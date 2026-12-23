from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar
from urllib.parse import parse_qs, urlsplit
from weakref import WeakValueDictionary

import aiosqlite
import certifi
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorClientSession
from pymongo import DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError, ServerSelectionTimeoutError

from bot.config import DEFAULT_LEVEL_UP_CHANNEL_ID, Settings

log = logging.getLogger(__name__)
from bot.database.models import (
    _AUTOQUEST_ACCESS_FIELDS,
    _BUG_REPORT_FIELDS,
    _COUPLE_FIELDS,
    _GUILD_CONFIG_FIELDS,
    _HUNTBOT_FIELDS,
    _LEDGER_FIELDS,
    _LIXI_ENVELOPE_FIELDS,
    _LOTTERY_FIELDS,
    _NEW_YEAR_CONFIG_FIELDS,
    _NEW_YEAR_WISH_FIELDS,
    _QUEST_FIELDS,
    _REDEEM_CODE_FIELDS,
    _SECRET_SANTA_CONFIG_FIELDS,
    _SECRET_SANTA_ENTRY_FIELDS,
    _TET_CONFIG_FIELDS,
    _TET_SPECIAL_EVENT_FIELDS,
    _TROLL_RULE_STORE_FIELDS,
    _UPDATE_DRAFT_FIELDS,
    _USER_BOT_BAN_FIELDS,
    _USER_ECONOMY_FIELDS,
    _USER_LOAN_FIELDS,
    _USER_QUEST_TRACKER_FIELDS,
    _USER_TET_FIELDS,
    _USER_TET_INVENTORY_FIELDS,
    _USER_WINTER_FIELDS,
    _VOICE_AI_CONFIG_FIELDS,
    _WINTER_CONFIG_FIELDS,
    _ZOO_FIELDS,
    DEFAULT_VOICE_STAY_CHANNEL_ID,
    DEFAULT_VOICE_STAY_GUILD_ID,
    TET_EVENT_KEYS,
    AutoQuestAccess,
    AutoResponderRule,
    AutoResponderStore,
    BirthdayConfig,
    BoosterConfig,
    BotPresenceConfig,
    BugReport,
    ConfessionConfig,
    ConfessionEntry,
    ConfessionReply,
    CoupleData,
    DailyQuestProgress,
    EconomyLedger,
    GachaConfig,
    GachaInventoryItem,
    GachaPayoutClaim,
    GachaRedeemKey,
    GiveawayTemplateConfig,
    GreeterConfig,
    GuildConfig,
    HuntbotState,
    LevelingConfig,
    LixiEnvelope,
    LotteryPool,
    NewYearConfig,
    NewYearWish,
    NoteReminder,
    Record,
    RedeemCode,
    SecretSantaConfig,
    SecretSantaEntry,
    TempVoiceConfig,
    TempVoiceRoom,
    TempVoiceUserPreset,
    TetConfig,
    TetEventKey,
    TetEventReminder,
    TetScheduledEvent,
    TetSpecialEventState,
    TicketConfig,
    TicketRecord,
    TrollRule,
    TrollRuleStore,
    UpdateDraft,
    UpdateProgressRecord,
    UserAnimal,
    UserBirthday,
    UserBotBan,
    UserEconomy,
    UserInventoryItem,
    UserLevelData,
    UserLoan,
    UserNotes,
    UserQuestTracker,
    UserTetData,
    UserTetInventory,
    UserWinterData,
    UserZooData,
    VoiceAIConfig,
    VotePollRecord,
    WinterConfig,
    default_gacha_tiers,
    default_tet_2027_schedules,
    format_autoquest_iso_utc,
    normalize_redeem_code,
    redeem_code_key,
)
from bot.utils.i18n import normalize_lang

R = TypeVar("R", bound=Record)
T = TypeVar("T")
Document = dict[str, Any]

_LEDGER_SEQ = itertools.count(1)


def _next_ledger_id() -> int:
    # 52-bit unique monotonic integer safe for both SQLite INTEGER and MongoDB/JSON numbers.
    ms = time.time_ns() // 1_000_000
    seq = next(_LEDGER_SEQ) & 0xFFF
    return ((ms & ((1 << 40) - 1)) << 12) | seq


def _reconcile_pair(primary: Any, alias: Any, baseline: Any) -> Any:
    if primary != baseline and alias == baseline:
        return primary
    if alias != baseline and primary == baseline:
        return alias
    return primary if primary == alias else (primary or alias)


def _sync_user_economy(item: UserEconomy, baseline: Document | None) -> None:
    if baseline is not None:
        base_cash = int(baseline.get("wallet", baseline.get("balance", 0)) or 0)
        base_streak = max(0, int(baseline.get("daily_streak", baseline.get("streak", 0)) or 0))
        base_cookies = max(0, int(baseline.get("cookies_received", baseline.get("cookies", 0)) or 0))
        base_give_day = str(baseline.get("give_day_vn") or baseline.get("daily_limit_date") or "")
        base_give_sent = max(0, int(baseline.get("give_sent_today", baseline.get("daily_given_amount", 0)) or 0))
        base_give_recv = max(0, int(baseline.get("give_recv_today", baseline.get("daily_received_amount", 0)) or 0))
    else:
        base_cash = 0
        base_streak = 0
        base_cookies = 0
        base_give_day = ""
        base_give_sent = 0
        base_give_recv = 0

    cash = int(_reconcile_pair(item.wallet, item.balance, base_cash) or 0)
    item.wallet = item.balance = cash
    item.infinite_balance = bool(item.infinite_balance)

    streak = max(0, int(_reconcile_pair(item.daily_streak, item.streak, base_streak) or 0))
    item.daily_streak = item.streak = streak

    cookies = max(0, int(_reconcile_pair(item.cookies_received, item.cookies, base_cookies) or 0))
    item.cookies_received = item.cookies = cookies

    give_day = str(_reconcile_pair(item.give_day_vn, item.daily_limit_date, base_give_day) or "")
    item.give_day_vn = item.daily_limit_date = give_day

    give_sent = max(0, int(_reconcile_pair(item.give_sent_today, item.daily_given_amount, base_give_sent) or 0))
    item.give_sent_today = item.daily_given_amount = give_sent

    give_recv = max(0, int(_reconcile_pair(item.give_recv_today, item.daily_received_amount, base_give_recv) or 0))
    item.give_recv_today = item.daily_received_amount = give_recv

    item.bank = max(0, int(item.bank or 0))
    item.__post_init__()


def record_body(item: Record) -> Document:
    if isinstance(item, UserEconomy):
        item.__post_init__()
    elif isinstance(item, LotteryPool):
        item.ends_at = item.closes = max(0, int(item.closes))
        item.total_pool = sum(item.entries.values())
    body = asdict(item)
    if isinstance(item, LevelingConfig):
        body["role_rewards"] = {str(key): value for key, value in item.role_rewards.items()}
        body["xp_multiplier_roles"] = {str(key): value for key, value in item.xp_multiplier_roles.items()}
        if not body.get("level_up_channel_id"):
            body["level_up_channel_id"] = DEFAULT_LEVEL_UP_CHANNEL_ID
    return body


_MODEL_FIELD_FILTERS: dict[type[Record], frozenset[str]] = {
    BugReport: _BUG_REPORT_FIELDS,
    GuildConfig: _GUILD_CONFIG_FIELDS,
    UserEconomy: _USER_ECONOMY_FIELDS,
    CoupleData: _COUPLE_FIELDS,
    LotteryPool: _LOTTERY_FIELDS,
    UserZooData: _ZOO_FIELDS,
    HuntbotState: _HUNTBOT_FIELDS,
    DailyQuestProgress: _QUEST_FIELDS,
    EconomyLedger: _LEDGER_FIELDS,
    LixiEnvelope: _LIXI_ENVELOPE_FIELDS,
    NewYearConfig: _NEW_YEAR_CONFIG_FIELDS,
    NewYearWish: _NEW_YEAR_WISH_FIELDS,
    RedeemCode: _REDEEM_CODE_FIELDS,
    SecretSantaConfig: _SECRET_SANTA_CONFIG_FIELDS,
    SecretSantaEntry: _SECRET_SANTA_ENTRY_FIELDS,
    TetConfig: _TET_CONFIG_FIELDS,
    TetSpecialEventState: _TET_SPECIAL_EVENT_FIELDS,
    TrollRuleStore: _TROLL_RULE_STORE_FIELDS,
    UpdateDraft: _UPDATE_DRAFT_FIELDS,
    UserBotBan: _USER_BOT_BAN_FIELDS,
    UserLoan: _USER_LOAN_FIELDS,
    UserQuestTracker: _USER_QUEST_TRACKER_FIELDS,
    UserTetData: _USER_TET_FIELDS,
    UserTetInventory: _USER_TET_INVENTORY_FIELDS,
    UserWinterData: _USER_WINTER_FIELDS,
    VoiceAIConfig: _VOICE_AI_CONFIG_FIELDS,
    WinterConfig: _WINTER_CONFIG_FIELDS,
}


async def get_user_tet_buff(
    target: Any,
    guild_id: int,
    user_id: int,
    buff_type: Literal["xp_boost", "work_boost"],
    now: float | None = None,
) -> int:
    stamp = time.time() if now is None else float(now)
    data: UserTetData | None = None
    find_fn = getattr(target, "find", None)
    if callable(find_fn):
        data = await find_fn(UserTetData, guild_id, user_id)
    else:
        getter = getattr(target, "get_user_tet_data", None)
        if callable(getter):
            data = await getter(guild_id, user_id)
    if (
        data is None
        or data.active_buff_type != buff_type
        or data.active_buff_percent <= 0
        or data.active_buff_until is None
        or stamp >= data.active_buff_until
    ):
        return 0
    return int(data.active_buff_percent)


class Transaction(ABC):
    def __init__(self) -> None:
        self._wallet_baselines: dict[tuple[int, int], Document] = {}
        self._logged_deltas: dict[tuple[int, int, str], int] = {}
        self._cleared_debts: list[tuple[int, int, int, int, bool]] = []

    def reset_tracking(self) -> None:
        self._wallet_baselines.clear()
        self._logged_deltas.clear()
        self._cleared_debts.clear()

    @abstractmethod
    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        raise NotImplementedError

    @abstractmethod
    async def read_by_key(self, bucket: str, key: int) -> Document | None:
        raise NotImplementedError

    @abstractmethod
    async def _put_raw(self, item: Record) -> None:
        raise NotImplementedError

    async def _ensure_wallet_baseline(self, guild: int, key: int) -> Document:
        pair = (guild, key)
        if pair not in self._wallet_baselines:
            existing = await self.read(UserEconomy.bucket, guild, key)
            self._wallet_baselines[pair] = deepcopy(existing) if existing is not None else {}
        return self._wallet_baselines[pair]

    async def log_economy_ledger(
        self,
        guild: int,
        user_id: int,
        *,
        delta: int,
        account: Literal["wallet", "bank"] = "wallet",
        reason: str,
        balance_after: int,
        ts: float | None = None,
    ) -> EconomyLedger | None:
        if int(delta) == 0:
            return None
        await self._ensure_wallet_baseline(guild, user_id)
        stamp = int(time.time() if ts is None else ts)
        entry = EconomyLedger(
            guild_id=guild,
            id=_next_ledger_id(),
            user_id=user_id,
            delta=int(delta),
            account=account,
            reason=reason,
            balance_after=int(balance_after),
            ts=max(1, stamp),
        )
        await self._put_raw(entry)
        dkey = (guild, user_id, entry.account)
        self._logged_deltas[dkey] = self._logged_deltas.get(dkey, 0) + entry.delta
        return entry

    async def apply_wallet_delta(
        self,
        guild_id: int,
        user_id: int,
        delta: int,
        *,
        reason: str = "wallet_credit",
        ts: float | None = None,
    ) -> tuple[UserEconomy, bool]:
        wallet = await self.get(UserEconomy, guild_id, user_id)
        old_wallet = int(wallet.wallet)
        old_inf = bool(wallet.infinite_balance)
        step = int(delta)
        if not (wallet.infinite_balance and step < 0):
            wallet.wallet = wallet.balance = old_wallet + step
        if step != 0 and not (wallet.infinite_balance and step < 0):
            await self.log_economy_ledger(
                guild_id,
                user_id,
                delta=step,
                account="wallet",
                reason=reason,
                balance_after=wallet.wallet,
                ts=ts,
            )
        await self.put(wallet)
        debt_cleared = (
            not old_inf
            and old_wallet < 0
            and (wallet.infinite_balance or wallet.wallet >= 0)
        )
        return wallet, debt_cleared

    credit_user_wallet = apply_wallet_delta

    async def put(self, item: Record) -> None:
        if isinstance(item, UserEconomy):
            baseline = await self._ensure_wallet_baseline(item.guild_id, item.id)
            _sync_user_economy(item, baseline)
            old_wallet = int(baseline.get("wallet", baseline.get("balance", 0)) or 0)
            old_inf = bool(baseline.get("infinite_balance", False))
            old_bank = max(0, int(baseline.get("bank", 0) or 0))
            await self._put_raw(item)

            if not old_inf and old_wallet < 0 and (item.infinite_balance or item.wallet >= 0):
                await self._mark_user_loans_repaid_in_tx(item.guild_id, item.id)
                self._cleared_debts.append(
                    (
                        item.guild_id,
                        item.id,
                        old_wallet,
                        int(item.wallet),
                        bool(item.infinite_balance),
                    )
                )

            wallet_diff = (item.wallet - old_wallet) - self._logged_deltas.get(
                (item.guild_id, item.id, "wallet"), 0
            )
            if wallet_diff != 0:
                await self.log_economy_ledger(
                    item.guild_id,
                    item.id,
                    delta=wallet_diff,
                    account="wallet",
                    reason="wallet_sync",
                    balance_after=item.wallet,
                )
            bank_diff = (item.bank - old_bank) - self._logged_deltas.get(
                (item.guild_id, item.id, "bank"), 0
            )
            if bank_diff != 0:
                await self.log_economy_ledger(
                    item.guild_id,
                    item.id,
                    delta=bank_diff,
                    account="bank",
                    reason="bank_sync",
                    balance_after=item.bank,
                )
            self._wallet_baselines[(item.guild_id, item.id)] = record_body(item)
            self._logged_deltas.pop((item.guild_id, item.id, "wallet"), None)
            self._logged_deltas.pop((item.guild_id, item.id, "bank"), None)
            return

        await self._put_raw(item)

    async def _mark_user_loans_repaid_in_tx(
        self, guild_id: int, user_id: int
    ) -> int:
        rows = await self.ranked(UserLoan.bucket, guild_id, None)
        updated = 0
        for row in rows:
            if int(row.get("user_id", 0) or 0) != int(user_id):
                continue
            status = str(row.get("status", "")).strip().lower()
            if status not in ("active", "overdue"):
                continue
            filtered = {k: v for k, v in row.items() if k in _USER_LOAN_FIELDS}
            loan = UserLoan(**filtered)
            loan.status = "repaid"
            loan.remaining = 0
            loan.__post_init__()
            await self._put_raw(loan)
            updated += 1
        return updated

    @abstractmethod
    async def delete(self, item: Record) -> None:
        raise NotImplementedError

    @abstractmethod
    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        raise NotImplementedError

    @abstractmethod
    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        raise NotImplementedError

    async def find(self, model: type[R], guild: int, key: int = 0) -> R | None:
        data = await self.read(model.bucket, guild, key)
        if data is None:
            if model is UserEconomy:
                self._wallet_baselines.setdefault((guild, key), {})
            return None
        if model is UserEconomy:
            self._wallet_baselines.setdefault((guild, key), deepcopy(data))
            cash = data.get("wallet", data.get("balance", 0))
            if data.get("balance", 0) and not data.get("wallet", 0):
                cash = data["balance"]
            data = dict(data)
            data["wallet"] = data["balance"] = cash
            data["infinite_balance"] = bool(data.get("infinite_balance", False))
            streak = data.get("daily_streak", data.get("streak", 0))
            if data.get("streak", 0) and not data.get("daily_streak", 0):
                streak = data["streak"]
            data["daily_streak"] = data["streak"] = streak
        if model is LevelingConfig:
            data = dict(data)
            if not data.get("level_up_channel_id"):
                data["level_up_channel_id"] = DEFAULT_LEVEL_UP_CHANNEL_ID
        if model is GuildConfig:
            data = dict(data)
            if (
                int(guild) == DEFAULT_VOICE_STAY_GUILD_ID
                and "voice_stay_enabled" not in data
                and not data.get("voice_stay_channel_id")
            ):
                data["voice_stay_enabled"] = True
                data["voice_stay_channel_id"] = DEFAULT_VOICE_STAY_CHANNEL_ID
        allowed = _MODEL_FIELD_FILTERS.get(model)
        if allowed is not None:
            data = {k: v for k, v in data.items() if k in allowed}
        return model(**data)

    async def get(self, model: type[R], guild: int, key: int = 0) -> R:
        found = await self.find(model, guild, key)
        if found is not None:
            return found
        if model is GuildConfig and int(guild) == DEFAULT_VOICE_STAY_GUILD_ID:
            return GuildConfig(
                guild_id=guild,
                voice_stay_enabled=True,
                voice_stay_channel_id=DEFAULT_VOICE_STAY_CHANNEL_ID,
                voice_stay_mute=True,
                voice_stay_deaf=True,
            )  # type: ignore[return-value]
        return model(guild, key)


