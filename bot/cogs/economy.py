from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.animals import Animals
from bot.database.adapter import Transaction
from bot.database.models import CoupleData, UserEconomy
from bot.services.accounts import accounts, card
from bot.services.ledger import MAX_ADMIN_AMOUNT
from bot.services.progression import (
    MAX_BET,
    MIN_BET,
    checked_amount,
    parse_amount,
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
    is_guild_owner,
    member_of,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, api, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t

__all__ = ["MAX_BET", "MIN_BET", "Economy", "parse_amount", "parse_bet_amount", "setup"]

if TYPE_CHECKING:
    from bot.main import Moonys


class Economy(MoonCog):
    @hybrid("ECONOMY", aliases=["b", "tien", "cash", "balance"])
    @app_commands.describe(member="Thành viên cần xem ví (bỏ trống để xem ví của bạn)")
    async def bal(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """Xem số dư MoonCoin và túi đồ của thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        user = member or ctx.author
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
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi thẻ ví MoonCoin")

    async def reward(
        self, ctx: commands.Context, action: Literal["daily", "work", "hunt"]
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        body = await self.bot.ledger.earn(guild.id, ctx.author.id, action)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        card = build_earn_v2_card(guild, ctx.author, action, body, wallet, lang=lang)
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi thẻ nhận thưởng")

    @hybrid("ECONOMY", aliases=["d", "diemdanh"])
    async def daily(self, ctx: commands.Context) -> None:
        """Nhận thưởng điểm danh mỗi ngày UTC và tích chuỗi."""
        await self.reward(ctx, "daily")

    @hybrid("ECONOMY", aliases=["w", "lamviec"])
    async def work(self, ctx: commands.Context) -> None:
        """Làm việc kiếm MoonCoin và thăng cấp bậc nghề nghiệp."""
        await self.reward(ctx, "work")

    @hybrid("ECONOMY", aliases=["hu", "san"])
    async def hunt(self, ctx: commands.Context) -> None:
        """Săn tìm và bán chiến lợi phẩm mặt trăng."""
        await self.bot.cog(Animals).hunt_animals(ctx)

    @hybrid("ECONOMY", aliases=["s", "cuahang"])
    async def shop(self, ctx: commands.Context) -> None:
        """Xem danh sách vật phẩm trong cửa hàng MoonCoin."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        view = ShopV2View(self.bot, guild, ctx.author, wallet.balance, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx, view, action="Gửi cửa hàng MoonCoin"
        )

    @hybrid("ECONOMY", aliases=["mua"])
    @app_commands.choices(
        item=[
            app_commands.Choice(name="💍 Nhẫn cưới (ring)", value="ring"),
            app_commands.Choice(name="🍀 Bùa may mắn (charm)", value="charm"),
            app_commands.Choice(name="🛡️ Khiên bảo vệ (shield)", value="shield"),
            app_commands.Choice(name="🎨 Role màu cá nhân (color)", value="color"),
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
        norm_item = item.strip().lower()
        if norm_item == "color" and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise Problem.from_key("economy.err.hex_color")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if norm_item != "color":
            body = await self.bot.ledger.buy(guild.id, ctx.author.id, norm_item)
        else:
            await acknowledge(ctx)
            async with self.bot.locks.for_key(("color", guild.id, ctx.author.id)):
                body = await self.bot.ledger.buy(guild.id, ctx.author.id, norm_item)
                await self.personal_color(
                    member_of(ctx), discord.Color(int(color.lstrip("#"), 16))
                )
        card = build_buy_receipt_v2_card(guild, ctx.author, body, lang=lang)
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi hóa đơn cửa hàng")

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

    @hybrid("ECONOMY", aliases=["cuop"])
    @app_commands.describe(member="Thành viên bạn muốn thử trộm MoonCoin")
    async def rob(self, ctx: commands.Context, member: discord.Member) -> None:
        """Mạo hiểm trộm MoonCoin từ người chơi khác."""
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        before = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).balance
        body = await self.bot.ledger.rob(guild.id, ctx.author.id, member.id)
        after = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).balance
        if after > before:
            accent = int(V2Palette.SUCCESS)
        elif after < before:
            accent = int(V2Palette.DANGER)
        else:
            accent = int(V2Palette.WARNING)
        card = build_rob_v2_card(
            guild, ctx.author, member, body, accent, lang=lang
        )
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi kết quả cướp MoonCoin")

    @hybrid("ECONOMY", aliases=["cf", "tungxu"])
    @app_commands.describe(bet="Số MoonCoin muốn đặt cược")
    async def coinflip(self, ctx: commands.Context, bet: str, side: str = "") -> None:
        """Tung đồng xu, chọn ngửa hoặc sấp."""
        sides = {"heads": "heads", "h": "heads", "ngua": "heads", "tails": "tails", "t": "tails", "sap": "tails"}
        side = side.lower()
        if side and side not in sides:
            raise Problem.from_key("owo.side")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        games = self.bot.ledger.games
        game = await games.begin(guild.id, ctx.author.id, bet)
        player = discord.utils.escape_markdown(str(ctx.author.display_name))
        try:
            if side:
                msg = await ComponentV2Factory.send_v2(ctx, game_card(player, game.wager, "coinflip", lang, details=["🪙 …"]))
            else:
                view = CoinflipV2View(self.bot, guild, ctx.author, game.wager, game=game, lang=lang)
                await ComponentV2Factory.send_v2(ctx, view)
                return
        except BaseException:
            await games.finish(game, game.wager, played=False)
            raise
        landed = self.bot.ledger.random.choice(("heads", "tails"))
        credit = game.wager * 2 if sides[side] == landed else 0
        await games.finish(game, credit)
        await asyncio.sleep(0.8)
        result = t(lang, "economy.coinflip_side." + landed)
        if msg:
            status, color = result_status(lang, game.wager, credit)
            await msg.edit(view=game_card(player, game.wager, "coinflip", lang, details=[result], status=status, color=color))

    @hybrid("ECONOMY", aliases=["bxh"])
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

    @hybrid(name="setbal")
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Đặt số dư (Set)", value="set"),
            app_commands.Choice(name="Cộng thêm (Add)", value="add"),
            app_commands.Choice(name="Trừ bớt (Remove)", value="remove"),
        ]
    )
    @app_commands.describe(
        user="Thành viên cần điều chỉnh số dư MoonCoin",
        action="Thao tác: Đặt số dư (set), Cộng thêm (add), hoặc Trừ bớt (remove)",
        amount="Số MoonCoin áp dụng (0 - 100,000,000,000)",
    )
    async def setbal(
        self,
        ctx: commands.Context,
        user: discord.Member,
        action: str,
        amount: str,
    ) -> None:
        """Đặt, cộng hoặc trừ số dư MoonCoin của thành viên."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if user.bot:
            raise Problem.from_key("economy.err.human_member")
        lang = await guild_lang(self.bot, guild.id)
        norm_action = str(action).strip().lower()
        if norm_action not in ("set", "add", "remove"):
            raise Problem.from_key("economy.err.setbal_action")
        parsed = checked_amount(amount, MAX_ADMIN_AMOUNT, zero=True)

        previous, delta, new_balance = await self.bot.ledger.adjust_balance(
            guild.id,
            user.id,
            norm_action,  # type: ignore[arg-type]
            parsed,
        )
        delta_text = f"+{delta:,}" if delta > 0 else f"{delta:,}"
        await respond(
            ctx,
            t(lang, "economy.setbal_title"),
            t(
                lang,
                "economy.setbal_body",
                user=user.mention,
                action=t(lang, f"economy.setbal_action.{norm_action}"),
                previous=previous,
                delta=delta_text,
                new_balance=new_balance,
                actor=ctx.author.mention,
            ),
            Tone.SUCCESS,
            lang=lang,
        )


    @hybrid("ECONOMY", aliases=["pay", "chuyentien"])
    async def give(self, ctx: commands.Context, member: discord.Member, amount: str) -> None:
        """Chuyển MoonCoin cho một thành viên."""
        guild = guild_of(ctx)
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        if member.id == ctx.author.id:
            raise Problem.from_key("economy.err.choose_other")
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        value = checked_amount(amount, wallet.balance)
        lang = await guild_lang(self.bot, guild.id)
        view = GiveConfirmationView(self.bot, guild, member_of(ctx), member, value, lang=lang)
        view.interaction = ctx.interaction
        await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())

    @hybrid("ECONOMY")
    async def bank(self, ctx: commands.Context, action: Literal["deposit", "withdraw", "view"] = "view", amount: str = "all") -> None:
        """Xem ngân hàng cá nhân, nạp hoặc rút MoonCoin."""
        def change(user: UserEconomy) -> str:
            if action != "view":
                value = checked_amount(amount, user.balance if action == "deposit" else user.bank)
                delta = value if action == "deposit" else -value
                user.balance -= delta
                user.bank += delta
            return f"👛 {user.balance:,} MC · 🏦 {user.bank:,} MC"

        result = await accounts(self.bot.db, guild_of(ctx).id, (ctx.author.id,), change)
        await card(ctx, "owo.bank", result)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
