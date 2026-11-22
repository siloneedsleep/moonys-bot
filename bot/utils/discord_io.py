from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, TypeVar, cast

import discord
from discord.ext import commands

from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger("moonys.discord")
T = TypeVar("T")


class Problem(Exception):
    def __init__(self, message: str, *, key: str = "", **params: Any) -> None:
        super().__init__(message)
        self.key = key
        self.params = params

    @classmethod
    def from_key(cls, key: str, **params: Any) -> Problem:
        return cls(t(DEFAULT_LANGUAGE, key, **params), key=key, **params)

    def render(self, lang: str) -> str:
        return t(lang, self.key, **self.params) if self.key else str(self)


class RankDenied(commands.CheckFailure, discord.app_commands.CheckFailure):
    def __init__(self, rank: str) -> None:
        self.rank = rank
        if rank == "Owner BOT":
            self.key = "errors.rank_bot"
        elif rank == "Event Manager":
            self.key = "errors.rank_event_manager"
        else:
            self.key = "errors.rank_server"
        super().__init__(t(DEFAULT_LANGUAGE, self.key))

    def render_title(self, lang: str) -> str:
        return t(lang, "errors.rank_denied_title", rank=self.rank)

    def render_body(self, lang: str) -> str:
        return t(lang, self.key)


async def lang_of(target: discord.Interaction | commands.Context[Any]) -> str:
    bot = cast(
        "Moonys | None",
        target.client if isinstance(target, discord.Interaction) else target.bot,
    )
    guild_id = target.guild.id if target.guild else None
    return await guild_lang(bot, guild_id)


async def api(action: str, call: Awaitable[T]) -> T:
    try:
        return await call
    except discord.Forbidden as exc:
        raise Problem.from_key("errors.forbidden", action=action) from exc
    except discord.NotFound as exc:
        raise Problem.from_key("errors.not_found", action=action) from exc
    except (discord.HTTPException, discord.RateLimited) as exc:
        log.warning("%s failed: %s", action, exc)
        raise Problem.from_key("errors.http", action=action) from exc


async def attempt(action: str, call: Awaitable[Any]) -> bool:
    try:
        await api(action, call)
        return True
    except Problem as exc:
        log.warning("%s", exc)
        return False


async def respond(
    target: discord.Interaction | commands.Context[Any],
    title: str,
    body: str,
    tone: Tone = Tone.BRAND,
    *,
    private: bool = False,
    lang: str | None = None,
    **kwargs: Any,
) -> None:
    resolved_lang = lang or await lang_of(target)
    kwargs["embed"] = EmbedFactory.build(title, body, tone, lang=resolved_lang)
    if isinstance(target, discord.Interaction):
        sender = (
            target.followup.send
            if target.response.is_done()
            else target.response.send_message
        )
        await api("Gửi phản hồi", sender(ephemeral=private, **kwargs))
    else:
        await api("Gửi phản hồi", target.send(ephemeral=private, **kwargs))


async def acknowledge(
    target: discord.Interaction | commands.Context[Any], private: bool = False
) -> None:
    interaction = (
        target if isinstance(target, discord.Interaction) else target.interaction
    )
    if interaction and not interaction.response.is_done():
        await api(
            "Xác nhận tương tác",
            interaction.response.defer(ephemeral=private, thinking=True),
        )


async def failure(
    target: discord.Interaction | commands.Context[Any], error: Exception
) -> None:
    error = getattr(error, "original", error)
    lang = await lang_of(target)
    if isinstance(error, RankDenied):
        tone = Tone.WARN if error.rank == "Event Manager" else Tone.DANGER
        try:
            await respond(
                target,
                error.render_title(lang),
                error.render_body(lang),
                tone,
                private=True,
                lang=lang,
            )
        except Problem as exc:
            log.warning("%s", exc)
        return
    if isinstance(error, commands.CommandOnCooldown):
        body = t(lang, "errors.cooldown", seconds=f"{error.retry_after:.0f}")
    elif isinstance(error, Problem):
        body = error.render(lang)
    elif isinstance(error, commands.MissingRequiredArgument):
        body = t(lang, "errors.missing_arg", param=error.param.name)
    elif isinstance(error, commands.UserInputError):
        body = t(lang, "errors.bad_input", detail=str(error))
    elif isinstance(error, (commands.CheckFailure, discord.app_commands.CheckFailure)):
        body = t(lang, "errors.no_access")
    else:
        log.error(
            "Unhandled operation", exc_info=(type(error), error, error.__traceback__)
        )
        body = t(lang, "errors.unhandled")
    try:
        await respond(
            target,
            t(lang, "errors.action_unavailable"),
            body,
            Tone.WARN,
            private=True,
            lang=lang,
        )
    except Problem as exc:
        log.warning("%s", exc)


async def log_event(
    guild: discord.Guild,
    channel_id: int,
    title: str,
    text: str,
    tone: Tone = Tone.DANGER,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> bool:
    log.info("guild=%s %s | %s", guild.id, title, text)
    channel = guild.get_channel(channel_id)
    if isinstance(channel, discord.TextChannel):
        return await attempt(
            "Ghi nhật ký bảo mật",
            channel.send(embed=EmbedFactory.build(title, text, tone, lang=lang)),
        )
    return False


async def safe_guild_channels(guild: discord.Guild, bot: Any = None) -> list[Any]:
    """Return cached guild categories & channels without calling guild.fetch_channels().

    discord.py's guild.fetch_channels() raises discord.InvalidData on newly added
    Discord channel types (e.g. channel type 20), whereas Gateway caching in
    guild.channels / guild.categories safely skips unknown channel types.
    """
    seen_ids: set[int] = set()
    channels: list[Any] = []
    for source in (
        getattr(guild, "categories", ()) or (),
        getattr(guild, "channels", ()) or (),
    ):
        for ch in source:
            cid = getattr(ch, "id", None)
            if isinstance(cid, int) and cid not in seen_ids:
                seen_ids.add(cid)
                channels.append(ch)
    if channels:
        return channels

    http = getattr(bot, "http", None) or getattr(
        getattr(guild, "_state", None), "http", None
    )
    get_raw = getattr(http, "get_all_guild_channels", None)
    if callable(get_raw):
        try:
            raw_items = await api("Tải danh sách kênh", get_raw(guild.id))
        except (Problem, AttributeError, RuntimeError):
            return channels
        if isinstance(raw_items, list):
            for raw in raw_items:
                if not isinstance(raw, dict) or "id" not in raw:
                    continue
                try:
                    cid = int(raw["id"])
                except (TypeError, ValueError):
                    continue
                if cid in seen_ids:
                    continue
                resolved = guild.get_channel(cid)
                if resolved is not None:
                    seen_ids.add(cid)
                    channels.append(resolved)
    return channels
