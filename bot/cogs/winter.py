from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import (
    UserEconomy,
    UserLevelData,
    UserWinterData,
    WinterConfig,
)
from bot.economy.engine import add_wallet_cash, apply_xp_gain
from bot.services.leveling import gain_xp
from bot.ui.v2_factory import ComponentV2Factory
from bot.ui.winter_v2 import (
    WINTER_SHOP_COIN_RATE,
    WINTER_SHOP_LUCK_CHARM_COST,
    WINTER_SHOP_ROLE_COST,
    WINTER_SHOP_VIP_FRAME_COST,
    GiftboxResult,
    SecretSantaView,
    SnowballResult,
    SnowmanDonateResult,
    WinterConfigView,
    WinterHubView,
    WinterLeaderboardView,
    WinterShopView,
    WinterSnowmanView,
    build_giftbox_card,
    build_secret_santa_dm_card,
    build_snowball_card,
    build_snowman_milestone_card,
    build_winter_closeout_card,
    snowman_level_for_snowflakes,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.security_helpers import Locks

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

GIFTBOX_COOLDOWN_SECONDS = 20 * 3600
GIFTBOX_STREAK_RESET_SECONDS = 48 * 3600
SNOWBALL_COOLDOWN_SECONDS = 30.0
SNOWMAN_COIN_PER_SNOWFLAKE = 2
SNOWMAN_XP_PER_SNOWFLAKE = 1


def giftbox_streak_bonus_pct(streak: int) -> int:
    return min(50, max(0, (max(1, int(streak)) - 1) * 5))


def build_derangement(user_ids: list[int], rng: random.Random) -> dict[int, int]:
    unique = list(dict.fromkeys(int(uid) for uid in user_ids if uid))
    if len(unique) < 2:
        raise ValueError("Secret Santa requires at least 2 participants")
    for _ in range(8):
        candidate = list(unique)
        rng.shuffle(candidate)
        if all(src != dst for src, dst in zip(unique, candidate, strict=True)):
            return dict(zip(unique, candidate, strict=True))
    cycled = list(unique)
    rng.shuffle(cycled)
    return {
        cycled[i]: cycled[(i + 1) % len(cycled)] for i in range(len(cycled))
    }


def _winter_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(
        name="winter",
        aliases=["winterinfo", "muadong"],
        invoke_without_command=True,
    )(app_commands.guild_only()(callback))


def _winter_subcommand(
    group: commands.HybridGroup, name: str
) -> Callable[..., commands.HybridCommand]:
    def decorate(callback: Callable[..., Any]) -> commands.HybridCommand:
        return group.command(name=name, hidden=True)(
            app_commands.guild_only()(callback)
        )

    return decorate


class Winter(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self.rng: random.Random = random.Random()
        self._user_locks = Locks()
        self._guild_locks = Locks()
        self._snowball_cooldowns: dict[tuple[int, int], float] = {}

    async def _ensure_event_enabled(self, guild_id: int) -> WinterConfig:
        cfg = await self.bot.db.get_winter_config(guild_id)
        if not cfg.enabled:
            raise Problem.from_key("winter.err.disabled")
        return cfg

    async def claim_giftbox_for_user(
        self, guild: discord.Guild, user_id: int
    ) -> GiftboxResult:
        async with self._user_locks.for_key((guild.id, user_id)):
            await self._ensure_event_enabled(guild.id)
            now = float(self.clock())
            rng = self.rng

            async def _claim(tx: Transaction) -> GiftboxResult:
                cfg = await tx.get(WinterConfig, guild.id)
                if not cfg.enabled:
                    raise Problem.from_key("winter.err.disabled")
                u_win = await tx.get(UserWinterData, guild.id, user_id)
                if u_win.last_giftbox_at is not None:
                    elapsed = now - u_win.last_giftbox_at
                    if elapsed < GIFTBOX_COOLDOWN_SECONDS:
                        ready_ts = int(u_win.last_giftbox_at + GIFTBOX_COOLDOWN_SECONDS)
                        raise Problem.from_key(
                            "winter.err.giftbox_cooldown", ready=ready_ts
                        )
                    streak = (
                        1
                        if elapsed > GIFTBOX_STREAK_RESET_SECONDS
                        else u_win.giftbox_streak + 1
                    )
                else:
                    streak = 1

                bonus_pct = giftbox_streak_bonus_pct(streak)
                mult = 1.0 + (bonus_pct / 100.0)

                roll = rng.random()
                tier_key: Literal["pouch", "frost", "chest"]
                bonus_item: str | None = None
                if roll < 0.55:
                    tier_key = "pouch"
                    base_coins = rng.randint(300, 750)
                    base_flakes = rng.randint(15, 30)
                    xp = 0
                elif roll < 0.85:
                    tier_key = "frost"
                    base_coins = rng.randint(800, 1400)
                    base_flakes = rng.randint(40, 70)
                    xp = 60
                else:
                    tier_key = "chest"
                    base_coins = rng.randint(1800, 2500)
                    base_flakes = 100
                    xp = 150
                    bonus_item = rng.choice(("shield", "charm"))

                coins = max(1, round(base_coins * mult))
                flakes = max(1, round(base_flakes * mult))

                u_win.snowflakes += flakes
                u_win.giftbox_streak = streak
                u_win.last_giftbox_at = now

                wallet = await tx.get(UserEconomy, guild.id, user_id)
                add_wallet_cash(wallet, coins)
                await tx.log_economy_ledger(
                    guild.id,
                    user_id,
                    delta=coins,
                    account="wallet",
                    reason="winter_giftbox",
                    balance_after=wallet.wallet,
                    ts=now,
                )
                if bonus_item is not None:
                    wallet.inventory[bonus_item] = (
                        wallet.inventory.get(bonus_item, 0) + 1
                    )
                if xp > 0:
                    await apply_xp_gain(tx, wallet, xp, now=now, clamp_daily=False)
                    lvl_user = await tx.get(UserLevelData, guild.id, user_id)
                    gain_xp(lvl_user, xp)
                    await tx.put(lvl_user)

                await tx.put(u_win)
                await tx.put(wallet)
                return GiftboxResult(
                    tier_key=tier_key,
                    coins=coins,
                    snowflakes=flakes,
                    xp=xp,
                    streak=streak,
                    bonus_pct=bonus_pct,
                    bonus_item=bonus_item,
                    total_snowflakes=u_win.snowflakes,
                )

            return await self.bot.db.mutate(guild.id, (user_id,), _claim)

    async def throw_snowball_at_member(
        self,
        guild: discord.Guild,
        attacker_id: int,
        target: discord.Member,
    ) -> SnowballResult:
        if target.bot or target.id == attacker_id:
            raise Problem.from_key("winter.err.snowball_target")

        cd_key = (guild.id, attacker_id)
        async with self._user_locks.for_key(cd_key):
            await self._ensure_event_enabled(guild.id)
            now = float(self.clock())
            last_used = self._snowball_cooldowns.get(cd_key)
            if last_used is not None and (now - last_used) < SNOWBALL_COOLDOWN_SECONDS:
                remaining = max(
                    1, round(SNOWBALL_COOLDOWN_SECONDS - (now - last_used))
                )
                raise Problem.from_key(
                    "winter.err.snowball_cooldown", seconds=remaining
                )

            rng = self.rng

            async def _throw(tx: Transaction) -> SnowballResult:
                cfg = await tx.get(WinterConfig, guild.id)
                if not cfg.enabled:
                    raise Problem.from_key("winter.err.disabled")
                attacker_win = await tx.get(UserWinterData, guild.id, attacker_id)
                target_win = await tx.get(UserWinterData, guild.id, target.id)

                roll = rng.random()
                outcome: Literal["hit", "crit", "miss"]
                if roll < 0.65:
                    outcome = "hit"
                    coins = rng.randint(30, 75)
                    xp = 15
                    flakes = 8
                elif roll < 0.80:
                    outcome = "crit"
                    coins = rng.randint(120, 180)
                    xp = 35
                    flakes = 20
                else:
                    outcome = "miss"
                    coins = 0
                    xp = 0
                    flakes = 0

                attacker_win.snowballs_thrown += 1
                if outcome != "miss":
                    attacker_win.snowballs_hit += 1
                    attacker_win.snowflakes += flakes
                    target_win.snowballs_received += 1

                    wallet = await tx.get(UserEconomy, guild.id, attacker_id)
                    add_wallet_cash(wallet, coins)
                    await tx.log_economy_ledger(
                        guild.id,
                        attacker_id,
                        delta=coins,
                        account="wallet",
                        reason=f"winter_snowball_{outcome}",
                        balance_after=wallet.wallet,
                        ts=now,
                    )
                    await apply_xp_gain(tx, wallet, xp, now=now, clamp_daily=False)
                    lvl_user = await tx.get(UserLevelData, guild.id, attacker_id)
                    gain_xp(lvl_user, xp)
                    await tx.put(lvl_user)
                    await tx.put(wallet)
                    await tx.put(target_win)

                await tx.put(attacker_win)
                return SnowballResult(
                    outcome=outcome,
                    coins=coins,
                    xp=xp,
                    snowflakes=flakes,
                    thrown=attacker_win.snowballs_thrown,
                    hits=attacker_win.snowballs_hit,
                    target_received=target_win.snowballs_received,
                )

            result = await self.bot.db.mutate(
                guild.id, (attacker_id, target.id), _throw
            )
            self._snowball_cooldowns[cd_key] = now
            return result

    async def donate_to_snowman(
        self,
        guild: discord.Guild,
        builder: discord.abc.User,
        *,
        amount: int | None,
        donate_all: bool = False,
        cap_to_balance: bool = False,
        fallback_channel: discord.TextChannel | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> SnowmanDonateResult:
        user_id = builder.id
        async with (
            self._guild_locks.for_key(guild.id),
            self._user_locks.for_key((guild.id, user_id)),
        ):
            now = float(self.clock())

            async def _donate(
                tx: Transaction,
            ) -> tuple[SnowmanDonateResult, int | None]:
                cfg = await tx.get(WinterConfig, guild.id)
                if not cfg.enabled:
                    raise Problem.from_key("winter.err.disabled")
                u_win = await tx.get(UserWinterData, guild.id, user_id)
                if donate_all:
                    if u_win.snowflakes <= 0:
                        raise Problem.from_key("winter.err.no_snowflakes")
                    donated = u_win.snowflakes
                elif cap_to_balance:
                    if u_win.snowflakes <= 0:
                        raise Problem.from_key("winter.err.no_snowflakes")
                    donated = min(max(1, int(amount or 10)), u_win.snowflakes)
                else:
                    req = int(amount or 0)
                    if req <= 0:
                        raise Problem.from_key("winter.err.invalid_amount")
                    if u_win.snowflakes < req:
                        raise Problem.from_key(
                            "winter.err.not_enough_snowflakes",
                            have=f"{u_win.snowflakes:,}",
                            need=f"{req:,}",
                        )
                    donated = req

                coins = donated * SNOWMAN_COIN_PER_SNOWFLAKE
                xp = donated * SNOWMAN_XP_PER_SNOWFLAKE

                u_win.snowflakes -= donated
                u_win.snowflakes_donated += donated

                old_level = cfg.snowman_level
                cfg.snowman_snowflakes += donated
                new_level = max(
                    old_level,
                    snowman_level_for_snowflakes(cfg.snowman_snowflakes),
                )
                cfg.snowman_level = new_level

                wallet = await tx.get(UserEconomy, guild.id, user_id)
                add_wallet_cash(wallet, coins)
                await tx.log_economy_ledger(
                    guild.id,
                    user_id,
                    delta=coins,
                    account="wallet",
                    reason="winter_snowman",
                    balance_after=wallet.wallet,
                    ts=now,
                )
                await apply_xp_gain(tx, wallet, xp, now=now, clamp_daily=False)
                lvl_user = await tx.get(UserLevelData, guild.id, user_id)
                gain_xp(lvl_user, xp)
                await tx.put(lvl_user)
                await tx.put(wallet)
                await tx.put(u_win)
                await tx.put(cfg)
                return (
                    SnowmanDonateResult(
                        donated=donated,
                        coins=coins,
                        xp=xp,
                        old_level=old_level,
                        new_level=new_level,
                        total_pool=cfg.snowman_snowflakes,
                        remaining_snowflakes=u_win.snowflakes,
                        user_total_donated=u_win.snowflakes_donated,
                    ),
                    cfg.announcement_channel_id,
                )

            result, announce_cid = await self.bot.db.mutate(
                guild.id, (user_id,), _donate
            )

        if result.new_level > result.old_level:
            target_ch = (
                guild.get_channel(announce_cid) if announce_cid else None
            )
            if not isinstance(target_ch, discord.TextChannel):
                target_ch = fallback_channel
            if isinstance(target_ch, discord.TextChannel):
                try:
                    milestone_view = build_snowman_milestone_card(
                        guild,
                        builder,
                        result.new_level,
                        result.total_pool,
                        lang=lang,
                    )
                    await target_ch.send(
                        view=milestone_view,
                        allowed_mentions=discord.AllowedMentions(
                            users=[builder], roles=False, everyone=False
                        ),
                    )
                except discord.HTTPException:
                    log.warning(
                        "Không thể gửi thông báo thăng cấp Người Tuyết tại server %s",
                        guild.id,
                    )
        return result

    async def exchange_snowflakes_for_user(
        self,
        guild: discord.Guild,
        user_id: int,
        *,
        amount: int | None = None,
        exchange_all: bool = False,
        lang: str = DEFAULT_LANGUAGE,
    ) -> str:
        async with self._user_locks.for_key((guild.id, user_id)):
            u_win = await self.bot.db.get_user_winter_data(guild.id, user_id)
            if exchange_all:
                if u_win.snowflakes <= 0:
                    raise Problem.from_key("winter.err.no_snowflakes")
                qty = u_win.snowflakes
            else:
                qty = int(amount or 0)
                if qty <= 0:
                    raise Problem.from_key("winter.err.invalid_amount")
                if u_win.snowflakes < qty:
                    raise Problem.from_key(
                        "winter.err.not_enough_snowflakes",
                        have=f"{u_win.snowflakes:,}",
                        need=f"{qty:,}",
                    )
            status, _, payout, wallet_after = (
                await self.bot.db.exchange_winter_snowflakes(
                    guild.id,
                    user_id,
                    qty,
                    rate=WINTER_SHOP_COIN_RATE,
                    now=float(self.clock()),
                )
            )
            if status != "ok":
                raise Problem.from_key("winter.err.no_snowflakes")
            return t(
                lang,
                "winter.shop.receipt_exchange",
                flakes=f"{qty:,}",
                coins=f"{payout:,}",
                wallet=f"{wallet_after:,}",
            )

    async def purchase_winter_item_for_user(
        self,
        guild: discord.Guild,
        member: discord.Member,
        item_key: Literal["vip_frame", "luck_charm", "event_role"],
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> str:
        async with self._user_locks.for_key((guild.id, member.id)):
            await self._ensure_event_enabled(guild.id)
            cfg = await self.bot.db.get_winter_config(guild.id)
            role_to_grant: discord.Role | None = None
            if item_key == "vip_frame":
                cost = WINTER_SHOP_VIP_FRAME_COST
            elif item_key == "luck_charm":
                cost = WINTER_SHOP_LUCK_CHARM_COST
            else:
                cost = WINTER_SHOP_ROLE_COST
                if not cfg.event_role_id:
                    raise Problem.from_key("winter.shop.err_no_role")
                role_to_grant = guild.get_role(cfg.event_role_id)
                if (
                    role_to_grant is None
                    or role_to_grant.is_default()
                    or role_to_grant.managed
                    or role_to_grant.permissions.administrator
                ):
                    raise Problem.from_key("winter.shop.err_no_role")
                me = guild.me
                if (
                    me is None
                    or not me.guild_permissions.manage_roles
                    or role_to_grant >= me.top_role
                ):
                    raise Problem.from_key("winter.shop.err_role_hierarchy")

            u_win = await self.bot.db.get_user_winter_data(guild.id, member.id)
            if u_win.snowflakes < cost:
                raise Problem.from_key(
                    "winter.err.not_enough_snowflakes",
                    have=f"{u_win.snowflakes:,}",
                    need=f"{cost:,}",
                )

            status, updated = await self.bot.db.buy_winter_shop_item(
                guild.id, member.id, item_key, cost
            )
            if status == "already_owned":
                raise Problem.from_key("winter.shop.err_already_owned")
            if status != "ok":
                raise Problem.from_key(
                    "winter.err.not_enough_snowflakes",
                    have=f"{updated.snowflakes:,}",
                    need=f"{cost:,}",
                )

            if role_to_grant is not None and role_to_grant not in member.roles:
                try:
                    await member.add_roles(
                        role_to_grant, reason="Moonys Winter Shop Event Role"
                    )
                except discord.HTTPException as exc:
                    updated.snowflakes += cost
                    updated.bought_event_role = False
                    await self.bot.db.upsert_user_winter_data(updated)
                    raise Problem.from_key("winter.shop.err_role_hierarchy") from exc

            return t(
                lang,
                f"winter.shop.receipt_{item_key}",
                cost=f"{cost:,}",
                left=f"{updated.snowflakes:,}",
            )

    async def register_santa_for_user(
        self,
        guild: discord.Guild,
        user_id: int,
        *,
        wish_note: str,
        gift_amount: int,
        lang: str = DEFAULT_LANGUAGE,
    ) -> str:
        async with self._user_locks.for_key((guild.id, user_id)):
            await self._ensure_event_enabled(guild.id)
            cleaned_wish = wish_note.strip()[:250]
            if len(cleaned_wish) < 3:
                raise Problem.from_key("winter.santa.err_wish_short")
            if gift_amount < 0 or gift_amount > 500_000:
                raise Problem.from_key("winter.santa.err_invalid_gift")
            status, _, wallet_after = await self.bot.db.register_secret_santa(
                guild.id,
                user_id,
                wish_note=cleaned_wish,
                gift_amount=gift_amount,
                now=float(self.clock()),
            )
            if status == "already_drawn":
                raise Problem.from_key("winter.santa.err_already_drawn")
            if status == "already_registered":
                raise Problem.from_key("winter.santa.err_already_registered")
            if status == "insufficient_funds":
                raise Problem.from_key(
                    "winter.santa.err_insufficient_funds",
                    need=f"{gift_amount:,}",
                    have=f"{wallet_after:,}",
                )
            return t(
                lang,
                "winter.santa.registered_ok",
                gift=f"{gift_amount:,}",
            )

    async def cancel_santa_for_user(
        self,
        guild: discord.Guild,
        user_id: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> str:
        async with self._user_locks.for_key((guild.id, user_id)):
            status, refund, _ = await self.bot.db.cancel_secret_santa(
                guild.id, user_id, now=float(self.clock())
            )
            if status == "already_drawn":
                raise Problem.from_key("winter.santa.err_already_drawn")
            if status != "ok":
                raise Problem.from_key("winter.santa.err_not_registered")
            return t(lang, "winter.santa.cancelled_ok", refund=f"{refund:,}")

    async def draw_santa_for_guild(
        self,
        guild: discord.Guild,
        *,
        fallback_channel: discord.TextChannel | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> str:
        async with self._guild_locks.for_key(guild.id):
            entries = await self.bot.db.list_secret_santa_entries(guild.id)
            if len(entries) < 2:
                raise Problem.from_key("winter.santa.err_need_two")
            pairings = build_derangement(
                [item.user_id for item in entries], self.rng
            )
            status, matched_entries = await self.bot.db.draw_secret_santa(
                guild.id, pairings, now=float(self.clock())
            )
            if status == "already_drawn":
                raise Problem.from_key("winter.santa.err_already_drawn")
            if status != "ok":
                raise Problem.from_key("winter.santa.err_need_two")

        dm_delivered = 0
        total_coins = sum(item.gift_amount for item in matched_entries)
        for entry in matched_entries:
            if not entry.matched_receiver_id:
                continue
            receiver = guild.get_member(entry.matched_receiver_id)
            user_obj: discord.abc.Messageable | None = receiver
            if user_obj is None:
                try:
                    user_obj = await self.bot.fetch_user(entry.matched_receiver_id)
                except discord.HTTPException:
                    user_obj = None
            if user_obj is not None:
                try:
                    dm_card = build_secret_santa_dm_card(
                        guild, entry.wish_note, entry.gift_amount, lang=lang
                    )
                    await user_obj.send(
                        view=dm_card,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    dm_delivered += 1
                except discord.HTTPException:
                    pass

        summary = t(
            lang,
            "winter.santa.draw_summary",
            count=len(matched_entries),
            dms=dm_delivered,
            coins=f"{total_coins:,}",
        )
        cfg = await self.bot.db.get_winter_config(guild.id)
        announce_ch = (
            guild.get_channel(cfg.announcement_channel_id)
            if cfg.announcement_channel_id
            else None
        )
        if not isinstance(announce_ch, discord.TextChannel):
            announce_ch = fallback_channel
        if isinstance(announce_ch, discord.TextChannel):
            try:
                announce_card = ComponentV2Factory.build_card(
                    title=t(lang, "winter.santa.announce_title"),
                    sections=[summary],
                    footer_text=t(lang, "winter.footer"),
                    brand=guild.name,
                    lang=lang,
                )
                await announce_ch.send(
                    view=announce_card,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass
        return summary

    async def closeout_season(
        self,
        guild: discord.Guild,
        *,
        fallback_channel: discord.TextChannel | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> tuple[WinterConfig, int, int]:
        async with self._guild_locks.for_key(guild.id):
            all_rows = await self.bot.db.list_user_winter_data(guild.id)
            builders = sorted(
                (r for r in all_rows if r.snowflakes_donated > 0),
                key=lambda r: (-r.snowflakes_donated, r.user_id),
            )[:3]
            snipers = sorted(
                (r for r in all_rows if r.snowballs_hit > 0),
                key=lambda r: (
                    -r.snowballs_hit,
                    -(r.snowballs_hit / max(1, r.snowballs_thrown)),
                    r.user_id,
                ),
            )[:3]
            cfg, users, coins = await self.bot.db.closeout_winter_season(
                guild.id,
                rate=WINTER_SHOP_COIN_RATE,
                now=float(self.clock()),
            )

        target_ch = (
            guild.get_channel(cfg.announcement_channel_id)
            if cfg.announcement_channel_id
            else None
        )
        if not isinstance(target_ch, discord.TextChannel):
            target_ch = fallback_channel
        if isinstance(target_ch, discord.TextChannel):
            try:
                card = build_winter_closeout_card(
                    guild, builders, snipers, users, coins, lang=lang
                )
                await target_ch.send(
                    view=card,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.warning(
                    "Không thể gửi thông báo tổng kết mùa đông tại server %s",
                    guild.id,
                )
        return cfg, users, coins

    async def _send_hub(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        cfg = await self.bot.db.get_winter_config(guild.id)
        user_data = await self.bot.db.get_user_winter_data(guild.id, ctx.author.id)
        view = WinterHubView(
            self, guild, ctx.author.id, cfg, user_data, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_giftbox(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        result = await self.claim_giftbox_for_user(guild, ctx.author.id)
        card = build_giftbox_card(ctx.author, guild, result, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx, card, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_snowball(
        self, ctx: commands.Context[Any], member: discord.Member
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        result = await self.throw_snowball_at_member(guild, ctx.author.id, member)
        card = build_snowball_card(ctx.author, member, guild, result, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            card,
            allowed_mentions=discord.AllowedMentions(
                users=[member], roles=False, everyone=False
            ),
        )

    async def _send_snowman(
        self, ctx: commands.Context[Any], amount: int | None = None
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        receipt: str | None = None
        if amount is not None:
            fallback_ch = (
                ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None
            )
            donated = await self.donate_to_snowman(
                guild,
                ctx.author,
                amount=amount,
                fallback_channel=fallback_ch,
                lang=lang,
            )
            receipt = t(
                lang,
                "winter.snowman.donated_inline",
                amount=f"{donated.donated:,}",
                coins=f"{donated.coins:,}",
                xp=f"{donated.xp:,}",
            )
        cfg = await self.bot.db.get_winter_config(guild.id)
        user_data = await self.bot.db.get_user_winter_data(guild.id, ctx.author.id)
        all_rows = await self.bot.db.list_user_winter_data(guild.id)
        all_rows.sort(
            key=lambda item: (-item.snowflakes_donated, -item.snowflakes, item.user_id)
        )
        view = WinterSnowmanView(
            self,
            guild,
            ctx.author.id,
            cfg,
            user_data,
            all_rows[:3],
            lang=lang,
            receipt_line=receipt,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_shop(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        cfg = await self.bot.db.get_winter_config(guild.id)
        user_data = await self.bot.db.get_user_winter_data(guild.id, ctx.author.id)
        view = WinterShopView(
            self, guild, ctx.author.id, cfg, user_data, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_santa(
        self, ctx: commands.Context[Any], action: str | None = None
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        status_note: str | None = None
        if action and action.strip().lower() == "draw":
            await require_guild_owner(self.bot, guild, ctx.author)
            fallback_ch = (
                ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None
            )
            status_note = await self.draw_santa_for_guild(
                guild, fallback_channel=fallback_ch, lang=lang
            )
        santa_cfg = await self.bot.db.get_secret_santa_config(guild.id)
        entries = await self.bot.db.list_secret_santa_entries(guild.id)
        view = SecretSantaView(
            self, guild, santa_cfg, entries, lang=lang, status_note=status_note
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_top(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        entries = await self.bot.db.list_user_winter_data(guild.id)
        view = WinterLeaderboardView(
            self, guild, ctx.author.id, entries, mode="snowman", page=1, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _send_config(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        cfg = await self.bot.db.get_winter_config(guild.id)
        view = WinterConfigView(self, guild, ctx.author.id, cfg, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @_winter_group
    async def winter(self, ctx: commands.Context[Any]) -> None:
        """Mở trung tâm sự kiện Winter Wonderland (Bông Tuyết, Hộp Quà & Người Tuyết)."""
        await self._send_hub(ctx)

    @_winter_subcommand(winter, "hub")
    async def winter_hub_sub(self, ctx: commands.Context[Any]) -> None:
        """Mở trung tâm sự kiện Winter Wonderland."""
        await self._send_hub(ctx)

    @_winter_subcommand(winter, "giftbox")
    async def winter_giftbox_sub(self, ctx: commands.Context[Any]) -> None:
        """Mở Hộp Quà Bí Ẩn Mùa Đông hằng ngày (hồi chiêu 20 giờ)."""
        await self._send_giftbox(ctx)

    @_winter_subcommand(winter, "snowball")
    @app_commands.describe(member="Thành viên bạn muốn ném cầu tuyết vào")
    async def winter_snowball_sub(
        self, ctx: commands.Context[Any], member: discord.Member
    ) -> None:
        """Ném cầu tuyết giao lưu PvP vào thành viên khác (hồi chiêu 30 giây)."""
        await self._send_snowball(ctx, member)

    @_winter_subcommand(winter, "snowman")
    @app_commands.describe(
        amount="Số ❄️ Bông Tuyết muốn góp (bỏ trống để xem tiến độ Người Tuyết)"
    )
    async def winter_snowman_sub(
        self, ctx: commands.Context[Any], amount: int | None = None
    ) -> None:
        """Xem tiến độ hoặc góp ❄️ Bông Tuyết xây Người Tuyết Cộng Đồng (Cấp 1 -> 10)."""
        await self._send_snowman(ctx, amount)

    @_winter_subcommand(winter, "shop")
    async def winter_shop_sub(self, ctx: commands.Context[Any]) -> None:
        """Cửa hàng Mùa Đông: đổi ❄️ Bông Tuyết lấy MoonCoin và vật phẩm giới hạn."""
        await self._send_shop(ctx)

    @_winter_subcommand(winter, "santa")
    @app_commands.describe(
        action="Tuỳ chọn cho Owner: nhập 'draw' để ghép cặp & phát quà Secret Santa"
    )
    async def winter_santa_sub(
        self, ctx: commands.Context[Any], action: str | None = None
    ) -> None:
        """Sự kiện Ông Già Noel Bí Mật (Secret Santa) ẩn danh."""
        await self._send_santa(ctx, action)

    @_winter_subcommand(winter, "top")
    async def winter_top_sub(self, ctx: commands.Context[Any]) -> None:
        """Xem bảng xếp hạng Sự Kiện Mùa Đông."""
        await self._send_top(ctx)

    @_winter_subcommand(winter, "config")
    @is_guild_owner()
    async def winter_config_sub(self, ctx: commands.Context[Any]) -> None:
        """Bảng điều khiển cấu hình Sự Kiện Mùa Đông (Owner Server / Owner BOT)."""
        await self._send_config(ctx)

    @hybrid(name="giftbox", aliases=["hopqua", "xmasgift"], with_app_command=False)
    async def giftbox(self, ctx: commands.Context[Any]) -> None:
        """Mở Hộp Quà Bí Ẩn Mùa Đông hằng ngày (hồi chiêu 20 giờ)."""
        await self._send_giftbox(ctx)

    @hybrid(name="snowball", aliases=["nemtuyet", "snow"], with_app_command=False)
    async def snowball(
        self, ctx: commands.Context[Any], member: discord.Member
    ) -> None:
        """Ném cầu tuyết giao lưu PvP vào thành viên khác (hồi chiêu 30 giây)."""
        await self._send_snowball(ctx, member)

    @hybrid(name="snowman", aliases=["nguoituyet", "buildsnow"], with_app_command=False)
    async def snowman(
        self, ctx: commands.Context[Any], amount: int | None = None
    ) -> None:
        """Xem tiến độ hoặc góp ❄️ Bông Tuyết xây Người Tuyết Cộng Đồng (Cấp 1 -> 10)."""
        await self._send_snowman(ctx, amount)

    @hybrid(
        name="wintershop",
        aliases=["wshop", "shopmuadong"],
        with_app_command=False,
    )
    async def wintershop(self, ctx: commands.Context[Any]) -> None:
        """Cửa hàng Mùa Đông: đổi ❄️ Bông Tuyết lấy MoonCoin và vật phẩm giới hạn."""
        await self._send_shop(ctx)

    @hybrid(
        name="secretsanta",
        aliases=["noelbimat", "santa"],
        with_app_command=False,
    )
    async def secretsanta(
        self, ctx: commands.Context[Any], action: str | None = None
    ) -> None:
        """Sự kiện Ông Già Noel Bí Mật (Secret Santa) ẩn danh."""
        await self._send_santa(ctx, action)

    @hybrid(name="wintertop", aliases=["wtop", "bxhmuadong"], with_app_command=False)
    async def wintertop(self, ctx: commands.Context[Any]) -> None:
        """Xem bảng xếp hạng Sự Kiện Mùa Đông (Top Xây Người Tuyết & Xạ Thủ Ném Tuyết)."""
        await self._send_top(ctx)

    @hybrid(name="winterconfig", with_app_command=False)
    @is_guild_owner()
    async def winterconfig(self, ctx: commands.Context[Any]) -> None:
        """Bảng điều khiển cấu hình Sự Kiện Mùa Đông (Owner Server / Owner BOT)."""
        await self._send_config(ctx)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Winter(bot))
