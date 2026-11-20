from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, attempt, respond
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.main import Moonys


class Handled(commands.CheckFailure):
    pass


def hybrid(category: str = "", **kwargs: Any) -> Callable[..., commands.HybridCommand]:
    def decorate(callback: Callable[..., Any]) -> commands.HybridCommand:
        command: commands.HybridCommand = commands.hybrid_command(
            extras={"category": category}, **kwargs
        )(discord.app_commands.guild_only()(callback))
        if command.app_command:
            command.app_command.extras["category"] = category
        return command

    return decorate


def guild_of(target: commands.Context | discord.Interaction) -> discord.Guild:
    if target.guild is None:
        raise Problem("Use this action inside a server.")
    return target.guild


def member_of(ctx: commands.Context) -> discord.Member:
    if not isinstance(ctx.author, discord.Member):
        raise Problem("Use this action inside a server.")
    return ctx.author


def staff(member: discord.Member, config: GuildConfig) -> bool:
    return member.guild_permissions.administrator or any(
        r.id in config.staff_roles for r in member.roles
    )


def require_admin(member: discord.Member | discord.User) -> None:
    if (
        not isinstance(member, discord.Member)
        or not member.guild_permissions.administrator
    ):
        raise Problem("A server administrator must perform this action.")


def accessible(
    member: discord.Member, channel: discord.abc.GuildChannel, config: GuildConfig
) -> bool:
    listed = channel.id in config.channels
    return channel.permissions_for(member).view_channel and (
        listed == (config.mode == "WHITELIST")
    )


async def restriction(
    bot: Moonys,
    member: discord.Member | discord.User,
    channel: Any,
    category: str,
) -> str | None:
    if not isinstance(member, discord.Member):
        return "Use this command inside a server."
    config = await bot.db.config(member.guild.id)
    if not getattr(config, category.lower()):
        return f"The {category.lower()} module is disabled in this server."
    if member.guild_permissions.administrator:
        return None
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    if isinstance(parent, discord.abc.GuildChannel) and accessible(
        member, parent, config
    ):
        return None
    allowed = [
        c.mention
        for c in member.guild.channels
        if not isinstance(c, discord.CategoryChannel)
        and c.id != config.trap
        and accessible(member, c, config)
    ]
    return (
        "Use an allowed channel: " + ", ".join(allowed[:25])
        if allowed
        else "No accessible channels are enabled. Contact a server administrator."
    )


async def command_guard(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        raise commands.NoPrivateMessage()
    category = ctx.command.extras.get("category") if ctx.command else None
    if not category:
        return True
    reason = await restriction(ctx.bot, ctx.author, ctx.channel, category)
    if reason:
        options: dict[str, Any] = {}
        if ctx.interaction is None:
            await attempt("Delete restricted command", ctx.message.delete())
            options["delete_after"] = 5
        await respond(
            ctx, "Command restricted", reason, Tone.WARN, private=True, **options
        )
        raise Handled()
    return True


class MoonCog(commands.Cog):
    def __init__(self, bot: Moonys) -> None:
        self.bot = bot
