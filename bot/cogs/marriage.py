from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import UserEconomy
from bot.ui.views import ChoiceView, Result
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t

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
        if wallet.couple or partner.couple or not wallet.inventory.get("ring", 0):
            raise Problem.from_key("marriage.err.single_and_ring")

        async def decide(interaction: discord.Interaction, decision: str) -> Result:
            current_lang = await guild_lang(self.bot, guild.id)
            if decision == "decline":
                return (
                    t(current_lang, "marriage.declined_title"),
                    t(current_lang, "marriage.declined_body", member=member.mention),
                    Tone.LOVE,
                )
            if guild.get_member(ctx.author.id) is None:
                raise Problem.from_key("marriage.err.proposer_left")
            if interaction.message is None:
                raise Problem.from_key("marriage.err.proposal_missing")
            couple = await self.bot.ledger.marry(
                guild.id, ctx.author.id, member.id, interaction.message.id
            )
            return (
                t(current_lang, "marriage.cert_title"),
                t(
                    current_lang,
                    "marriage.cert_body",
                    author=ctx.author.mention,
                    member=member.mention,
                    married_at=couple.married_at,
                    cert_id=couple.id,
                ),
                Tone.LOVE,
            )

        choices = [
            (t(lang, "marriage.btn_accept"), "accept", discord.ButtonStyle.success),
            (t(lang, "marriage.btn_decline"), "decline", discord.ButtonStyle.secondary),
        ]
        view = ChoiceView(self.bot, member.id, "MARRIAGE", choices, decide)
        await respond(
            ctx,
            t(lang, "marriage.proposal_title"),
            t(
                lang,
                "marriage.proposal_body",
                member=member.mention,
                author=ctx.author.mention,
            ),
            Tone.LOVE,
            view=view,
            lang=lang,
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
    async def bank(self, ctx: commands.Context, action: str, amount: int) -> None:
        """Nạp hoặc rút MoonCoin giữa ví cá nhân và ngân hàng chung."""
        norm_action = action.strip().lower()
        if norm_action not in ("deposit", "withdraw"):
            raise Problem.from_key("marriage.err.unknown_op")
        await self.house(ctx, norm_action, amount)

    @hybrid("MARRIAGE", aliases=["nha"])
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
        result = await self.bot.ledger.household(
            guild.id, ctx.author.id, action, amount
        )
        await respond(
            ctx, t(lang, "marriage.household_title"), result, Tone.LOVE, lang=lang
        )

    @hybrid("MARRIAGE")
    async def divorce(self, ctx: commands.Context) -> None:
        """Xem mức chia tài sản và xác nhận chấm dứt hôn nhân."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        if not wallet.couple:
            raise Problem.from_key("marriage.err.single")

        async def decide(interaction: discord.Interaction, value: str) -> Result:
            current_lang = await guild_lang(self.bot, guild.id)
            if value == "cancel":
                return (
                    t(current_lang, "marriage.divorce_cancelled_title"),
                    t(current_lang, "marriage.divorce_cancelled_body"),
                    Tone.LOVE,
                )
            result = await self.bot.ledger.household(
                guild.id, ctx.author.id, "divorce", expected=wallet.couple
            )
            return t(current_lang, "marriage.divorce_settled_title"), result, Tone.WARN

        choices = [
            (
                t(lang, "marriage.btn_divorce_confirm"),
                "confirm",
                discord.ButtonStyle.danger,
            ),
            (
                t(lang, "marriage.btn_divorce_cancel"),
                "cancel",
                discord.ButtonStyle.secondary,
            ),
        ]
        view = ChoiceView(self.bot, ctx.author.id, "MARRIAGE", choices, decide)
        await respond(
            ctx,
            t(lang, "marriage.divorce_review_title"),
            t(lang, "marriage.divorce_review_body"),
            Tone.WARN,
            view=view,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Marriage(bot))
