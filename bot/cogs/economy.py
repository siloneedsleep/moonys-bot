from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

MIN_BET = 50
MAX_BET = 250000


def parse_bet_amount(raw: str, wallet: int, bank: int = 0, *, bank_bet: bool = False) -> int:
    raw = str(raw).strip().lower()
    if raw in ("all", "max"):
        amount = wallet
    elif raw == "half":
        amount = wallet // 2
    else:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", raw)
        if not m:
            raise ValueError("invalid bet amount")
        num = float(m.group(1))
        suffix = m.group(2)
        if suffix == "k":
            num *= 1000
        elif suffix == "m":
            num *= 1000000
        amount = int(num)
    if bank_bet:
        raise ValueError("bank bet not allowed")
    if amount < MIN_BET:
        raise ValueError(f"min bet {MIN_BET}")
    if amount > MAX_BET:
        raise ValueError(f"max bet {MAX_BET}")
    if amount > wallet:
        raise ValueError("insufficient funds")
    return amount

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import CoupleData, UserEconomy
from bot.services.ledger import MAX_ADMIN_AMOUNT, amount_ok
from bot.ui.economy_v2 import (
    BalanceV2View,
    CoinflipV2View,
    LeaderboardV2View,
    ShopV2View,
    build_buy_receipt_v2_card,
    build_earn_v2_card,
    build_rob_v2_card,
)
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
        await self.reward(ctx, "hunt")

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

            await self.bot.db.run(remember)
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
    async def coinflip(self, ctx: commands.Context, bet: int) -> None:
        """Đặt cược MoonCoin và chọn mặt đồng xu."""
        amount_ok(bet)
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        view = CoinflipV2View(self.bot, guild, ctx.author, bet, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx, view, action="Gửi trò chơi tung đồng xu"
        )

    @hybrid("ECONOMY", aliases=["lb", "top", "bxh"])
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
        action: Literal["set", "add", "remove"],
        amount: app_commands.Range[int, 0, MAX_ADMIN_AMOUNT],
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

        previous, delta, new_balance = await self.bot.ledger.adjust_balance(
            guild.id,
            user.id,
            norm_action,  # type: ignore[arg-type]
            amount,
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


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
