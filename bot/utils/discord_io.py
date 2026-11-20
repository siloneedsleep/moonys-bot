from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import Any, TypeVar

import discord
from discord.ext import commands

from bot.utils.embed_factory import EmbedFactory, Tone

log = logging.getLogger("moonys.discord")
T = TypeVar("T")


class Problem(Exception):
    """An actionable message suitable for a member or moderator."""


class RankDenied(commands.CheckFailure, discord.app_commands.CheckFailure):
    """Raised when a member lacks the required Owner BOT or Owner Server rank."""

    def __init__(self, rank: str) -> None:
        self.rank = rank
        message = (
            "This action requires **Owner BOT** permission."
            if rank == "Owner BOT"
            else "This action requires **Owner Server** (or **Owner BOT**) permission."
        )
        super().__init__(message)


async def api(action: str, call: Awaitable[T]) -> T:
    try:
        return await call
    except discord.Forbidden as exc:
        raise Problem(
            f"{action} was denied. Check my permissions and role position."
        ) from exc
    except discord.NotFound as exc:
        raise Problem(
            f"{action} could not finish because the Discord resource is gone."
        ) from exc
    except (discord.HTTPException, discord.RateLimited) as exc:
        log.warning("%s failed: %s", action, exc)
        raise Problem(f"{action} could not finish. Please retry in a moment.") from exc


async def attempt(action: str, call: Awaitable[Any]) -> bool:
    try:
        await api(action, call)
        return True
    except Problem as exc:
        log.warning("%s", exc)
        return False


async def respond(
    target: discord.Interaction | commands.Context,
    title: str,
    body: str,
    tone: Tone = Tone.BRAND,
    *,
    private: bool = False,
    **kwargs: Any,
) -> None:
    kwargs["embed"] = EmbedFactory.build(title, body, tone)
    if isinstance(target, discord.Interaction):
        sender = (
            target.followup.send
            if target.response.is_done()
            else target.response.send_message
        )
        await api("Send response", sender(ephemeral=private, **kwargs))
    else:
        await api("Send response", target.send(ephemeral=private, **kwargs))


async def acknowledge(
    target: discord.Interaction | commands.Context, private: bool = False
) -> None:
    interaction = (
        target if isinstance(target, discord.Interaction) else target.interaction
    )
    if interaction and not interaction.response.is_done():
        await api(
            "Acknowledge interaction",
            interaction.response.defer(ephemeral=private, thinking=True),
        )


async def failure(
    target: discord.Interaction | commands.Context, error: Exception
) -> None:
    error = getattr(error, "original", error)
    if isinstance(error, RankDenied):
        try:
            await respond(
                target,
                f"Permission Denied • {error.rank}",
                str(error),
                Tone.DANGER,
                private=True,
            )
        except Problem as exc:
            log.warning("%s", exc)
        return
    if isinstance(error, commands.CommandOnCooldown):
        body = f"Try again in {error.retry_after:.0f} seconds."
    elif isinstance(error, (Problem, commands.UserInputError)):
        body = str(error)
    elif isinstance(error, (commands.CheckFailure, discord.app_commands.CheckFailure)):
        body = "You do not have access to this action here."
    else:
        log.error(
            "Unhandled operation", exc_info=(type(error), error, error.__traceback__)
        )
        body = "Moonys could not finish that operation. See the bot log for details."
    try:
        await respond(target, "Action unavailable", body, Tone.WARN, private=True)
    except Problem as exc:
        log.warning("%s", exc)


async def log_event(
    guild: discord.Guild,
    channel_id: int,
    title: str,
    text: str,
    tone: Tone = Tone.DANGER,
) -> bool:
    log.info("guild=%s %s | %s", guild.id, title, text)
    channel = guild.get_channel(channel_id)
    if isinstance(channel, discord.TextChannel):
        return await attempt(
            "Post security log",
            channel.send(embed=EmbedFactory.build(title, text, tone)),
        )
    return False
