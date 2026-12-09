from __future__ import annotations

import contextlib
import logging
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import (
    TET_INGREDIENT_KEYS,
    UserEconomy,
    UserLevelData,
    UserTetInventory,
)
from bot.economy.engine import add_wallet_cash, apply_xp_gain, ensure_not_in_debt
from bot.services.leveling import gain_xp
from bot.ui.tet_kitchen_v2 import (
    TET_RECIPES,
    BepLuaView,
    IngredientKey,
    RecipeKey,
    TetTradeView,
    TradeReceiveKey,
    build_tet_inventory_view,
    build_top_chef_view,
    can_craft_recipe,
    ingredient_label,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem, attempt
from bot.utils.event_gate import ensure_tet_event_access, is_event_unlocked
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import Locks

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

CHAT_DROP_CHANCE = 0.18
CHAT_DROP_COOLDOWN_SEC = 45.0
ACTIVITY_DROP_CHANCE = 0.35
ACTIVITY_DROP_COOLDOWN_SEC = 60.0

COMMON_INGREDIENTS: tuple[IngredientKey, ...] = ("la_dong", "gao_nep", "lat_tre")
ACTIVITY_WEIGHTED_POOL: tuple[tuple[IngredientKey, int], ...] = (
    ("dau_xanh", 35),
    ("thit_mo", 30),
    ("la_dong", 12),
    ("gao_nep", 12),
    ("lat_tre", 11),
)

MIN_TRADE_ACCOUNT_AGE_SEC = 14 * 86400
MIN_TRADE_LEVEL = 3

TRADE_GIVE_CHOICES = [
    app_commands.Choice(name="🌿 Lá Dong", value="la_dong"),
    app_commands.Choice(name="🍚 Gạo Nếp", value="gao_nep"),
    app_commands.Choice(name="🎋 Lạt Tre", value="lat_tre"),
    app_commands.Choice(name="🫘 Đậu Xanh", value="dau_xanh"),
    app_commands.Choice(name="🥩 Thịt Mỡ", value="thit_mo"),
]

TRADE_RECEIVE_CHOICES = [
    *TRADE_GIVE_CHOICES,
    app_commands.Choice(name="🪙 MoonCoin", value="mooncoin"),
]


@dataclass(slots=True)
class CraftOutcome:
    inventory: UserTetInventory
    coins_rewarded: int
    xp_rewarded: int
    tickets_rewarded: int
    points_rewarded: int
    wallet_after: int
    granted_vip_role_id: int | None = None


class TetKitchen(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self.sys_rng: random.Random = random.SystemRandom()
        self._user_locks = Locks()

    async def maybe_drop_chat_ingredient(
        self,
        message: discord.Message,
        *,
        now: float | None = None,
    ) -> IngredientKey | None:
        if message.guild is None or message.author.bot:
            return None
        stamp = float(self.clock() if now is None else now)
        guild_id = message.guild.id
        user_id = message.author.id

        if not await is_event_unlocked(self.bot, guild_id, "tet", now=stamp):
            return None
        cfg = await self.bot.db.get_tet_config(guild_id)
        if not cfg.tet_ingredient_drops_enabled:
            return None
        if await self.bot.db.get_active_bot_ban(guild_id, user_id, now=stamp) is not None:
            return None

        async with self._user_locks.for_key((guild_id, user_id)):
            inv_now = await self.bot.db.get_user_tet_inventory(guild_id, user_id)
            if stamp - inv_now.last_chat_drop_at < CHAT_DROP_COOLDOWN_SEC:
                return None
            if self.sys_rng.random() >= CHAT_DROP_CHANCE:
                return None

            dropped: IngredientKey = self.sys_rng.choice(COMMON_INGREDIENTS)

            async def _drop_tx(tx: Transaction) -> None:
                inv = await tx.get(UserTetInventory, guild_id, user_id)
                inv.ingredients[dropped] = inv.ingredients.get(dropped, 0) + 1
                inv.last_chat_drop_at = stamp
                await tx.put(inv)

            await self.bot.db.mutate(guild_id, (user_id,), _drop_tx)

        lang = await guild_lang(self.bot, guild_id)
        notice = t(
            lang,
            "tet.kitchen.chat_drop_notice",
            user=message.author.mention,
            item=ingredient_label(dropped, lang),
        )
        with contextlib.suppress(discord.HTTPException, AttributeError, TypeError):
            await message.channel.send(
                notice,
                delete_after=8.0,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return dropped

    async def maybe_drop_activity_ingredient(
        self,
        guild_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> IngredientKey | None:
        stamp = float(self.clock() if now is None else now)
        if not await is_event_unlocked(self.bot, guild_id, "tet", now=stamp):
            return None
        cfg = await self.bot.db.get_tet_config(guild_id)
        if not cfg.tet_ingredient_drops_enabled:
            return None
        if await self.bot.db.get_active_bot_ban(guild_id, user_id, now=stamp) is not None:
            return None

        async with self._user_locks.for_key((guild_id, user_id)):
            inv_now = await self.bot.db.get_user_tet_inventory(guild_id, user_id)
            if stamp - inv_now.last_activity_drop_at < ACTIVITY_DROP_COOLDOWN_SEC:
                return None
            if self.sys_rng.random() >= ACTIVITY_DROP_CHANCE:
                return None

            keys = [item[0] for item in ACTIVITY_WEIGHTED_POOL]
            weights = [item[1] for item in ACTIVITY_WEIGHTED_POOL]
            dropped: IngredientKey = self.sys_rng.choices(keys, weights=weights, k=1)[0]

            async def _drop_tx(tx: Transaction) -> None:
                inv = await tx.get(UserTetInventory, guild_id, user_id)
                inv.ingredients[dropped] = inv.ingredients.get(dropped, 0) + 1
                inv.last_activity_drop_at = stamp
                await tx.put(inv)

            await self.bot.db.mutate(guild_id, (user_id,), _drop_tx)
        return dropped

    async def craft_recipe_for_user(
        self,
        guild: discord.Guild,
        user: discord.abc.User,
        recipe_key: RecipeKey,
    ) -> CraftOutcome:
        recipe = TET_RECIPES[recipe_key]
        now = float(self.clock())
        async with self._user_locks.for_key((guild.id, user.id)):
            cfg = await self.bot.db.get_tet_config(guild.id)

            async def _craft_tx(tx: Transaction) -> tuple[UserTetInventory, int, bool]:
                inv = await tx.get(UserTetInventory, guild.id, user.id)
                if not can_craft_recipe(inv, recipe):
                    raise Problem.from_key("tet.kitchen.err_missing_ingredients")

                wallet = await tx.get(UserEconomy, guild.id, user.id)
                ensure_not_in_debt(wallet)

                for ing_key, req in recipe.ingredients.items():
                    inv.ingredients[ing_key] = max(
                        0, inv.ingredients.get(ing_key, 0) - req
                    )
                for dish_key, req in recipe.crafted_req.items():
                    setattr(
                        inv,
                        dish_key,
                        max(0, int(getattr(inv, dish_key, 0)) - req),
                    )

                if recipe_key == "hop_mut":
                    inv.hop_mut += 1
                elif recipe_key == "banh_chung":
                    inv.banh_chung += 1
                else:
                    inv.mam_co += 1
                inv.raffle_tickets += recipe.reward_tickets
                inv.chef_points += recipe.reward_chef_points

                should_grant_vip = (
                    recipe_key == "banh_chung"
                    and cfg.tet_vip_role_id is not None
                    and not inv.vip_role_claimed
                )
                if should_grant_vip:
                    inv.vip_role_claimed = True
                await tx.put(inv)

                if recipe.reward_coins > 0:
                    add_wallet_cash(wallet, recipe.reward_coins)
                    await tx.log_economy_ledger(
                        guild.id,
                        user.id,
                        delta=recipe.reward_coins,
                        account="wallet",
                        reason=f"tet_craft:{recipe_key}",
                        balance_after=wallet.wallet,
                        ts=now,
                    )
                if recipe.reward_xp > 0:
                    await apply_xp_gain(
                        tx,
                        wallet,
                        recipe.reward_xp,
                        now=now,
                        clamp_daily=False,
                        preserve_first_chat=True,
                    )
                    lvl_data = await tx.get(UserLevelData, guild.id, user.id)
                    gain_xp(lvl_data, recipe.reward_xp)
                    await tx.put(lvl_data)
                await tx.put(wallet)
                return inv, int(wallet.wallet), should_grant_vip

            updated_inv, wallet_after, should_grant_vip = await self.bot.db.mutate(
                guild.id, (user.id,), _craft_tx
            )

        granted_role_id: int | None = None
        if should_grant_vip and cfg.tet_vip_role_id is not None:
            member = (
                user
                if isinstance(user, discord.Member)
                else guild.get_member(user.id)
            )
            vip_role = guild.get_role(cfg.tet_vip_role_id)
            if member is not None and vip_role is not None:
                if vip_role not in member.roles:
                    with contextlib.suppress(discord.HTTPException):
                        await member.add_roles(
                            vip_role,
                            reason="Moonys Tết: Hoàn thành Bánh Chưng Hoàn Chỉnh đầu tiên",
                        )
                        granted_role_id = vip_role.id
                else:
                    granted_role_id = vip_role.id

        if granted_role_id is not None and cfg.announcement_channel_id:
            ann_ch = guild.get_channel(cfg.announcement_channel_id)
            if isinstance(ann_ch, (discord.TextChannel, discord.Thread)):
                lang = await guild_lang(self.bot, guild.id)
                ann_view = ComponentV2Factory.build_card(
                    title=t(lang, "tet.kitchen.vip_announce_title"),
                    sections=[
                        t(
                            lang,
                            "tet.kitchen.vip_announce_body",
                            user=user.mention,
                            role_id=granted_role_id,
                        )
                    ],
                    accent_color=V2Palette.TET_GOLD,
                    brand=guild.name,
                    lang=lang,
                )
                await attempt(
                    "Thông báo VIP Tết",
                    ann_ch.send(
                        view=ann_view,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    ),
                )

        return CraftOutcome(
            inventory=updated_inv,
            coins_rewarded=recipe.reward_coins,
            xp_rewarded=recipe.reward_xp,
            tickets_rewarded=recipe.reward_tickets,
            points_rewarded=recipe.reward_chef_points,
            wallet_after=wallet_after,
            granted_vip_role_id=granted_role_id,
        )

    async def execute_trade(
        self,
        *,
        guild_id: int,
        sender_id: int,
        receiver_id: int,
        give_item: IngredientKey,
        give_amount: int,
        receive_item: TradeReceiveKey,
        receive_amount: int,
    ) -> None:
        if sender_id == receiver_id:
            raise Problem.from_key("tet.trade.err_self")
        if give_amount < 1 or receive_amount < 1:
            raise Problem.from_key("tet.trade.err_invalid_amount")

        now = float(self.clock())
        first_uid, second_uid = sorted((sender_id, receiver_id))
        async with (
            self._user_locks.for_key((guild_id, first_uid)),
            self._user_locks.for_key((guild_id, second_uid)),
        ):
            async def _swap_tx(tx: Transaction) -> None:
                    sender_inv = await tx.get(UserTetInventory, guild_id, sender_id)
                    if sender_inv.ingredients.get(give_item, 0) < give_amount:
                        raise Problem.from_key("tet.trade.err_sender_insufficient")

                    receiver_inv = await tx.get(
                        UserTetInventory, guild_id, receiver_id
                    )
                    if receive_item == "mooncoin":
                        receiver_wallet = await tx.get(
                            UserEconomy, guild_id, receiver_id
                        )
                        ensure_not_in_debt(receiver_wallet)
                        if (
                            not receiver_wallet.infinite_balance
                            and receiver_wallet.wallet < receive_amount
                        ):
                            raise Problem.from_key("tet.trade.err_receiver_insufficient")
                        sender_wallet = await tx.get(UserEconomy, guild_id, sender_id)
                        ensure_not_in_debt(sender_wallet)
                        if not receiver_wallet.infinite_balance:
                            add_wallet_cash(receiver_wallet, -receive_amount)
                            await tx.log_economy_ledger(
                                guild_id,
                                receiver_id,
                                delta=-receive_amount,
                                account="wallet",
                                reason=f"tet_trade:{sender_id}",
                                balance_after=receiver_wallet.wallet,
                                ts=now,
                            )
                        add_wallet_cash(sender_wallet, receive_amount)
                        await tx.log_economy_ledger(
                            guild_id,
                            sender_id,
                            delta=receive_amount,
                            account="wallet",
                            reason=f"tet_trade:{receiver_id}",
                            balance_after=sender_wallet.wallet,
                            ts=now,
                        )
                        await tx.put(receiver_wallet)
                        await tx.put(sender_wallet)
                    else:
                        if (
                            receiver_inv.ingredients.get(receive_item, 0)
                            < receive_amount
                        ):
                            raise Problem.from_key("tet.trade.err_receiver_insufficient")
                        receiver_inv.ingredients[receive_item] -= receive_amount
                        sender_inv.ingredients[receive_item] = (
                            sender_inv.ingredients.get(receive_item, 0) + receive_amount
                        )

                    sender_inv.ingredients[give_item] -= give_amount
                    receiver_inv.ingredients[give_item] = (
                        receiver_inv.ingredients.get(give_item, 0) + give_amount
                    )
                    await tx.put(sender_inv)
                    await tx.put(receiver_inv)

            await self.bot.db.mutate(guild_id, (first_uid, second_uid), _swap_tx)

    async def _validate_trade_account(
        self,
        guild_id: int,
        member: discord.Member,
        *,
        now: float,
    ) -> None:
        if member.bot:
            raise Problem.from_key("tet.trade.err_bot")
        created_at = getattr(member, "created_at", None)
        if created_at is not None and (now - created_at.timestamp()) < MIN_TRADE_ACCOUNT_AGE_SEC:
            raise Problem.from_key("tet.trade.err_alt_age", user=member.mention)
        lvl_data = await self.bot.db.get(UserLevelData, guild_id, member.id)
        wallet = await self.bot.db.get(UserEconomy, guild_id, member.id)
        effective_level = max(int(lvl_data.level), int(wallet.level))
        if effective_level < MIN_TRADE_LEVEL:
            raise Problem.from_key(
                "tet.trade.err_alt_level",
                user=member.mention,
                min_level=MIN_TRADE_LEVEL,
            )

    @hybrid("ECONOMY", aliases=["nl", "tuitet", "tui-tet"])
    async def nguyenlieu(self, ctx: commands.Context[Any]) -> None:
        """Xem túi nguyên liệu Tết, thành phẩm đã gói và công thức Bếp Lửa Moonys."""
        guild = guild_of(ctx)
        cfg = await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)
        inv = await self.bot.db.get_user_tet_inventory(guild.id, ctx.author.id)
        view = build_tet_inventory_view(
            ctx.author,
            inv,
            vip_role_id=cfg.tet_vip_role_id,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid("ECONOMY", aliases=["gb", "beplua", "bep-lua"])
    async def goibanh(self, ctx: commands.Context[Any]) -> None:
        """Mở Bếp Lửa Moonys để gói Hộp Mứt Tết, Bánh Chưng & Mâm Cỗ Giao Thừa."""
        guild = guild_of(ctx)
        await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)
        inv = await self.bot.db.get_user_tet_inventory(guild.id, ctx.author.id)
        view = BepLuaView(self, guild, ctx.author, inv, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid("ECONOMY", aliases=["td", "doinguyenlieu"])
    @app_commands.choices(
        give_item=TRADE_GIVE_CHOICES,
        receive_item=TRADE_RECEIVE_CHOICES,
    )
    @app_commands.describe(
        user="Thành viên muốn trao đổi nguyên liệu Tết",
        give_item="Loại nguyên liệu bạn đưa ra",
        give_amount="Số lượng nguyên liệu bạn đưa ra (>= 1)",
        receive_item="Nguyên liệu hoặc MoonCoin bạn muốn nhận lại",
        receive_amount="Số lượng nguyên liệu hoặc MoonCoin bạn muốn nhận (>= 1)",
    )
    async def traodoi(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
        give_item: str,
        give_amount: int,
        receive_item: str,
        receive_amount: int,
    ) -> None:
        """Chợ trao đổi nguyên liệu Tết an toàn giữa hai thành viên."""
        guild = guild_of(ctx)
        now = float(self.clock())
        await ensure_tet_event_access(self.bot, guild, ctx.author, ctx, now=now)
        lang = await guild_lang(self.bot, guild.id)

        norm_give = str(give_item or "").strip().lower()
        norm_recv = str(receive_item or "").strip().lower()
        if norm_give not in TET_INGREDIENT_KEYS or (
            norm_recv not in TET_INGREDIENT_KEYS and norm_recv != "mooncoin"
        ):
            raise Problem.from_key("tet.trade.err_invalid_item")
        if give_amount < 1 or receive_amount < 1:
            raise Problem.from_key("tet.trade.err_invalid_amount")
        if user.id == ctx.author.id:
            raise Problem.from_key("tet.trade.err_self")
        if user.bot:
            raise Problem.from_key("tet.trade.err_bot")

        if isinstance(ctx.author, discord.Member):
            await self._validate_trade_account(guild.id, ctx.author, now=now)
        await self._validate_trade_account(guild.id, user, now=now)

        sender_inv = await self.bot.db.get_user_tet_inventory(guild.id, ctx.author.id)
        if sender_inv.ingredients.get(norm_give, 0) < give_amount:
            raise Problem.from_key("tet.trade.err_sender_insufficient")

        assert isinstance(ctx.author, discord.Member)
        typed_give: IngredientKey = norm_give  # type: ignore[assignment]
        typed_recv: TradeReceiveKey = norm_recv  # type: ignore[assignment]
        view = TetTradeView(
            self,
            guild,
            ctx.author,
            user,
            typed_give,
            give_amount,
            typed_recv,
            receive_amount,
            lang=lang,
        )
        sent = await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions(users=[user]),
        )
        view.message = sent

    @hybrid("ECONOMY", aliases=["bep", "tetchef"])
    async def bepbanh(self, ctx: commands.Context[Any]) -> None:
        """Xem Bảng Xếp Hạng Top 10 Đầu Bếp Ngày Tết theo điểm Đầu Bếp."""
        guild = guild_of(ctx)
        await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)
        records = await self.bot.db.list_user_tet_inventories(guild.id)
        caller_inv = await self.bot.db.get_user_tet_inventory(guild.id, ctx.author.id)
        view = build_top_chef_view(
            guild=guild,
            records=records,
            caller_inv=caller_inv,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(TetKitchen(bot))