class Repository(ABC):
    def __init__(self) -> None:
        self._users: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
        self._config: dict[int, GuildConfig] = {}
        self._config_writer = asyncio.Lock()
        self._presence_writer = asyncio.Lock()
        self._autoresponder_writer = asyncio.Lock()
        self._troll_writer = asyncio.Lock()
        self._voice_ai_writer = asyncio.Lock()
        self._winter_writer = asyncio.Lock()
        self._santa_writer = asyncio.Lock()
        self._new_year_writer = asyncio.Lock()
        self._tet_writer = asyncio.Lock()
        self._debt_cleared_callbacks: list[
            Callable[[int, int, int, int, bool], Awaitable[None]]
        ] = []

    def on_debt_cleared(
        self, callback: Callable[[int, int, int, int, bool], Awaitable[None]]
    ) -> None:
        if callback not in self._debt_cleared_callbacks:
            self._debt_cleared_callbacks.append(callback)

    async def _emit_cleared_debts(
        self, events: Sequence[tuple[int, int, int, int, bool]]
    ) -> None:
        if not events or not self._debt_cleared_callbacks:
            return
        deduped: dict[tuple[int, int], tuple[int, int, int, int, bool]] = {}
        for event in events:
            deduped[(event[0], event[1])] = event
        for guild_id, user_id, old_wallet, new_wallet, new_inf in deduped.values():
            for callback in list(self._debt_cleared_callbacks):
                try:
                    await callback(guild_id, user_id, old_wallet, new_wallet, new_inf)
                except Exception:
                    log.exception(
                        "Error in debt-cleared callback for guild=%s user=%s",
                        guild_id,
                        user_id,
                    )

    async def mutate(self, guild: int, users: tuple[int, ...], operation: Callable[[Transaction], Awaitable[T]]) -> T:
        async with AsyncExitStack() as stack:
            for user in sorted(set(users)):
                lock = self._users.setdefault((guild, user), asyncio.Lock())
                await stack.enter_async_context(lock)
            return await self.run(operation)

    async def config(self, guild: int) -> GuildConfig:
        if guild not in self._config:
            loaded = await self.get(GuildConfig, guild)
            self._config.setdefault(guild, loaded)
        return deepcopy(self._config[guild])

    @abstractmethod
    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    async def get(self, model: type[R], guild: int, key: int = 0) -> R:
        return await self.run(lambda tx: tx.get(model, guild, key))

    async def find(self, model: type[R], guild: int, key: int = 0) -> R | None:
        return await self.run(lambda tx: tx.find(model, guild, key))

    async def save(self, item: Record) -> None:
        if isinstance(item, UserEconomy):
            await self.mutate(item.guild_id, (item.id,), lambda tx: tx.put(item))
        else:
            await self.run(lambda tx: tx.put(item))
        if isinstance(item, GuildConfig):
            self._config[item.guild_id] = deepcopy(item)

    async def ranked(
        self, model: type[R], guild: int, limit: int | None
    ) -> list[Document]:
        return await self.run(lambda tx: tx.ranked(model.bucket, guild, limit))

    async def due(self, model: type[R], cutoff: int) -> list[Document]:
        return await self.run(lambda tx: tx.due(model.bucket, cutoff))

    async def delete(self, item: Record) -> None:
        await self.run(lambda tx: tx.delete(item))

    @staticmethod
    def _short_record_key(value: str) -> int | None:
        if len(value) != 10 or any(ch not in "0123456789abcdef" for ch in value):
            return None
        return int(value, 16)

    @staticmethod
    def _draft_record_key(value: str) -> int | None:
        cleaned = value.strip().lower()
        if len(cleaned) != 8 or any(ch not in "0123456789abcdef" for ch in cleaned):
            return None
        return int(cleaned, 16)

    async def create_update_draft(self, item: UpdateDraft) -> None:
        item.__post_init__()

        async def create(tx: Transaction) -> None:
            if await tx.find(UpdateDraft, item.guild_id, item.id) is not None:
                raise ValueError("duplicate update draft")
            cutoff = item.created_at - (7 * 86400)
            if cutoff > 0:
                for row in await tx.ranked(UpdateDraft.bucket, item.guild_id, None):
                    if float(row.get("created_at", 0) or 0) < cutoff:
                        stale_key = int(row.get("id", 0) or 0)
                        await tx.delete(UpdateDraft(guild_id=item.guild_id, id=stale_key))
            await tx.put(item)

        await self.run(create)

    async def get_update_draft(self, guild: int, draft_id: str) -> UpdateDraft | None:
        key = self._draft_record_key(draft_id)
        if key is None:
            return None
        return await self.find(UpdateDraft, guild, key)

    async def update_update_draft(self, item: UpdateDraft) -> None:
        item.__post_init__()

        async def update(tx: Transaction) -> None:
            if await tx.find(UpdateDraft, item.guild_id, item.id) is None:
                raise ValueError("unknown update draft")
            await tx.put(item)

        await self.run(update)

    async def delete_update_draft(self, guild: int, draft_id: str) -> bool:
        key = self._draft_record_key(draft_id)
        if key is None:
            return False

        async def remove(tx: Transaction) -> bool:
            existing = await tx.find(UpdateDraft, guild, key)
            if existing is None:
                return False
            await tx.delete(existing)
            return True

        return await self.run(remove)

    async def create_update_progress(self, item: UpdateProgressRecord) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(UpdateProgressRecord, item.guild_id, item.id) is not None:
                raise ValueError("duplicate tracker")
            await tx.put(item)
        await self.run(create)

    async def get_update_progress(self, guild: int, tracker_id: str) -> UpdateProgressRecord | None:
        key = self._short_record_key(tracker_id)
        return await self.find(UpdateProgressRecord, guild, key) if key is not None else None

    async def list_update_progress(self, guild: int) -> list[UpdateProgressRecord]:
        return [UpdateProgressRecord(**row) for row in await self.ranked(UpdateProgressRecord, guild, None)]

    async def update_update_progress(self, item: UpdateProgressRecord) -> None:
        async def update(tx: Transaction) -> None:
            if await tx.find(UpdateProgressRecord, item.guild_id, item.id) is None:
                raise ValueError("unknown tracker")
            await tx.put(item)
        await self.run(update)

    async def delete_update_progress(self, item: UpdateProgressRecord) -> None:
        await self.delete(item)

    async def create_vote_poll(self, item: VotePollRecord) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(VotePollRecord, item.guild_id, item.id) is not None:
                raise ValueError("duplicate poll")
            await tx.put(item)
        await self.run(create)

    async def get_vote_poll(self, guild: int, poll_id: str) -> VotePollRecord | None:
        key = self._short_record_key(poll_id)
        return await self.find(VotePollRecord, guild, key) if key is not None else None

    async def list_vote_polls(self, guild: int) -> list[VotePollRecord]:
        polls = [VotePollRecord(**row) for row in await self.ranked(VotePollRecord, guild, None)]
        return sorted(polls, key=lambda item: item.created_at, reverse=True)

    async def update_vote_poll(self, item: VotePollRecord) -> None:
        async def update(tx: Transaction) -> None:
            if await tx.find(VotePollRecord, item.guild_id, item.id) is None:
                raise ValueError("unknown poll")
            await tx.put(item)
        await self.run(update)

    async def delete_vote_poll(self, item: VotePollRecord) -> None:
        await self.delete(item)

    async def due_vote_polls(self, cutoff: float) -> list[VotePollRecord]:
        return [VotePollRecord(**row) for row in await self.due(VotePollRecord, int(cutoff))]

    async def get_booster_config(self, guild_id: int) -> BoosterConfig:
        return await self.get(BoosterConfig, guild_id)

    async def upsert_booster_config(self, config: BoosterConfig) -> None:
        await self.mutate(config.guild_id, (0,), lambda tx: tx.put(config))

    async def get_ticket_config(self, guild_id: int) -> TicketConfig:
        return await self.get(TicketConfig, guild_id)

    async def get_temp_voice_config(self, guild_id: int) -> TempVoiceConfig:
        return await self.get(TempVoiceConfig, guild_id)

    async def get_voice_ai_config(self, guild_id: int) -> VoiceAIConfig:
        return await self.get(VoiceAIConfig, guild_id)

    async def upsert_voice_ai_config(self, config: VoiceAIConfig) -> VoiceAIConfig:
        config.__post_init__()
        async with self._voice_ai_writer:
            await self.save(config)
            return deepcopy(config)

    async def update_voice_ai_config(
        self, guild_id: int, **changes: Any
    ) -> VoiceAIConfig:
        async def update(tx: Transaction) -> VoiceAIConfig:
            current = await tx.get(VoiceAIConfig, guild_id)
            for name, value in changes.items():
                if name in _VOICE_AI_CONFIG_FIELDS and name not in ("guild_id", "id"):
                    setattr(current, name, value)
            current.__post_init__()
            await tx.put(current)
            return current

        async with self._voice_ai_writer:
            return deepcopy(await self.run(update))

    async def get_winter_config(self, guild_id: int) -> WinterConfig:
        return await self.get(WinterConfig, guild_id)

    async def upsert_winter_config(self, config: WinterConfig) -> WinterConfig:
        config.__post_init__()
        async with self._winter_writer:
            await self.save(config)
            return deepcopy(config)

    async def update_winter_config(
        self, guild_id: int, **changes: Any
    ) -> WinterConfig:
        async def update(tx: Transaction) -> WinterConfig:
            current = await tx.get(WinterConfig, guild_id)
            for name, value in changes.items():
                if name in _WINTER_CONFIG_FIELDS and name not in ("guild_id", "id"):
                    setattr(current, name, value)
            current.__post_init__()
            await tx.put(current)
            return current

        async with self._winter_writer:
            return deepcopy(await self.run(update))

    async def get_user_winter_data(
        self, guild_id: int, user_id: int
    ) -> UserWinterData:
        return await self.get(UserWinterData, guild_id, user_id)

    async def upsert_user_winter_data(
        self, data: UserWinterData
    ) -> UserWinterData:
        data.__post_init__()
        await self.mutate(data.guild_id, (data.id,), lambda tx: tx.put(data))
        return deepcopy(data)

    async def list_user_winter_data(self, guild_id: int) -> list[UserWinterData]:
        rows = await self.ranked(UserWinterData, guild_id, None)
        return [
            UserWinterData(
                **{k: v for k, v in row.items() if k in _USER_WINTER_FIELDS}
            )
            for row in rows
        ]

    async def reset_winter_season(self, guild_id: int) -> WinterConfig:
        async def reset_all(tx: Transaction) -> WinterConfig:
            cfg = await tx.get(WinterConfig, guild_id)
            cfg.snowman_snowflakes = 0
            cfg.snowman_level = 1
            cfg.season_closed = False
            await tx.put(cfg)
            for row in await tx.ranked(UserWinterData.bucket, guild_id, None):
                uid = int(row.get("id", 0) or 0)
                await tx.delete(UserWinterData(guild_id=guild_id, id=uid))
            return cfg

        async with self._winter_writer:
            return deepcopy(await self.run(reset_all))

    async def closeout_winter_season(
        self,
        guild_id: int,
        *,
        rate: int = 15,
        now: float | None = None,
    ) -> tuple[WinterConfig, int, int]:
        coin_rate = max(1, int(rate))
        stamp = time.time() if now is None else float(now)

        async def closeout(tx: Transaction) -> tuple[WinterConfig, int, int]:
            cfg = await tx.get(WinterConfig, guild_id)
            if cfg.season_closed:
                return cfg, 0, 0
            cfg.winter_theme_enabled = False
            cfg.enabled = False
            cfg.season_closed = True
            converted_users = 0
            total_coins = 0
            for row in await tx.ranked(UserWinterData.bucket, guild_id, None):
                u_win = UserWinterData(
                    **{k: v for k, v in row.items() if k in _USER_WINTER_FIELDS}
                )
                if u_win.snowflakes <= 0:
                    continue
                payout = u_win.snowflakes * coin_rate
                eco = await tx.get(UserEconomy, guild_id, u_win.id)
                eco.wallet += payout
                eco.balance = eco.wallet
                await tx.log_economy_ledger(
                    guild_id,
                    u_win.id,
                    delta=payout,
                    account="wallet",
                    reason="winter_closeout",
                    balance_after=eco.wallet,
                    ts=stamp,
                )
                await tx.put(eco)
                u_win.snowflakes = 0
                await tx.put(u_win)
                converted_users += 1
                total_coins += payout
            await tx.put(cfg)
            return cfg, converted_users, total_coins

        async with self._winter_writer:
            cfg, users, coins = await self.run(closeout)
            return deepcopy(cfg), users, coins

    async def exchange_winter_snowflakes(
        self,
        guild_id: int,
        user_id: int,
        amount: int,
        *,
        rate: int = 15,
        now: float | None = None,
    ) -> tuple[str, UserWinterData, int, int]:
        qty = max(1, int(amount))
        coin_rate = max(1, int(rate))
        stamp = time.time() if now is None else float(now)

        async def exchange(tx: Transaction) -> tuple[str, UserWinterData, int, int]:
            u_win = await tx.get(UserWinterData, guild_id, user_id)
            if u_win.snowflakes < qty:
                return "insufficient_snowflakes", u_win, 0, 0
            u_win.snowflakes -= qty
            payout = qty * coin_rate
            eco = await tx.get(UserEconomy, guild_id, user_id)
            eco.wallet += payout
            eco.balance = eco.wallet
            await tx.log_economy_ledger(
                guild_id,
                user_id,
                delta=payout,
                account="wallet",
                reason="winter_shop_exchange",
                balance_after=eco.wallet,
                ts=stamp,
            )
            await tx.put(u_win)
            await tx.put(eco)
            return "ok", u_win, payout, eco.wallet

        status, updated, payout, wallet_after = await self.mutate(
            guild_id, (user_id,), exchange
        )
        return status, deepcopy(updated), payout, wallet_after

    async def buy_winter_shop_item(
        self,
        guild_id: int,
        user_id: int,
        item_key: str,
        cost: int,
    ) -> tuple[str, UserWinterData]:
        price = max(1, int(cost))

        async def purchase(tx: Transaction) -> tuple[str, UserWinterData]:
            u_win = await tx.get(UserWinterData, guild_id, user_id)
            if item_key == "vip_frame" and u_win.vip_frost_frame:
                return "already_owned", u_win
            if item_key == "event_role" and u_win.bought_event_role:
                return "already_owned", u_win
            if u_win.snowflakes < price:
                return "insufficient_snowflakes", u_win
            u_win.snowflakes -= price
            if item_key == "vip_frame":
                u_win.vip_frost_frame = True
            elif item_key == "luck_charm":
                u_win.winter_luck_charms += 1
                eco = await tx.get(UserEconomy, guild_id, user_id)
                eco.inventory["charm"] = eco.inventory.get("charm", 0) + 1
                eco.luck_points += 15
                await tx.put(eco)
            elif item_key == "event_role":
                u_win.bought_event_role = True
            else:
                return "unknown_item", u_win
            await tx.put(u_win)
            return "ok", u_win

        status, updated = await self.mutate(guild_id, (user_id,), purchase)
        return status, deepcopy(updated)

    async def get_secret_santa_config(self, guild_id: int) -> SecretSantaConfig:
        return await self.get(SecretSantaConfig, guild_id)

    async def get_secret_santa_entry(
        self, guild_id: int, user_id: int
    ) -> SecretSantaEntry | None:
        return await self.find(SecretSantaEntry, guild_id, user_id)

    async def list_secret_santa_entries(self, guild_id: int) -> list[SecretSantaEntry]:
        rows = await self.ranked(SecretSantaEntry, guild_id, None)
        entries = [
            SecretSantaEntry(
                **{k: v for k, v in row.items() if k in _SECRET_SANTA_ENTRY_FIELDS}
            )
            for row in rows
        ]
        entries.sort(key=lambda item: (item.created_at, item.id))
        return entries

    async def register_secret_santa(
        self,
        guild_id: int,
        user_id: int,
        *,
        wish_note: str,
        gift_amount: int,
        now: float | None = None,
    ) -> tuple[str, SecretSantaEntry | None, int]:
        amount = max(0, int(gift_amount))
        stamp = time.time() if now is None else float(now)

        async def register(
            tx: Transaction,
        ) -> tuple[str, SecretSantaEntry | None, int]:
            cfg = await tx.get(SecretSantaConfig, guild_id)
            if cfg.drawn:
                return "already_drawn", None, 0
            if await tx.find(SecretSantaEntry, guild_id, user_id) is not None:
                return "already_registered", None, 0
            eco = await tx.get(UserEconomy, guild_id, user_id)
            if amount > 0:
                if eco.infinite_balance:
                    pass
                elif eco.wallet < 0 or eco.wallet < amount:
                    return "insufficient_funds", None, eco.wallet
                else:
                    eco.wallet -= amount
                    eco.balance = eco.wallet
                    await tx.log_economy_ledger(
                        guild_id,
                        user_id,
                        delta=-amount,
                        account="wallet",
                        reason="secret_santa_register",
                        balance_after=eco.wallet,
                        ts=stamp,
                    )
                    await tx.put(eco)
            entry = SecretSantaEntry(
                guild_id=guild_id,
                id=user_id,
                wish_note=wish_note,
                gift_amount=amount,
                created_at=stamp,
            )
            await tx.put(entry)
            return "ok", entry, eco.wallet

        async with self._santa_writer:
            status, entry, wallet_after = await self.mutate(
                guild_id, (user_id,), register
            )
            return status, deepcopy(entry), wallet_after

    async def cancel_secret_santa(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> tuple[str, int, int]:
        stamp = time.time() if now is None else float(now)

        async def cancel(tx: Transaction) -> tuple[str, int, int]:
            cfg = await tx.get(SecretSantaConfig, guild_id)
            if cfg.drawn:
                return "already_drawn", 0, 0
            entry = await tx.find(SecretSantaEntry, guild_id, user_id)
            if entry is None:
                return "not_registered", 0, 0
            eco = await tx.get(UserEconomy, guild_id, user_id)
            refund = entry.gift_amount
            if refund > 0:
                eco.wallet += refund
                eco.balance = eco.wallet
                await tx.log_economy_ledger(
                    guild_id,
                    user_id,
                    delta=refund,
                    account="wallet",
                    reason="secret_santa_refund",
                    balance_after=eco.wallet,
                    ts=stamp,
                )
                await tx.put(eco)
            await tx.delete(entry)
            return "ok", refund, eco.wallet

        async with self._santa_writer:
            return await self.mutate(guild_id, (user_id,), cancel)

    async def draw_secret_santa(
        self,
        guild_id: int,
        pairings: dict[int, int],
        *,
        now: float | None = None,
    ) -> tuple[str, list[SecretSantaEntry]]:
        stamp = time.time() if now is None else float(now)
        participants = tuple(sorted(set(pairings.keys()) | set(pairings.values())))

        async def draw(tx: Transaction) -> tuple[str, list[SecretSantaEntry]]:
            cfg = await tx.get(SecretSantaConfig, guild_id)
            if cfg.drawn:
                return "already_drawn", []
            updated: list[SecretSantaEntry] = []
            for sender_id, receiver_id in pairings.items():
                entry = await tx.find(SecretSantaEntry, guild_id, sender_id)
                if entry is None:
                    return "stale_entries", []
                entry.matched_receiver_id = receiver_id
                entry.delivered = True
                await tx.put(entry)
                if entry.gift_amount > 0:
                    recv_eco = await tx.get(UserEconomy, guild_id, receiver_id)
                    recv_eco.wallet += entry.gift_amount
                    recv_eco.balance = recv_eco.wallet
                    await tx.log_economy_ledger(
                        guild_id,
                        receiver_id,
                        delta=entry.gift_amount,
                        account="wallet",
                        reason="secret_santa_gift",
                        balance_after=recv_eco.wallet,
                        ts=stamp,
                    )
                    await tx.put(recv_eco)
                updated.append(entry)
            cfg.drawn = True
            cfg.drawn_at = stamp
            await tx.put(cfg)
            return "ok", updated

        async with self._santa_writer:
            status, entries = await self.mutate(guild_id, participants, draw)
            return status, deepcopy(entries)

    async def reset_secret_santa_round(
        self, guild_id: int, *, now: float | None = None
    ) -> SecretSantaConfig:
        stamp = time.time() if now is None else float(now)

        async def reset_round(tx: Transaction) -> SecretSantaConfig:
            cfg = await tx.get(SecretSantaConfig, guild_id)
            was_drawn = cfg.drawn
            for row in await tx.ranked(SecretSantaEntry.bucket, guild_id, None):
                entry = SecretSantaEntry(
                    **{k: v for k, v in row.items() if k in _SECRET_SANTA_ENTRY_FIELDS}
                )
                if not was_drawn and entry.gift_amount > 0:
                    eco = await tx.get(UserEconomy, guild_id, entry.id)
                    eco.wallet += entry.gift_amount
                    eco.balance = eco.wallet
                    await tx.log_economy_ledger(
                        guild_id,
                        entry.id,
                        delta=entry.gift_amount,
                        account="wallet",
                        reason="secret_santa_refund",
                        balance_after=eco.wallet,
                        ts=stamp,
                    )
                    await tx.put(eco)
                await tx.delete(entry)
            cfg.drawn = False
            cfg.drawn_at = None
            cfg.round_id += 1
            await tx.put(cfg)
            return cfg

        async with self._santa_writer:
            return deepcopy(await self.run(reset_round))

    async def get_user_quest_tracker(
        self, guild_id: int, user_id: int
    ) -> UserQuestTracker:
        return await self.get(UserQuestTracker, guild_id, user_id)

    async def upsert_user_quest_tracker(
        self, tracker: UserQuestTracker
    ) -> UserQuestTracker:
        tracker.__post_init__()
        await self.mutate(tracker.guild_id, (tracker.id,), lambda tx: tx.put(tracker))
        return deepcopy(tracker)

    async def get_new_year_config(self, guild_id: int) -> NewYearConfig:
        return await self.get(NewYearConfig, guild_id)

    async def update_new_year_config(
        self, guild_id: int, **changes: Any
    ) -> NewYearConfig:
        async def update(tx: Transaction) -> NewYearConfig:
            current = await tx.get(NewYearConfig, guild_id)
            for name, value in changes.items():
                if name in _NEW_YEAR_CONFIG_FIELDS and name not in ("guild_id", "id"):
                    setattr(current, name, value)
            current.__post_init__()
            await tx.put(current)
            return current

        async with self._new_year_writer:
            return deepcopy(await self.run(update))

    async def list_pending_new_year_configs(self) -> list[NewYearConfig]:
        rows = await self.due(NewYearConfig, 1)
        return [
            NewYearConfig(
                **{k: v for k, v in row.items() if k in _NEW_YEAR_CONFIG_FIELDS}
            )
            for row in rows
        ]

    async def claim_new_year_chest(
        self,
        guild_id: int,
        user_id: int,
        *,
        reward_coins: int = 2027,
        now: float | None = None,
    ) -> tuple[str, int]:
        stamp = time.time() if now is None else float(now)
        coins = max(1, int(reward_coins))

        async def claim(tx: Transaction) -> tuple[str, int]:
            cfg = await tx.get(NewYearConfig, guild_id)
            if cfg.chest_active_until <= 0 or stamp > cfg.chest_active_until:
                return "expired", 0
            if user_id in cfg.claimed_user_ids:
                return "already_claimed", 0
            cfg.claimed_user_ids.append(user_id)
            cfg.__post_init__()
            await tx.put(cfg)
            eco = await tx.get(UserEconomy, guild_id, user_id)
            eco.wallet += coins
            eco.balance = eco.wallet
            await tx.log_economy_ledger(
                guild_id,
                user_id,
                delta=coins,
                account="wallet",
                reason="new_year_2027_chest",
                balance_after=eco.wallet,
                ts=stamp,
            )
            await tx.put(eco)
            return "ok", eco.wallet

        async with self._new_year_writer:
            return await self.mutate(guild_id, (user_id,), claim)

    async def get_new_year_wish(
        self, guild_id: int, user_id: int
    ) -> NewYearWish | None:
        return await self.find(NewYearWish, guild_id, user_id)

    async def upsert_new_year_wish(self, wish: NewYearWish) -> NewYearWish:
        wish.__post_init__()
        await self.mutate(wish.guild_id, (wish.id,), lambda tx: tx.put(wish))
        return deepcopy(wish)

    async def list_new_year_wishes(
        self,
        guild_id: int,
        *,
        visibility: str | None = None,
        limit: int | None = 50,
    ) -> list[NewYearWish]:
        rows = await self.ranked(NewYearWish, guild_id, limit)
        wishes = [
            NewYearWish(
                **{k: v for k, v in row.items() if k in _NEW_YEAR_WISH_FIELDS}
            )
            for row in rows
        ]
        if visibility is not None:
            wishes = [w for w in wishes if w.visibility == visibility]
        return wishes

    async def get_redeem_code(self, guild_id: int, code: str) -> RedeemCode | None:
        normalized = normalize_redeem_code(code)
        if not normalized:
            return None
        found = await self.find(RedeemCode, guild_id, redeem_code_key(normalized))
        if found is None or found.code != normalized:
            return None
        return deepcopy(found)

    async def create_redeem_code(self, record: RedeemCode) -> RedeemCode:
        record.__post_init__()
        key = record.id

        async def _create(tx: Transaction) -> RedeemCode:
            existing = await tx.find(RedeemCode, record.guild_id, key)
            if existing is not None and existing.active and existing.code == record.code:
                raise ValueError("already_exists")
            await tx.put(record)
            return record

        created = await self.mutate(record.guild_id, (0, key), _create)
        return deepcopy(created)

    async def deactivate_redeem_code(
        self, guild_id: int, code: str
    ) -> RedeemCode | None:
        normalized = normalize_redeem_code(code)
        if not normalized:
            return None
        key = redeem_code_key(normalized)

        async def _deactivate(tx: Transaction) -> RedeemCode | None:
            existing = await tx.find(RedeemCode, guild_id, key)
            if existing is None or existing.code != normalized or not existing.active:
                return None
            existing.active = False
            await tx.put(existing)
            return existing

        updated = await self.mutate(guild_id, (0, key), _deactivate)
        return deepcopy(updated) if updated is not None else None

    async def list_redeem_codes(
        self, guild_id: int, *, active_only: bool = True
    ) -> list[RedeemCode]:
        rows = await self.ranked(RedeemCode, guild_id, None)
        items: list[RedeemCode] = []
        for row in rows:
            filtered = {k: v for k, v in row.items() if k in _REDEEM_CODE_FIELDS}
            item = RedeemCode(**filtered)
            if active_only and not item.active:
                continue
            items.append(item)
        items.sort(key=lambda r: (r.created_at, r.code), reverse=True)
        return items

    async def redeem_code_atomic(
        self,
        guild_id: int,
        code: str,
        user_id: int,
        *,
        now: float | None = None,
    ) -> tuple[
        Literal["ok", "not_found", "expired", "already_claimed", "exhausted"],
        RedeemCode | None,
        UserEconomy | None,
        bool,
    ]:
        normalized = normalize_redeem_code(code)
        if not normalized:
            return "not_found", None, None, False
        key = redeem_code_key(normalized)
        stamp = time.time() if now is None else float(now)

        async def _redeem(
            tx: Transaction,
        ) -> tuple[
            Literal["ok", "not_found", "expired", "already_claimed", "exhausted"],
            RedeemCode | None,
            UserEconomy | None,
            bool,
        ]:
            record = await tx.find(RedeemCode, guild_id, key)
            if record is None or record.code != normalized or not record.active:
                return "not_found", None, None, False
            if record.expires_at is not None and stamp >= record.expires_at:
                return "expired", record, None, False
            if user_id in record.claimed_by:
                return "already_claimed", record, None, False
            if record.max_uses > 0 and record.used_count >= record.max_uses:
                return "exhausted", record, None, False

            record.used_count += 1
            record.claimed_by.append(user_id)
            await tx.put(record)

            debt_cleared = False
            if record.mooncoin > 0:
                wallet, debt_cleared = await tx.credit_user_wallet(
                    guild_id,
                    user_id,
                    record.mooncoin,
                    reason=f"redeem:{record.code}",
                    ts=stamp,
                )
            else:
                wallet = await tx.get(UserEconomy, guild_id, user_id)

            if record.xp > 0:
                from bot.economy.engine import apply_xp_gain
                from bot.services.leveling import gain_xp

                await apply_xp_gain(
                    tx,
                    wallet,
                    record.xp,
                    now=stamp,
                    clamp_daily=False,
                    preserve_first_chat=True,
                )
                await tx.put(wallet)
                lvl_user = await tx.get(UserLevelData, guild_id, user_id)
                gain_xp(lvl_user, record.xp)
                await tx.put(lvl_user)

            if record.snowflakes > 0:
                u_win = await tx.get(UserWinterData, guild_id, user_id)
                u_win.snowflakes += record.snowflakes
                await tx.put(u_win)

            return "ok", record, wallet, debt_cleared

        status, rec, eco, cleared = await self.mutate(
            guild_id, (user_id, key), _redeem
        )
        return (
            status,
            deepcopy(rec) if rec is not None else None,
            deepcopy(eco) if eco is not None else None,
            cleared,
        )

    async def get_active_or_overdue_loan(
        self, guild_id: int, user_id: int
    ) -> UserLoan | None:
        rows = await self.ranked(UserLoan, guild_id, None)
        candidates: list[UserLoan] = []
        for row in rows:
            if int(row.get("user_id", 0) or 0) != int(user_id):
                continue
            filtered = {k: v for k, v in row.items() if k in _USER_LOAN_FIELDS}
            loan = UserLoan(**filtered)
            if loan.status in ("active", "overdue"):
                candidates.append(loan)
        if not candidates:
            return None
        candidates.sort(
            key=lambda item: (0 if item.status == "overdue" else 1, item.created_at)
        )
        return deepcopy(candidates[0])

    async def upsert_user_loan(self, loan: UserLoan) -> UserLoan:
        loan.__post_init__()
        await self.mutate(
            loan.guild_id,
            (loan.user_id,),
            lambda tx: tx.put(loan),
        )
        return deepcopy(loan)

    async def list_open_loans(
        self, guild_id: int | None = None
    ) -> list[UserLoan]:
        rows = (
            await self.due(UserLoan, 1 << 62)
            if guild_id is None
            else await self.ranked(UserLoan, guild_id, None)
        )
        items: list[UserLoan] = []
        for row in rows:
            filtered = {k: v for k, v in row.items() if k in _USER_LOAN_FIELDS}
            loan = UserLoan(**filtered)
            if loan.status in ("active", "overdue"):
                items.append(loan)
        items.sort(key=lambda item: (item.due_at, item.created_at, item.loan_id))
        return items

    async def mark_user_loans_repaid(
        self, guild_id: int, user_id: int
    ) -> int:
        return await self.mutate(
            guild_id,
            (user_id,),
            lambda tx: tx._mark_user_loans_repaid_in_tx(guild_id, user_id),
        )

    async def get_tet_config(self, guild_id: int) -> TetConfig:
        return await self.get(TetConfig, guild_id)

    async def upsert_tet_config(self, config: TetConfig) -> TetConfig:
        config.__post_init__()
        async with self._tet_writer:
            await self.run(lambda tx: tx.put(config))
            return deepcopy(config)

    async def update_tet_config(
        self, guild_id: int, **changes: Any
    ) -> TetConfig:
        async def update(tx: Transaction) -> TetConfig:
            current = await tx.get(TetConfig, guild_id)
            for name, value in changes.items():
                if name in _TET_CONFIG_FIELDS and name not in ("guild_id", "id"):
                    setattr(current, name, value)
            current.__post_init__()
            await tx.put(current)
            return current

        async with self._tet_writer:
            return deepcopy(await self.run(update))

    async def get_user_tet_data(
        self, guild_id: int, user_id: int
    ) -> UserTetData:
        return await self.get(UserTetData, guild_id, user_id)

    async def upsert_user_tet_data(self, data: UserTetData) -> UserTetData:
        data.__post_init__()
        await self.mutate(data.guild_id, (data.id,), lambda tx: tx.put(data))
        return deepcopy(data)

    async def list_user_tet_data(
        self, guild_id: int, *, limit: int | None = None
    ) -> list[UserTetData]:
        rows = await self.ranked(UserTetData, guild_id, limit)
        return [
            UserTetData(**{k: v for k, v in row.items() if k in _USER_TET_FIELDS})
            for row in rows
        ]

    async def get_user_tet_inventory(
        self, guild_id: int, user_id: int
    ) -> UserTetInventory:
        return await self.get(UserTetInventory, guild_id, user_id)

    async def upsert_user_tet_inventory(
        self, inv: UserTetInventory
    ) -> UserTetInventory:
        inv.__post_init__()
        await self.mutate(inv.guild_id, (inv.id,), lambda tx: tx.put(inv))
        return deepcopy(inv)

    async def list_user_tet_inventories(
        self, guild_id: int, *, limit: int | None = None
    ) -> list[UserTetInventory]:
        rows = await self.ranked(UserTetInventory, guild_id, limit)
        return [
            UserTetInventory(
                **{k: v for k, v in row.items() if k in _USER_TET_INVENTORY_FIELDS}
            )
            for row in rows
        ]

    @abstractmethod
    async def get_tet_special_event(self, guild_id: int) -> TetSpecialEventState:
        raise NotImplementedError

    @abstractmethod
    async def upsert_tet_special_event(
        self, state: TetSpecialEventState
    ) -> TetSpecialEventState:
        raise NotImplementedError

    @abstractmethod
    async def get_user_game_stats(
        self, guild_id: int, user_id: int
    ) -> dict[str, int]:
        raise NotImplementedError

    @abstractmethod
    async def upsert_user_game_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        best_2048: int = 0,
        connect4_wins: int = 0,
        connect4_ai_nh_wins: int = 0,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    async def ensure_tet_event_schedules(
        self, guild_id: int
    ) -> list[TetScheduledEvent]:
        raise NotImplementedError

    @abstractmethod
    async def list_all_enabled_tet_schedules(self) -> list[TetScheduledEvent]:
        raise NotImplementedError

    @abstractmethod
    async def upsert_tet_scheduled_event(
        self, event: TetScheduledEvent, *, reset_reminders: bool = False
    ) -> TetScheduledEvent:
        raise NotImplementedError

    @abstractmethod
    async def claim_tet_schedule_5m_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def claim_tet_schedule_started_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def list_tet_reminders(
        self,
        guild_id: int,
        *,
        event_key: TetEventKey | None = None,
        user_id: int | None = None,
        only_unnotified: bool = False,
    ) -> list[TetEventReminder]:
        raise NotImplementedError

    @abstractmethod
    async def count_tet_reminders_by_event(
        self, guild_id: int
    ) -> dict[TetEventKey, int]:
        raise NotImplementedError

    @abstractmethod
    async def set_tet_reminder_subscription(
        self,
        guild_id: int,
        event_key: TetEventKey,
        user_id: int,
        *,
        subscribe: bool,
        now: float | None = None,
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def mark_tet_reminder_notified(
        self, guild_id: int, event_key: TetEventKey, user_id: int
    ) -> None:
        raise NotImplementedError

    async def create_lixi_envelope(self, env: LixiEnvelope) -> LixiEnvelope:
        env.__post_init__()

        async def create(tx: Transaction) -> LixiEnvelope:
            if await tx.read_by_key(LixiEnvelope.bucket, env.id) is not None:
                raise ValueError("duplicate lixi envelope id")
            await tx.put(env)
            return env

        return deepcopy(await self.run(create))

    async def upsert_lixi_envelope(self, env: LixiEnvelope) -> LixiEnvelope:
        env.__post_init__()
        await self.run(lambda tx: tx.put(env))
        return deepcopy(env)

    async def get_lixi_envelope(
        self, guild_id: int, envelope_id: str
    ) -> LixiEnvelope | None:
        key = self._short_record_key(envelope_id.strip().lower())
        if key is None:
            return None
        return await self.find(LixiEnvelope, guild_id, key)

    async def find_lixi_envelope_by_id(
        self, envelope_id: str
    ) -> LixiEnvelope | None:
        key = self._short_record_key(envelope_id.strip().lower())
        if key is None:
            return None

        async def load(tx: Transaction) -> LixiEnvelope | None:
            raw = await tx.read_by_key(LixiEnvelope.bucket, key)
            if raw is None:
                return None
            return LixiEnvelope(
                **{k: v for k, v in raw.items() if k in _LIXI_ENVELOPE_FIELDS}
            )

        return await self.run(load)

    async def due_lixi_envelopes(self, cutoff: float) -> list[LixiEnvelope]:
        rows = await self.due(LixiEnvelope, int(cutoff))
        return [
            LixiEnvelope(
                **{k: v for k, v in row.items() if k in _LIXI_ENVELOPE_FIELDS}
            )
            for row in rows
            if not row.get("closed")
            and float(row.get("expires_at", 0) or 0) <= cutoff
            and int(row.get("remaining_amount", 0) or 0) > 0
        ]

    @staticmethod
    def _bug_report_key(report_id: str) -> int | None:
        cleaned = report_id.strip().upper()
        hex_part = cleaned.removeprefix("BUG-")
        if len(hex_part) != 6 or any(ch not in "0123456789ABCDEF" for ch in hex_part):
            return None
        return int(hex_part, 16)

    async def create_bug_report(self, report: BugReport) -> BugReport:
        report.__post_init__()

        async def create(tx: Transaction) -> BugReport:
            if await tx.read_by_key(BugReport.bucket, report.id) is not None:
                raise ValueError("duplicate bug report id")
            await tx.put(report)
            return report

        return deepcopy(await self.run(create))

    async def get_bug_report(self, report_id: str) -> BugReport | None:
        key = self._bug_report_key(report_id)
        if key is None:
            return None

        async def load(tx: Transaction) -> BugReport | None:
            raw = await tx.read_by_key(BugReport.bucket, key)
            if raw is None:
                return None
            filtered = {k: v for k, v in raw.items() if k in _BUG_REPORT_FIELDS}
            return BugReport(**filtered)

        return await self.run(load)

    async def update_bug_report_status(
        self,
        report_id: str,
        status: str,
        *,
        owner_note: str | None = None,
        resolved_at: float | None = None,
    ) -> BugReport | None:
        key = self._bug_report_key(report_id)
        if key is None:
            return None

        async def update(tx: Transaction) -> BugReport | None:
            raw = await tx.read_by_key(BugReport.bucket, key)
            if raw is None:
                return None
            filtered = {k: v for k, v in raw.items() if k in _BUG_REPORT_FIELDS}
            report = BugReport(**filtered)
            report.status = status
            report.owner_note = owner_note
            report.resolved_at = time.time() if resolved_at is None else resolved_at
            report.__post_init__()
            await tx.put(report)
            return report

        return deepcopy(await self.run(update))

    async def get_confession_config(self, guild_id: int) -> ConfessionConfig:
        return await self.get(ConfessionConfig, guild_id)

    async def upsert_confession_config(self, config: ConfessionConfig) -> None:
        async def update(tx: Transaction) -> None:
            current = await tx.find(ConfessionConfig, config.guild_id)
            if current is not None:
                config.counter = max(config.counter, current.counter)
            await tx.put(config)
        await self.run(update)

    async def increment_confession_counter(self, guild_id: int) -> int:
        async def increment(tx: Transaction) -> int:
            config = await tx.get(ConfessionConfig, guild_id)
            config.counter += 1
            await tx.put(config)
            return config.counter
        return await self.run(increment)

    async def create_confession_entry(self, entry: ConfessionEntry) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(ConfessionEntry, entry.guild_id, entry.id):
                raise ValueError("duplicate confession")
            await tx.put(entry)
        await self.run(create)

    async def update_confession_entry(self, entry: ConfessionEntry) -> None:
        async def update(tx: Transaction) -> None:
            if await tx.find(ConfessionEntry, entry.guild_id, entry.id) is None:
                raise ValueError("unknown confession")
            await tx.put(entry)
        await self.run(update)

    async def get_confession_by_id(self, guild_id: int, confession_id: str) -> ConfessionEntry | None:
        if len(confession_id) != 10 or any(c not in "0123456789abcdef" for c in confession_id):
            return None
        return await self.find(ConfessionEntry, guild_id, int(confession_id, 16))

    async def get_confession_by_number(self, guild_id: int, number: int) -> ConfessionEntry | None:
        return next((ConfessionEntry(**row) for row in await self.ranked(ConfessionEntry, guild_id, None) if row.get("number") == number), None)

    async def create_confession_reply(self, reply: ConfessionReply) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(ConfessionReply, reply.guild_id, reply.id):
                raise ValueError("duplicate reply")
            await tx.put(reply)
        await self.run(create)

    async def list_confession_replies(self, guild_id: int, confession_id: str) -> list[ConfessionReply]:
        replies = [ConfessionReply(**row) for row in await self.ranked(ConfessionReply, guild_id, None) if row.get("confession_id") == confession_id]
        return sorted(replies, key=lambda reply: reply.reply_number)

    async def get_confession_stats(self, guild_id: int) -> Document:
        rows = await self.ranked(ConfessionEntry, guild_id, None)
        config = await self.get_confession_config(guild_id)
        return {**{status: sum(row.get("status") == status for row in rows) for status in ("pending", "approved", "rejected", "deleted")},
                "replies": sum(int(row.get("reply_count", 0)) for row in rows), "banned": len(config.banned_user_ids)}

    async def upsert_temp_voice_config(self, config: TempVoiceConfig) -> None:
        await self.save(config)

    async def create_temp_voice_room(self, room: TempVoiceRoom) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(TempVoiceRoom, room.guild_id, room.id):
                raise ValueError("duplicate room")
            await tx.put(room)
        await self.run(create)

    async def update_temp_voice_room(self, room: TempVoiceRoom) -> None:
        async def update(tx: Transaction) -> None:
            if await tx.find(TempVoiceRoom, room.guild_id, room.id) is None:
                raise ValueError("unknown room")
            await tx.put(room)
        await self.run(update)

    async def delete_temp_voice_room(self, channel_id: int) -> None:
        room = await self.get_temp_voice_room(channel_id)
        if room is not None:
            await self.delete(room)

    async def get_temp_voice_room(self, channel_id: int) -> TempVoiceRoom | None:
        return next((room for room in await self.list_all_temp_voice_rooms() if room.id == channel_id), None)

    async def get_temp_voice_room_by_owner(self, guild_id: int, owner_id: int) -> TempVoiceRoom | None:
        return next((room for room in await self.list_temp_voice_rooms(guild_id) if room.owner_id == owner_id), None)

    async def list_temp_voice_rooms(self, guild_id: int) -> list[TempVoiceRoom]:
        return [TempVoiceRoom(**row) for row in await self.ranked(TempVoiceRoom, guild_id, None)]

    async def list_all_temp_voice_rooms(self) -> list[TempVoiceRoom]:
        return [TempVoiceRoom(**row) for row in await self.due(TempVoiceRoom, 1)]

    async def get_temp_voice_preset(self, guild_id: int, user_id: int) -> TempVoiceUserPreset | None:
        return await self.find(TempVoiceUserPreset, guild_id, user_id)

    async def upsert_temp_voice_preset(self, preset: TempVoiceUserPreset) -> None:
        await self.save(preset)

    async def upsert_ticket_config(self, config: TicketConfig) -> None:
        async def save_config(tx: Transaction) -> None:
            current = await tx.find(TicketConfig, config.guild_id)
            if current is not None:
                config.ticket_counter = max(config.ticket_counter, current.ticket_counter)
            await tx.put(config)
        await self.run(save_config)

    async def increment_ticket_counter(self, guild_id: int) -> int:
        async def increment(tx: Transaction) -> int:
            config = await tx.get(TicketConfig, guild_id)
            config.ticket_counter += 1
            await tx.put(config)
            return config.ticket_counter
        return await self.run(increment)

    async def create_ticket_record(self, record: TicketRecord) -> None:
        async def create(tx: Transaction) -> None:
            if await tx.find(TicketRecord, record.guild_id, record.id) is not None:
                raise ValueError("duplicate ticket id")
            await tx.put(record)
        await self.run(create)

    async def update_ticket_record(self, record: TicketRecord) -> None:
        async def update(tx: Transaction) -> None:
            if await tx.find(TicketRecord, record.guild_id, record.id) is None:
                raise ValueError("unknown ticket id")
            await tx.put(record)
        await self.run(update)

    async def get_ticket_by_id(self, guild_id: int, ticket_id: str) -> TicketRecord | None:
        try:
            if len(ticket_id) != 10 or any(c not in "0123456789abcdef" for c in ticket_id):
                return None
            key = int(ticket_id, 16)
        except ValueError:
            return None
        return await self.find(TicketRecord, guild_id, key)

    async def get_ticket_by_channel(self, guild_id: int, channel_id: int) -> TicketRecord | None:
        return next((TicketRecord(**row) for row in await self.ranked(TicketRecord, guild_id, None) if row.get("channel_id") == channel_id), None)

    async def list_open_tickets(self, guild_id: int) -> list[TicketRecord]:
        return [TicketRecord(**row) for row in await self.ranked(TicketRecord, guild_id, None) if row.get("status") == "open"]

    async def list_open_tickets_for_user(self, guild_id: int, user_id: int) -> list[TicketRecord]:
        return [record for record in await self.list_open_tickets(guild_id) if record.opener_id == user_id]

    async def get_ticket_stats(self, guild_id: int) -> Document:
        rows = await self.ranked(TicketRecord, guild_id, None)
        scores = [row["rating"] for row in rows if isinstance(row.get("rating"), int) and 1 <= row["rating"] <= 5]
        claimed: dict[int, int] = {}
        resolved: dict[int, int] = {}
        for row in rows:
            staff = row.get("claimed_by_id")
            if isinstance(staff, int):
                claimed[staff] = claimed.get(staff, 0) + 1
            closer = row.get("closed_by_id")
            if isinstance(closer, int) and row.get("status") in ("closed", "deleted"):
                resolved[closer] = resolved.get(closer, 0) + 1
        return {"total": len(rows), "open": sum(row.get("status") == "open" for row in rows),
                "closed": sum(row.get("status") in ("closed", "deleted") for row in rows),
                "claimed": claimed, "resolved": resolved, "average_rating": sum(scores) / len(scores) if scores else None}

    async def create_note(self, note: NoteReminder, *, limit: int = 15) -> bool:
        async def update(tx: Transaction) -> bool:
            store = await tx.get(UserNotes, note.user_id)
            if sum(n["status"] in ("pending", "sending") for n in store.notes) >= limit:
                return False
            if any(n["note_id"] == note.note_id for n in store.notes):
                raise ValueError("duplicate note id")
            finished = [n for n in store.notes if n["status"] not in ("pending", "sending")]
            store.notes = [*finished[-50:], *(n for n in store.notes if n["status"] in ("pending", "sending")), asdict(note)]
            await tx.put(store)
            return True
        return await self.mutate(0, (note.user_id,), update)

    async def pending_notes(self, user_id: int) -> list[NoteReminder]:
        store = await self.get(UserNotes, user_id)
        return sorted((NoteReminder(**n) for n in store.notes if n["status"] == "pending"), key=lambda n: n.trigger_at)

    async def cancel_note(self, user_id: int, note_id: str) -> bool:
        async def update(tx: Transaction) -> bool:
            store = await tx.get(UserNotes, user_id)
            for note in store.notes:
                if note["note_id"] == note_id and note["status"] == "pending":
                    note["status"] = "cancelled"
                    await tx.put(store)
                    return True
            return False
        return await self.mutate(0, (user_id,), update)

    async def due_notes(self, now: float) -> list[NoteReminder]:
        stores = await self.due(UserNotes, int(now))
        return [NoteReminder(**note) for store in stores for note in store["notes"]
                if (note["status"] == "pending" and note["trigger_at"] <= now)
                or (note["status"] == "sending" and note.get("claim_until", 0) <= now)]

    async def claim_note(self, user_id: int, note_id: str, token: str, now: float) -> NoteReminder | None:
        async def update(tx: Transaction) -> NoteReminder | None:
            store = await tx.get(UserNotes, user_id)
            for note in store.notes:
                if note["note_id"] != note_id:
                    continue
                if not ((note["status"] == "pending" and note["trigger_at"] <= now) or
                        (note["status"] == "sending" and note.get("claim_until", 0) <= now)):
                    return None
                note.update(status="sending", claim_token=token, claim_until=now + 120)
                await tx.put(store)
                return NoteReminder(**note)
            return None
        return await self.mutate(0, (user_id,), update)

    async def finish_note(self, user_id: int, note_id: str, token: str, status: str) -> bool:
        if status not in ("sent", "failed_dm", "pending"):
            raise ValueError("invalid note status")
        async def update(tx: Transaction) -> bool:
            store = await tx.get(UserNotes, user_id)
            for note in store.notes:
                if note["note_id"] == note_id and note["status"] == "sending" and note.get("claim_token") == token:
                    note.update(status=status, claim_token="", claim_until=0)
                    await tx.put(store)
                    return True
            return False
        return await self.mutate(0, (user_id,), update)

    async def configure(self, guild: int, **changes: Any) -> GuildConfig:
        async def update(tx: Transaction) -> GuildConfig:
            config = await tx.get(GuildConfig, guild)
            for name, value in changes.items():
                if name == "language":
                    value = normalize_lang(value)
                elif name == "anti_nuke_punishment":
                    value = "ban" if str(value).strip().lower() == "ban" else "strip"
                elif name in (
                    "whitelisted_user_ids",
                    "trusted_bot_ids",
                    "event_manager_role_ids",
                    "event_manager_user_ids",
                    "verify_exempt_channel_ids",
                ):
                    value = list(dict.fromkeys(int(uid) for uid in value if uid))
                elif name == "greeter" and isinstance(value, dict):
                    value = GreeterConfig(**value)
                elif name == "birthday" and isinstance(value, dict):
                    value = BirthdayConfig(**value)
                elif name == "giveaway_presets" and isinstance(value, dict):
                    value = {
                        str(k).strip().lower(): (
                            v
                            if isinstance(v, GiveawayTemplateConfig)
                            else GiveawayTemplateConfig(**v)
                        )
                        for k, v in value.items()
                        if str(k).strip()
                    }
                elif name == "active_giveaway_preset":
                    value = str(value or "default").strip().lower()
                elif name in (
                    "voice_stay_channel_id",
                    "verify_member_role_id",
                    "verify_channel_id",
                    "verify_message_id",
                ):
                    value = int(value) if value else None
                elif name == "verify_mode":
                    value = (
                        "captcha"
                        if str(value).strip().lower() == "captcha"
                        else "button"
                    )
                elif name in (
                    "verify_initialized",
                    "verify_lock_new_channels",
                    "bot_commands_locked",
                    "web_locked",
                ):
                    value = bool(value)
                elif name in ("bot_lock_reason", "web_lock_reason"):
                    value = str(value or "").strip()[:500]
                elif name == "bot_lock_notice_channel_id":
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        value = 0
                elif name == "web_locked_by":
                    try:
                        value = int(value) if value else None
                    except (TypeError, ValueError):
                        value = None
                elif name == "web_locked_at":
                    value = str(value).strip()[:64] if value else None
                setattr(config, name, value)
            config.__post_init__()
            await tx.put(config)
            return config

        async with self._config_writer:
            config = await self.run(update)
            self._config[guild] = config
            return deepcopy(config)

    async def presence(self) -> BotPresenceConfig:
        return await self.get(BotPresenceConfig, 0, 0)

    async def save_presence(self, **changes: Any) -> BotPresenceConfig:
        async def update(tx: Transaction) -> BotPresenceConfig:
            current = await tx.get(BotPresenceConfig, 0, 0)
            for name, value in changes.items():
                setattr(current, name, value)
            await tx.put(current)
            return current

        async with self._presence_writer:
            return deepcopy(await self.run(update))

    async def _save_rule_in_store(
        self,
        writer_lock: asyncio.Lock,
        store_cls: type[R],
        rule: Any,
    ) -> list[Any]:
        async def upsert(tx: Transaction) -> list[Any]:
            store: Any = await tx.get(store_cls, rule.guild_id, 0)
            rules: list[Any] = store.rules
            for idx, existing in enumerate(rules):
                if existing.rule_id == rule.rule_id:
                    rules[idx] = rule
                    break
            else:
                rules.append(rule)
            await tx.put(store)
            return rules

        async with writer_lock:
            return deepcopy(await self.run(upsert))

    async def _delete_rule_from_store(
        self,
        writer_lock: asyncio.Lock,
        store_cls: type[R],
        guild: int,
        rule_id: str,
    ) -> tuple[bool, list[Any]]:
        target_id = rule_id.strip().lower()

        async def remove(tx: Transaction) -> tuple[bool, list[Any]]:
            store: Any = await tx.get(store_cls, guild, 0)
            rules: list[Any] = store.rules
            before = len(rules)
            kept = [r for r in rules if r.rule_id != target_id]
            store.rules = kept
            deleted = len(kept) != before
            if deleted:
                await tx.put(store)
            return deleted, kept

        async with writer_lock:
            deleted, updated = await self.run(remove)
            return deleted, deepcopy(updated)

    async def autoresponder_rules(self, guild: int) -> list[AutoResponderRule]:
        store = await self.get(AutoResponderStore, guild, 0)
        return deepcopy(store.rules)

    async def save_autoresponder_rule(
        self, rule: AutoResponderRule
    ) -> list[AutoResponderRule]:
        return await self._save_rule_in_store(
            self._autoresponder_writer, AutoResponderStore, rule
        )

    async def delete_autoresponder_rule(
        self, guild: int, rule_id: str
    ) -> tuple[bool, list[AutoResponderRule]]:
        return await self._delete_rule_from_store(
            self._autoresponder_writer, AutoResponderStore, guild, rule_id
        )

    async def troll_rules(self, guild: int) -> list[TrollRule]:
        store = await self.get(TrollRuleStore, guild, 0)
        return deepcopy(store.rules)

    async def save_troll_rule(self, rule: TrollRule) -> list[TrollRule]:
        return await self._save_rule_in_store(
            self._troll_writer, TrollRuleStore, rule
        )

    async def delete_troll_rule(
        self, guild: int, rule_id: str
    ) -> tuple[bool, list[TrollRule]]:
        return await self._delete_rule_from_store(
            self._troll_writer, TrollRuleStore, guild, rule_id
        )

    async def user_birthday(self, guild: int, user_id: int) -> UserBirthday | None:
        return await self.find(UserBirthday, guild, user_id)

    async def save_user_birthday(self, record: UserBirthday) -> None:
        await self.save(record)

    async def delete_user_birthday(self, guild: int, user_id: int) -> bool:
        async def remove(tx: Transaction) -> bool:
            existing = await tx.find(UserBirthday, guild, user_id)
            if existing is None:
                return False
            await tx.delete(existing)
            return True

        return await self.run(remove)

    async def list_guild_birthdays(self, guild: int) -> list[UserBirthday]:
        rows = await self.ranked(UserBirthday, guild, None)
        return [UserBirthday(**row) for row in rows]

    async def due_birthday_roles(self, cutoff: int) -> list[UserBirthday]:
        rows = await self.due(UserBirthday, cutoff)
        return [UserBirthday(**row) for row in rows]

    async def claim_birthday_celebration(
        self, guild: int, user_id: int, year: int
    ) -> UserBirthday | None:
        async def claim(tx: Transaction) -> UserBirthday | None:
            record = await tx.find(UserBirthday, guild, user_id)
            if record is None or record.last_celebrated_year == year:
                return None
            record.last_celebrated_year = year
            await tx.put(record)
            return record

        return await self.run(claim)

    async def list_user_ledger(self, guild: int, user_id: int) -> list[EconomyLedger]:
        rows = await self.ranked(EconomyLedger, guild, None)
        entries = [
            EconomyLedger(**{k: v for k, v in row.items() if k in _LEDGER_FIELDS})
            for row in rows
            if int(row.get("user_id", 0)) == user_id
        ]
        entries.sort(key=lambda item: (item.ts, item.id))
        return entries

    async def sum_user_ledger(self, guild: int, user_id: int) -> int:
        return sum(entry.delta for entry in await self.list_user_ledger(guild, user_id))

    async def get_user_animals(self, guild: int, user_id: int) -> list[UserAnimal]:
        from bot.services.zoo import SPECIES

        zoo = await self.get(UserZooData, guild, user_id)
        locked_set = set(zoo.locked_animals)
        items: list[UserAnimal] = []
        for animal_id, count in sorted(zoo.animals.items()):
            rarity = SPECIES[animal_id].tier if animal_id in SPECIES else "common"
            items.append(
                UserAnimal(
                    guild_id=guild,
                    user_id=user_id,
                    animal_id=animal_id,
                    rarity=rarity,
                    count=count,
                    locked=animal_id in locked_set,
                )
            )
        return items

    async def get_user_inventory(self, guild: int, user_id: int) -> list[UserInventoryItem]:
        wallet = await self.get(UserEconomy, guild, user_id)
        return [
            UserInventoryItem(
                guild_id=guild,
                user_id=user_id,
                item_id=item_id,
                quantity=qty,
                metadata={"type": "shop_item"},
            )
            for item_id, qty in sorted(wallet.inventory.items())
            if qty > 0
        ]

    @abstractmethod
    async def upsert_bot_ban(self, ban: UserBotBan) -> UserBotBan:
        raise NotImplementedError

    @abstractmethod
    async def get_active_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        raise NotImplementedError

    @abstractmethod
    async def deactivate_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        raise NotImplementedError

    @abstractmethod
    async def list_active_bot_bans(
        self,
        guild_id: int,
        *,
        now: float | None = None,
    ) -> list[UserBotBan]:
        raise NotImplementedError

    @abstractmethod
    async def get_gacha_config(self, guild_id: int) -> GachaConfig:
        raise NotImplementedError

    @abstractmethod
    async def upsert_gacha_config(self, config: GachaConfig) -> GachaConfig:
        raise NotImplementedError

    @abstractmethod
    async def reserve_gacha_vnd_stock(
        self, guild_id: int, count: int = 1
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def list_gacha_inventory(
        self, guild_id: int, user_id: int
    ) -> list[GachaInventoryItem]:
        raise NotImplementedError

    @abstractmethod
    async def add_gacha_inventory_item(
        self, item: GachaInventoryItem
    ) -> GachaInventoryItem:
        raise NotImplementedError

    @abstractmethod
    async def consume_gacha_inventory_item(
        self,
        guild_id: int,
        user_id: int,
        item_id: str,
        count: int = 1,
    ) -> GachaInventoryItem | None:
        raise NotImplementedError

    @abstractmethod
    async def create_gacha_redeem_key(
        self, key: GachaRedeemKey
    ) -> GachaRedeemKey:
        raise NotImplementedError

    @abstractmethod
    async def get_gacha_redeem_key(self, code: str) -> GachaRedeemKey | None:
        raise NotImplementedError

    @abstractmethod
    async def insert_gacha_payout_claim(
        self, claim: GachaPayoutClaim
    ) -> GachaPayoutClaim:
        raise NotImplementedError

    @abstractmethod
    async def get_gacha_payout_claim(
        self, claim_id: str
    ) -> GachaPayoutClaim | None:
        raise NotImplementedError

    @abstractmethod
    async def claim_unnotified_gacha_payouts(
        self, limit: int = 25
    ) -> list[GachaPayoutClaim]:
        raise NotImplementedError

    @abstractmethod
    async def mark_gacha_payout_paid(
        self,
        claim_id: str,
        paid_by: int,
        paid_at: datetime | None = None,
    ) -> tuple[GachaPayoutClaim | None, bool]:
        raise NotImplementedError

    @staticmethod
    def _coerce_autoquest_access(
        guild_id: int,
        user_id: int,
        record: AutoQuestAccess | Mapping[str, Any],
    ) -> AutoQuestAccess:
        gid = int(guild_id)
        uid = int(user_id)
        if isinstance(record, AutoQuestAccess):
            item = deepcopy(record)
            item.guild_id = gid
            item.user_id = uid
            item.__post_init__()
            return item
        cleaned = {k: v for k, v in record.items() if k in _AUTOQUEST_ACCESS_FIELDS}
        cleaned["guild_id"] = gid
        cleaned["user_id"] = uid
        return AutoQuestAccess(**cleaned)

    @abstractmethod
    async def get_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess | None:
        raise NotImplementedError

    @abstractmethod
    async def upsert_autoquest_access(
        self,
        guild_id: int,
        user_id: int,
        record: AutoQuestAccess | Mapping[str, Any],
    ) -> AutoQuestAccess:
        raise NotImplementedError

    @abstractmethod
    async def revoke_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess:
        raise NotImplementedError


class SQLiteTransaction(Transaction):
    def __init__(self, connection: aiosqlite.Connection) -> None:
        super().__init__()
        self.connection = connection

    async def _merge_wallet_flag(
        self, guild: int, key: int, doc: Document
    ) -> Document:
        async with self.connection.execute(
            "SELECT infinite_balance FROM user_economy WHERE guild=? AND id=?",
            (guild, key),
        ) as cursor:
            meta = await cursor.fetchone()
        doc = dict(doc)
        doc["infinite_balance"] = bool(
            doc.get("infinite_balance", False) or (meta[0] if meta else 0)
        )
        return doc

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? AND id=?",
            (bucket, guild, key),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        doc: Document = json.loads(row[0])
        if bucket == UserEconomy.bucket:
            return await self._merge_wallet_flag(guild, key, doc)
        return doc

    async def read_by_key(self, bucket: str, key: int) -> Document | None:
        async with self.connection.execute(
            "SELECT guild, body FROM records WHERE bucket=? AND id=? LIMIT 1",
            (bucket, key),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        doc: Document = json.loads(row[1])
        if bucket == UserEconomy.bucket:
            return await self._merge_wallet_flag(int(row[0]), key, doc)
        return doc

    async def _put_raw(self, item: Record) -> None:
        await self.connection.execute(
            "INSERT INTO records VALUES (?,?,?,?,?) ON CONFLICT(bucket,guild,id) "
            "DO UPDATE SET score=excluded.score, body=excluded.body",
            (
                item.bucket,
                item.guild_id,
                item.id,
                item.rank,
                json.dumps(record_body(item)),
            ),
        )
        if isinstance(item, UserEconomy):
            await self.connection.execute(
                "INSERT INTO user_economy (guild, id, wallet, infinite_balance) "
                "VALUES (?,?,?,?) ON CONFLICT(guild,id) "
                "DO UPDATE SET wallet=excluded.wallet, "
                "infinite_balance=excluded.infinite_balance",
                (
                    item.guild_id,
                    item.id,
                    int(item.wallet),
                    1 if item.infinite_balance else 0,
                ),
            )

    async def delete(self, item: Record) -> None:
        await self.connection.execute(
            "DELETE FROM records WHERE bucket=? AND guild=? AND id=?",
            (item.bucket, item.guild_id, item.id),
        )
        if isinstance(item, UserEconomy):
            await self.connection.execute(
                "DELETE FROM user_economy WHERE guild=? AND id=?",
                (item.guild_id, item.id),
            )

    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        if bucket == UserEconomy.bucket:
            async with self.connection.execute(
                "SELECT r.body, COALESCE(u.infinite_balance, 0) "
                "FROM records r LEFT JOIN user_economy u "
                "ON u.guild = r.guild AND u.id = r.id "
                "WHERE r.bucket=? AND r.guild=? "
                "ORDER BY r.score DESC, r.id ASC LIMIT ?",
                (bucket, guild, -1 if limit is None else limit),
            ) as cursor:
                items: list[Document] = []
                for raw_body, inf_col in await cursor.fetchall():
                    doc: Document = json.loads(raw_body)
                    doc["infinite_balance"] = bool(
                        doc.get("infinite_balance", False) or inf_col
                    )
                    items.append(doc)
                return items
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? "
            "ORDER BY score DESC,id ASC LIMIT ?",
            (bucket, guild, -1 if limit is None else limit),
        ) as cursor:
            return [json.loads(row[0]) for row in await cursor.fetchall()]

    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND score > 0 AND score <= ? "
            "ORDER BY score ASC,id ASC",
            (bucket, cutoff),
        ) as cursor:
            return [json.loads(row[0]) for row in await cursor.fetchall()]


class SQLiteRepository(Repository):
    def __init__(self, connection: aiosqlite.Connection) -> None:
        super().__init__()
        self.tx = SQLiteTransaction(connection)
        self.lock = asyncio.Lock()

    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        cleared_events: list[tuple[int, int, int, int, bool]] = []
        async with self.lock:
            connection = self.tx.connection
            self.tx.reset_tracking()
            try:
                await connection.execute("BEGIN IMMEDIATE")
                result = await operation(self.tx)
                await connection.commit()
                cleared_events = list(self.tx._cleared_debts)
            except BaseException:
                await connection.rollback()
                raise
            finally:
                self.tx.reset_tracking()
        if cleared_events:
            await self._emit_cleared_debts(cleared_events)
        return result

    async def close(self) -> None:
        await self.tx.connection.close()

    @staticmethod
    def _row_to_bot_ban(row: Sequence[Any]) -> UserBotBan:
        return UserBotBan(
            guild_id=int(row[0]),
            id=int(row[1]),
            user_id=int(row[1]),
            scope="economy" if str(row[2]).lower() == "economy" else "full",
            reason=str(row[3] or ""),
            banned_by=int(row[4] or 0),
            created_at=float(row[5] or 0.0),
            expires_at=float(row[6]) if row[6] is not None else None,
            active=bool(row[7]),
        )

    async def upsert_bot_ban(self, ban: UserBotBan) -> UserBotBan:
        ban.__post_init__()
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO user_bot_bans "
                "(guild_id, user_id, scope, reason, banned_by, created_at, expires_at, active) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET "
                "scope=excluded.scope, reason=excluded.reason, banned_by=excluded.banned_by, "
                "created_at=excluded.created_at, expires_at=excluded.expires_at, active=excluded.active",
                (
                    ban.guild_id,
                    ban.user_id,
                    ban.scope,
                    ban.reason,
                    ban.banned_by,
                    ban.created_at,
                    ban.expires_at,
                    1 if ban.active else 0,
                ),
            )
            await conn.commit()
        return deepcopy(ban)

    async def get_active_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        gid = int(guild_id)
        uid = int(user_id)
        stamp = float(time.time() if now is None else now)
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT guild_id, user_id, scope, reason, banned_by, created_at, expires_at, active "
                "FROM user_bot_bans WHERE guild_id=? AND user_id=?",
                (gid, uid),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                return None
            ban = self._row_to_bot_ban(row)
            if not ban.active:
                return None
            if ban.expires_at is not None and stamp >= ban.expires_at:
                await conn.execute(
                    "UPDATE user_bot_bans SET active=0 WHERE guild_id=? AND user_id=?",
                    (gid, uid),
                )
                await conn.commit()
                return None
            return ban

    async def deactivate_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        existing = await self.get_active_bot_ban(guild_id, user_id, now=now)
        gid = int(guild_id)
        uid = int(user_id)
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "UPDATE user_bot_bans SET active=0 WHERE guild_id=? AND user_id=?",
                (gid, uid),
            )
            await conn.commit()
        return existing

    async def list_active_bot_bans(
        self,
        guild_id: int,
        *,
        now: float | None = None,
    ) -> list[UserBotBan]:
        gid = int(guild_id)
        stamp = float(time.time() if now is None else now)
        expired_uids: list[int] = []
        active_bans: list[UserBotBan] = []
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT guild_id, user_id, scope, reason, banned_by, created_at, expires_at, active "
                "FROM user_bot_bans WHERE guild_id=? AND active=1 ORDER BY created_at DESC",
                (gid,),
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                ban = self._row_to_bot_ban(row)
                if ban.expires_at is not None and stamp >= ban.expires_at:
                    expired_uids.append(ban.user_id)
                elif ban.active:
                    active_bans.append(ban)
            if expired_uids:
                await conn.executemany(
                    "UPDATE user_bot_bans SET active=0 WHERE guild_id=? AND user_id=?",
                    [(gid, uid) for uid in expired_uids],
                )
                await conn.commit()
        return active_bans

    async def get_tet_special_event(self, guild_id: int) -> TetSpecialEventState:
        gid = int(guild_id)
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT body FROM tet_special_events WHERE guild_id=?",
                (gid,),
            ) as cursor:
                row = await cursor.fetchone()
        if not row:
            return TetSpecialEventState(guild_id=gid, id=0)
        raw = json.loads(row[0])
        filtered = {k: v for k, v in raw.items() if k in _TET_SPECIAL_EVENT_FIELDS}
        filtered["guild_id"] = gid
        filtered["id"] = 0
        return TetSpecialEventState(**filtered)

    async def upsert_tet_special_event(
        self, state: TetSpecialEventState
    ) -> TetSpecialEventState:
        state.__post_init__()
        payload = json.dumps(record_body(state))
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO tet_special_events (guild_id, body, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET body=excluded.body, updated_at=excluded.updated_at",
                (state.guild_id, payload, state.updated_at),
            )
            await conn.commit()
        return deepcopy(state)

    async def get_user_game_stats(
        self, guild_id: int, user_id: int
    ) -> dict[str, int]:
        gid = int(guild_id)
        uid = int(user_id)
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT best_2048, connect4_wins, connect4_ai_nh_wins "
                "FROM user_game_stats WHERE guild_id=? AND user_id=?",
                (gid, uid),
            ) as cursor:
                row = await cursor.fetchone()
        if not row:
            return {"best_2048": 0, "connect4_wins": 0, "connect4_ai_nh_wins": 0}
        return {
            "best_2048": max(0, int(row[0] or 0)),
            "connect4_wins": max(0, int(row[1] or 0)),
            "connect4_ai_nh_wins": max(0, int(row[2] or 0)),
        }

    async def upsert_user_game_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        best_2048: int = 0,
        connect4_wins: int = 0,
        connect4_ai_nh_wins: int = 0,
    ) -> None:
        gid = int(guild_id)
        uid = int(user_id)
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO user_game_stats "
                "(guild_id, user_id, best_2048, connect4_wins, connect4_ai_nh_wins) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET "
                "best_2048=excluded.best_2048, "
                "connect4_wins=excluded.connect4_wins, "
                "connect4_ai_nh_wins=excluded.connect4_ai_nh_wins",
                (
                    gid,
                    uid,
                    max(0, int(best_2048)),
                    max(0, int(connect4_wins)),
                    max(0, int(connect4_ai_nh_wins)),
                ),
            )
            await conn.commit()

    @staticmethod
    def _row_to_tet_schedule(row: Any) -> TetScheduledEvent:
        return TetScheduledEvent(
            guild_id=int(row[0]),
            event_key=row[1],
            title=str(row[2] or ""),
            description=str(row[3] or ""),
            start_at=float(row[4] or 0.0),
            end_at=float(row[5] or 0.0),
            channel_id=int(row[6]) if row[6] is not None else None,
            reminded_5m=bool(row[7]),
            started_notified=bool(row[8]),
            enabled=bool(row[9]),
        )

    async def ensure_tet_event_schedules(
        self, guild_id: int
    ) -> list[TetScheduledEvent]:
        gid = int(guild_id)
        defaults = {ev.event_key: ev for ev in default_tet_2027_schedules(gid)}
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT guild_id, event_key, title, description, start_at, end_at, "
                "channel_id, reminded_5m, started_notified, enabled "
                "FROM tet_event_schedules WHERE guild_id=?",
                (gid,),
            ) as cursor:
                rows = await cursor.fetchall()
            existing = {
                ev.event_key: ev
                for ev in (self._row_to_tet_schedule(r) for r in rows)
            }
            inserted = False
            for key in TET_EVENT_KEYS:
                if key not in existing:
                    ev = defaults[key]
                    await conn.execute(
                        "INSERT INTO tet_event_schedules "
                        "(guild_id, event_key, title, description, start_at, end_at, "
                        "channel_id, reminded_5m, started_notified, enabled) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            ev.guild_id,
                            ev.event_key,
                            ev.title,
                            ev.description,
                            ev.start_at,
                            ev.end_at,
                            ev.channel_id,
                            int(ev.reminded_5m),
                            int(ev.started_notified),
                            int(ev.enabled),
                        ),
                    )
                    existing[key] = ev
                    inserted = True
            if inserted:
                await conn.commit()
        return [existing[k] for k in TET_EVENT_KEYS]

    async def list_all_enabled_tet_schedules(self) -> list[TetScheduledEvent]:
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT guild_id, event_key, title, description, start_at, end_at, "
                "channel_id, reminded_5m, started_notified, enabled "
                "FROM tet_event_schedules WHERE enabled=1"
            ) as cursor:
                rows = await cursor.fetchall()
        return [self._row_to_tet_schedule(r) for r in rows]

    async def upsert_tet_scheduled_event(
        self, event: TetScheduledEvent, *, reset_reminders: bool = False
    ) -> TetScheduledEvent:
        event.__post_init__()
        if reset_reminders:
            event.reminded_5m = False
            event.started_notified = False
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO tet_event_schedules "
                "(guild_id, event_key, title, description, start_at, end_at, "
                "channel_id, reminded_5m, started_notified, enabled) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, event_key) DO UPDATE SET "
                "title=excluded.title, description=excluded.description, "
                "start_at=excluded.start_at, end_at=excluded.end_at, "
                "channel_id=excluded.channel_id, reminded_5m=excluded.reminded_5m, "
                "started_notified=excluded.started_notified, enabled=excluded.enabled",
                (
                    event.guild_id,
                    event.event_key,
                    event.title,
                    event.description,
                    event.start_at,
                    event.end_at,
                    event.channel_id,
                    int(event.reminded_5m),
                    int(event.started_notified),
                    int(event.enabled),
                ),
            )
            if reset_reminders:
                await conn.execute(
                    "UPDATE tet_event_reminders SET notified_5m=0 "
                    "WHERE guild_id=? AND event_key=?",
                    (event.guild_id, event.event_key),
                )
            await conn.commit()
        return deepcopy(event)

    async def claim_tet_schedule_5m_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        async with self.lock:
            conn = self.tx.connection
            cur = await conn.execute(
                "UPDATE tet_event_schedules SET reminded_5m=1 "
                "WHERE guild_id=? AND event_key=? AND reminded_5m=0",
                (int(guild_id), event_key),
            )
            await conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    async def claim_tet_schedule_started_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        async with self.lock:
            conn = self.tx.connection
            cur = await conn.execute(
                "UPDATE tet_event_schedules SET started_notified=1 "
                "WHERE guild_id=? AND event_key=? AND started_notified=0",
                (int(guild_id), event_key),
            )
            await conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    async def list_tet_reminders(
        self,
        guild_id: int,
        *,
        event_key: TetEventKey | None = None,
        user_id: int | None = None,
        only_unnotified: bool = False,
    ) -> list[TetEventReminder]:
        clauses = ["guild_id=?"]
        params: list[Any] = [int(guild_id)]
        if event_key is not None:
            clauses.append("event_key=?")
            params.append(event_key)
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(int(user_id))
        if only_unnotified:
            clauses.append("notified_5m=0")
        sql = (
            "SELECT guild_id, event_key, user_id, subscribed_at, notified_5m "
            f"FROM tet_event_reminders WHERE {' AND '.join(clauses)}"
        )
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(sql, tuple(params)) as cursor:
                rows = await cursor.fetchall()
        return [
            TetEventReminder(
                guild_id=int(r[0]),
                event_key=r[1],
                user_id=int(r[2]),
                subscribed_at=float(r[3] or 0.0),
                notified_5m=bool(r[4]),
            )
            for r in rows
        ]

    async def count_tet_reminders_by_event(
        self, guild_id: int
    ) -> dict[TetEventKey, int]:
        counts: dict[TetEventKey, int] = {k: 0 for k in TET_EVENT_KEYS}
        async with self.lock:
            conn = self.tx.connection
            async with conn.execute(
                "SELECT event_key, COUNT(*) FROM tet_event_reminders "
                "WHERE guild_id=? GROUP BY event_key",
                (int(guild_id),),
            ) as cursor:
                rows = await cursor.fetchall()
        for r in rows:
            k = str(r[0])
            if k in counts:
                counts[k] = int(r[1] or 0)  # type: ignore[index]
        return counts

    async def set_tet_reminder_subscription(
        self,
        guild_id: int,
        event_key: TetEventKey,
        user_id: int,
        *,
        subscribe: bool,
        now: float | None = None,
    ) -> bool:
        gid = int(guild_id)
        uid = int(user_id)
        stamp = float(now if now is not None else time.time())
        async with self.lock:
            conn = self.tx.connection
            if subscribe:
                await conn.execute(
                    "INSERT INTO tet_event_reminders "
                    "(guild_id, event_key, user_id, subscribed_at, notified_5m) "
                    "VALUES (?, ?, ?, ?, 0) "
                    "ON CONFLICT(guild_id, event_key, user_id) DO NOTHING",
                    (gid, event_key, uid, stamp),
                )
            else:
                await conn.execute(
                    "DELETE FROM tet_event_reminders "
                    "WHERE guild_id=? AND event_key=? AND user_id=?",
                    (gid, event_key, uid),
                )
            await conn.commit()
        return subscribe

    async def mark_tet_reminder_notified(
        self, guild_id: int, event_key: TetEventKey, user_id: int
    ) -> None:
        async with self.lock:
            conn = self.tx.connection
            await conn.execute(
                "UPDATE tet_event_reminders SET notified_5m=1 "
                "WHERE guild_id=? AND event_key=? AND user_id=?",
                (int(guild_id), event_key, int(user_id)),
            )
            await conn.commit()

    async def _ensure_gacha_tables_locked(self) -> None:
        if getattr(self, "_gacha_tables_ready", False):
            return
        conn = self.tx.connection
        await conn.executescript(
            "CREATE TABLE IF NOT EXISTS gacha_configs ("
            "guild_id INTEGER PRIMARY KEY, "
            "vnd_stock_remaining INTEGER NOT NULL DEFAULT 5, "
            "payout_log_channel_id INTEGER, "
            "tiers_json TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS user_gacha_inventory ("
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "item_id TEXT NOT NULL, "
            "item_name TEXT NOT NULL, "
            "item_type TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "quantity INTEGER NOT NULL DEFAULT 0, "
            "reward_pool_json TEXT NOT NULL DEFAULT '[]', "
            "updated_at REAL NOT NULL DEFAULT 0, "
            "PRIMARY KEY(guild_id, user_id, item_id));"
            "CREATE TABLE IF NOT EXISTS gacha_redeem_keys ("
            "code TEXT PRIMARY KEY, "
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "key_type TEXT NOT NULL, "
            "card_id TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "tier_label TEXT NOT NULL, "
            "reward_pool_json TEXT NOT NULL DEFAULT '[]', "
            "status TEXT NOT NULL DEFAULT 'unused', "
            "is_test_mode INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, "
            "claimed_at REAL, "
            "expires_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS gacha_payout_claims ("
            "claim_id TEXT PRIMARY KEY, "
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "username TEXT NOT NULL, "
            "display_name TEXT NOT NULL, "
            "code TEXT NOT NULL, "
            "key_type TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "tier_label TEXT NOT NULL, "
            "prize_label TEXT NOT NULL, "
            "prize_amount INTEGER NOT NULL DEFAULT 0, "
            "is_test_mode INTEGER NOT NULL DEFAULT 0, "
            "payout_status TEXT NOT NULL DEFAULT 'pending', "
            "notified_discord INTEGER NOT NULL DEFAULT 0, "
            "paid_by INTEGER, "
            "paid_at REAL, "
            "created_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS moonys_autoquest_access ("
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "license_key_hash TEXT NOT NULL DEFAULT '', "
            "license_key_prefix TEXT NOT NULL DEFAULT '', "
            "expires_at TEXT, "
            "device_id TEXT, "
            "source TEXT NOT NULL DEFAULT 'purchase', "
            "granted_by INTEGER, "
            "total_months_bought INTEGER NOT NULL DEFAULT 0, "
            "device_reset_at TEXT, "
            "key_rotated_at TEXT, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(guild_id, user_id));"
        )
        self._gacha_tables_ready = True

    async def get_gacha_config(self, guild_id: int) -> GachaConfig:
        gid = int(guild_id)
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT vnd_stock_remaining, payout_log_channel_id, tiers_json "
                "FROM gacha_configs WHERE guild_id=?",
                (gid,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                default_cfg = GachaConfig(guild_id=gid)
                await conn.execute(
                    "INSERT INTO gacha_configs "
                    "(guild_id, vnd_stock_remaining, payout_log_channel_id, tiers_json) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        gid,
                        default_cfg.vnd_stock_remaining,
                        default_cfg.payout_log_channel_id,
                        json.dumps(default_cfg.tiers),
                    ),
                )
                await conn.commit()
                return default_cfg
        return GachaConfig(
            guild_id=gid,
            vnd_stock_remaining=int(row[0]),
            payout_log_channel_id=int(row[1]) if row[1] is not None else None,
            tiers=json.loads(row[2]) if row[2] else default_gacha_tiers(),
        )

    async def upsert_gacha_config(self, config: GachaConfig) -> GachaConfig:
        config.__post_init__()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO gacha_configs "
                "(guild_id, vnd_stock_remaining, payout_log_channel_id, tiers_json) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET "
                "vnd_stock_remaining=excluded.vnd_stock_remaining, "
                "payout_log_channel_id=excluded.payout_log_channel_id, "
                "tiers_json=excluded.tiers_json",
                (
                    config.guild_id,
                    config.vnd_stock_remaining,
                    config.payout_log_channel_id,
                    json.dumps(config.tiers),
                ),
            )
            await conn.commit()
        return deepcopy(config)

    async def reserve_gacha_vnd_stock(
        self, guild_id: int, count: int = 1
    ) -> bool:
        gid = int(guild_id)
        need = max(1, int(count))
        await self.get_gacha_config(gid)
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            cur = await conn.execute(
                "UPDATE gacha_configs SET vnd_stock_remaining = vnd_stock_remaining - ? "
                "WHERE guild_id=? AND vnd_stock_remaining >= ?",
                (need, gid, need),
            )
            await conn.commit()
            return bool(cur.rowcount and cur.rowcount > 0)

    async def list_gacha_inventory(
        self, guild_id: int, user_id: int
    ) -> list[GachaInventoryItem]:
        gid = int(guild_id)
        uid = int(user_id)
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT item_id, item_name, item_type, source_tier, quantity, "
                "reward_pool_json, updated_at "
                "FROM user_gacha_inventory "
                "WHERE guild_id=? AND user_id=? AND quantity > 0 "
                "ORDER BY source_tier DESC, item_id ASC",
                (gid, uid),
            ) as cur:
                rows = await cur.fetchall()
        return [
            GachaInventoryItem(
                guild_id=gid,
                user_id=uid,
                item_id=str(r[0]),
                item_name=str(r[1]),
                item_type=r[2],
                source_tier=int(r[3]),
                quantity=int(r[4]),
                reward_pool=json.loads(r[5]) if r[5] else [],
                updated_at=float(r[6] or 0.0),  # type: ignore[arg-type]
            )
            for r in rows
        ]

    async def add_gacha_inventory_item(
        self, item: GachaInventoryItem
    ) -> GachaInventoryItem:
        item.__post_init__()
        add_qty = max(1, int(item.quantity or 1))
        stamp = item.updated_at.timestamp()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO user_gacha_inventory "
                "(guild_id, user_id, item_id, item_name, item_type, source_tier, "
                "quantity, reward_pool_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id, item_id) DO UPDATE SET "
                "item_name=excluded.item_name, "
                "item_type=excluded.item_type, "
                "source_tier=excluded.source_tier, "
                "quantity=user_gacha_inventory.quantity + excluded.quantity, "
                "reward_pool_json=excluded.reward_pool_json, "
                "updated_at=excluded.updated_at",
                (
                    item.guild_id,
                    item.user_id,
                    item.item_id,
                    item.item_name,
                    item.item_type,
                    item.source_tier,
                    add_qty,
                    json.dumps(item.reward_pool),
                    stamp,
                ),
            )
            async with conn.execute(
                "SELECT quantity FROM user_gacha_inventory "
                "WHERE guild_id=? AND user_id=? AND item_id=?",
                (item.guild_id, item.user_id, item.item_id),
            ) as cur:
                row = await cur.fetchone()
            await conn.commit()
        out = deepcopy(item)
        out.quantity = int(row[0]) if row else add_qty
        return out

    async def consume_gacha_inventory_item(
        self,
        guild_id: int,
        user_id: int,
        item_id: str,
        count: int = 1,
    ) -> GachaInventoryItem | None:
        gid = int(guild_id)
        uid = int(user_id)
        norm_id = str(item_id).strip().lower()
        need = max(1, int(count))
        now_ts = datetime.now(UTC).timestamp()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT item_name, item_type, source_tier, quantity, reward_pool_json "
                "FROM user_gacha_inventory "
                "WHERE guild_id=? AND user_id=? AND item_id=?",
                (gid, uid, norm_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None or int(row[3]) < need:
                return None
            new_qty = int(row[3]) - need
            if new_qty <= 0:
                await conn.execute(
                    "DELETE FROM user_gacha_inventory "
                    "WHERE guild_id=? AND user_id=? AND item_id=?",
                    (gid, uid, norm_id),
                )
            else:
                await conn.execute(
                    "UPDATE user_gacha_inventory SET quantity=?, updated_at=? "
                    "WHERE guild_id=? AND user_id=? AND item_id=?",
                    (new_qty, now_ts, gid, uid, norm_id),
                )
            await conn.commit()
        return GachaInventoryItem(
            guild_id=gid,
            user_id=uid,
            item_id=norm_id,
            item_name=str(row[0]),
            item_type=row[1],
            source_tier=int(row[2]),
            quantity=new_qty,
            reward_pool=json.loads(row[4]) if row[4] else [],
            updated_at=now_ts,  # type: ignore[arg-type]
        )

    async def create_gacha_redeem_key(
        self, key: GachaRedeemKey
    ) -> GachaRedeemKey:
        key.__post_init__()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            try:
                await conn.execute(
                    "INSERT INTO gacha_redeem_keys "
                    "(code, guild_id, user_id, key_type, card_id, title, source_tier, "
                    "tier_label, reward_pool_json, status, is_test_mode, created_at, "
                    "claimed_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key.code,
                        key.guild_id,
                        key.user_id,
                        key.key_type,
                        key.card_id,
                        key.title,
                        key.source_tier,
                        key.tier_label,
                        json.dumps(key.reward_pool),
                        key.status,
                        int(key.is_test_mode),
                        key.created_at.timestamp(),
                        key.claimed_at.timestamp() if key.claimed_at else None,
                        key.expires_at.timestamp(),
                    ),
                )
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                raise ValueError("duplicate_gacha_redeem_code") from exc
        return deepcopy(key)

    async def get_gacha_redeem_key(self, code: str) -> GachaRedeemKey | None:
        norm = str(code).strip().upper()
        now_ts = datetime.now(UTC).timestamp()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT code, guild_id, user_id, key_type, card_id, title, source_tier, "
                "tier_label, reward_pool_json, status, is_test_mode, created_at, "
                "claimed_at, expires_at "
                "FROM gacha_redeem_keys WHERE code=?",
                (norm,),
            ) as cur:
                row = await cur.fetchone()
        if row is None or float(row[13]) <= now_ts:
            return None
        return GachaRedeemKey(
            code=str(row[0]),
            guild_id=int(row[1]),
            user_id=int(row[2]),
            key_type=row[3],
            card_id=str(row[4]),
            title=str(row[5]),
            source_tier=int(row[6]),
            tier_label=str(row[7]),
            reward_pool=json.loads(row[8]) if row[8] else [],
            status=row[9],
            is_test_mode=bool(row[10]),
            created_at=float(row[11]),  # type: ignore[arg-type]
            claimed_at=float(row[12]) if row[12] is not None else None,  # type: ignore[arg-type]
            expires_at=float(row[13]),  # type: ignore[arg-type]
        )

    @staticmethod
    def _row_to_gacha_claim(row: Sequence[Any]) -> GachaPayoutClaim:
        return GachaPayoutClaim(
            claim_id=str(row[0]),
            guild_id=int(row[1]),
            user_id=int(row[2]),
            username=str(row[3]),
            display_name=str(row[4]),
            code=str(row[5]),
            key_type=row[6],
            source_tier=int(row[7]),
            tier_label=str(row[8]),
            prize_label=str(row[9]),
            prize_amount=int(row[10]),
            is_test_mode=bool(row[11]),
            payout_status=row[12],
            notified_discord=bool(row[13]),
            paid_by=int(row[14]) if row[14] is not None else None,
            paid_at=float(row[15]) if row[15] is not None else None,  # type: ignore[arg-type]
            created_at=float(row[16]),  # type: ignore[arg-type]
        )

    async def insert_gacha_payout_claim(
        self, claim: GachaPayoutClaim
    ) -> GachaPayoutClaim:
        claim.__post_init__()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO gacha_payout_claims "
                "(claim_id, guild_id, user_id, username, display_name, code, key_type, "
                "source_tier, tier_label, prize_label, prize_amount, is_test_mode, "
                "payout_status, notified_discord, paid_by, paid_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    claim.claim_id,
                    claim.guild_id,
                    claim.user_id,
                    claim.username,
                    claim.display_name,
                    claim.code,
                    claim.key_type,
                    claim.source_tier,
                    claim.tier_label,
                    claim.prize_label,
                    claim.prize_amount,
                    int(claim.is_test_mode),
                    claim.payout_status,
                    int(claim.notified_discord),
                    claim.paid_by,
                    claim.paid_at.timestamp() if claim.paid_at else None,
                    claim.created_at.timestamp(),
                ),
            )
            await conn.commit()
        return deepcopy(claim)

    async def get_gacha_payout_claim(
        self, claim_id: str
    ) -> GachaPayoutClaim | None:
        cid = str(claim_id).strip()
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT claim_id, guild_id, user_id, username, display_name, code, "
                "key_type, source_tier, tier_label, prize_label, prize_amount, "
                "is_test_mode, payout_status, notified_discord, paid_by, paid_at, created_at "
                "FROM gacha_payout_claims WHERE claim_id=?",
                (cid,),
            ) as cur:
                row = await cur.fetchone()
        return self._row_to_gacha_claim(row) if row is not None else None

    async def claim_unnotified_gacha_payouts(
        self, limit: int = 25
    ) -> list[GachaPayoutClaim]:
        cap = max(1, min(100, int(limit)))
        claimed: list[GachaPayoutClaim] = []
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT claim_id, guild_id, user_id, username, display_name, code, "
                "key_type, source_tier, tier_label, prize_label, prize_amount, "
                "is_test_mode, payout_status, notified_discord, paid_by, paid_at, created_at "
                "FROM gacha_payout_claims WHERE notified_discord=0 "
                "ORDER BY created_at ASC LIMIT ?",
                (cap,),
            ) as cur:
                rows = await cur.fetchall()
            for r in rows:
                upd = await conn.execute(
                    "UPDATE gacha_payout_claims SET notified_discord=1 "
                    "WHERE claim_id=? AND notified_discord=0",
                    (str(r[0]),),
                )
                if upd.rowcount and upd.rowcount > 0:
                    item = self._row_to_gacha_claim(r)
                    item.notified_discord = True
                    claimed.append(item)
            if claimed:
                await conn.commit()
        return claimed

    async def mark_gacha_payout_paid(
        self,
        claim_id: str,
        paid_by: int,
        paid_at: datetime | None = None,
    ) -> tuple[GachaPayoutClaim | None, bool]:
        cid = str(claim_id).strip()
        stamp = (paid_at or datetime.now(UTC)).astimezone(UTC)
        newly_paid = False
        async with self.lock:
            await self._ensure_gacha_tables_locked()
            conn = self.tx.connection
            upd = await conn.execute(
                "UPDATE gacha_payout_claims "
                "SET payout_status='paid', paid_by=?, paid_at=? "
                "WHERE claim_id=? AND payout_status != 'paid'",
                (int(paid_by), stamp.timestamp(), cid),
            )
            if upd.rowcount and upd.rowcount > 0:
                newly_paid = True
                await conn.commit()
            async with conn.execute(
                "SELECT claim_id, guild_id, user_id, username, display_name, code, "
                "key_type, source_tier, tier_label, prize_label, prize_amount, "
                "is_test_mode, payout_status, notified_discord, paid_by, paid_at, created_at "
                "FROM gacha_payout_claims WHERE claim_id=?",
                (cid,),
            ) as cur:
                row = await cur.fetchone()
        return (self._row_to_gacha_claim(row) if row is not None else None, newly_paid)

    async def _ensure_autoquest_table_locked(self) -> None:
        if getattr(self, "_autoquest_table_ready", False):
            return
        conn = self.tx.connection
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS moonys_autoquest_access ("
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "license_key_hash TEXT NOT NULL DEFAULT '', "
            "license_key_prefix TEXT NOT NULL DEFAULT '', "
            "expires_at TEXT, "
            "device_id TEXT, "
            "source TEXT NOT NULL DEFAULT 'purchase', "
            "granted_by INTEGER, "
            "total_months_bought INTEGER NOT NULL DEFAULT 0, "
            "device_reset_at TEXT, "
            "key_rotated_at TEXT, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(guild_id, user_id))"
        )
        self._autoquest_table_ready = True

    @staticmethod
    def _row_to_autoquest_access(row: Sequence[Any]) -> AutoQuestAccess:
        return AutoQuestAccess(
            guild_id=int(row[0]),
            user_id=int(row[1]),
            status=row[2],
            license_key_hash=str(row[3] or ""),
            license_key_prefix=str(row[4] or ""),
            expires_at=row[5],
            device_id=row[6],
            source=row[7],
            granted_by=int(row[8]) if row[8] is not None else None,
            total_months_bought=int(row[9] or 0),
            device_reset_at=row[10],
            key_rotated_at=row[11],
            updated_at=row[12] or format_autoquest_iso_utc(),
        )

    async def get_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess | None:
        gid = int(guild_id)
        uid = int(user_id)
        async with self.lock:
            await self._ensure_autoquest_table_locked()
            conn = self.tx.connection
            async with conn.execute(
                "SELECT guild_id, user_id, status, license_key_hash, "
                "license_key_prefix, expires_at, device_id, source, granted_by, "
                "total_months_bought, device_reset_at, key_rotated_at, updated_at "
                "FROM moonys_autoquest_access WHERE guild_id=? AND user_id=?",
                (gid, uid),
            ) as cur:
                row = await cur.fetchone()
        return self._row_to_autoquest_access(row) if row is not None else None

    async def upsert_autoquest_access(
        self,
        guild_id: int,
        user_id: int,
        record: AutoQuestAccess | Mapping[str, Any],
    ) -> AutoQuestAccess:
        item = self._coerce_autoquest_access(guild_id, user_id, record)
        async with self.lock:
            await self._ensure_autoquest_table_locked()
            conn = self.tx.connection
            await conn.execute(
                "INSERT INTO moonys_autoquest_access "
                "(guild_id, user_id, status, license_key_hash, license_key_prefix, "
                "expires_at, device_id, source, granted_by, total_months_bought, "
                "device_reset_at, key_rotated_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET "
                "status=excluded.status, "
                "license_key_hash=excluded.license_key_hash, "
                "license_key_prefix=excluded.license_key_prefix, "
                "expires_at=excluded.expires_at, "
                "device_id=excluded.device_id, "
                "source=excluded.source, "
                "granted_by=excluded.granted_by, "
                "total_months_bought=excluded.total_months_bought, "
                "device_reset_at=excluded.device_reset_at, "
                "key_rotated_at=excluded.key_rotated_at, "
                "updated_at=excluded.updated_at",
                (
                    item.guild_id,
                    item.user_id,
                    item.status,
                    item.license_key_hash,
                    item.license_key_prefix,
                    item.expires_at,
                    item.device_id,
                    item.source,
                    item.granted_by,
                    item.total_months_bought,
                    item.device_reset_at,
                    item.key_rotated_at,
                    item.updated_at,
                ),
            )
            await conn.commit()
        return deepcopy(item)

    async def revoke_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess:
        existing = await self.get_autoquest_access(guild_id, user_id)
        revoked = AutoQuestAccess(
            guild_id=int(guild_id),
            user_id=int(user_id),
            status="revoked",
            license_key_hash="",
            license_key_prefix="",
            expires_at=existing.expires_at if existing is not None else None,
            device_id=None,
            source=existing.source if existing is not None else "owner_grant",
            granted_by=existing.granted_by if existing is not None else None,
            total_months_bought=(
                existing.total_months_bought if existing is not None else 0
            ),
            device_reset_at=(
                existing.device_reset_at if existing is not None else None
            ),
            key_rotated_at=existing.key_rotated_at if existing is not None else None,
            updated_at=format_autoquest_iso_utc(),
        )
        return await self.upsert_autoquest_access(guild_id, user_id, revoked)


