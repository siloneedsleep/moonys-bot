from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import ActionCounts
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.action_gifs import reaction_gif
from bot.utils.checks import guild_of, hybrid
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class Reply(discord.ui.Button):
    def __init__(self, cog, action, sender, target, lang):
        super().__init__(emoji="🔄", label=t(lang, "owo.reply"))
        self.cog, self.action, self.sender, self.target = cog, action, sender, target
        self.lock = asyncio.Lock()
        self.used = False

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.target.id:
            raise Problem.from_key("v2.err.owner_only")
        await interaction.response.defer()
        async with self.lock:
            if self.used:
                raise Problem.from_key("buttons.choice_recorded")
            view = await self.cog.make_view(
                interaction.guild_id, self.target, self.sender, self.action, reply=False
            )
            self.used = True
            if self.view is not None:
                self.view.stop()
            await ComponentV2Factory.edit_v2(
                interaction, view, allowed_mentions=discord.AllowedMentions.none()
            )


def action_command(name: str):
    async def command(self, ctx: commands.Context, user: discord.Member):
        await self._execute_action(ctx, user, name)

    command.__qualname__ = f"Actions.{name}"
    return hybrid(
        name=name,
        aliases=["pats"] if name == "pat" else [],
        description=f"Biểu cảm {name} cùng một thành viên.",
    )(command)


@app_commands.guild_only()
class Actions(commands.GroupCog, group_name="action"):
    """Biểu cảm và phản hồi."""

    def __init__(self, bot: Moonys):
        self.bot = bot

    async def cog_load(self):
        self.session = aiohttp.ClientSession()

    async def cog_unload(self):
        await self.session.close()

    async def make_view(self, guild, sender, target, key, *, reply=True):
        lang = await guild_lang(self.bot, guild)
        now = int(self.bot.ledger.clock())

        async def increment(tx: Transaction):
            record = await tx.get(ActionCounts, guild, sender.id)
            if record.ready > now:
                raise Problem.from_key("owo.wait", ready=record.ready)
            record.ready = now + 3
            pair = f"{target.id}:{key}"
            count = record.counts.get(pair, 0) + 1
            record.counts[pair] = count
            await tx.put(record)
            return count

        count = await self.bot.db.mutate(guild, (sender.id,), increment)
        image = await reaction_gif(self.session, key)
        phrase = t(lang, "owo.act." + key)
        body = f"{sender.mention} {phrase} {target.mention} · ×{count}"
        rows = []
        if sender.id == target.id:
            body += "\n" + t(lang, "owo.self")
        elif target.bot:
            body += "\n" + t(lang, "owo.bot")
        elif reply:
            rows.append(discord.ui.ActionRow(Reply(self, key, sender, target, lang)))
        return ComponentV2Factory.build_card(
            title=t(lang, "owo.social"),
            sections=[body],
            banner_url=image,
            accent_color=V2Palette.LOVE,
            action_rows=rows,
            author_id=target.id,
            timeout=60 if rows else None,
            lang=lang,
        )

    async def _execute_action(self, ctx, user, key):
        if ctx.interaction:
            await ctx.defer()
        view = await self.make_view(guild_of(ctx).id, ctx.author, user, key)
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    cuddle = action_command("cuddle")
    hug = action_command("hug")
    kiss = action_command("kiss")
    lick = action_command("lick")
    nom = action_command("nom")
    pat = action_command("pat")
    poke = action_command("poke")
    slap = action_command("slap")
    stare = action_command("stare")
    highfive = action_command("highfive")
    bite = action_command("bite")
    greet = action_command("greet")
    punch = action_command("punch")
    handholding = action_command("handholding")
    tickle = action_command("tickle")
    kill = action_command("kill")
    hold = action_command("hold")
    wave = action_command("wave")
    boop = action_command("boop")
    snuggle = action_command("snuggle")
    bully = action_command("bully")
    dance = action_command("dance")


async def setup(bot):
    await bot.add_cog(Actions(bot))
