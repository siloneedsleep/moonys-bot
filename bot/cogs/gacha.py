from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.config import ALLOWED_GUILD_ID
from bot.database.adapter import Transaction
from bot.database.models import (
    GachaConfig,
    GachaInventoryItem,
    GachaKeyType,
    GachaPayoutClaim,
    GachaRedeemKey,
    UserEconomy,
    UserTetData,
    UserWinterData,
    generate_gacha_redeem_code,
)
from bot.economy.engine import add_wallet_cash, apply_xp_gain
from bot.ui.gacha_v2 import (
    GachaConfigView,
    GachaHubView,
    GachaInventoryView,
    PrivateKeyRevealView,
    build_gacha_redeem_key_view,
    build_payout_claim_card,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    is_owner_equivalent,
)
from bot.utils.debt_guard import is_user_in_debt
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

OWNER_BOT_ID: int = 914831312295165982

_USER_GACHA_LOCKS: WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
    WeakValueDictionary()
)

CLASSIC_ECONOMY_USE_ITEMS: frozenset[str] = frozenset(
    {"lootbox", "weapon_crate", "xp_booster", "mystery_box"}
)


def get_gacha_user_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (int(guild_id), int(user_id))
    lock = _USER_GACHA_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _USER_GACHA_LOCKS[key] = lock
    return lock


def pick_weighted_entry(
    entries: list[dict[str, Any]],
    rng: secrets.SystemRandom,
) -> dict[str, Any]:
    valid = [
        e for e in entries if max(0.0, float(e.get("weight", 0.0) or 0.0)) > 0.0
    ]
    if not valid:
        raise Problem.from_key("gacha.err_empty_pool")
    total = sum(float(e["weight"]) for e in valid)
    needle = rng.uniform(0.0, total)
    acc = 0.0
    for entry in valid:
        acc += float(entry["weight"])
        if needle <= acc:
            return entry
    return valid[-1]


def roll_stepped_int(
    low: int,
    high: int,
    step: int,
    rng: secrets.SystemRandom,
) -> int:
    lo = int(low)
    hi = max(lo, int(high))
    st = max(1, int(step))
    steps = (hi - lo) // st
    if steps <= 0:
        return lo
    return lo + rng.randint(0, steps) * st


@dataclass(slots=True)
class GachaPullOutcome:
    entry_id: str
    kind: str | None
    label: str
    summary_line: str
    coins_won: int = 0
    xp_won: int = 0
    snowflakes_won: int = 0
    item_id: str | None = None
    item_type: str | None = None
    vnd_fallback_triggered: bool = False


def build_owner_infinite_gacha_inventory(
    cfg: GachaConfig,
    guild_id: int,
    user_id: int,
    existing: list[GachaInventoryItem],
) -> list[GachaInventoryItem]:
    by_id: dict[str, GachaInventoryItem] = {it.item_id: it for it in existing}
    ordered: list[GachaInventoryItem] = []
    seen: set[str] = set()

    for spec in cfg.tiers:
        t_num = int(spec.get("tier", 1))
        t_name = str(spec.get("name") or f"Bậc {t_num}")
        ticket_id = str(spec.get("ticket_item_id") or f"ticket_tier_{t_num}").strip().lower()
        if ticket_id not in seen:
            seen.add(ticket_id)
            cur = by_id.get(ticket_id)
            ordered.append(
                GachaInventoryItem(
                    guild_id=guild_id,
                    user_id=user_id,
                    item_id=ticket_id,
                    item_name=(
                        cur.item_name
                        if cur is not None
                        else f"🎟️ Vé Quay Bậc {t_num} ({t_name})"
                    ),
                    item_type="ticket",
                    source_tier=t_num,
                    quantity=max(1, cur.quantity if cur is not None else 1),
                )
            )
        for entry in spec.get("entries") or []:
            kind = entry.get("kind")
            if kind in (None, "coin_refund", "exp_snow"):
                continue
            item_id = str(entry.get("item_id") or entry.get("id") or "").strip().lower()
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            cur = by_id.get(item_id)
            item_name = str(
                (cur.item_name if cur is not None else None)
                or entry.get("item_name")
                or entry.get("label")
                or item_id
            )
            item_type = str(
                (cur.item_type if cur is not None else None)
                or entry.get("item_type")
                or "buff"
            )
            reward_pool = list(
                (cur.reward_pool if cur is not None and cur.reward_pool else None)
                or entry.get("reward_pool")
                or []
            )
            ordered.append(
                GachaInventoryItem(
                    guild_id=guild_id,
                    user_id=user_id,
                    item_id=item_id,
                    item_name=item_name,
                    item_type=item_type,  # type: ignore[arg-type]
                    source_tier=t_num,
                    quantity=max(1, cur.quantity if cur is not None else 1),
                    reward_pool=reward_pool,
                )
            )

    for it in existing:
        if it.item_id not in seen:
            seen.add(it.item_id)
            ordered.append(it)
    return ordered


