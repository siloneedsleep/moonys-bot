from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import UserEconomy
from bot.services.ledger import has_any_wedding_ring
from bot.ui.marriage_v2 import (
    DivorceV2View,
    HomeV2View,
    ProposalV2View,
    build_couple_bank_v2_card,
    build_marriage_certificate_file,
    load_couple_for_user,
)
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang

if TYPE_CHECKING:
    from bot.main import Moonys


class Marriage(MoonCog):
    @hybrid("MARRIAGE", aliases=["cuoi", "kethon"])
    @app_commands.describe(member="Thành viên bạn muốn gửi lời cầu hôn")
    async def marry(self, ctx: commands.Context, member: discord.Member) -> None:
        """Gửi lời cầu hôn bằng nhẫn cưới."""
        if member == ctx.author or member.bot:
            raise Problem.from_key("marriage.err.other_human")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        partner = await self.bot.db.get(UserEconomy, guild.id, member.id)
        if wallet.couple or partner.couple or not has_any_wedding_ring(wallet):
            raise Problem.from_key("marriage.err.single_and_ring")
        view = ProposalV2View(self.bot, guild, ctx.author, member, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions(users=True),
            action="Gửi lời cầu hôn",
        )

    @hybrid("MARRIAGE", aliases=["lv", "yeu"])
    async def love(self, ctx: commands.Context) -> None:
        """Tương tác tình cảm cặp đôi mỗi ngày UTC."""
        await self.house(ctx, "love")

    @hybrid("MARRIAGE", name="couple-bank", aliases=["cb", "nganhang"])
    @app_commands.choices(
        action=[
            app_commands.Choice(
                name="📥 Nạp vào ngân hàng chung (deposit)", value="deposit"
            ),
            app_commands.Choice(
                name="📤 Rút về ví cá nhân (withdraw)", value="withdraw"
            ),
        ]
    )
    @app_commands.describe(
        action="Chọn nạp vào (deposit) hoặc rút ra (withdraw)",
        amount="Số MoonCoin muốn nạp hoặc rút",
    )
    async def bank(self, ctx: commands.Context, action: str, amount: str) -> None:
        """Nạp hoặc rút MoonCoin giữa ví cá nhân và ngân hàng chung."""
        norm_action = action.strip().lower()
        if norm_action not in ("deposit", "withdraw"):
            raise Problem.from_key("marriage.err.unknown_op")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        moved, detail = await self.bot.ledger.bank_move(
            guild.id, ctx.author.id, norm_action, amount
        )
        card = build_couple_bank_v2_card(
            guild,
            ctx.author,
            "deposit" if norm_action == "deposit" else "withdraw",
            moved,
            detail,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, card, action="Gửi biên lai ngân hàng chung"
        )

    @hybrid("MARRIAGE", aliases=["nha", "marriage"])
    @app_commands.choices(
        action=[
            app_commands.Choice(name="🏠 Xem thông tin nhà (view)", value="view"),
            app_commands.Choice(name="⬆️ Nâng cấp bậc nhà (upgrade)", value="upgrade"),
        ]
    )
    @app_commands.describe(
        action="Chọn xem thông tin (view) hoặc nâng cấp nhà (upgrade)"
    )
    async def home(self, ctx: commands.Context, action: str = "view") -> None:
        """Xem thông tin hoặc nâng cấp tổ ấm chung của cặp đôi."""
        norm_action = action.strip().lower()
        if norm_action not in ("view", "upgrade"):
            raise Problem.from_key("marriage.err.unknown_op")
        await self.house(ctx, norm_action)

    async def house(self, ctx: commands.Context, action: str, amount: int = 0) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        notice: str | None = None
        if action != "view":
            notice = await self.bot.ledger.household(
                guild.id, ctx.author.id, action, amount
            )
        couple = await load_couple_for_user(self.bot, guild.id, ctx.author.id)
        cert_file = await build_marriage_certificate_file(guild, couple, lang=lang)
        view = HomeV2View(
            self.bot,
            guild,
            ctx.author,
            couple,
            notice=notice,
            has_certificate=cert_file is not None,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            files=[cert_file] if cert_file is not None else None,
            action="Gửi thẻ tổ ấm cặp đôi",
        )

    @hybrid("MARRIAGE")
    async def divorce(self, ctx: commands.Context) -> None:
        """Xem mức chia tài sản và xác nhận chấm dứt hôn nhân."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        if not wallet.couple:
            raise Problem.from_key("marriage.err.single")
        couple = await load_couple_for_user(self.bot, guild.id, ctx.author.id)
        view = DivorceV2View(self.bot, guild, ctx.author, couple, lang=lang)
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi thẻ xác nhận ly hôn")


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Marriage(bot))
