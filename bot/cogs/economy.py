from __future__ import annotations

import asyncio
import re
import secrets
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.commands.view import StringView

from bot.cogs.animals import Animals
from bot.database.adapter import Transaction
from bot.database.models import (
    REDEEM_CODE_RE,
    CoupleData,
    UserEconomy,
    normalize_redeem_code,
)
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    apply_xp_gain,
    checked_amount,
    ensure_not_in_debt,
    format_mooncoin_balance,
    is_infinite_keyword,
    move_personal_bank,
    parse_amount,
    parse_give_arguments,
    parse_setbal_inputs,
)
from bot.services.accounts import card, is_give_unlimited_owner
from bot.services.games import resolve_coinflip
from bot.services.ledger import MAX_ADMIN_AMOUNT, consume, normalize_item_key
from bot.services.progression import (
    MAX_BET,
    MAX_ENTRY,
    MIN_BET,
    MIN_ENTRY,
    parse_bet_amount,
)
from bot.ui.economy_v2 import (
    BalanceV2View,
    CoinflipV2View,
    GiveConfirmationView,
    LeaderboardV2View,
    ShopV2View,
    build_buy_receipt_v2_card,
    build_earn_v2_card,
    build_rob_v2_card,
)
from bot.ui.games_v2 import game_card, result_status
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_admin,
    is_owner_equivalent,
    member_of,
    require_bot_admin,
    restriction,
)
from bot.utils.debt_guard import debt_notification_scope, is_user_in_debt
from bot.utils.discord_io import Problem, acknowledge, api, attempt
from bot.utils.i18n import guild_lang, t

__all__ = [
    "MAX_BET",
    "MAX_ENTRY",
    "MIN_BET",
    "MIN_ENTRY",
    "Economy",
    "format_mooncoin_balance",
    "is_give_unlimited_owner",
    "parse_amount",
    "parse_bet_amount",
    "setup",
]

if TYPE_CHECKING:
    from bot.main import Moonys


def _install_order_independent_give(cmd: commands.HybridCommand[Any, ..., Any]) -> None:
    original_parse = cmd._parse_arguments

    async def _wrapped_parse(ctx: commands.Context[Any]) -> None:
        if ctx.interaction is None and ctx.view is not None:
            raw = ctx.view.buffer[ctx.view.index :].strip()
            parts = raw.split(maxsplit=2)
            if len(parts) >= 2:
                target_tok, amount_tok = parse_give_arguments(parts[0], parts[1])
                rest = f" {parts[2]}" if len(parts) > 2 else ""
                reordered = f"{target_tok} {amount_tok}{rest}"
                if reordered != raw:
                    ctx.view = StringView(reordered)
        await original_parse(ctx)

    cmd._parse_arguments = _wrapped_parse  # type: ignore[method-assign]


def _install_order_independent_setbal(cmd: commands.HybridCommand[Any, ..., Any]) -> None:
    original_parse = cmd._parse_arguments

    async def _wrapped_parse(ctx: commands.Context[Any]) -> None:
        if ctx.interaction is None and ctx.view is not None:
            raw = ctx.view.buffer[ctx.view.index :].strip()
            normalized = re.sub(
                r"\b(vô\s+cực|vo\s+cuc)\b",
                "vocuc",
                raw,
                flags=re.IGNORECASE,
            )
            if normalized != raw:
                ctx.view = StringView(normalized)
        await original_parse(ctx)

    cmd._parse_arguments = _wrapped_parse  # type: ignore[method-assign]


