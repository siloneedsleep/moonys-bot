from __future__ import annotations

import functools
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import TetConfig
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import Handled, is_owner_equivalent
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

EventKey = Literal["tet"]
F = TypeVar("F", bound=Callable[..., Any])


class TetEventLockedError(Handled, app_commands.CheckFailure):
    """Raised when a non-owner attempts to access a locked Tết event command."""

    def __init__(self, unlock_at: float | None = None) -> None:
        self.unlock_at = unlock_at
        super().__init__("Tết event is currently locked")


async def is_event_unlocked(
    bot: Moonys,
    guild_id: int,
    event_name: EventKey = "tet",
    *,
    now: float | None = None,
) -> bool:
    if not hasattr(bot, "db"):
        return False
    if event_name == "tet":
        cfg = await bot.db.get_tet_config(guild_id)
        if not cfg.enabled:
            return False
        if cfg.tet_unlock_at is not None:
            stamp = float(
                now
                if now is not None
                else (bot.ledger.clock() if hasattr(bot, "ledger") else time.time())
            )
            if stamp < cfg.tet_unlock_at:
                return False
        return True
    return False


def build_tet_locked_v2_view(
    cfg: TetConfig,
    *,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys Xuân Đinh Mùi 2027",
) -> BaseV2LayoutView:
    if cfg.tet_unlock_at is not None and cfg.tet_unlock_at > 0:
        ts = int(cfg.tet_unlock_at)
        body = t(lang, "tet.gate.locked_countdown", ts=ts)
    else:
        body = t(lang, "tet.gate.locked_closed")
    return ComponentV2Factory.build_card(
        title=t(lang, "tet.gate.locked_title"),
        sections=[body],
        accent_color=V2Palette.TET_RED,
        footer_text=t(lang, "tet.gate.locked_footer"),
        brand=brand,
        lang=lang,
    )


async def ensure_tet_event_access(
    bot: Moonys,
    guild: discord.Guild,
    user: discord.abc.User,
    target: commands.Context[Any] | discord.Interaction | None = None,
    *,
    now: float | None = None,
) -> TetConfig:
    cfg = await bot.db.get_tet_config(guild.id)
    stamp = float(
        now
        if now is not None
        else (bot.ledger.clock() if hasattr(bot, "ledger") else time.time())
    )
    unlocked = bool(cfg.enabled) and (
        cfg.tet_unlock_at is None or stamp >= cfg.tet_unlock_at
    )
    if unlocked:
        return cfg

    if await is_owner_equivalent(bot, guild, user):
        return cfg

    if target is not None:
        lang = await guild_lang(bot, guild.id)
        view = build_tet_locked_v2_view(cfg, lang=lang, brand=guild.name)
        is_slash = isinstance(target, discord.Interaction) or (
            getattr(target, "interaction", None) is not None
        )
        if is_slash:
            await ComponentV2Factory.send_v2(
                target,
                view,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Thông báo sự kiện Tết chưa mở khóa",
            )
        else:
            await ComponentV2Factory.send_v2(
                target,
                view,
                delete_after=12.0,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Thông báo sự kiện Tết chưa mở khóa",
            )
    raise TetEventLockedError(cfg.tet_unlock_at)


check_event_access = ensure_tet_event_access


def require_event_unlocked(event_name: EventKey = "tet") -> Callable[[F], F]:
    def decorator(func: F) -> F:
        @functools.wraps(func)
        async def wrapper(self: Any, ctx: commands.Context[Any], *args: Any, **kwargs: Any) -> Any:
            if event_name == "tet" and ctx.guild is not None:
                await ensure_tet_event_access(ctx.bot, ctx.guild, ctx.author, ctx)
            return await func(self, ctx, *args, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorator
