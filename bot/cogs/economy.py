from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

import discord
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import UserEconomy
from bot.services.ledger import CATALOG, amount_ok
from bot.ui.views import ChoiceView, Result
from bot.utils.checks import MoonCog, guild_of, hybrid, member_of
from bot.utils.discord_io import Problem, acknowledge, api, respond
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.main import Moonys


class Economy(MoonCog):
    @hybrid("ECONOMY")
    async def bal(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """View a member's MoonCoin and inventory."""
        user = member or ctx.author
        wallet = await self.bot.db.get(UserEconomy, guild_of(ctx).id, user.id)
        items = ", ".join(f"{k} ×{v}" for k, v in wallet.inventory.items() if v)
        await respond(
            ctx,
            "MoonCoin wallet",
            f"{user.mention} • **{wallet.balance:,} MoonCoin**\nInventory • {items or 'empty'}",
        )

    async def reward(
        self, ctx: commands.Context, action: Literal["daily", "work", "hunt"]
    ) -> None:
        body = await self.bot.ledger.earn(guild_of(ctx).id, ctx.author.id, action)
        await respond(ctx, action.title(), body, Tone.SUCCESS)

    @hybrid("ECONOMY")
    async def daily(self, ctx: commands.Context) -> None:
        """Collect a daily reward and build your UTC-day streak."""
        await self.reward(ctx, "daily")

    @hybrid("ECONOMY")
    async def work(self, ctx: commands.Context) -> None:
        """Earn MoonCoin and progress to higher job tiers."""
        await self.reward(ctx, "work")

    @hybrid("ECONOMY")
    async def hunt(self, ctx: commands.Context) -> None:
        """Find and sell lunar loot."""
        await self.reward(ctx, "hunt")

    @hybrid("ECONOMY")
    async def shop(self, ctx: commands.Context) -> None:
        """Browse the MoonCoin shop."""
        rows = [
            f"**{name}** • {item.price:,} MoonCoin\n{item.description}"
            for name, item in CATALOG.items()
        ]
        await respond(ctx, "MoonCoin shop", "\n\n".join(rows))

    @hybrid("ECONOMY")
    async def buy(
        self,
        ctx: commands.Context,
        item: Literal["ring", "charm", "shield", "color"],
        color: str = "8F83FF",
    ) -> None:
        """Buy a shop item. For a personal role, supply a six-digit hex color."""
        if item == "color" and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise Problem("Enter a six-digit hex color such as 8F83FF.")
        if item != "color":
            body = await self.bot.ledger.buy(guild_of(ctx).id, ctx.author.id, item)
        else:
            await acknowledge(ctx)
            async with self.bot.locks.for_key(
                ("color", guild_of(ctx).id, ctx.author.id)
            ):
                body = await self.bot.ledger.buy(guild_of(ctx).id, ctx.author.id, item)
                await self.personal_color(
                    member_of(ctx), discord.Color(int(color.lstrip("#"), 16))
                )
        await respond(ctx, "Shop receipt", body, Tone.SUCCESS)

    async def personal_color(
        self, member: discord.Member, color: discord.Color
    ) -> None:
        guild = member.guild
        wallet = await self.bot.db.get(UserEconomy, guild.id, member.id)
        role = guild.get_role(wallet.color_role)
        if role:
            if role.permissions.value or not role.is_assignable() or role.managed:
                raise Problem(
                    "The saved color role changed permissions or hierarchy. Ask an administrator to review it."
                )
            await api(
                "Recolor personal role", role.edit(color=color, reason="Moonys shop")
            )
        else:
            role = await api(
                "Create personal role",
                guild.create_role(
                    name=f"Moon • {member.id}",
                    color=color,
                    permissions=discord.Permissions.none(),
                    reason="Moonys shop",
                ),
            )

            async def remember(tx: Transaction) -> None:
                account = await tx.get(UserEconomy, guild.id, member.id)
                account.color_role = role.id
                await tx.put(account)

            await self.bot.db.run(remember)
        await api("Assign personal color", member.add_roles(role, reason="Moonys shop"))

    @hybrid("ECONOMY")
    async def rob(self, ctx: commands.Context, member: discord.Member) -> None:
        """Risk a fine to steal MoonCoin from another player."""
        if member.bot:
            raise Problem("Choose a human member.")
        body = await self.bot.ledger.rob(guild_of(ctx).id, ctx.author.id, member.id)
        await respond(ctx, "Robbery result", body)

    @hybrid("ECONOMY")
    async def coinflip(self, ctx: commands.Context, bet: int) -> None:
        """Wager MoonCoin and choose a side."""
        amount_ok(bet)

        async def choose(interaction: discord.Interaction, side: str) -> Result:
            body = await self.bot.ledger.flip(
                guild_of(ctx).id, ctx.author.id, bet, side
            )
            return "Coinflip result", body, Tone.BRAND

        choices = [
            (side.title(), side, discord.ButtonStyle.primary)
            for side in ("heads", "tails")
        ]
        view = ChoiceView(self.bot, ctx.author.id, "ECONOMY", choices, choose)
        await respond(
            ctx,
            "Coinflip",
            f"{ctx.author.mention}, choose a side for your **{bet:,} MoonCoin** wager.",
            view=view,
        )

    @hybrid("ECONOMY")
    async def leaderboard(self, ctx: commands.Context) -> None:
        """Toggle between the richest members and couples with the most love."""

        async def choose(interaction: discord.Interaction, kind: str) -> Result:
            couples = kind == "couples"
            return (
                "Top couples" if couples else "Richest members",
                await self.bot.ledger.ranking(guild_of(ctx).id, couples),
                Tone.LOVE if couples else Tone.BRAND,
            )

        choices = [
            (label, value, discord.ButtonStyle.secondary)
            for label, value in (
                ("Richest members", "rich"),
                ("Top couples", "couples"),
            )
        ]
        view = ChoiceView(
            self.bot, ctx.author.id, "ECONOMY", choices, choose, repeat=True
        )
        await respond(
            ctx,
            "Richest members",
            await self.bot.ledger.ranking(guild_of(ctx).id, False),
            view=view,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