class DropView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild_id: int,
        sender_id: int,
        amount: int,
        lang: str,
        token: str,
    ) -> None:
        super().__init__(timeout=60)
        self.bot, self.guild_id, self.sender_id, self.amount, self.lang = (
            bot,
            guild_id,
            sender_id,
            amount,
            lang,
        )
        self.lock = asyncio.Lock()
        self.token = token
        self.finished = False
        self.message: discord.Message | None = None
        self.build(t(lang, "economy.drop_open", amount=amount))

    def build(self, text: str, *, active: bool = True) -> None:
        self.clear_items()
        rows = [discord.ui.ActionRow(DropButton())] if active else []
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "economy.drop_title"),
                sections=[text],
                action_rows=rows,
            )
        )

    async def claim(self, interaction: discord.Interaction) -> None:
        if interaction.user.bot or interaction.user.id == self.sender_id:
            await interaction.response.send_message(
                view=ComponentV2Factory.build_card(
                    title=t(self.lang, "economy.drop_title"),
                    sections=[t(self.lang, "economy.drop_denied")],
                ),
                ephemeral=True,
            )
            return
        reason = await restriction(
            self.bot, interaction.user, interaction.channel, "ECONOMY"
        )
        if reason:
            raise Problem(reason)
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                return
            now = self.bot.ledger.clock()

            async def credit(tx: Transaction) -> bool:
                sender = await tx.get(UserEconomy, self.guild_id, self.sender_id)
                recipient = await tx.get(
                    UserEconomy, self.guild_id, interaction.user.id
                )
                drop = sender.pending_drops.get(self.token)
                if not drop or drop["expires"] <= now:
                    return False
                sender.pending_drops.pop(self.token)
                amt = int(drop["amount"])
                add_wallet_cash(recipient, amt)
                await tx.log_economy_ledger(
                    self.guild_id,
                    interaction.user.id,
                    delta=amt,
                    account="wallet",
                    reason=f"drop_claim:{self.sender_id}",
                    balance_after=recipient.wallet,
                    ts=now,
                )
                await tx.put(sender)
                await tx.put(recipient)
                return True

            claimed = await self.bot.db.mutate(
                self.guild_id, (self.sender_id, interaction.user.id), credit
            )
            if not claimed:
                self.build(t(self.lang, "economy.drop_expired"), active=False)
                await interaction.edit_original_response(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
                return
            self.finished = True
            self.stop()
            self.build(
                t(
                    self.lang,
                    "economy.drop_claimed",
                    user=interaction.user.id,
                    amount=self.amount,
                ),
                active=False,
            )
            await interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

    async def refund(self) -> None:
        async with self.lock:
            if self.finished:
                return
            now = self.bot.ledger.clock()

            async def credit(tx: Transaction) -> None:
                wallet = await tx.get(UserEconomy, self.guild_id, self.sender_id)
                drop = wallet.pending_drops.pop(self.token, None)
                if drop:
                    amt = int(drop["amount"])
                    if drop.get("deducted", 1):
                        add_wallet_cash(wallet, amt)
                        await tx.log_economy_ledger(
                            self.guild_id,
                            self.sender_id,
                            delta=amt,
                            account="wallet",
                            reason="drop_refund",
                            balance_after=wallet.wallet,
                            ts=now,
                        )
                    await tx.put(wallet)

            await self.bot.db.mutate(self.guild_id, (self.sender_id,), credit)
            self.finished = True
            self.build(
                t(self.lang, "economy.drop_refunded", amount=self.amount), active=False
            )

    async def on_timeout(self) -> None:
        await self.refund()
        if self.message:
            await self.message.edit(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )


class DropButton(discord.ui.Button[DropView]):
    def __init__(self) -> None:
        super().__init__(label="💰 Nhặt ngay", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.claim(interaction)


class Economy(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        if isinstance(self.give, commands.HybridCommand):
            _install_order_independent_give(self.give)
        if isinstance(self.setbal, commands.HybridCommand):
            _install_order_independent_setbal(self.setbal)

    async def cog_load(self) -> None:
        self.recover_drops.start()

    async def cog_unload(self) -> None:
        self.recover_drops.cancel()

    @tasks.loop(seconds=15)
    async def recover_drops(self) -> None:
        now = int(self.bot.ledger.clock())
        for guild in self.bot.guilds:
            for row in await self.bot.db.ranked(UserEconomy, guild.id, None):
                if not any(
                    drop.get("expires", 0) <= now
                    for drop in row.get("pending_drops", {}).values()
                ):
                    continue
                uid = int(row["id"])

                async def refund_expired(
                    tx: Transaction, guild_id: int = guild.id, user_id: int = uid
                ) -> None:
                    wallet = await tx.get(UserEconomy, guild_id, user_id)
                    refunded = 0
                    for token, drop in list(wallet.pending_drops.items()):
                        if drop.get("expires", 0) <= now:
                            if drop.get("deducted", 1):
                                refunded += int(drop["amount"])
                            del wallet.pending_drops[token]
                    if refunded > 0:
                        add_wallet_cash(wallet, refunded)
                        await tx.log_economy_ledger(
                            guild_id,
                            user_id,
                            delta=refunded,
                            account="wallet",
                            reason="drop_refund",
                            balance_after=wallet.wallet,
                            ts=now,
                        )
                    await tx.put(wallet)

                await self.bot.db.mutate(guild.id, (uid,), refund_expired)

    @recover_drops.before_loop
    async def before_recover_drops(self) -> None:
        await self.bot.wait_until_ready()

    @hybrid("ECONOMY", aliases=["b", "coin", "money", "tien", "cash", "balance"])
    @app_commands.describe(
        member="Thành viên cần xem ví (bỏ trống để xem ví của bạn)"
    )
    async def bal(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """Xem số dư MoonCoin, ngân hàng và túi đồ của thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        user = member or ctx.author
        is_owner = await is_owner_equivalent(self.bot, guild, user)
        wallet = await self.bot.db.get(UserEconomy, guild.id, user.id)
        couple = (
            await self.bot.db.find(CoupleData, guild.id, wallet.couple)
            if wallet.couple
            else None
        )
        view = BalanceV2View(
            self.bot,
            guild,
            user,
            ctx.author.id,
            wallet,
            couple,
            is_owner=is_owner,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi thẻ ví MoonCoin")

    async def reward(
        self, ctx: commands.Context, action: Literal["daily", "work", "hunt"]
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_booster = getattr(ctx.author, "premium_since", None) is not None
        with debt_notification_scope(
            ctx.channel
            if isinstance(getattr(ctx, "channel", None), discord.abc.Messageable)
            else None
        ):
            body = await self.bot.ledger.earn(
                guild.id, ctx.author.id, action, is_booster=is_booster
            )
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        v2_card = build_earn_v2_card(
            guild, ctx.author, action, body, wallet, lang=lang
        )
        if action in {"daily", "work"} and (
            wallet.infinite_balance or wallet.wallet >= 0
        ):
            kitchen_cog = self.bot.get_cog("TetKitchen")
            if kitchen_cog is not None and hasattr(
                kitchen_cog, "maybe_drop_activity_ingredient"
            ):
                dropped = await kitchen_cog.maybe_drop_activity_ingredient(
                    guild.id, ctx.author.id
                )
                if dropped and v2_card.children:
                    from bot.ui.tet_kitchen_v2 import ingredient_label

                    container = v2_card.children[0]
                    if isinstance(container, discord.ui.Container):
                        container.add_item(
                            discord.ui.TextDisplay(
                                t(
                                    lang,
                                    "tet.kitchen.activity_drop_line",
                                    item=ingredient_label(dropped, lang),
                                )
                            )
                        )
        await ComponentV2Factory.send_v2(ctx, v2_card, action="Gửi thẻ nhận thưởng")

    @hybrid("ECONOMY", aliases=["d", "diemdanh"])
    async def daily(self, ctx: commands.Context) -> None:
        """Nhận thưởng điểm danh mỗi ngày theo giờ Việt Nam (UTC+7) và tích chuỗi."""
        await self.reward(ctx, "daily")

    @hybrid("ECONOMY", aliases=["w", "lamviec"])
    async def work(self, ctx: commands.Context) -> None:
        """Làm việc kiếm MoonCoin và thăng cấp bậc nghề nghiệp."""
        await self.reward(ctx, "work")

    @hybrid("ECONOMY", aliases=["hu", "san"])
    async def hunt(self, ctx: commands.Context) -> None:
        """Săn thú thủ công (-5 MoonCoin, 5% rơi Lootbox)."""
        await self.bot.cog(Animals).hunt_animals(ctx)

    @hybrid("ECONOMY", aliases=["giftcode", "nhapcode", "code"])
    @app_commands.describe(code="Mã giftcode muốn nhập (vd: MOONYS2027)")
    async def redeem(self, ctx: commands.Context[Any], code: str) -> None:
        """Nhập mã giftcode để nhận thưởng MoonCoin, EXP hoặc Bông Tuyết."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None
        norm_code = normalize_redeem_code(code)

        async def _reject(key: str, *, danger: bool = False, **fmt: Any) -> None:
            card_view = ComponentV2Factory.build_card(
                title=t(lang, "redeem.title"),
                emoji="🚫" if danger else "⚠️",
                sections=[t(lang, key, **fmt)],
                accent_color=V2Palette.DANGER if danger else V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                card_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Từ chối nhập giftcode",
            )

        if not REDEEM_CODE_RE.fullmatch(norm_code):
            await _reject("redeem.err.not_found", code=norm_code or code)
            return

        notify_ch = (
            ctx.channel
            if isinstance(getattr(ctx, "channel", None), discord.abc.Messageable)
            else None
        )
        now = float(self.bot.ledger.clock())
        with debt_notification_scope(notify_ch):
            status, record, wallet, _cleared = await self.bot.db.redeem_code_atomic(
                guild.id, norm_code, ctx.author.id, now=now
            )

        if status == "not_found" or record is None:
            await _reject("redeem.err.not_found", code=norm_code)
            return
        if status == "expired":
            await _reject("redeem.err.expired", danger=True, code=record.code)
            return
        if status == "already_claimed":
            await _reject("redeem.err.already_claimed", code=record.code)
            return
        if status == "exhausted":
            await _reject("redeem.err.exhausted", danger=True, code=record.code)
            return

        reward_lines: list[str] = []
        if record.mooncoin > 0:
            reward_lines.append(f"• 🪙 **+{record.mooncoin:,} MoonCoin**")
        if record.xp > 0:
            reward_lines.append(f"• ✨ **+{record.xp:,} EXP**")
        if record.snowflakes > 0:
            reward_lines.append(f"• ❄️ **+{record.snowflakes:,} Bông Tuyết**")
        rewards_block = "\n".join(reward_lines)

        note_line = (
            f"\n📝 **{t(lang, 'redeem.note_label')}:** {discord.utils.escape_mentions(record.note)}"
            if record.note
            else ""
        )
        balance_text = format_mooncoin_balance(
            wallet.wallet if wallet is not None else 0,
            wallet.infinite_balance if wallet is not None else False,
        )
        if record.max_uses <= 0:
            remaining_text = t(lang, "admin.code.unlimited_uses")
        else:
            remaining = max(0, record.max_uses - record.used_count)
            remaining_text = f"{remaining:,}/{record.max_uses:,}"
        success_body = t(
            lang,
            "redeem.success_body",
            code=record.code,
            note_line=note_line,
            rewards=rewards_block,
            balance=balance_text,
            remaining_text=remaining_text,
        )
        success_view = ComponentV2Factory.build_card(
            title=t(lang, "redeem.success_title"),
            sections=[success_body],
            accent_color=V2Palette.SUCCESS,
            footer_text=ctx.author.display_name,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            success_view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi kết quả nhập giftcode thành công",
        )
        events_cog = self.bot.get_cog("TetEvents")
        if events_cog is not None and hasattr(events_cog, "process_arg_redeem"):
            is_arg, arg_rank, arg_bonus = await events_cog.process_arg_redeem(
                guild, ctx.author, norm_code
            )
            if is_arg and arg_bonus > 0:
                if arg_rank == 1:
                    arg_title = "🎆 ĐỒNG HỒ GIAO THỪA ĐÃ ĐƯỢC GIẢI CỨU!"
                    arg_body = (
                        f"🏆 Anh hùng đầu tiên <@{ctx.author.id}> đã giải mã thành công mật mã ARG!\n"
                        f"💰 Phần thưởng: **+{arg_bonus:,} MoonCoin** + Role **Người Cứu Giao Thừa** + Giải thưởng Nitro!"
                    )
                else:
                    arg_title = f"🎖️ ĐỘI ĐẶC NHIỆM GIẢI CỨU GIAO THỪA (#{arg_rank}/10)"
                    arg_body = (
                        f"🕵️ Đặc vụ <@{ctx.author.id}> đã về đích ở vị trí **#{arg_rank}/10**!\n"
                        f"💰 Phần thưởng: **+{arg_bonus:,} MoonCoin**!"
                    )
                arg_card = ComponentV2Factory.build_card(
                    title=arg_title,
                    sections=[arg_body],
                    accent_color=V2Palette.TET_GOLD,
                )
                await ctx.channel.send(view=arg_card)

    @hybrid("ECONOMY", aliases=["s", "cuahang"])
    async def shop(self, ctx: commands.Context) -> None:
        """Xem danh sách vật phẩm trong cửa hàng MoonCoin."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        view = ShopV2View(
            self.bot,
            guild,
            ctx.author,
            wallet.wallet,
            infinite=bool(wallet.infinite_balance or is_owner),
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi cửa hàng MoonCoin")

    @hybrid("ECONOMY", aliases=["mua"])
    @app_commands.choices(
        item=[
            app_commands.Choice(name="💍 Nhẫn cưới cơ bản (ring)", value="ring"),
            app_commands.Choice(name="🥈 Nhẫn bạc (silver_ring)", value="silver_ring"),
            app_commands.Choice(name="🥇 Nhẫn vàng (gold_ring)", value="gold_ring"),
            app_commands.Choice(
                name="💎 Nhẫn kim cương (diamond_ring)", value="diamond_ring"
            ),
            app_commands.Choice(name="🍀 Bùa may mắn (charm)", value="charm"),
            app_commands.Choice(name="🛡️ Khiên bảo vệ (shield)", value="shield"),
            app_commands.Choice(name="✨ Bình EXP (xp_booster)", value="xp_booster"),
            app_commands.Choice(
                name="🎁 Hộp bí ẩn (mystery_box)", value="mystery_box"
            ),
            app_commands.Choice(name="📦 Hộp thú (lootbox)", value="lootbox"),
            app_commands.Choice(
                name="🧰 Hộp vũ khí (weapon_crate)", value="weapon_crate"
            ),
            app_commands.Choice(name="🎨 Role màu cá nhân (color)", value="color"),
            app_commands.Choice(
                name="📡 Playground Pass 30 ngày (playground · 20M MC)", value="playground"
            ),
        ]
    )
    @app_commands.describe(
        item="Vật phẩm muốn mua trong cửa hàng",
        color="Mã màu hex 6 ký tự khi mua role màu cá nhân (VD: 8F83FF)",
    )
    async def buy(
        self,
        ctx: commands.Context,
        item: str,
        color: str = "8F83FF",
    ) -> None:
        """Mua vật phẩm cửa hàng (nhập mã hex 6 ký tự cho role màu cá nhân)."""
        norm_item = normalize_item_key(item)
        if norm_item in ("playground", "pg", "pgpass", "silozone", "silo", "silopass", "sz"):
            from bot.cogs.silo_zone import (
                SILO_DEFAULT_OWNER_ID,
                SiloZonePassView,
                get_silo_subscription_doc,
                purchase_silo_zone_pass,
            )

            guild = guild_of(ctx)
            lang = await guild_lang(self.bot, guild.id)
            is_owner = (
                ctx.author.id == SILO_DEFAULT_OWNER_ID
                or await is_owner_equivalent(self.bot, guild, ctx.author)
            )
            brand = "Silo Zone" if is_owner else "Playground"
            await acknowledge(ctx)
            receipt = await purchase_silo_zone_pass(
                self.bot,
                guild_id=guild.id,
                user_id=ctx.author.id,
                months=1,
                free_owner=is_owner,
            )
            ts = int(receipt["expires_at"].timestamp())
            sub_doc = await get_silo_subscription_doc(self.bot, ctx.author.id)
            view = SiloZonePassView(
                self.bot,
                guild,
                ctx.author,
                int(receipt["wallet_after"]),
                bool(receipt["infinite_balance"]),
                sub_doc,
                is_owner=is_owner,
                notice=(
                    f"✅ **Đã mua +1 tháng {brand} Pass!** "
                    f"Trừ `{receipt['cost']:,} MC` • Hạn mới: **<t:{ts}:F>**."
                ),
                lang=lang,
            )
            await ComponentV2Factory.send_v2(ctx, view, action=f"Gửi hóa đơn {brand} Pass")
            return
        if norm_item == "color" and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise Problem.from_key("economy.err.hex_color")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        if norm_item != "color":
            body = await self.bot.ledger.buy(
                guild.id, ctx.author.id, norm_item, free_owner=is_owner
            )
        else:
            await acknowledge(ctx)
            async with self.bot.locks.for_key(("color", guild.id, ctx.author.id)):
                body = await self.bot.ledger.buy(
                    guild.id, ctx.author.id, norm_item, free_owner=is_owner
                )
                await self.personal_color(
                    member_of(ctx), discord.Color(int(color.lstrip("#"), 16))
                )
        v2_card = build_buy_receipt_v2_card(guild, ctx.author, body, lang=lang)
        await ComponentV2Factory.send_v2(ctx, v2_card, action="Gửi hóa đơn cửa hàng")

    async def personal_color(
        self, member: discord.Member, color: discord.Color
    ) -> None:
        guild = member.guild
        wallet = await self.bot.db.get(UserEconomy, guild.id, member.id)
        role = guild.get_role(wallet.color_role)
        if role:
            if role.permissions.value or not role.is_assignable() or role.managed:
                raise Problem.from_key("economy.err.color_role_changed")
            await api(
                "Đổi màu role cá nhân", role.edit(color=color, reason="Cửa hàng Moonys")
            )
        else:
            role = await api(
                "Tạo role màu cá nhân",
                guild.create_role(
                    name=f"Moon • {member.id}",
                    color=color,
                    permissions=discord.Permissions.none(),
                    reason="Cửa hàng Moonys",
                ),
            )

            async def remember(tx: Transaction) -> None:
                account = await tx.get(UserEconomy, guild.id, member.id)
                account.color_role = role.id
                await tx.put(account)

            await self.bot.db.mutate(guild.id, (member.id,), remember)
        await api(
            "Gán role màu cá nhân", member.add_roles(role, reason="Cửa hàng Moonys")
        )

    @hybrid("ECONOMY", name="econinv", with_app_command=False, hidden=True)
    async def inv(self, ctx: commands.Context) -> None:
        """Xem vật phẩm, hộp và mảnh vũ khí trong túi đồ."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        if is_owner:
            from bot.services.ledger import CATALOG

            lines = [
                f"{t(lang, 'economy.item_name.' + name)} (`{name}`) × ∞"
                for name in CATALOG
                if name not in {"lootbox", "weapon_crate"}
            ]
            lines.extend(
                [
                    f"{t(lang, 'economy.item_name.lootbox')} (`lootbox`) × ∞",
                    f"{t(lang, 'economy.item_name.weapon_crate')} (`weapon_crate`) × ∞",
                    f"{t(lang, 'economy.item_name.weapon_shards')} (`weapon_shards`) × ∞",
                    "✨ Essence (`essence`) × ∞",
                ]
            )
        else:
            lines = [
                f"{t(lang, 'economy.item_name.' + name)} (`{name}`) × {amount:,}"
                for name, amount in sorted(wallet.inventory.items())
                if amount > 0
            ]
            if wallet.lootboxes > 0:
                lines.append(
                    f"{t(lang, 'economy.item_name.lootbox')} (`lootbox`) × {wallet.lootboxes:,}"
                )
            if wallet.weapon_crates > 0:
                lines.append(
                    f"{t(lang, 'economy.item_name.weapon_crate')} (`weapon_crate`) × {wallet.weapon_crates:,}"
                )
            if wallet.weapon_shards > 0:
                lines.append(
                    f"{t(lang, 'economy.item_name.weapon_shards')} (`weapon_shards`) × {wallet.weapon_shards:,}"
                )
            if wallet.essence > 0:
                lines.append(f"✨ Essence (`essence`) × {wallet.essence:,}")
        await card(
            ctx,
            "economy.bal.inventory_header",
            "\n".join(lines) or t(lang, "economy.inventory_empty"),
        )

    @hybrid("ECONOMY", name="econuse", with_app_command=False, hidden=True)
    async def use(self, ctx: commands.Context, item: str) -> None:
        """Sử dụng bình EXP, hộp bí ẩn hoặc hộp OwO trong túi đồ."""
        norm = normalize_item_key(item)
        if norm == "lootbox":
            await self.bot.cog(Animals).open_boxes(ctx, "1", False)
            return
        if norm == "weapon_crate":
            await self.bot.cog(Animals).open_boxes(ctx, "1", True)
            return
        if norm not in {"xp_booster", "mystery_box"}:
            raise Problem.from_key("economy.err.choose_item")

        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        now = self.bot.ledger.clock()

        if norm == "xp_booster":
            async def use_booster(tx: Transaction) -> None:
                wallet = await tx.get(UserEconomy, guild.id, ctx.author.id)
                if not is_owner:
                    consume(wallet, "xp_booster")
                await apply_xp_gain(
                    tx,
                    wallet,
                    100,
                    now=now,
                    clamp_daily=True,
                    preserve_first_chat=True,
                )
                await tx.put(wallet)

            await self.bot.db.mutate(guild.id, (ctx.author.id,), use_booster)
            await card(
                ctx, "economy.item_name.xp_booster", t(lang, "economy.boost_used")
            )
            return

        rng = self.bot.ledger.random

        async def open_box(tx: Transaction) -> tuple[int, int, str, int]:
            wallet = await tx.get(UserEconomy, guild.id, ctx.author.id)
            if not is_owner:
                consume(wallet, "mystery_box")
            jackpot = rng.randrange(100) < 20
            coins = rng.randint(900, 1500) if jackpot else rng.randint(250, 750)
            xp_gain = 60 if jackpot else 35
            bonus_item = ""
            if jackpot:
                bonus_item = "charm" if not wallet.inventory.get("charm") else "shield"
                wallet.inventory[bonus_item] = wallet.inventory.get(bonus_item, 0) + 1
            add_wallet_cash(wallet, coins)
            await tx.log_economy_ledger(
                guild.id,
                ctx.author.id,
                delta=coins,
                account="wallet",
                reason="mystery_box",
                balance_after=wallet.wallet,
                ts=now,
            )
            await apply_xp_gain(
                tx,
                wallet,
                xp_gain,
                now=now,
                clamp_daily=True,
                preserve_first_chat=True,
            )
            await tx.put(wallet)
            return coins, xp_gain, bonus_item, wallet.wallet

        coins, xp_gain, bonus_item, new_balance = await self.bot.db.mutate(
            guild.id, (ctx.author.id,), open_box
        )
        bonus_line = (
            t(
                lang,
                "economy.mystery_box_bonus",
                item=t(lang, f"economy.item_name.{bonus_item}"),
            )
            if bonus_item
            else ""
        )
        await card(
            ctx,
            "economy.item_name.mystery_box",
            t(
                lang,
                "economy.mystery_box_used",
                coins=coins,
                xp=xp_gain,
                bonus=bonus_line,
                balance=new_balance,
            ),
        )

    @hybrid("ECONOMY", aliases=["cuop"])
    @app_commands.describe(member="Thành viên bạn muốn thử trộm MoonCoin")
    async def rob(self, ctx: commands.Context, member: discord.Member) -> None:
        """Mạo hiểm trộm MoonCoin từ người chơi khác."""
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        before = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).wallet
        body = await self.bot.ledger.rob(guild.id, ctx.author.id, member.id)
        after = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).wallet
        if after > before:
            accent = int(V2Palette.SUCCESS)
        elif after < before:
            accent = int(V2Palette.DANGER)
        else:
            accent = int(V2Palette.WARNING)
        v2_card = build_rob_v2_card(
            guild, ctx.author, member, body, accent, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx, v2_card, action="Gửi kết quả cướp MoonCoin"
        )

    @hybrid("ECONOMY", aliases=["cf", "tungxu"])
    @app_commands.describe(
        bet="Số MoonCoin muốn đặt (50 - 100,000, all, half, 1.5k)",
        side="Mặt đồng xu: heads/h/ngua hoặc tails/t/sap (mặc định heads)",
    )
    async def coinflip(
        self, ctx: commands.Context, bet: str, side: str = "heads"
    ) -> None:
        """Tung đồng xu (50..100,000 MoonCoin, mặc định heads, thắng nhận 1.95x)."""
        sides: dict[str, Literal["heads", "tails"]] = {
            "heads": "heads",
            "h": "heads",
            "head": "heads",
            "ngua": "heads",
            "ngửa": "heads",
            "tails": "tails",
            "t": "tails",
            "tail": "tails",
            "sap": "tails",
            "sấp": "tails",
        }
        normalized_side = (side or "heads").strip().lower()
        interactive_mode = normalized_side in {"pick", "interactive", "select"}
        if not interactive_mode and normalized_side not in sides:
            raise Problem.from_key("owo.side")

        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        games = self.bot.ledger.games
        game = await games.begin(
            guild.id,
            ctx.author.id,
            bet,
            min_entry=ECON.COINFLIP_MIN_ENTRY,
            kind="coinflip",
        )
        player = discord.utils.escape_markdown(str(ctx.author.display_name))
        settled = False
        final_credit = 0
        try:
            if interactive_mode:
                view = CoinflipV2View(
                    self.bot, guild, ctx.author, game.wager, game=game, lang=lang
                )
                view.interaction = ctx.interaction
                await ComponentV2Factory.send_v2(
                    ctx, view, allowed_mentions=discord.AllowedMentions.none()
                )
                return

            msg = await ComponentV2Factory.send_v2(
                ctx,
                game_card(player, game.wager, "coinflip", lang, details=["🪙 …"]),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await asyncio.sleep(0.8)
            landed, raw_credit = resolve_coinflip(
                self.bot.ledger.random, sides[normalized_side], game.wager
            )
            final_credit = await games.finish(game, raw_credit)
            settled = True
        except BaseException:
            if not settled:
                await games.finish(game, game.wager, played=False)
            raise
        result = t(lang, "economy.coinflip_side." + landed)
        if msg:
            status, color = result_status(lang, game.wager, final_credit)
            await attempt(
                "Hiển thị kết quả tung đồng xu",
                msg.edit(
                    view=game_card(
                        player,
                        game.wager,
                        "coinflip",
                        lang,
                        details=[result],
                        status=status,
                        color=color,
                    )
                ),
            )

    @hybrid("ECONOMY", aliases=["bxh"], with_app_command=False)
    async def leaderboard(self, ctx: commands.Context) -> None:
        """Xem bảng xếp hạng giàu nhất và cặp đôi nhiều điểm yêu nhất."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        rows, caller_rank, caller_value = await self.bot.ledger.ranking_data(
            guild.id, False, caller_id=ctx.author.id
        )
        view = LeaderboardV2View(
            self.bot,
            guild,
            ctx.author.id,
            couples=False,
            rows=rows,
            caller_rank=caller_rank,
            caller_value=caller_value,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, action="Gửi bảng xếp hạng MoonCoin"
        )

    async def _send_setbal_guard_card(
        self,
        ctx: commands.Context[Any],
        guild: discord.Guild,
        *,
        title: str,
        emoji: str,
        body: str,
        accent_color: int,
        lang: str,
        action: str,
    ) -> None:
        card_view = ComponentV2Factory.build_card(
            title=title,
            emoji=emoji,
            sections=[body],
            accent_color=accent_color,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            card_view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
            action=action,
        )

    async def _dispatch_setbal_audit(
        self,
        guild: discord.Guild,
        *,
        actor: discord.abc.User,
        target: discord.Member,
        action: str,
        previous_text: str,
        new_text: str,
        prev_wallet: int,
        prev_inf: bool,
        new_wallet: int,
        new_inf: bool,
        lang: str,
    ) -> None:
        cfg = await self.bot.db.config(guild.id)
        log_channel_id = cfg.security_log_channel_id
        if not log_channel_id:
            return
        log_channel = guild.get_channel(log_channel_id)
        if not isinstance(log_channel, discord.abc.Messageable):
            return
        in_debt = not new_inf and new_wallet < 0
        cleared_debt = not prev_inf and prev_wallet < 0 and (new_inf or new_wallet >= 0)
        if in_debt:
            debt_status = t(lang, "economy.setbal_audit_debt_locked")
            accent = V2Palette.WARNING
        elif cleared_debt:
            debt_status = t(lang, "economy.setbal_audit_debt_cleared")
            accent = V2Palette.SUCCESS
        else:
            debt_status = t(lang, "economy.setbal_audit_debt_none")
            accent = V2Palette.BRAND
        audit_card = ComponentV2Factory.build_card(
            title=t(lang, "economy.setbal_audit_title"),
            emoji="🧾",
            sections=[
                t(
                    lang,
                    "economy.setbal_audit_body",
                    actor=actor.mention,
                    target=target.mention,
                    action=t(lang, f"economy.setbal_action.{action}"),
                    previous=previous_text,
                    new_balance=new_text,
                    debt_status=debt_status,
                )
            ],
            accent_color=accent,
            brand=guild.name,
            lang=lang,
        )
        await attempt(
            "Gửi nhật ký kiểm toán /setbal",
            log_channel.send(
                view=audit_card,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )

    @hybrid(name="setbal")
    @is_bot_admin()
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Đặt mới (set)", value="set"),
            app_commands.Choice(name="Cộng thêm (add)", value="add"),
            app_commands.Choice(name="Trừ / Ghi nợ (remove)", value="remove"),
        ]
    )
    @app_commands.describe(
        member="Thành viên cần điều chỉnh số dư MoonCoin",
        amount="Số MoonCoin (vd: 5000, 50k, -5000, inf / vô cực - chỉ Owner)",
        action="Thao tác: Đặt mới (set), Cộng thêm (add), hoặc Trừ / Ghi nợ (remove)",
    )
    async def setbal(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
        amount: str,
        action: str = "set",
    ) -> None:
        """Đặt, cộng, trừ/ghi nợ MoonCoin cho thành viên (Owner có thêm chế độ Vô Cực)."""
        guild = guild_of(ctx)
        await require_bot_admin(self.bot, ctx.author, guild)
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        lang = await guild_lang(self.bot, guild.id)
        norm_action, is_inf, parsed_val = parse_setbal_inputs(
            amount, action, max_amount=MAX_ADMIN_AMOUNT
        )
        caller_is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)

        if not caller_is_owner:
            if is_inf:
                await self._send_setbal_guard_card(
                    ctx,
                    guild,
                    title=t(lang, "economy.setbal_inf_owner_only_title"),
                    emoji="⚠️",
                    body=t(lang, "economy.err.setbal_inf_owner_only"),
                    accent_color=V2Palette.WARNING,
                    lang=lang,
                    action="Chặn Bot Admin cấp tiền vô cực",
                )
                return
            if await is_owner_equivalent(self.bot, guild, member):
                await self._send_setbal_guard_card(
                    ctx,
                    guild,
                    title=t(lang, "economy.setbal_denied_title"),
                    emoji="❌",
                    body=t(lang, "economy.err.setbal_target_owner"),
                    accent_color=V2Palette.DANGER,
                    lang=lang,
                    action="Chặn Bot Admin chỉnh số dư Owner",
                )
                return
            target_wallet = await self.bot.db.get(UserEconomy, guild.id, member.id)
            if target_wallet.infinite_balance:
                await self._send_setbal_guard_card(
                    ctx,
                    guild,
                    title=t(lang, "economy.setbal_denied_title"),
                    emoji="❌",
                    body=t(lang, "economy.err.setbal_target_infinite"),
                    accent_color=V2Palette.DANGER,
                    lang=lang,
                    action="Chặn Bot Admin chỉnh tài khoản vô cực",
                )
                return

        if is_inf and norm_action == "remove":
            await self._send_setbal_guard_card(
                ctx,
                guild,
                title=t(lang, "economy.setbal_warn_title"),
                emoji="⚠️",
                body=t(
                    lang,
                    "economy.err.setbal_remove_inf",
                    user=member.mention,
                ),
                accent_color=V2Palette.WARNING,
                lang=lang,
                action="Gửi cảnh báo gỡ trạng thái vô cực",
            )
            return

        with debt_notification_scope(ctx.channel):
            prev_wallet, prev_inf, new_wallet, new_inf = (
                await self.bot.ledger.adjust_balance_state(
                    guild.id,
                    member.id,
                    norm_action,
                    is_inf=is_inf,
                    amount=parsed_val,
                )
            )
        previous_text = format_mooncoin_balance(prev_wallet, prev_inf)
        new_text = format_mooncoin_balance(new_wallet, new_inf)
        if new_inf:
            delta_text = "∞ (Vô Cực)"
        elif prev_inf:
            delta_text = f"∞ → {new_wallet:,} MC"
        else:
            diff = new_wallet - prev_wallet
            delta_text = f"+{diff:,} MC" if diff > 0 else f"{diff:,} MC"

        in_debt = not new_inf and new_wallet < 0
        v2_card = ComponentV2Factory.build_card(
            title=t(
                lang,
                "economy.setbal_debt_title" if in_debt else "economy.setbal_title",
            ),
            emoji="🔴" if in_debt else "🪙",
            sections=[
                t(
                    lang,
                    "economy.setbal_body",
                    user=member.mention,
                    action=t(lang, f"economy.setbal_action.{norm_action}"),
                    previous=previous_text,
                    delta=delta_text,
                    new_balance=new_text,
                    actor=ctx.author.mention,
                )
            ],
            accent_color=V2Palette.WARNING if in_debt else V2Palette.SUCCESS,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            v2_card,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi kết quả điều chỉnh số dư",
        )
        await self._dispatch_setbal_audit(
            guild,
            actor=ctx.author,
            target=member,
            action=norm_action,
            previous_text=previous_text,
            new_text=new_text,
            prev_wallet=prev_wallet,
            prev_inf=prev_inf,
            new_wallet=new_wallet,
            new_inf=new_inf,
            lang=lang,
        )

    @hybrid("ECONOMY", aliases=["pay", "chuyentien"], with_app_command=False)
    @app_commands.describe(
        member="Thành viên nhận MoonCoin",
        amount="Số MoonCoin muốn chuyển (vd: 5k, 10,000, all, half)",
    )
    async def give(
        self,
        ctx: commands.Context,
        member: discord.Member,
        amount: str,
    ) -> None:
        """Chuyển MoonCoin cho một thành viên (hỗ trợ cả mgive @user 5k và mgive 5k @user)."""
        if isinstance(member, str) and isinstance(amount, discord.Member):  # type: ignore[unreachable]
            member, amount = amount, member  # type: ignore[unreachable]
        guild = guild_of(ctx)
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        if member.id == ctx.author.id:
            raise Problem.from_key("economy.err.choose_other")
        if is_infinite_keyword(amount):
            raise Problem.from_key("economy.err.give_no_inf")
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        ensure_not_in_debt(wallet)
        lang = await guild_lang(self.bot, guild.id)
        receiver_wallet = await self.bot.db.get(UserEconomy, guild.id, member.id)
        if is_user_in_debt(receiver_wallet):
            blocked_card = ComponentV2Factory.build_card(
                title=t(lang, "owo.give"),
                emoji="🚫",
                sections=[
                    t(
                        lang,
                        "economy.err.receiver_in_debt",
                        user_id=member.id,
                        debt=format_mooncoin_balance(receiver_wallet.wallet, False),
                    )
                ],
                accent_color=V2Palette.DANGER,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                blocked_card,
                private=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Chặn chuyển tiền cho người đang nợ",
            )
            return
        sender_is_owner = await is_give_unlimited_owner(
            self.bot, guild, ctx.author.id
        )
        owner_unlimited = sender_is_owner or await is_give_unlimited_owner(
            self.bot, guild, member.id
        )
        if wallet.infinite_balance or sender_is_owner:
            if str(amount).strip().lower() in {"all", "max", "half"}:
                raise Problem.from_key("economy.err.give_inf_specify_amount")
            cap = None if owner_unlimited else 1_000_000_000
            value = checked_amount(amount, cap)
        else:
            cap = (
                wallet.wallet
                if owner_unlimited
                else min(wallet.wallet, 1_000_000_000)
            )
            value = checked_amount(amount, cap)
        view = GiveConfirmationView(
            self.bot, guild, member_of(ctx), member, value, lang=lang
        )
        view.interaction = ctx.interaction
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    @hybrid("ECONOMY", with_app_command=False)
    async def drop(self, ctx: commands.Context, amount: str) -> None:
        """Thả MoonCoin cho người khác nhặt trong 60 giây."""
        if is_infinite_keyword(amount):
            raise Problem.from_key("owo.amount")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        token = secrets.token_hex(12)
        now = int(self.bot.ledger.clock())

        async def debit(tx: Transaction) -> int:
            wallet = await tx.get(UserEconomy, guild.id, ctx.author.id)
            ensure_not_in_debt(wallet)
            if wallet.infinite_balance:
                if str(amount).strip().lower() in {"all", "max", "half"}:
                    raise Problem.from_key("economy.err.give_inf_specify_amount")
                value = checked_amount(amount, 1_000_000_000)
                wallet.pending_drops[token] = {
                    "amount": value,
                    "expires": now + 60,
                    "deducted": 0,
                }
            else:
                value = checked_amount(amount, wallet.wallet)
                add_wallet_cash(wallet, -value)
                wallet.pending_drops[token] = {
                    "amount": value,
                    "expires": now + 60,
                    "deducted": 1,
                }
                await tx.log_economy_ledger(
                    guild.id,
                    ctx.author.id,
                    delta=-value,
                    account="wallet",
                    reason="drop_hold",
                    balance_after=wallet.wallet,
                    ts=now,
                )
            await tx.put(wallet)
            return value

        value = await self.bot.db.mutate(guild.id, (ctx.author.id,), debit)
        view = DropView(self.bot, guild.id, ctx.author.id, value, lang, token)
        try:
            view.message = await ComponentV2Factory.send_v2(
                ctx, view, allowed_mentions=discord.AllowedMentions.none()
            )
            if view.message is None:
                await view.refund()
                view.stop()
        except Exception:
            await view.refund()
            raise

    @hybrid("ECONOMY", with_app_command=False)
    async def bank(
        self,
        ctx: commands.Context,
        action: Literal["deposit", "withdraw", "view"] = "view",
        amount: str = "all",
    ) -> None:
        """Xem ngân hàng cá nhân, nạp hoặc rút MoonCoin."""
        await self._bank(ctx, action, amount)

    async def _bank(
        self,
        ctx: commands.Context,
        action: Literal["deposit", "withdraw", "view"],
        amount: str,
    ) -> None:
        guild = guild_of(ctx)
        now = self.bot.ledger.clock()
        if action == "view":
            user = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        else:
            _, user = await self.bot.db.mutate(
                guild.id,
                (ctx.author.id,),
                lambda tx: move_personal_bank(
                    tx, guild.id, ctx.author.id, action, amount, now=now
                ),
            )
        await card(
            ctx,
            "owo.bank",
            f"👛 {format_mooncoin_balance(user.wallet, user.infinite_balance)} · 🏦 {user.bank:,} MC",
        )

    @commands.command(name="dep", extras={"category": "ECONOMY"})
    async def deposit(self, ctx: commands.Context, amount: str) -> None:
        """Nạp MoonCoin vào ngân hàng cá nhân."""
        await self._bank(ctx, "deposit", amount)

    @commands.command(name="with", extras={"category": "ECONOMY"})
    async def withdraw(self, ctx: commands.Context, amount: str) -> None:
        """Rút MoonCoin từ ngân hàng cá nhân."""
        await self._bank(ctx, "withdraw", amount)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
