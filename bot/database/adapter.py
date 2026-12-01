from __future__ import annotations

import asyncio
import itertools
import json
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import asdict
from typing import Any, Literal, TypeVar
from urllib.parse import parse_qs, urlsplit
from weakref import WeakValueDictionary

import aiosqlite
import certifi
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorClientSession
from pymongo import DESCENDING
from pymongo.errors import ServerSelectionTimeoutError

from bot.config import Settings
from bot.database.models import (
    _COUPLE_FIELDS,
    _GUILD_CONFIG_FIELDS,
    _HUNTBOT_FIELDS,
    _LEDGER_FIELDS,
    _LOTTERY_FIELDS,
    _QUEST_FIELDS,
    _UPDATE_DRAFT_FIELDS,
    _USER_ECONOMY_FIELDS,
    _VOICE_AI_CONFIG_FIELDS,
    _ZOO_FIELDS,
    AutoResponderRule,
    AutoResponderStore,
    BirthdayConfig,
    BoosterConfig,
    BotPresenceConfig,
    ConfessionConfig,
    ConfessionEntry,
    ConfessionReply,
    CoupleData,
    DailyQuestProgress,
    EconomyLedger,
    GiveawayTemplateConfig,
    GreeterConfig,
    GuildConfig,
    HuntbotState,
    LevelingConfig,
    LotteryPool,
    NoteReminder,
    Record,
    TempVoiceConfig,
    TempVoiceRoom,
    TempVoiceUserPreset,
    TicketConfig,
    TicketRecord,
    UpdateDraft,
    UpdateProgressRecord,
    UserAnimal,
    UserBirthday,
    UserEconomy,
    UserInventoryItem,
    UserNotes,
    UserZooData,
    VoiceAIConfig,
    VotePollRecord,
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
        base_cash = max(0, int(baseline.get("wallet", baseline.get("balance", 0)) or 0))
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

    cash = max(0, int(_reconcile_pair(item.wallet, item.balance, base_cash) or 0))
    item.wallet = item.balance = cash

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
    return body


_MODEL_FIELD_FILTERS: dict[type[Record], frozenset[str]] = {
    GuildConfig: _GUILD_CONFIG_FIELDS,
    UserEconomy: _USER_ECONOMY_FIELDS,
    CoupleData: _COUPLE_FIELDS,
    LotteryPool: _LOTTERY_FIELDS,
    UserZooData: _ZOO_FIELDS,
    HuntbotState: _HUNTBOT_FIELDS,
    DailyQuestProgress: _QUEST_FIELDS,
    EconomyLedger: _LEDGER_FIELDS,
    UpdateDraft: _UPDATE_DRAFT_FIELDS,
    VoiceAIConfig: _VOICE_AI_CONFIG_FIELDS,
}


class Transaction(ABC):
    def __init__(self) -> None:
        self._wallet_baselines: dict[tuple[int, int], Document] = {}
        self._logged_deltas: dict[tuple[int, int, str], int] = {}

    def reset_tracking(self) -> None:
        self._wallet_baselines.clear()
        self._logged_deltas.clear()

    @abstractmethod
    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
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
            balance_after=max(0, int(balance_after)),
            ts=max(1, stamp),
        )
        await self._put_raw(entry)
        dkey = (guild, user_id, entry.account)
        self._logged_deltas[dkey] = self._logged_deltas.get(dkey, 0) + entry.delta
        return entry

    async def put(self, item: Record) -> None:
        if isinstance(item, UserEconomy):
            baseline = await self._ensure_wallet_baseline(item.guild_id, item.id)
            _sync_user_economy(item, baseline)
            old_wallet = max(0, int(baseline.get("wallet", baseline.get("balance", 0)) or 0))
            old_bank = max(0, int(baseline.get("bank", 0) or 0))
            await self._put_raw(item)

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
            streak = data.get("daily_streak", data.get("streak", 0))
            if data.get("streak", 0) and not data.get("daily_streak", 0):
                streak = data["streak"]
            data["daily_streak"] = data["streak"] = streak
        allowed = _MODEL_FIELD_FILTERS.get(model)
        if allowed is not None:
            data = {k: v for k, v in data.items() if k in allowed}
        return model(**data)

    async def get(self, model: type[R], guild: int, key: int = 0) -> R:
        return await self.find(model, guild, key) or model(guild, key)


