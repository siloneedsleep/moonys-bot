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
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class Economy(MoonCog):
    @hybrid("ECONOMY")
    async def bal(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """View a member's MoonCoin and inventory."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        user = member or ctx.author
        wallet = await self.bot.db.get(UserEconomy, guild.id, user.id)
        items = ", ".join(f"{k} ×{v}" for k, v in wallet.inventory.items() if v)
        await respond(
            ctx,
            t(lang, "economy.wallet_title"),
            t(
                lang,
                "economy.wallet_body",
                user=user.mention,
                balance=wallet.balance,
                items=items or t(lang, "economy.inventory_empty"),
            ),
            lang=lang,
        )

    async def reward(
        self, ctx: commands.Context, action: Literal["daily", "work", "hunt"]
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        body = await self.bot.ledger.earn(guild.id, ctx.author.id, action)
        await respond(
            ctx, t(lang, f"economy.title.{action}"), body, Tone.SUCCESS, lang=lang
        )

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
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        rows = [
            t(
                lang,
                "economy.shop_row",
                name=name,
                price=item.price,
                desc=t(lang, item.description_key),
            )
            for name, item in CATALOG.items()
        ]
        await respond(ctx, t(lang, "economy.shop_title"), "\n\n".join(rows), lang=lang)

    @hybrid("ECONOMY")
    async def buy(
        self,
        ctx: commands.Context,
        item: Literal["ring", "charm", "shield", "color"],
        color: str = "8F83FF",
    ) -> None:
        """Buy a shop item. For a personal role, supply a six-digit hex color."""
        if item == "color" and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise Problem.from_key("economy.err.hex_color")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if item != "color":
            body = await self.bot.ledger.buy(guild.id, ctx.author.id, item)
        else:
            await acknowledge(ctx)
            async with self.bot.locks.for_key(("color", guild.id, ctx.author.id)):
                body = await self.bot.ledger.buy(guild.id, ctx.author.id, item)
                await self.personal_color(
                    member_of(ctx), discord.Color(int(color.lstrip("#"), 16))
                )
        await respond(
            ctx, t(lang, "economy.receipt_title"), body, Tone.SUCCESS, lang=lang
        )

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
            raise Problem.from_key("economy.err.human_member")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        body = await self.bot.ledger.rob(guild.id, ctx.author.id, member.id)
        await respond(ctx, t(lang, "economy.rob_title"), body, lang=lang)

    @hybrid("ECONOMY")
    async def coinflip(self, ctx: commands.Context, bet: int) -> None:
        """Wager MoonCoin and choose a side."""
        amount_ok(bet)
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)

        async def choose(interaction: discord.Interaction, side: str) -> Result:
            current_lang = await guild_lang(self.bot, guild.id)
            body = await self.bot.ledger.flip(guild.id, ctx.author.id, bet, side)
            return t(current_lang, "economy.coinflip_result_title"), body, Tone.BRAND

        choices = [
            (
                t(lang, f"economy.coinflip_side.{side}"),
                side,
                discord.ButtonStyle.primary,
            )
            for side in ("heads", "tails")
        ]
        view = ChoiceView(self.bot, ctx.author.id, "ECONOMY", choices, choose)
        await respond(
            ctx,
            t(lang, "economy.coinflip_title"),
            t(lang, "economy.coinflip_prompt", user=ctx.author.mention, bet=bet),
            view=view,
            lang=lang,
        )

    @hybrid("ECONOMY")
    async def leaderboard(self, ctx: commands.Context) -> None:
        """Toggle between the richest members and couples with the most love."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)

        async def choose(interaction: discord.Interaction, kind: str) -> Result:
            current_lang = await guild_lang(self.bot, guild.id)
            couples = kind == "couples"
            return (
                t(
                    current_lang,
                    "economy.leaderboard_couples"
                    if couples
                    else "economy.leaderboard_rich",
                ),
                await self.bot.ledger.ranking(guild.id, couples),
                Tone.LOVE if couples else Tone.BRAND,
            )

        choices = [
            (t(lang, label_key), value, discord.ButtonStyle.secondary)
            for label_key, value in (
                ("economy.leaderboard_rich", "rich"),
                ("economy.leaderboard_couples", "couples"),
            )
        ]
        view = ChoiceView(
            self.bot, ctx.author.id, "ECONOMY", choices, choose, repeat=True
        )
        await respond(
            ctx,
            t(lang, "economy.leaderboard_rich"),
            await self.bot.ledger.ranking(guild.id, False),
            view=view,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