class MongoTransaction(Transaction):
    def __init__(self, collection: Any, session: AsyncIOMotorClientSession) -> None:
        super().__init__()
        self.collection = collection
        self.session = session

    @staticmethod
    def identity(bucket: str, guild: int, key: int) -> str:
        return f"{bucket}/{guild}/{key}"

    @staticmethod
    def _decode_doc(bucket: str, doc: Document | None) -> Document | None:
        if doc is None:
            return None
        body = dict(doc["body"])
        if bucket == UserEconomy.bucket:
            body["infinite_balance"] = bool(
                body.get("infinite_balance", False) or doc.get("infinite_balance", False)
            )
        return body

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        doc = await self.collection.find_one(
            {"_id": self.identity(bucket, guild, key)},
            session=self.session,
        )
        return self._decode_doc(bucket, doc)

    async def read_by_key(self, bucket: str, key: int) -> Document | None:
        doc = await self.collection.find_one(
            {"bucket": bucket, "key": key},
            session=self.session,
        )
        return self._decode_doc(bucket, doc)

    async def _put_raw(self, item: Record) -> None:
        identity = self.identity(item.bucket, item.guild_id, item.id)
        payload: Document = {
            "_id": identity,
            "guild": item.guild_id,
            "bucket": item.bucket,
            "key": item.id,
            "score": item.rank,
            "body": record_body(item),
        }
        if isinstance(item, UserEconomy):
            payload["infinite_balance"] = bool(item.infinite_balance)
        await self.collection.replace_one(
            {"_id": identity},
            payload,
            upsert=True,
            session=self.session,
        )

    async def delete(self, item: Record) -> None:
        await self.collection.delete_one(
            {"_id": self.identity(item.bucket, item.guild_id, item.id)},
            session=self.session,
        )

    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        if limit == 0:
            return []
        cursor = self.collection.find(
            {"guild": guild, "bucket": bucket}, session=self.session
        )
        cursor = cursor.sort([("score", DESCENDING), ("key", 1)])
        if limit is not None:
            cursor = cursor.limit(limit)
        return [
            decoded
            async for doc in cursor
            if (decoded := self._decode_doc(bucket, doc)) is not None
        ]

    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        cursor = self.collection.find(
            {"bucket": bucket, "score": {"$gt": 0, "$lte": cutoff}},
            session=self.session,
        )
        cursor = cursor.sort([("score", 1), ("key", 1)])
        return [doc["body"] async for doc in cursor]