class Gacha(MoonCog):
    """Hệ thống Gacha 5 bậc đốt MoonCoin & Đổi thưởng Web an toàn."""

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.rng: secrets.SystemRandom = secrets.SystemRandom()

    async def cog_load(self) -> None:
        if not self.payout_watcher.is_running():
            self.payout_watcher.start()

    async def cog_unload(self) -> None:
        if self.payout_watcher.is_running():
            self.payout_watcher.cancel()

    @tasks.loop(seconds=20.0)
    async def payout_watcher(self) -> None:
        try:
            await self.process_pending_payout_claims()
        except Exception:
            log.exception("Lỗi khi quét gacha_payout_claims")

    @payout_watcher.before_loop
    async def _before_payout_watcher(self) -> None:
        try:
            await self.bot.wait_until_ready()
        except RuntimeError:
            self.payout_watcher.cancel()

    async def _assert_not_debt_locked(
        self, guild: discord.Guild, user: discord.abc.User
    ) -> UserEconomy:
        wallet = await self.bot.db.get(UserEconomy, guild.id, user.id)
        if await is_owner_equivalent(self.bot, guild, user):
            return wallet
        if is_user_in_debt(wallet):
            raise Problem.from_key("gacha.err_in_debt")
        open_loan = await self.bot.db.get_active_or_overdue_loan(guild.id, user.id)
        if open_loan is not None and open_loan.status == "overdue":
            raise Problem.from_key("gacha.err_in_debt")
        return wallet

    async def roll_gacha_for_user(
        self,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        tier_num: int,
        pull_count: int = 1,
    ) -> tuple[
        list[GachaPullOutcome],
        GachaConfig,
        UserEconomy,
        list[GachaInventoryItem],
    ]:
        count = 10 if int(pull_count) >= 10 else 1
        t_num = max(1, min(5, int(tier_num)))
        user_lock = get_gacha_user_lock(guild.id, user.id)

        async with user_lock:
            is_owner = await is_owner_equivalent(self.bot, guild, user)
            wallet_pre = await self._assert_not_debt_locked(guild, user)
            cfg = await self.bot.db.get_gacha_config(guild.id)
            tier_spec = cfg.get_tier(t_num)
            price = max(0, int(tier_spec.get("price", 50_000)))
            ticket_id = str(
                tier_spec.get("ticket_item_id") or f"ticket_tier_{t_num}"
            )

            inv_before = await self.bot.db.list_gacha_inventory(guild.id, user.id)
            if is_owner:
                tickets_to_use = 0
                paid_pulls = 0
                total_cost = 0
            else:
                owned_tickets = next(
                    (it.quantity for it in inv_before if it.item_id == ticket_id),
                    0,
                )
                tickets_to_use = min(count, owned_tickets)
                paid_pulls = count - tickets_to_use
                total_cost = paid_pulls * price

            if (
                not is_owner
                and not wallet_pre.infinite_balance
                and wallet_pre.wallet < total_cost
            ):
                raise Problem.from_key(
                    "gacha.err_insufficient_mc",
                    needed=f"{total_cost:,}",
                    balance=f"{wallet_pre.wallet:,}",
                )

            if tickets_to_use > 0:
                consumed_ticket = await self.bot.db.consume_gacha_inventory_item(
                    guild.id, user.id, ticket_id, count=tickets_to_use
                )
                if consumed_ticket is None:
                    raise Problem.from_key("gacha.err_ticket_sync")

            is_test_mode = bool(wallet_pre.infinite_balance or is_owner)
            entries = list(tier_spec.get("entries") or [])
            outcomes: list[GachaPullOutcome] = []
            total_coin_refund = 0
            total_xp_gain = 0
            total_snow_gain = 0
            inventory_drops: dict[str, GachaInventoryItem] = {}

            for _ in range(count):
                picked = pick_weighted_entry(entries, self.rng)
                eid = str(picked.get("id") or "unknown")
                kind = picked.get("kind")
                label = str(picked.get("label") or eid)

                if kind is None:
                    outcomes.append(
                        GachaPullOutcome(
                            entry_id=eid,
                            kind=None,
                            label=label,
                            summary_line="💨 **Chúc may mắn lần sau** *(Có cái nịt)*",
                        )
                    )
                    continue

                if kind == "coin_refund":
                    coins = roll_stepped_int(
                        int(picked.get("min", 10_000)),
                        int(picked.get("max", 20_000)),
                        int(picked.get("step", 1_000)),
                        self.rng,
                    )
                    exp_bonus = 0
                    if picked.get("exp_max"):
                        exp_bonus = roll_stepped_int(
                            int(picked.get("exp_min", 500)),
                            int(picked.get("exp_max", 1_500)),
                            int(picked.get("exp_step", 250)),
                            self.rng,
                        )
                    total_coin_refund += coins
                    total_xp_gain += exp_bonus
                    exp_str = f" + `{exp_bonus:,} EXP`" if exp_bonus > 0 else ""
                    outcomes.append(
                        GachaPullOutcome(
                            entry_id=eid,
                            kind="coin_refund",
                            label=label,
                            summary_line=f"🪙 Đồ banner lỏ — Hoàn **`+{coins:,} MC`**{exp_str}",
                            coins_won=coins,
                            xp_won=exp_bonus,
                        )
                    )
                    continue

                if kind == "exp_snow":
                    xp_val = roll_stepped_int(
                        int(picked.get("min", 150)),
                        int(picked.get("max", 400)),
                        int(picked.get("step", 50)),
                        self.rng,
                    )
                    snow_val = roll_stepped_int(
                        int(picked.get("snow_min", 10)),
                        int(picked.get("snow_max", 25)),
                        int(picked.get("snow_step", 5)),
                        self.rng,
                    )
                    total_xp_gain += xp_val
                    total_snow_gain += snow_val
                    outcomes.append(
                        GachaPullOutcome(
                            entry_id=eid,
                            kind="exp_snow",
                            label=label,
                            summary_line=f"❄️ Nhận **`+{xp_val:,} EXP`** & **`+{snow_val:,} Bông tuyết`**",
                            xp_won=xp_val,
                            snowflakes_won=snow_val,
                        )
                    )
                    continue

                item_id = str(picked.get("item_id") or eid).strip().lower()
                item_name = str(picked.get("item_name") or label)
                item_type = str(picked.get("item_type") or "buff")
                reward_pool = list(picked.get("reward_pool") or [])
                fallback_triggered = False

                if item_type == "vnd_card" and not is_test_mode:
                    reserved = await self.bot.db.reserve_gacha_vnd_stock(
                        guild.id, 1
                    )
                    if not reserved:
                        fallback_triggered = True
                        item_id = str(
                            picked.get("fallback_item_id") or "owo_vip"
                        ).lower()
                        item_name = str(
                            picked.get("fallback_item_name")
                            or "🌟 Thẻ OwO Random VIP (15k–500k OwO)"
                        )
                        item_type = str(
                            picked.get("fallback_item_type") or "owo_card"
                        )
                        reward_pool = list(
                            picked.get("fallback_reward_pool") or []
                        )

                existing_drop = inventory_drops.get(item_id)
                if existing_drop is not None:
                    existing_drop.quantity += 1
                else:
                    inventory_drops[item_id] = GachaInventoryItem(
                        guild_id=guild.id,
                        user_id=user.id,
                        item_id=item_id,
                        item_name=item_name,
                        item_type=item_type,  # type: ignore[arg-type]
                        source_tier=t_num,
                        quantity=1,
                        reward_pool=reward_pool,
                    )

                badge = "🌟 **TRÚNG LỚN:** " if picked.get("is_jackpot") else "🎁 "
                fb_note = " *(Quỹ VND đã hết → Chuyển bảo toàn sang Thẻ OwO VIP)*" if fallback_triggered else ""
                outcomes.append(
                    GachaPullOutcome(
                        entry_id=eid,
                        kind="inventory",
                        label=item_name,
                        summary_line=f"{badge}**1× {item_name}** (`{item_id}`){fb_note}",
                        item_id=item_id,
                        item_type=item_type,
                        vnd_fallback_triggered=fallback_triggered,
                    )
                )

            now = float(self.bot.ledger.clock())

            async def _apply_economy_mutation(tx: Transaction) -> UserEconomy:
                w = await tx.get(UserEconomy, guild.id, user.id)
                if not is_owner and not w.infinite_balance and w.wallet < total_cost:
                    raise Problem.from_key(
                        "gacha.err_insufficient_mc",
                        needed=f"{total_cost:,}",
                        balance=f"{w.wallet:,}",
                    )
                if total_cost > 0 and not is_owner and not w.infinite_balance:
                    w.wallet = w.balance = int(w.wallet) - total_cost
                    await tx.log_economy_ledger(
                        guild.id,
                        user.id,
                        delta=-total_cost,
                        account="wallet",
                        reason=f"gacha_tier_{t_num}_x{paid_pulls}",
                        balance_after=w.wallet,
                        ts=now,
                    )
                if total_coin_refund > 0:
                    add_wallet_cash(w, total_coin_refund)
                    if not w.infinite_balance:
                        await tx.log_economy_ledger(
                            guild.id,
                            user.id,
                            delta=total_coin_refund,
                            account="wallet",
                            reason=f"gacha_refund_t{t_num}",
                            balance_after=w.wallet,
                            ts=now,
                        )
                if total_xp_gain > 0:
                    await apply_xp_gain(
                        tx,
                        w,
                        total_xp_gain,
                        now=now,
                        clamp_daily=False,
                        preserve_first_chat=True,
                    )
                await tx.put(w)
                if total_snow_gain > 0:
                    win_data = await tx.get(UserWinterData, guild.id, user.id)
                    win_data.snowflakes = max(0, int(win_data.snowflakes)) + total_snow_gain
                    await tx.put(win_data)
                return w

            updated_wallet = await self.bot.db.mutate(
                guild.id, (user.id,), _apply_economy_mutation
            )

            for drop_item in inventory_drops.values():
                await self.bot.db.add_gacha_inventory_item(drop_item)

            refreshed_cfg = await self.bot.db.get_gacha_config(guild.id)
            refreshed_inv = await self.bot.db.list_gacha_inventory(
                guild.id, user.id
            )
            if is_owner:
                refreshed_inv = build_owner_infinite_gacha_inventory(
                    refreshed_cfg, guild.id, user.id, refreshed_inv
                )
            return outcomes, refreshed_cfg, updated_wallet, refreshed_inv

    async def consume_card_and_create_key(
        self,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        item_id: str,
    ) -> GachaRedeemKey:
        user_lock = get_gacha_user_lock(guild.id, user.id)
        async with user_lock:
            is_owner = await is_owner_equivalent(self.bot, guild, user)
            wallet = await self._assert_not_debt_locked(guild, user)
            cfg = await self.bot.db.get_gacha_config(guild.id)
            inv = await self.bot.db.list_gacha_inventory(guild.id, user.id)
            if is_owner:
                inv = build_owner_infinite_gacha_inventory(
                    cfg, guild.id, user.id, inv
                )
            norm = str(item_id).strip().lower()
            matched = self._match_inventory_item(inv, norm)
            if matched is None or matched.item_type not in ("owo_card", "vnd_card"):
                raise Problem.from_key("gacha.err_no_card")

            if is_owner:
                consumed = matched
            else:
                consumed_db = await self.bot.db.consume_gacha_inventory_item(
                    guild.id, user.id, matched.item_id, count=1
                )
                if consumed_db is None:
                    raise Problem.from_key("gacha.err_no_card")
                consumed = consumed_db

            tier_spec = cfg.get_tier(consumed.source_tier)
            tier_label = str(
                tier_spec.get("name") or f"Bậc {consumed.source_tier}"
            )
            key_type: GachaKeyType = (
                "vnd" if consumed.item_type == "vnd_card" else "owo"
            )
            is_test = bool(wallet.infinite_balance or is_owner)
            now_utc = datetime.now(UTC)
            expires_utc = now_utc + timedelta(days=7)

            for _ in range(12):
                code = generate_gacha_redeem_code(key_type)
                candidate = GachaRedeemKey(
                    code=code,
                    guild_id=guild.id,
                    user_id=user.id,
                    key_type=key_type,
                    card_id=consumed.item_id,
                    title=consumed.item_name,
                    source_tier=consumed.source_tier,
                    tier_label=tier_label,
                    reward_pool=consumed.reward_pool,
                    status="unused",
                    is_test_mode=is_test,
                    created_at=now_utc,
                    claimed_at=None,
                    expires_at=expires_utc,
                )
                try:
                    return await self.bot.db.create_gacha_redeem_key(candidate)
                except ValueError:
                    continue
            raise Problem.from_key("gacha.err_key_collision")

    @staticmethod
    def _match_inventory_item(
        items: list[GachaInventoryItem], query: str
    ) -> GachaInventoryItem | None:
        norm = query.strip().lower()
        if not norm:
            return None
        for it in items:
            if it.item_id == norm:
                return it
        aliases: dict[str, tuple[str, ...]] = {
            "vnd": ("vnd_10k",),
            "10k": ("vnd_10k",),
            "thevnd": ("vnd_10k",),
            "owo": ("owo_vip", "owo_high", "owo_mid", "owo_mini"),
            "owovip": ("owo_vip",),
            "owohigh": ("owo_high",),
            "owomid": ("owo_mid",),
            "owomini": ("owo_mini",),
            "shard": ("shard_tier_5",),
            "manhve": ("shard_tier_5",),
        }
        if norm in aliases:
            for target_id in aliases[norm]:
                for it in items:
                    if it.item_id == target_id:
                        return it
        for it in items:
            if norm in it.item_id or norm in it.item_name.lower():
                return it
        return None

    async def process_pending_payout_claims(self) -> int:
        claims = await self.bot.db.claim_unnotified_gacha_payouts(limit=25)
        notified_count = 0
        for claim in claims:
            if claim.is_test_mode:
                log.info(
                    "Bỏ qua ping trao giải cho Gacha Test Mode claim_id=%s code=%s",
                    claim.claim_id,
                    claim.code,
                )
                continue
            await self._notify_dual_owners_for_claim(claim)
            notified_count += 1
        return notified_count

    async def _notify_dual_owners_for_claim(
        self, claim: GachaPayoutClaim
    ) -> None:
        target_gid = claim.guild_id or ALLOWED_GUILD_ID
        guild = self.bot.get_guild(target_gid) or self.bot.get_guild(
            ALLOWED_GUILD_ID
        )
        cfg = await self.bot.db.get_gacha_config(target_gid)
        lang = await guild_lang(self.bot, target_gid) if guild else DEFAULT_LANGUAGE
        brand = guild.name if guild is not None else "Moonys Gacha Web"

        owner_ids: list[int] = [OWNER_BOT_ID]
        guild_owner_id = getattr(guild, "owner_id", None) if guild else None
        if (
            isinstance(guild_owner_id, int)
            and guild_owner_id > 0
            and guild_owner_id not in owner_ids
        ):
            owner_ids.append(guild_owner_id)

        if cfg.payout_log_channel_id and guild is not None:
            channel = guild.get_channel(cfg.payout_log_channel_id)
            if isinstance(channel, discord.abc.Messageable):
                ch_view = build_payout_claim_card(
                    claim,
                    owner_ping_ids=owner_ids,
                    lang=lang,
                    brand=brand,
                )
                try:
                    await ComponentV2Factory.send_v2(
                        channel,
                        ch_view,
                        allowed_mentions=discord.AllowedMentions(
                            users=True,
                            roles=False,
                            everyone=False,
                        ),
                        action="Thông báo trúng thưởng Gacha Web vào kênh Log",
                    )
                except (discord.HTTPException, Problem):
                    log.warning(
                        "Không thể gửi thông báo Gacha claim=%s vào kênh %s",
                        claim.claim_id,
                        cfg.payout_log_channel_id,
                    )

        for oid in owner_ids:
            try:
                owner_user = self.bot.get_user(oid) or await self.bot.fetch_user(oid)
                if owner_user is None:
                    continue
                dm_view = build_payout_claim_card(
                    claim,
                    owner_ping_ids=None,
                    lang=lang,
                    brand=brand,
                )
                await ComponentV2Factory.send_v2(
                    owner_user,
                    dm_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                    action="DM thông báo trúng thưởng Gacha Web cho Owner",
                )
            except (discord.Forbidden, discord.HTTPException, Problem):
                log.warning(
                    "Không thể gửi DM thông báo Gacha claim=%s tới Owner %s",
                    claim.claim_id,
                    oid,
                )

    @hybrid("ECONOMY", name="gacha", aliases=["quay", "roll"])
    @app_commands.describe(tier="Chọn bậc Hũ Gacha muốn mở (1 – 5)")
    async def gacha(
        self,
        ctx: commands.Context[Any],
        tier: app_commands.Range[int, 1, 5] = 1,
    ) -> None:
        """Mở Sảnh Gacha 5 bậc đốt MoonCoin săn Thẻ OwO & Thẻ VND 10,000đ."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        wallet = await self._assert_not_debt_locked(guild, ctx.author)
        cfg = await self.bot.db.get_gacha_config(guild.id)
        inv = await self.bot.db.list_gacha_inventory(guild.id, ctx.author.id)
        if is_owner:
            inv = build_owner_infinite_gacha_inventory(
                cfg, guild.id, ctx.author.id, inv
            )
        view = GachaHubView(
            self,
            guild=guild,
            user=ctx.author,
            config=cfg,
            wallet=wallet,
            inventory=inv,
            selected_tier=tier,
            is_owner=is_owner,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Mở Sảnh Gacha")

    @hybrid("ECONOMY", name="inventory", aliases=["tui", "bag", "inv"])
    async def inventory(self, ctx: commands.Context[Any]) -> None:
        """Xem túi thẻ Gacha, vé quay miễn phí, phiếu Role và tạo Key đổi thưởng Web."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        items = await self.bot.db.list_gacha_inventory(guild.id, ctx.author.id)
        if is_owner:
            cfg = await self.bot.db.get_gacha_config(guild.id)
            items = build_owner_infinite_gacha_inventory(
                cfg, guild.id, ctx.author.id, items
            )
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        view = GachaInventoryView(
            self,
            guild=guild,
            user=ctx.author,
            items=items,
            wallet=wallet,
            is_owner=is_owner,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Xem túi Gacha")

    @hybrid("ECONOMY", name="use", aliases=["xai", "dung"])
    @app_commands.describe(
        item="Mã vật phẩm Gacha (VD: owo_vip, vnd_10k, shard_tier_5, buff_x2_1h, lootbox)"
    )
    async def use(self, ctx: commands.Context[Any], *, item: str) -> None:
        """Sử dụng Thẻ OwO / VND để nhận Key đổi Web riêng tư hoặc kích hoạt Bùa / Phiếu Gacha."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        cleaned = item.strip().lower()

        if cleaned in CLASSIC_ECONOMY_USE_ITEMS:
            from bot.cogs.economy import Economy

            econ_cog = self.bot.cog(Economy)
            await cast(Any, econ_cog.use.callback)(econ_cog, ctx, cleaned)
            return

        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        inv = await self.bot.db.list_gacha_inventory(guild.id, ctx.author.id)
        if is_owner:
            cfg = await self.bot.db.get_gacha_config(guild.id)
            inv = build_owner_infinite_gacha_inventory(
                cfg, guild.id, ctx.author.id, inv
            )
        matched = self._match_inventory_item(inv, cleaned)
        if matched is None:
            raise Problem.from_key("gacha.err_item_not_found", item=item.strip()[:40])

        if matched.item_type in ("owo_card", "vnd_card"):
            key = await self.consume_card_and_create_key(
                guild=guild,
                user=ctx.author,
                item_id=matched.item_id,
            )
            await self._deliver_private_redeem_key(ctx, guild, key, lang)
            return

        if matched.item_id == "shard_tier_5":
            user_lock = get_gacha_user_lock(guild.id, ctx.author.id)
            async with user_lock:
                if not is_owner:
                    consumed = await self.bot.db.consume_gacha_inventory_item(
                        guild.id, ctx.author.id, "shard_tier_5", count=3
                    )
                    if consumed is None:
                        raise Problem.from_key("gacha.err_need_3_shards")
                await self.bot.db.add_gacha_inventory_item(
                    GachaInventoryItem(
                        guild_id=guild.id,
                        user_id=ctx.author.id,
                        item_id="ticket_tier_5",
                        item_name="🎟️ Vé Quay Bậc 5 Miễn Phí",
                        item_type="ticket",
                        source_tier=5,
                        quantity=1,
                    )
                )
            view = ComponentV2Factory.build_card(
                title="🧩 Ghép Vé Bậc 5 Thành Công",
                sections=[
                    (
                        "Bạn đã ghép **`3× Mảnh Vé Bậc 5`** thành **`1× 🎟️ Vé Quay Bậc 5 Miễn Phí`**!\n"
                        "💡 Mở `/gacha tier:5` (`mquay 5`) để quay Hũ Tối Thượng miễn phí ngay."
                    )
                ],
                accent_color=V2Palette.SUCCESS,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx, view, private=(ctx.interaction is not None)
            )
            return

        if matched.item_type == "ticket":
            qty_label = "∞" if is_owner else str(matched.quantity)
            view = ComponentV2Factory.build_card(
                title="🎫 Vé Quay Gacha Miễn Phí",
                sections=[
                    (
                        f"Bạn đang có **`{qty_label}× {matched.item_name}`**.\n"
                        f"💡 Hãy mở `/gacha tier:{matched.source_tier}` — hệ thống sẽ **tự động dùng vé miễn phí trước** khi trừ MoonCoin!"
                    )
                ],
                accent_color=V2Palette.BRAND,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx, view, private=(ctx.interaction is not None)
            )
            return

        if matched.item_type == "buff":
            user_lock = get_gacha_user_lock(guild.id, ctx.author.id)
            async with user_lock:
                if not is_owner:
                    consumed = await self.bot.db.consume_gacha_inventory_item(
                        guild.id, ctx.author.id, matched.item_id, count=1
                    )
                    if consumed is None:
                        raise Problem.from_key(
                            "gacha.err_item_not_found", item=matched.item_id
                        )
                until_ts = time.time() + 3600.0
                tet_data = await self.bot.db.get(
                    UserTetData, guild.id, ctx.author.id
                )
                tet_data.active_buff_type = "work_boost"
                tet_data.active_buff_percent = 25
                tet_data.active_buff_until = max(
                    until_ts, float(tet_data.active_buff_until or 0.0) + 3600.0
                )
                await self.bot.db.save(tet_data)
                exp_ts = int(tet_data.active_buff_until)
            view = ComponentV2Factory.build_card(
                title="⚡ Đã Kích Hoạt Bùa Buff",
                sections=[
                    f"Đã kích hoạt **{matched.item_name}** (+25% thưởng Work/Daily) hiệu lực tới <t:{exp_ts}:F> (<t:{exp_ts}:R>)!"
                ],
                accent_color=V2Palette.SUCCESS,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx, view, private=(ctx.interaction is not None)
            )
            return

        user_lock = get_gacha_user_lock(guild.id, ctx.author.id)
        async with user_lock:
            if not is_owner:
                consumed = await self.bot.db.consume_gacha_inventory_item(
                    guild.id, ctx.author.id, matched.item_id, count=1
                )
                if consumed is None:
                    raise Problem.from_key(
                        "gacha.err_item_not_found", item=matched.item_id
                    )
        cfg = await self.bot.db.get_gacha_config(guild.id)
        if cfg.payout_log_channel_id:
            ch = guild.get_channel(cfg.payout_log_channel_id)
            if isinstance(ch, discord.abc.Messageable):
                log_card = ComponentV2Factory.build_card(
                    title="🎨 YÊU CẦU ĐỔI PHIẾU ROLE GACHA",
                    sections=[
                        (
                            f"👤 **Thành viên:** {ctx.author.mention} (`{ctx.author.id}`)\n"
                            f"🏷️ **Phiếu đã dùng:** **{matched.item_name}** (`{matched.item_id}`)\n"
                            f"🏛️ **Nguồn:** Hũ Bậc {matched.source_tier}"
                        )
                    ],
                    accent_color=V2Palette.GOLD,
                    brand=guild.name,
                    lang=lang,
                )
                try:
                    await ComponentV2Factory.send_v2(
                        ch,
                        log_card,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.HTTPException, Problem):
                    pass
        done_card = ComponentV2Factory.build_card(
            title="🎨 Đã Kích Hoạt Phiếu Đặc Quyền",
            sections=[
                (
                    f"Bạn đã sử dụng **`1× {matched.item_name}`**!\n"
                    "📩 Yêu cầu cấp Role theo mùa / Custom của bạn đã được ghi nhận gửi tới Owner & BQT."
                )
            ],
            accent_color=V2Palette.SUCCESS,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, done_card, private=(ctx.interaction is not None)
        )

    @use.autocomplete("item")
    async def _use_item_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        is_owner = await is_owner_equivalent(
            self.bot, interaction.guild, interaction.user
        )
        inv = await self.bot.db.list_gacha_inventory(
            interaction.guild.id, interaction.user.id
        )
        if is_owner:
            cfg = await self.bot.db.get_gacha_config(interaction.guild.id)
            inv = build_owner_infinite_gacha_inventory(
                cfg, interaction.guild.id, interaction.user.id, inv
            )
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for it in inv:
            if (
                not needle
                or needle in it.item_id
                or needle in it.item_name.lower()
            ):
                qty_str = "∞" if is_owner else str(it.quantity)
                label = f"{it.item_name} (x{qty_str}) [{it.item_id}]"
                choices.append(
                    app_commands.Choice(name=label[:100], value=it.item_id)
                )
        return choices[:25]

    async def _deliver_private_redeem_key(
        self,
        ctx: commands.Context[Any],
        guild: discord.Guild,
        key: GachaRedeemKey,
        lang: str,
    ) -> None:
        key_view = build_gacha_redeem_key_view(
            key, lang=lang, brand=guild.name
        )
        if ctx.interaction is not None:
            await ComponentV2Factory.send_v2(
                ctx.interaction,
                key_view,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Gửi Key Gacha riêng tư",
            )
            return

        try:
            await ComponentV2Factory.send_v2(
                ctx.author,
                key_view,
                allowed_mentions=discord.AllowedMentions.none(),
                action="DM Key Gacha riêng tư",
            )
            dm_ok = ComponentV2Factory.build_card(
                title=t(lang, "gacha.dm_sent_title"),
                emoji="📩",
                sections=[t(lang, "gacha.dm_sent_body")],
                accent_color=V2Palette.SUCCESS,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                dm_ok,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException, Problem):
            fallback_view = PrivateKeyRevealView(
                author_id=ctx.author.id,
                key=key,
                lang=lang,
                brand=guild.name,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                fallback_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @hybrid(name="gachaconfig", aliases=["gcfg"])
    @is_guild_owner()
    @app_commands.describe(
        vnd_stock="Cập nhật nhanh số lượng Thẻ VND 10,000đ còn lại",
        log_channel="Chọn kênh gửi thông báo trúng thưởng Gacha Web",
        tier="Bậc Gacha muốn xem hoặc đổi giá nhanh (1 – 5)",
        price="Giá MoonCoin mới cho bậc đã chọn",
    )
    async def gachaconfig(
        self,
        ctx: commands.Context[Any],
        vnd_stock: app_commands.Range[int, 0, 10_000] | None = None,
        log_channel: discord.TextChannel | None = None,
        tier: app_commands.Range[int, 1, 5] | None = None,
        price: app_commands.Range[int, 1_000, 1_000_000_000] | None = None,
    ) -> None:
        """Bảng điều khiển cấu hình Gacha 5 bậc, quỹ Thẻ VND & kênh Log (Owner Only)."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        cfg = await self.bot.db.get_gacha_config(guild.id)
        notices: list[str] = []

        if vnd_stock is not None:
            cfg.vnd_stock_remaining = max(0, int(vnd_stock))
            notices.append(f"Quỹ Thẻ VND → `{cfg.vnd_stock_remaining}`")
        if log_channel is not None:
            cfg.payout_log_channel_id = log_channel.id
            notices.append(f"Kênh Log → {log_channel.mention}")
        if tier is not None and price is not None:
            spec = cfg.get_tier(tier)
            spec["price"] = max(1_000, int(price))
            notices.append(f"Giá Bậc {tier} → `{spec['price']:,} MC`")

        if notices:
            cfg = await self.bot.db.upsert_gacha_config(cfg)

        view = GachaConfigView(
            self,
            guild=guild,
            author_id=ctx.author.id,
            config=cfg,
            selected_tier=tier or 5,
            notice=" • ".join(notices) if notices else None,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=(ctx.interaction is not None),
            allowed_mentions=discord.AllowedMentions.none(),
            action="Mở bảng điều khiển /gachaconfig",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Gacha(bot))
