from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import discord
from discord.ext import commands

from bot.database.models import UserEconomy
from bot.ui.views import ChoiceView, Result
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem, respond
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.main import Moonys


class Marriage(MoonCog):
    @hybrid("MARRIAGE")
    async def marry(self, ctx: commands.Context, member: discord.Member) -> None:
        """Propose marriage with a wedding ring."""
        if member == ctx.author or member.bot:
            raise Problem("Choose another human member.")
        wallet = await self.bot.db.get(UserEconomy, guild_of(ctx).id, ctx.author.id)
        partner = await self.bot.db.get(UserEconomy, guild_of(ctx).id, member.id)
        if wallet.couple or partner.couple or not wallet.inventory.get("ring", 0):
            raise Problem(
                "Both partners must be single and the proposer must own a ring."
            )

        async def decide(interaction: discord.Interaction, decision: str) -> Result:
            if decision == "decline":
                return (
                    "Proposal declined",
                    f"{member.mention} declined the proposal.",
                    Tone.LOVE,
                )
            if guild_of(ctx).get_member(ctx.author.id) is None:
                raise Problem("The proposer has left this server.")
            if interaction.message is None:
                raise Problem("This proposal message is missing.")
            couple = await self.bot.ledger.marry(
                guild_of(ctx).id, ctx.author.id, member.id, interaction.message.id
            )
            return (
                "Marriage Certificate",
                f"{ctx.author.mention} & {member.mention}\nMarried <t:{couple.married_at}:D> • Certificate {couple.id}",
                Tone.LOVE,
            )

        choices = [
            ("Accept", "accept", discord.ButtonStyle.success),
            ("Decline", "decline", discord.ButtonStyle.secondary),
        ]
        view = ChoiceView(self.bot, member.id, "MARRIAGE", choices, decide)
        await respond(
            ctx,
            "A marriage proposal",
            f"{member.mention}, will you marry {ctx.author.mention}?",
            Tone.LOVE,
            view=view,
        )

    @hybrid("MARRIAGE")
    async def love(self, ctx: commands.Context) -> None:
        """Celebrate together once per UTC day."""
        await self.house(ctx, "love")

    @hybrid("MARRIAGE", name="couple-bank")
    async def bank(
        self, ctx: commands.Context, action: Literal["deposit", "withdraw"], amount: int
    ) -> None:
        """Move MoonCoin between your wallet and your shared bank."""
        await self.house(ctx, action, amount)

    @hybrid("MARRIAGE")
    async def home(
        self, ctx: commands.Context, action: Literal["view", "upgrade"] = "view"
    ) -> None:
        """View or upgrade your shared home."""
        await self.house(ctx, action)

    async def house(self, ctx: commands.Context, action: str, amount: int = 0) -> None:
        result = await self.bot.ledger.household(
            guild_of(ctx).id, ctx.author.id, action, amount
        )
        await respond(ctx, "Couple household", result, Tone.LOVE)

    @hybrid("MARRIAGE")
    async def divorce(self, ctx: commands.Context) -> None:
        """Review the settlement and confirm dissolution of your marriage."""
        wallet = await self.bot.db.get(UserEconomy, guild_of(ctx).id, ctx.author.id)
        if not wallet.couple:
            raise Problem("You are currently single.")

        async def decide(interaction: discord.Interaction, value: str) -> Result:
            if value == "cancel":
                return "Divorce cancelled", "Your marriage continues.", Tone.LOVE
            result = await self.bot.ledger.household(
                guild_of(ctx).id, ctx.author.id, "divorce", expected=wallet.couple
            )
            return "Divorce settlement", result, Tone.WARN

        choices = [
            ("Confirm divorce", "confirm", discord.ButtonStyle.danger),
            ("Stay married", "cancel", discord.ButtonStyle.secondary),
        ]
        view = ChoiceView(self.bot, ctx.author.id, "MARRIAGE", choices, decide)
        await respond(
            ctx,
            "Review divorce settlement",
            "The court takes 20% of the shared bank, rounded up to a whole MoonCoin. The partners split the remainder and give up the shared home. Confirm to proceed.",
            Tone.WARN,
            view=view,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Marriage(bot))