class Repository(ABC):
    def __init__(self) -> None:
        self._users: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
        self._config: dict[int, GuildConfig] = {}
        self._config_writer = asyncio.Lock()
        self._presence_writer = asyncio.Lock()
        self._autoresponder_writer = asyncio.Lock()
        self._voice_ai_writer = asyncio.Lock()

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
                ):
                    value = bool(value)
                elif name == "bot_lock_reason":
                    value = str(value or "").strip()[:500]
                elif name == "bot_lock_notice_channel_id":
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        value = 0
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

    async def autoresponder_rules(self, guild: int) -> list[AutoResponderRule]:
        store = await self.get(AutoResponderStore, guild, 0)
        return deepcopy(store.rules)

    async def save_autoresponder_rule(
        self, rule: AutoResponderRule
    ) -> list[AutoResponderRule]:
        async def upsert(tx: Transaction) -> list[AutoResponderRule]:
            store = await tx.get(AutoResponderStore, rule.guild_id, 0)
            for idx, existing in enumerate(store.rules):
                if existing.rule_id == rule.rule_id:
                    store.rules[idx] = rule
                    break
            else:
                store.rules.append(rule)
            await tx.put(store)
            return store.rules

        async with self._autoresponder_writer:
            return deepcopy(await self.run(upsert))

    async def delete_autoresponder_rule(
        self, guild: int, rule_id: str
    ) -> tuple[bool, list[AutoResponderRule]]:
        target_id = rule_id.strip().lower()

        async def remove(tx: Transaction) -> tuple[bool, list[AutoResponderRule]]:
            store = await tx.get(AutoResponderStore, guild, 0)
            before = len(store.rules)
            store.rules = [r for r in store.rules if r.rule_id != target_id]
            deleted = len(store.rules) != before
            if deleted:
                await tx.put(store)
            return deleted, store.rules

        async with self._autoresponder_writer:
            deleted, updated = await self.run(remove)
            return deleted, deepcopy(updated)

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


class SQLiteTransaction(Transaction):
    def __init__(self, connection: aiosqlite.Connection) -> None:
        super().__init__()
        self.connection = connection

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? AND id=?",
            (bucket, guild, key),
        ) as cursor:
            row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    async def _put_raw(self, item: Record) -> None:
        await self.connection.execute(
            "INSERT INTO records VALUES (?,?,?,?,?) ON CONFLICT(bucket,guild,id) "
            "DO UPDATE SET score=excluded.score, body=excluded.body",
            (item.bucket, item.guild_id, item.id, item.rank, json.dumps(record_body(item))),
        )

    async def delete(self, item: Record) -> None:
        await self.connection.execute(
            "DELETE FROM records WHERE bucket=? AND guild=? AND id=?",
            (item.bucket, item.guild_id, item.id),
        )

    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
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
        async with self.lock:
            connection = self.tx.connection
            self.tx.reset_tracking()
            try:
                await connection.execute("BEGIN IMMEDIATE")
                result = await operation(self.tx)
                await connection.commit()
                return result
            except BaseException:
                await connection.rollback()
                raise
            finally:
                self.tx.reset_tracking()

    async def close(self) -> None:
        await self.tx.connection.close()


class MongoTransaction(Transaction):
    def __init__(self, collection: Any, session: AsyncIOMotorClientSession) -> None:
        super().__init__()
        self.collection = collection
        self.session = session

    @staticmethod
    def identity(bucket: str, guild: int, key: int) -> str:
        return f"{bucket}/{guild}/{key}"

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        doc = await self.collection.find_one(
            {"_id": self.identity(bucket, guild, key)},
            session=self.session,
        )
        return doc["body"] if doc else None

    async def _put_raw(self, item: Record) -> None:
        identity = self.identity(item.bucket, item.guild_id, item.id)
        await self.collection.replace_one(
            {"_id": identity},
            {
                "_id": identity,
                "guild": item.guild_id,
                "bucket": item.bucket,
                "key": item.id,
                "score": item.rank,
                "body": record_body(item),
            },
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
        return [doc["body"] async for doc in cursor]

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
        self.collection = client[database].records

    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        async def execute(session: AsyncIOMotorClientSession) -> T:
            return await operation(MongoTransaction(self.collection, session))

        async with await self.client.start_session() as session:
            return await session.with_transaction(execute)

    async def close(self) -> None:
        self.client.close()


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
        )
    except BaseException:
        await connection.close()
        raise
    return SQLiteRepository(connection)