class MongoRepository(Repository):
    def __init__(self, client: AsyncIOMotorClient, database: str) -> None:
        super().__init__()
        self.client = client
        self.database = client[database]
        self.collection = self.database.records

    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        cleared_events: list[tuple[int, int, int, int, bool]] = []

        async def execute(session: AsyncIOMotorClientSession) -> T:
            nonlocal cleared_events
            tx = MongoTransaction(self.collection, session)
            out = await operation(tx)
            cleared_events = list(tx._cleared_debts)
            return out

        async with await self.client.start_session() as session:
            result: T = await session.with_transaction(execute)
        if cleared_events:
            await self._emit_cleared_debts(cleared_events)
        return result

    async def close(self) -> None:
        self.client.close()

    @staticmethod
    def _doc_to_bot_ban(doc: Document) -> UserBotBan:
        uid = int(doc.get("user_id", 0) or 0)
        raw_exp = doc.get("expires_at")
        return UserBotBan(
            guild_id=int(doc.get("guild_id", 0) or 0),
            id=uid,
            user_id=uid,
            scope="economy" if str(doc.get("scope", "full")).lower() == "economy" else "full",
            reason=str(doc.get("reason") or ""),
            banned_by=int(doc.get("banned_by", 0) or 0),
            created_at=float(doc.get("created_at", 0.0) or 0.0),
            expires_at=float(raw_exp) if raw_exp is not None else None,
            active=bool(doc.get("active", False)),
        )

    async def upsert_bot_ban(self, ban: UserBotBan) -> UserBotBan:
        ban.__post_init__()
        col = self.database["user_bot_bans"]
        payload: Document = {
            "guild_id": ban.guild_id,
            "user_id": ban.user_id,
            "scope": ban.scope,
            "reason": ban.reason,
            "banned_by": ban.banned_by,
            "created_at": ban.created_at,
            "expires_at": ban.expires_at,
            "active": bool(ban.active),
        }
        await col.delete_many(
            {
                "guild_id": {"$in": [ban.guild_id, str(ban.guild_id)]},
                "user_id": {"$in": [ban.user_id, str(ban.user_id)]},
                "$or": [
                    {"guild_id": {"$type": "string"}},
                    {"user_id": {"$type": "string"}},
                ],
            }
        )
        await col.update_one(
            {"guild_id": ban.guild_id, "user_id": ban.user_id},
            {"$set": payload},
            upsert=True,
        )
        return deepcopy(ban)

    async def get_active_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        gid = int(guild_id)
        uid = int(user_id)
        stamp = float(time.time() if now is None else now)
        col = self.database["user_bot_bans"]
        doc = await col.find_one(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "user_id": {"$in": [uid, str(uid)]},
            }
        )
        if not doc:
            return None
        ban = self._doc_to_bot_ban(doc)
        if not ban.active:
            return None
        if ban.expires_at is not None and stamp >= ban.expires_at:
            await col.update_many(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "user_id": {"$in": [uid, str(uid)]},
                },
                {"$set": {"active": False}},
            )
            return None
        return ban

    async def deactivate_bot_ban(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> UserBotBan | None:
        existing = await self.get_active_bot_ban(guild_id, user_id, now=now)
        gid = int(guild_id)
        uid = int(user_id)
        col = self.database["user_bot_bans"]
        await col.update_many(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "user_id": {"$in": [uid, str(uid)]},
            },
            {"$set": {"active": False}},
        )
        return existing

    async def list_active_bot_bans(
        self,
        guild_id: int,
        *,
        now: float | None = None,
    ) -> list[UserBotBan]:
        gid = int(guild_id)
        stamp = float(time.time() if now is None else now)
        col = self.database["user_bot_bans"]
        cursor = col.find(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "active": True,
            }
        ).sort("created_at", DESCENDING)
        active_bans: list[UserBotBan] = []
        expired_uids: list[int | str] = []
        async for doc in cursor:
            ban = self._doc_to_bot_ban(doc)
            if ban.expires_at is not None and stamp >= ban.expires_at:
                expired_uids.extend([ban.user_id, str(ban.user_id)])
            elif ban.active:
                active_bans.append(ban)
        if expired_uids:
            await col.update_many(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "user_id": {"$in": expired_uids},
                },
                {"$set": {"active": False}},
            )
        return active_bans

    async def get_tet_special_event(self, guild_id: int) -> TetSpecialEventState:
        gid = int(guild_id)
        col = self.database["tet_special_events"]
        doc = await col.find_one({"guild_id": {"$in": [gid, str(gid)]}})
        if not doc:
            return TetSpecialEventState(guild_id=gid, id=0)
        filtered = {k: v for k, v in doc.items() if k in _TET_SPECIAL_EVENT_FIELDS}
        filtered["guild_id"] = gid
        filtered["id"] = 0
        return TetSpecialEventState(**filtered)

    async def upsert_tet_special_event(
        self, state: TetSpecialEventState
    ) -> TetSpecialEventState:
        state.__post_init__()
        col = self.database["tet_special_events"]
        payload = record_body(state)
        payload["guild_id"] = state.guild_id
        payload.pop("id", None)
        await col.update_one(
            {"guild_id": state.guild_id},
            {"$set": payload},
            upsert=True,
        )
        return deepcopy(state)

    async def get_user_game_stats(
        self, guild_id: int, user_id: int
    ) -> dict[str, int]:
        gid = int(guild_id)
        uid = int(user_id)
        col = self.database["user_game_stats"]
        doc = await col.find_one(
            {"_id": f"{gid}:{uid}"},
            projection={"best_2048": 1, "connect4_wins": 1, "connect4_ai_nh_wins": 1},
        )
        if not doc:
            doc = await col.find_one(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "user_id": {"$in": [uid, str(uid)]},
                },
                projection={"best_2048": 1, "connect4_wins": 1, "connect4_ai_nh_wins": 1},
            )
        if not doc:
            return {"best_2048": 0, "connect4_wins": 0, "connect4_ai_nh_wins": 0}
        return {
            "best_2048": max(0, int(doc.get("best_2048", 0) or 0)),
            "connect4_wins": max(0, int(doc.get("connect4_wins", 0) or 0)),
            "connect4_ai_nh_wins": max(0, int(doc.get("connect4_ai_nh_wins", 0) or 0)),
        }

    async def upsert_user_game_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        best_2048: int = 0,
        connect4_wins: int = 0,
        connect4_ai_nh_wins: int = 0,
    ) -> None:
        gid = int(guild_id)
        uid = int(user_id)
        col = self.database["user_game_stats"]
        await col.update_one(
            {"_id": f"{gid}:{uid}"},
            {
                "$set": {
                    "guild_id": gid,
                    "user_id": uid,
                    "best_2048": max(0, int(best_2048)),
                    "connect4_wins": max(0, int(connect4_wins)),
                    "connect4_ai_nh_wins": max(0, int(connect4_ai_nh_wins)),
                }
            },
            upsert=True,
        )

    @staticmethod
    def _doc_to_tet_schedule(doc: Document) -> TetScheduledEvent:
        raw_ch = doc.get("channel_id")
        return TetScheduledEvent(
            guild_id=int(doc["guild_id"]),
            event_key=doc.get("event_key", "daugia"),
            title=str(doc.get("title") or ""),
            description=str(doc.get("description") or ""),
            start_at=float(doc.get("start_at") or 0.0),
            end_at=float(doc.get("end_at") or 0.0),
            channel_id=int(raw_ch) if raw_ch is not None and int(raw_ch) > 0 else None,
            reminded_5m=bool(doc.get("reminded_5m", False)),
            started_notified=bool(doc.get("started_notified", False)),
            enabled=bool(doc.get("enabled", True)),
        )

    async def ensure_tet_event_schedules(
        self, guild_id: int
    ) -> list[TetScheduledEvent]:
        gid = int(guild_id)
        col = self.database["tet_event_schedules"]
        docs = await col.find({"guild_id": {"$in": [gid, str(gid)]}}).to_list(length=20)
        existing = {
            ev.event_key: ev for ev in (self._doc_to_tet_schedule(d) for d in docs)
        }
        defaults = {ev.event_key: ev for ev in default_tet_2027_schedules(gid)}
        for key in TET_EVENT_KEYS:
            if key not in existing:
                ev = defaults[key]
                await col.update_one(
                    {"guild_id": gid, "event_key": key},
                    {
                        "$setOnInsert": {
                            "guild_id": gid,
                            "event_key": ev.event_key,
                            "title": ev.title,
                            "description": ev.description,
                            "start_at": ev.start_at,
                            "end_at": ev.end_at,
                            "channel_id": ev.channel_id,
                            "reminded_5m": False,
                            "started_notified": False,
                            "enabled": True,
                        }
                    },
                    upsert=True,
                )
                existing[key] = ev
        return [existing[k] for k in TET_EVENT_KEYS]

    async def list_all_enabled_tet_schedules(self) -> list[TetScheduledEvent]:
        col = self.database["tet_event_schedules"]
        docs = await col.find({"enabled": True}).to_list(length=500)
        return [self._doc_to_tet_schedule(d) for d in docs]

    async def upsert_tet_scheduled_event(
        self, event: TetScheduledEvent, *, reset_reminders: bool = False
    ) -> TetScheduledEvent:
        event.__post_init__()
        if reset_reminders:
            event.reminded_5m = False
            event.started_notified = False
        gid = event.guild_id
        col = self.database["tet_event_schedules"]
        await col.update_one(
            {"guild_id": {"$in": [gid, str(gid)]}, "event_key": event.event_key},
            {
                "$set": {
                    "guild_id": gid,
                    "event_key": event.event_key,
                    "title": event.title,
                    "description": event.description,
                    "start_at": event.start_at,
                    "end_at": event.end_at,
                    "channel_id": event.channel_id,
                    "reminded_5m": event.reminded_5m,
                    "started_notified": event.started_notified,
                    "enabled": event.enabled,
                }
            },
            upsert=True,
        )
        if reset_reminders:
            await self.database["tet_event_reminders"].update_many(
                {"guild_id": {"$in": [gid, str(gid)]}, "event_key": event.event_key},
                {"$set": {"notified_5m": False}},
            )
        return deepcopy(event)

    async def claim_tet_schedule_5m_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        gid = int(guild_id)
        res = await self.database["tet_event_schedules"].update_one(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "event_key": event_key,
                "reminded_5m": {"$ne": True},
            },
            {"$set": {"reminded_5m": True}},
        )
        return bool(res.modified_count and res.modified_count > 0)

    async def claim_tet_schedule_started_flag(
        self, guild_id: int, event_key: TetEventKey
    ) -> bool:
        gid = int(guild_id)
        res = await self.database["tet_event_schedules"].update_one(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "event_key": event_key,
                "started_notified": {"$ne": True},
            },
            {"$set": {"started_notified": True}},
        )
        return bool(res.modified_count and res.modified_count > 0)

    async def list_tet_reminders(
        self,
        guild_id: int,
        *,
        event_key: TetEventKey | None = None,
        user_id: int | None = None,
        only_unnotified: bool = False,
    ) -> list[TetEventReminder]:
        gid = int(guild_id)
        query: dict[str, Any] = {"guild_id": {"$in": [gid, str(gid)]}}
        if event_key is not None:
            query["event_key"] = event_key
        if user_id is not None:
            uid = int(user_id)
            query["user_id"] = {"$in": [uid, str(uid)]}
        if only_unnotified:
            query["notified_5m"] = {"$ne": True}
        docs = await self.database["tet_event_reminders"].find(query).to_list(length=5000)
        return [
            TetEventReminder(
                guild_id=int(d["guild_id"]),
                event_key=d.get("event_key", "daugia"),
                user_id=int(d["user_id"]),
                subscribed_at=float(d.get("subscribed_at") or 0.0),
                notified_5m=bool(d.get("notified_5m", False)),
            )
            for d in docs
        ]

    async def count_tet_reminders_by_event(
        self, guild_id: int
    ) -> dict[TetEventKey, int]:
        gid = int(guild_id)
        counts: dict[TetEventKey, int] = {k: 0 for k in TET_EVENT_KEYS}
        pipeline: list[dict[str, Any]] = [
            {"$match": {"guild_id": {"$in": [gid, str(gid)]}}},
            {"$group": {"_id": "$event_key", "total": {"$sum": 1}}},
        ]
        docs = await self.database["tet_event_reminders"].aggregate(pipeline).to_list(length=20)
        for d in docs:
            k = str(d.get("_id", ""))
            if k in counts:
                counts[k] = int(d.get("total", 0) or 0)  # type: ignore[index]
        return counts

    async def set_tet_reminder_subscription(
        self,
        guild_id: int,
        event_key: TetEventKey,
        user_id: int,
        *,
        subscribe: bool,
        now: float | None = None,
    ) -> bool:
        gid = int(guild_id)
        uid = int(user_id)
        col = self.database["tet_event_reminders"]
        if subscribe:
            stamp = float(now if now is not None else time.time())
            await col.update_one(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "event_key": event_key,
                    "user_id": {"$in": [uid, str(uid)]},
                },
                {
                    "$setOnInsert": {
                        "guild_id": gid,
                        "event_key": event_key,
                        "user_id": uid,
                        "subscribed_at": stamp,
                        "notified_5m": False,
                    }
                },
                upsert=True,
            )
        else:
            await col.delete_many(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "event_key": event_key,
                    "user_id": {"$in": [uid, str(uid)]},
                }
            )
        return subscribe

    async def mark_tet_reminder_notified(
        self, guild_id: int, event_key: TetEventKey, user_id: int
    ) -> None:
        gid = int(guild_id)
        uid = int(user_id)
        await self.database["tet_event_reminders"].update_many(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "event_key": event_key,
                "user_id": {"$in": [uid, str(uid)]},
            },
            {"$set": {"notified_5m": True}},
        )

    @staticmethod
    def _doc_to_gacha_config(gid: int, doc: Document | None) -> GachaConfig:
        if not doc:
            return GachaConfig(guild_id=gid)
        raw_ch = doc.get("payout_log_channel_id")
        return GachaConfig(
            guild_id=gid,
            vnd_stock_remaining=int(doc.get("vnd_stock_remaining", 5) or 0),
            payout_log_channel_id=(
                int(raw_ch) if raw_ch is not None and int(raw_ch) > 0 else None
            ),
            tiers=doc.get("tiers") or default_gacha_tiers(),
        )

    async def get_gacha_config(self, guild_id: int) -> GachaConfig:
        gid = int(guild_id)
        col = self.database["gacha_configs"]
        doc = await col.find_one({"guild_id": {"$in": [gid, str(gid)]}})
        if doc is None:
            default_cfg = GachaConfig(guild_id=gid)
            await col.update_one(
                {"guild_id": gid},
                {
                    "$setOnInsert": {
                        "guild_id": gid,
                        "vnd_stock_remaining": default_cfg.vnd_stock_remaining,
                        "payout_log_channel_id": default_cfg.payout_log_channel_id,
                        "tiers": default_cfg.tiers,
                    }
                },
                upsert=True,
            )
            doc = await col.find_one({"guild_id": {"$in": [gid, str(gid)]}})
        return self._doc_to_gacha_config(gid, doc)

    async def upsert_gacha_config(self, config: GachaConfig) -> GachaConfig:
        config.__post_init__()
        gid = config.guild_id
        col = self.database["gacha_configs"]
        await col.update_one(
            {"guild_id": {"$in": [gid, str(gid)]}},
            {
                "$set": {
                    "guild_id": gid,
                    "vnd_stock_remaining": config.vnd_stock_remaining,
                    "payout_log_channel_id": config.payout_log_channel_id,
                    "tiers": config.tiers,
                }
            },
            upsert=True,
        )
        return deepcopy(config)

    async def reserve_gacha_vnd_stock(
        self, guild_id: int, count: int = 1
    ) -> bool:
        gid = int(guild_id)
        need = max(1, int(count))
        await self.get_gacha_config(gid)
        res = await self.database["gacha_configs"].update_one(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "vnd_stock_remaining": {"$gte": need},
            },
            {"$inc": {"vnd_stock_remaining": -need}},
        )
        return bool(res.modified_count and res.modified_count > 0)

    @staticmethod
    def _doc_to_gacha_inventory(doc: Document) -> GachaInventoryItem:
        return GachaInventoryItem(
            guild_id=int(doc["guild_id"]),
            user_id=int(doc["user_id"]),
            item_id=str(doc["item_id"]),
            item_name=str(doc.get("item_name") or doc["item_id"]),
            item_type=doc.get("item_type", "buff"),
            source_tier=int(doc.get("source_tier", 1) or 1),
            quantity=int(doc.get("quantity", 0) or 0),
            reward_pool=doc.get("reward_pool") or [],
            updated_at=doc.get("updated_at") or datetime.now(UTC),
        )

    async def list_gacha_inventory(
        self, guild_id: int, user_id: int
    ) -> list[GachaInventoryItem]:
        gid = int(guild_id)
        uid = int(user_id)
        col = self.database["user_gacha_inventory"]
        docs = (
            await col.find(
                {
                    "guild_id": {"$in": [gid, str(gid)]},
                    "user_id": {"$in": [uid, str(uid)]},
                    "quantity": {"$gt": 0},
                }
            )
            .sort([("source_tier", DESCENDING), ("item_id", 1)])
            .to_list(length=200)
        )
        return [self._doc_to_gacha_inventory(d) for d in docs]

    async def add_gacha_inventory_item(
        self, item: GachaInventoryItem
    ) -> GachaInventoryItem:
        item.__post_init__()
        add_qty = max(1, int(item.quantity or 1))
        col = self.database["user_gacha_inventory"]
        doc = await col.find_one_and_update(
            {
                "guild_id": {"$in": [item.guild_id, str(item.guild_id)]},
                "user_id": {"$in": [item.user_id, str(item.user_id)]},
                "item_id": item.item_id,
            },
            {
                "$set": {
                    "guild_id": item.guild_id,
                    "user_id": item.user_id,
                    "item_id": item.item_id,
                    "item_name": item.item_name,
                    "item_type": item.item_type,
                    "source_tier": item.source_tier,
                    "reward_pool": item.reward_pool,
                    "updated_at": item.updated_at,
                },
                "$inc": {"quantity": add_qty},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            out = deepcopy(item)
            out.quantity = add_qty
            return out
        return self._doc_to_gacha_inventory(doc)

    async def consume_gacha_inventory_item(
        self,
        guild_id: int,
        user_id: int,
        item_id: str,
        count: int = 1,
    ) -> GachaInventoryItem | None:
        gid = int(guild_id)
        uid = int(user_id)
        norm_id = str(item_id).strip().lower()
        need = max(1, int(count))
        now_dt = datetime.now(UTC)
        col = self.database["user_gacha_inventory"]
        doc = await col.find_one_and_update(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "user_id": {"$in": [uid, str(uid)]},
                "item_id": norm_id,
                "quantity": {"$gte": need},
            },
            {
                "$inc": {"quantity": -need},
                "$set": {"updated_at": now_dt},
            },
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            return None
        updated = self._doc_to_gacha_inventory(doc)
        if updated.quantity <= 0:
            await col.delete_one({"_id": doc["_id"], "quantity": {"$lte": 0}})
        return updated

    @staticmethod
    def _doc_to_gacha_key(doc: Document) -> GachaRedeemKey:
        return GachaRedeemKey(
            code=str(doc["code"]),
            guild_id=int(doc["guild_id"]),
            user_id=int(doc["user_id"]),
            key_type=doc.get("key_type", "owo"),
            card_id=str(doc.get("card_id") or ""),
            title=str(doc.get("title") or ""),
            source_tier=int(doc.get("source_tier", 1) or 1),
            tier_label=str(doc.get("tier_label") or ""),
            reward_pool=doc.get("reward_pool") or [],
            status=doc.get("status", "unused"),
            is_test_mode=bool(doc.get("is_test_mode", False)),
            created_at=doc.get("created_at") or datetime.now(UTC),
            claimed_at=doc.get("claimed_at"),
            expires_at=doc.get("expires_at") or datetime.now(UTC),
        )

    async def create_gacha_redeem_key(
        self, key: GachaRedeemKey
    ) -> GachaRedeemKey:
        key.__post_init__()
        col = self.database["gacha_redeem_keys"]
        payload: Document = {
            "code": key.code,
            "guild_id": key.guild_id,
            "user_id": key.user_id,
            "key_type": key.key_type,
            "card_id": key.card_id,
            "title": key.title,
            "source_tier": key.source_tier,
            "tier_label": key.tier_label,
            "reward_pool": key.reward_pool,
            "status": key.status,
            "is_test_mode": key.is_test_mode,
            "created_at": key.created_at,
            "claimed_at": key.claimed_at,
            "expires_at": key.expires_at,
        }
        try:
            await col.insert_one(payload)
        except DuplicateKeyError as exc:
            raise ValueError("duplicate_gacha_redeem_code") from exc
        return deepcopy(key)

    async def get_gacha_redeem_key(self, code: str) -> GachaRedeemKey | None:
        norm = str(code).strip().upper()
        doc = await self.database["gacha_redeem_keys"].find_one({"code": norm})
        if doc is None:
            return None
        parsed = self._doc_to_gacha_key(doc)
        if parsed.expires_at <= datetime.now(UTC):
            return None
        return parsed

    @staticmethod
    def _doc_to_gacha_claim(doc: Document) -> GachaPayoutClaim:
        raw_paid_by = doc.get("paid_by")
        return GachaPayoutClaim(
            claim_id=str(doc["claim_id"]),
            guild_id=int(doc.get("guild_id") or 0),
            user_id=int(doc.get("user_id") or 0),
            username=str(doc.get("username") or ""),
            display_name=str(doc.get("display_name") or doc.get("username") or ""),
            code=str(doc.get("code") or ""),
            key_type=doc.get("key_type", "owo"),
            source_tier=int(doc.get("source_tier", 1) or 1),
            tier_label=str(doc.get("tier_label") or ""),
            prize_label=str(doc.get("prize_label") or ""),
            prize_amount=int(doc.get("prize_amount", 0) or 0),
            is_test_mode=bool(doc.get("is_test_mode", False)),
            payout_status=doc.get("payout_status", "pending"),
            notified_discord=bool(doc.get("notified_discord", False)),
            paid_by=(
                int(raw_paid_by)
                if raw_paid_by is not None and str(raw_paid_by).strip().isdigit()
                else None
            ),
            paid_at=doc.get("paid_at"),
            created_at=doc.get("created_at") or datetime.now(UTC),
        )

    async def insert_gacha_payout_claim(
        self, claim: GachaPayoutClaim
    ) -> GachaPayoutClaim:
        claim.__post_init__()
        payload: Document = {
            "claim_id": claim.claim_id,
            "guild_id": claim.guild_id,
            "user_id": claim.user_id,
            "username": claim.username,
            "display_name": claim.display_name,
            "code": claim.code,
            "key_type": claim.key_type,
            "source_tier": claim.source_tier,
            "tier_label": claim.tier_label,
            "prize_label": claim.prize_label,
            "prize_amount": claim.prize_amount,
            "is_test_mode": claim.is_test_mode,
            "payout_status": claim.payout_status,
            "notified_discord": claim.notified_discord,
            "paid_by": claim.paid_by,
            "paid_at": claim.paid_at,
            "created_at": claim.created_at,
        }
        await self.database["gacha_payout_claims"].insert_one(payload)
        return deepcopy(claim)

    async def get_gacha_payout_claim(
        self, claim_id: str
    ) -> GachaPayoutClaim | None:
        cid = str(claim_id).strip()
        doc = await self.database["gacha_payout_claims"].find_one({"claim_id": cid})
        return self._doc_to_gacha_claim(doc) if doc is not None else None

    async def claim_unnotified_gacha_payouts(
        self, limit: int = 25
    ) -> list[GachaPayoutClaim]:
        cap = max(1, min(100, int(limit)))
        col = self.database["gacha_payout_claims"]
        claimed: list[GachaPayoutClaim] = []
        for _ in range(cap):
            doc = await col.find_one_and_update(
                {"notified_discord": {"$ne": True}},
                {"$set": {"notified_discord": True}},
                sort=[("created_at", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                break
            claimed.append(self._doc_to_gacha_claim(doc))
        return claimed

    async def mark_gacha_payout_paid(
        self,
        claim_id: str,
        paid_by: int,
        paid_at: datetime | None = None,
    ) -> tuple[GachaPayoutClaim | None, bool]:
        cid = str(claim_id).strip()
        stamp = (paid_at or datetime.now(UTC)).astimezone(UTC)
        col = self.database["gacha_payout_claims"]
        updated_doc = await col.find_one_and_update(
            {"claim_id": cid, "payout_status": {"$ne": "paid"}},
            {
                "$set": {
                    "payout_status": "paid",
                    "paid_by": int(paid_by),
                    "paid_at": stamp,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_doc is not None:
            return self._doc_to_gacha_claim(updated_doc), True
        existing_doc = await col.find_one({"claim_id": cid})
        return (
            self._doc_to_gacha_claim(existing_doc) if existing_doc is not None else None,
            False,
        )

    @staticmethod
    def _doc_to_autoquest_access(doc: Document) -> AutoQuestAccess:
        filtered = {k: v for k, v in doc.items() if k in _AUTOQUEST_ACCESS_FIELDS}
        filtered["guild_id"] = int(doc["guild_id"])
        filtered["user_id"] = int(doc["user_id"])
        return AutoQuestAccess(**filtered)

    async def get_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess | None:
        gid = int(guild_id)
        uid = int(user_id)
        doc = await self.database["moonys_autoquest_access"].find_one(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "user_id": {"$in": [uid, str(uid)]},
            }
        )
        return self._doc_to_autoquest_access(doc) if doc is not None else None

    async def upsert_autoquest_access(
        self,
        guild_id: int,
        user_id: int,
        record: AutoQuestAccess | Mapping[str, Any],
    ) -> AutoQuestAccess:
        item = self._coerce_autoquest_access(guild_id, user_id, record)
        gid = item.guild_id
        uid = item.user_id
        col = self.database["moonys_autoquest_access"]
        await col.delete_many(
            {
                "guild_id": {"$in": [gid, str(gid)]},
                "user_id": {"$in": [uid, str(uid)]},
                "$or": [
                    {"guild_id": {"$type": "string"}},
                    {"user_id": {"$type": "string"}},
                ],
            }
        )
        await col.update_one(
            {"guild_id": gid, "user_id": uid},
            {"$set": item.to_dict()},
            upsert=True,
        )
        return deepcopy(item)

    async def revoke_autoquest_access(
        self, guild_id: int, user_id: int
    ) -> AutoQuestAccess:
        existing = await self.get_autoquest_access(guild_id, user_id)
        revoked = AutoQuestAccess(
            guild_id=int(guild_id),
            user_id=int(user_id),
            status="revoked",
            license_key_hash="",
            license_key_prefix="",
            expires_at=existing.expires_at if existing is not None else None,
            device_id=None,
            source=existing.source if existing is not None else "owner_grant",
            granted_by=existing.granted_by if existing is not None else None,
            total_months_bought=(
                existing.total_months_bought if existing is not None else 0
            ),
            device_reset_at=(
                existing.device_reset_at if existing is not None else None
            ),
            key_rotated_at=existing.key_rotated_at if existing is not None else None,
            updated_at=format_autoquest_iso_utc(),
        )
        return await self.upsert_autoquest_access(guild_id, user_id, revoked)


def _mongo_client_kwargs(uri: str) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"serverSelectionTimeoutMS": 15000}
    parsed = urlsplit(uri)
    params = {k.lower(): v[-1].lower() for k, v in parse_qs(parsed.query).items() if v}
    tls_explicit = params.get("tls", params.get("ssl"))
    uses_tls = (
        parsed.scheme.lower() == "mongodb+srv" and tls_explicit != "false"
    ) or tls_explicit == "true"
    # Only pass certifi's CA bundle when TLS is enabled so local plain-TCP replica sets keep working.
    if uses_tls and "tlscafile" not in params and "ssl_ca_certs" not in params:
        kwargs["tlsCAFile"] = certifi.where()
    return kwargs


async def open_repository(settings: Settings) -> Repository:
    if settings.mongo_uri:
        client: AsyncIOMotorClient = AsyncIOMotorClient(
            settings.mongo_uri, **_mongo_client_kwargs(settings.mongo_uri)
        )
        try:
            try:
                status = await client.admin.command("hello")
            except ServerSelectionTimeoutError as exc:
                detail = str(exc)
                if (
                    "TLSV1_ALERT_INTERNAL_ERROR" in detail
                    or "SSL handshake failed" in detail
                ):
                    raise RuntimeError(
                        "MongoDB TLS handshake failed. If using MongoDB Atlas, whitelist this host's IP "
                        "(or 0.0.0.0/0 for dynamic containers) under Atlas -> Network Access -> IP Access List, "
                        "or clear MONGO_URI in .env to run on SQLite."
                    ) from exc
                raise
            if not (status.get("setName") or status.get("msg") == "isdbgrid"):
                raise RuntimeError("MONGO_URI must connect to a replica set or mongos.")
            repo = MongoRepository(client, settings.database)
            await repo.collection.create_index(
                [("bucket", 1), ("guild", 1), ("score", -1), ("key", 1)],
            )
            await repo.collection.create_index(
                [("bucket", 1), ("score", 1), ("key", 1)],
            )
            ban_col = repo.database["user_bot_bans"]
            await ban_col.create_index(
                [("guild_id", 1), ("user_id", 1)], unique=True
            )
            await ban_col.create_index([("expires_at", 1)])
            await ban_col.create_index(
                [("guild_id", 1), ("active", 1), ("expires_at", 1)]
            )
            await repo.database["tet_special_events"].create_index(
                [("guild_id", 1)], unique=True
            )
            await repo.database["tet_event_schedules"].create_index(
                [("guild_id", 1), ("event_key", 1)], unique=True
            )
            await repo.database["tet_event_reminders"].create_index(
                [("guild_id", 1), ("event_key", 1), ("user_id", 1)], unique=True
            )
            await repo.database["gacha_configs"].create_index(
                [("guild_id", 1)], unique=True
            )
            await repo.database["user_gacha_inventory"].create_index(
                [("guild_id", 1), ("user_id", 1), ("item_id", 1)], unique=True
            )
            keys_col = repo.database["gacha_redeem_keys"]
            await keys_col.create_index([("code", 1)], unique=True)
            await keys_col.create_index([("expires_at", 1)], expireAfterSeconds=0)
            await keys_col.create_index([("guild_id", 1), ("user_id", 1)])
            claims_col = repo.database["gacha_payout_claims"]
            await claims_col.create_index([("claim_id", 1)], unique=True)
            await claims_col.create_index([("notified_discord", 1), ("created_at", 1)])
            await repo.database["moonys_autoquest_access"].create_index(
                [("guild_id", 1), ("user_id", 1)], unique=True
            )
            return repo
        except BaseException:
            client.close()
            raise
    settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    connection = await aiosqlite.connect(settings.sqlite_path, timeout=15)
    try:
        await connection.executescript(
            "PRAGMA journal_mode=WAL;"
            "CREATE TABLE IF NOT EXISTS records (bucket TEXT, guild INTEGER, id INTEGER,"
            "score INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(bucket,guild,id));"
            "CREATE INDEX IF NOT EXISTS ranking ON records(bucket,guild,score DESC,id);"
            "CREATE INDEX IF NOT EXISTS schedule ON records(bucket,score,id);"
            "CREATE TABLE IF NOT EXISTS user_economy ("
            "guild INTEGER NOT NULL, id INTEGER NOT NULL, "
            "wallet INTEGER NOT NULL DEFAULT 0, "
            "infinite_balance INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY(guild, id));"
            "CREATE TABLE IF NOT EXISTS user_bot_bans ("
            "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
            "scope TEXT NOT NULL DEFAULT 'full', "
            "reason TEXT NOT NULL, "
            "banned_by INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL DEFAULT 0, "
            "expires_at REAL, "
            "active INTEGER NOT NULL DEFAULT 1, "
            "PRIMARY KEY(guild_id, user_id));"
            "CREATE INDEX IF NOT EXISTS idx_user_bot_bans_expires "
            "ON user_bot_bans(guild_id, active, expires_at);"
            "CREATE TABLE IF NOT EXISTS tet_special_events ("
            "guild_id INTEGER PRIMARY KEY, "
            "body TEXT NOT NULL, "
            "updated_at REAL NOT NULL DEFAULT 0);"
            "CREATE TABLE IF NOT EXISTS user_game_stats ("
            "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
            "best_2048 INTEGER NOT NULL DEFAULT 0, "
            "connect4_wins INTEGER NOT NULL DEFAULT 0, "
            "connect4_ai_nh_wins INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY(guild_id, user_id));"
            "CREATE TABLE IF NOT EXISTS tet_event_schedules ("
            "guild_id INTEGER NOT NULL, "
            "event_key TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "description TEXT NOT NULL, "
            "start_at REAL NOT NULL, "
            "end_at REAL NOT NULL, "
            "channel_id INTEGER, "
            "reminded_5m INTEGER NOT NULL DEFAULT 0, "
            "started_notified INTEGER NOT NULL DEFAULT 0, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "PRIMARY KEY(guild_id, event_key));"
            "CREATE TABLE IF NOT EXISTS tet_event_reminders ("
            "guild_id INTEGER NOT NULL, "
            "event_key TEXT NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "subscribed_at REAL NOT NULL DEFAULT 0, "
            "notified_5m INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY(guild_id, event_key, user_id));"
            "CREATE TABLE IF NOT EXISTS gacha_configs ("
            "guild_id INTEGER PRIMARY KEY, "
            "vnd_stock_remaining INTEGER NOT NULL DEFAULT 5, "
            "payout_log_channel_id INTEGER, "
            "tiers_json TEXT NOT NULL);"
            "CREATE TABLE IF NOT EXISTS user_gacha_inventory ("
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "item_id TEXT NOT NULL, "
            "item_name TEXT NOT NULL, "
            "item_type TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "quantity INTEGER NOT NULL DEFAULT 0, "
            "reward_pool_json TEXT NOT NULL DEFAULT '[]', "
            "updated_at REAL NOT NULL DEFAULT 0, "
            "PRIMARY KEY(guild_id, user_id, item_id));"
            "CREATE TABLE IF NOT EXISTS gacha_redeem_keys ("
            "code TEXT PRIMARY KEY, "
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "key_type TEXT NOT NULL, "
            "card_id TEXT NOT NULL, "
            "title TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "tier_label TEXT NOT NULL, "
            "reward_pool_json TEXT NOT NULL DEFAULT '[]', "
            "status TEXT NOT NULL DEFAULT 'unused', "
            "is_test_mode INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, "
            "claimed_at REAL, "
            "expires_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS gacha_payout_claims ("
            "claim_id TEXT PRIMARY KEY, "
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "username TEXT NOT NULL, "
            "display_name TEXT NOT NULL, "
            "code TEXT NOT NULL, "
            "key_type TEXT NOT NULL, "
            "source_tier INTEGER NOT NULL DEFAULT 1, "
            "tier_label TEXT NOT NULL, "
            "prize_label TEXT NOT NULL, "
            "prize_amount INTEGER NOT NULL DEFAULT 0, "
            "is_test_mode INTEGER NOT NULL DEFAULT 0, "
            "payout_status TEXT NOT NULL DEFAULT 'pending', "
            "notified_discord INTEGER NOT NULL DEFAULT 0, "
            "paid_by INTEGER, "
            "paid_at REAL, "
            "created_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS moonys_autoquest_access ("
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "license_key_hash TEXT NOT NULL DEFAULT '', "
            "license_key_prefix TEXT NOT NULL DEFAULT '', "
            "expires_at TEXT, "
            "device_id TEXT, "
            "source TEXT NOT NULL DEFAULT 'purchase', "
            "granted_by INTEGER, "
            "total_months_bought INTEGER NOT NULL DEFAULT 0, "
            "device_reset_at TEXT, "
            "key_rotated_at TEXT, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(guild_id, user_id));"
        )
        async with connection.execute("PRAGMA table_info(user_economy)") as cursor:
            existing_cols = {str(row[1]).lower() for row in await cursor.fetchall()}
        if "infinite_balance" not in existing_cols:
            await connection.execute(
                "ALTER TABLE user_economy ADD COLUMN infinite_balance INTEGER NOT NULL DEFAULT 0"
            )
            await connection.commit()
        async with connection.execute("PRAGMA table_info(user_game_stats)") as cursor:
            game_stats_cols = {str(row[1]).lower() for row in await cursor.fetchall()}
        if "connect4_ai_nh_wins" not in game_stats_cols:
            await connection.execute(
                "ALTER TABLE user_game_stats ADD COLUMN connect4_ai_nh_wins INTEGER NOT NULL DEFAULT 0"
            )
            await connection.commit()
    except BaseException:
        await connection.close()
        raise
    return SQLiteRepository(connection)
