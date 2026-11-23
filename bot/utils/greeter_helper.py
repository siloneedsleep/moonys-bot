from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import Any, Literal

import discord

from bot.cogs.giveaway import parse_hex_color, validate_hex_color
from bot.database.models import GreeterConfig
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    sanitize_url,
    user_avatar_url,
)
from bot.utils.discord_io import Problem, api
from bot.utils.embed_factory import Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, t

log = logging.getLogger(__name__)

GreeterSlot = Literal["welcome_1", "welcome_2", "goodbye"]
GreeterTab = Literal["welcome_1", "welcome_2", "goodbye", "autorole"]

VALID_THUMBNAIL_MODES: tuple[str, ...] = ("user", "server", "none")
_THUMB_ALIASES: dict[str, str] = {
    "user": "user",
    "avatar": "user",
    "member": "user",
    "server": "server",
    "guild": "server",
    "icon": "server",
    "none": "none",
    "off": "none",
    "tat": "none",
    "tắt": "none",
    "khong": "none",
    "không": "none",
}
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
_HEX_TOKEN_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


@dataclass(frozen=True, slots=True)
class SlotSettings:
    slot: GreeterSlot
    enabled: bool
    channel_id: int | None
    use_embed: bool
    outside_text: str
    title: str
    description: str
    color: str
    banner_url: str | None
    thumbnail_mode: str
    footer: str | None


def default_slot_color(slot: GreeterSlot) -> str:
    return "#FF8FA3" if slot == "goodbye" else "#C8B6FF"


def get_slot_settings(greeter: GreeterConfig, slot: GreeterSlot) -> SlotSettings:
    footer = greeter.welcome_1_footer if slot == "welcome_1" else None
    return SlotSettings(
        slot=slot,
        enabled=bool(getattr(greeter, f"{slot}_enabled")),
        channel_id=getattr(greeter, f"{slot}_channel_id"),
        use_embed=bool(getattr(greeter, f"{slot}_use_embed")),
        outside_text=str(getattr(greeter, f"{slot}_outside_text") or ""),
        title=str(getattr(greeter, f"{slot}_title") or ""),
        description=str(getattr(greeter, f"{slot}_description") or ""),
        color=str(getattr(greeter, f"{slot}_color") or default_slot_color(slot)),
        banner_url=getattr(greeter, f"{slot}_banner_url"),
        thumbnail_mode=str(getattr(greeter, f"{slot}_thumbnail_mode") or "user"),
        footer=footer,
    )


def update_slot_settings(
    greeter: GreeterConfig, slot: GreeterSlot, **changes: Any
) -> GreeterConfig:
    mapped: dict[str, Any] = {}
    for key, value in changes.items():
        if key == "footer":
            if slot == "welcome_1":
                mapped["welcome_1_footer"] = value
        else:
            mapped[f"{slot}_{key}"] = value
    return replace(greeter, **mapped)


def normalize_thumbnail_mode(raw: str | None, default: str = "user") -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return default if default in VALID_THUMBNAIL_MODES else "user"
    resolved = _THUMB_ALIASES.get(cleaned)
    if resolved is None:
        raise Problem.from_key("greeter.err.color_thumb")
    return resolved


def parse_color_and_thumbnail(
    raw: str | None,
    default_color: str,
    default_thumb: str,
) -> tuple[str, str]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default_color, default_thumb

    if "|" in cleaned:
        parts = [p.strip() for p in cleaned.split("|") if p.strip()]
    elif "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    else:
        parts = [p.strip() for p in cleaned.split() if p.strip()]

    if len(parts) == 1:
        token = parts[0]
        if _HEX_TOKEN_RE.fullmatch(token):
            return validate_hex_color(token, default_color), default_thumb
        return default_color, normalize_thumbnail_mode(token, default_thumb)

    if len(parts) == 2:
        first, second = parts
        if _HEX_TOKEN_RE.fullmatch(first):
            return (
                validate_hex_color(first, default_color),
                normalize_thumbnail_mode(second, default_thumb),
            )
        if _HEX_TOKEN_RE.fullmatch(second):
            return (
                validate_hex_color(second, default_color),
                normalize_thumbnail_mode(first, default_thumb),
            )

    raise Problem.from_key("greeter.err.color_thumb")


def render_greeter_text(
    template: str,
    member: discord.Member,
    guild: discord.Guild | None = None,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> str:
    if not template:
        return ""
    target_guild = guild or member.guild
    member_count = (
        target_guild.member_count
        if target_guild.member_count is not None
        else len(target_guild.members)
    )
    created_ts = int(member.created_at.timestamp())
    joined_rel = (
        f"<t:{int(member.joined_at.timestamp())}:R>"
        if member.joined_at is not None
        else t(lang, "greeter.unknown_time")
    )
    values: dict[str, str] = {
        "user": f"<@{member.id}>",
        "username": member.display_name,
        "tag": str(member),
        "user_id": str(member.id),
        "server": target_guild.name,
        "member_count": str(member_count),
        "created_relative": f"<t:{created_ts}:R>",
        "joined_relative": joined_rel,
    }
    rendered = _PLACEHOLDER_RE.sub(
        lambda match: values.get(match.group(1), match.group(0)),
        template,
    )
    return resolve_emoji_shortcodes(rendered, target_guild, bot=bot)


def resolve_thumbnail_url(
    mode: str, member: discord.Member, guild: discord.Guild
) -> str | None:
    if mode == "user":
        return user_avatar_url(member)
    if mode == "server":
        return guild_icon_url(guild)
    return None


def build_greeter_v2_view(
    greeter: GreeterConfig,
    slot: GreeterSlot,
    member: discord.Member,
    guild: discord.Guild,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> BaseV2LayoutView | None:
    cfg = get_slot_settings(greeter, slot)
    if not cfg.use_embed:
        return None
    outside = render_greeter_text(
        cfg.outside_text, member, guild, lang=lang, bot=bot
    ).strip()
    title = render_greeter_text(cfg.title, member, guild, lang=lang, bot=bot).strip()
    desc = render_greeter_text(
        cfg.description, member, guild, lang=lang, bot=bot
    ).strip()
    banner = sanitize_url(cfg.banner_url)
    if not any((outside, title, desc, banner)):
        return None

    fallback_tone = int(V2Palette.LOVE if slot == "goodbye" else V2Palette.BRAND)
    color = parse_hex_color(cfg.color, fallback_tone).value
    thumb_url = resolve_thumbnail_url(cfg.thumbnail_mode, member, guild)
    footer_text = ""
    if slot == "welcome_1" and cfg.footer:
        rendered_footer = render_greeter_text(
            cfg.footer, member, guild, lang=lang, bot=bot
        ).strip()
        if rendered_footer:
            footer_text = (
                rendered_footer
                if rendered_footer.startswith("-# ")
                else f"-# ✦ {rendered_footer}"
            )
    return ComponentV2Factory.build_card(
        title=title or guild.name,
        sections=[desc] if desc else [],
        thumbnail_url=thumb_url,
        banner_url=banner,
        outside_text=outside or None,
        accent_color=color,
        footer_text=footer_text,
        brand=guild.name,
        lang=lang,
    )


def build_greeter_payload(
    greeter: GreeterConfig,
    slot: GreeterSlot,
    member: discord.Member,
    guild: discord.Guild,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> tuple[str | None, discord.Embed | None]:
    cfg = get_slot_settings(greeter, slot)
    outside = render_greeter_text(
        cfg.outside_text, member, guild, lang=lang, bot=bot
    ).strip()
    title = render_greeter_text(cfg.title, member, guild, lang=lang, bot=bot).strip()
    desc = render_greeter_text(
        cfg.description, member, guild, lang=lang, bot=bot
    ).strip()

    if not cfg.use_embed:
        plain = outside or desc or title
        return (plain[:2000] if plain else None), None

    fallback_tone = Tone.LOVE.value if slot == "goodbye" else Tone.BRAND.value
    color = parse_hex_color(cfg.color, fallback_tone)
    embed = discord.Embed(
        title=title[:256] if title else None,
        description=desc[:4096] if desc else None,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    thumb_url = resolve_thumbnail_url(cfg.thumbnail_mode, member, guild)
    if thumb_url:
        embed.set_thumbnail(url=thumb_url)
    if cfg.banner_url:
        embed.set_image(url=cfg.banner_url)

    guild_icon = guild.icon.url if guild.icon is not None else None
    if slot == "welcome_1" and cfg.footer:
        footer_text = render_greeter_text(
            cfg.footer, member, guild, lang=lang, bot=bot
        ).strip()
        if footer_text:
            embed.set_footer(text=footer_text[:2048], icon_url=guild_icon)
    else:
        embed.set_footer(text=t(lang, "embed.footer"), icon_url=guild_icon)

    return (outside[:2000] if outside else None), embed


async def dispatch_greeter_slot(
    guild: discord.Guild,
    greeter: GreeterConfig,
    slot: GreeterSlot,
    member: discord.Member,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
    raise_on_error: bool = False,
) -> discord.Message | None:
    cfg = get_slot_settings(greeter, slot)
    if not cfg.channel_id:
        if raise_on_error:
            raise Problem.from_key("greeter.err.no_channel")
        return None

    channel = guild.get_channel(cfg.channel_id)
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        if raise_on_error:
            raise Problem.from_key("greeter.err.channel_missing")
        return None

    cfg = get_slot_settings(greeter, slot)
    send_kwargs: dict[str, Any] = {
        "allowed_mentions": discord.AllowedMentions(
            users=True, roles=False, everyone=False
        ),
    }
    if cfg.use_embed:
        v2_view = build_greeter_v2_view(
            greeter, slot, member, guild, lang=lang, bot=bot
        )
        if v2_view is None:
            if raise_on_error:
                raise Problem.from_key("greeter.err.empty_content")
            return None
        send_kwargs["view"] = v2_view
    else:
        content, _ = build_greeter_payload(
            greeter, slot, member, guild, lang=lang, bot=bot
        )
        if content is None:
            if raise_on_error:
                raise Problem.from_key("greeter.err.empty_content")
            return None
        send_kwargs["content"] = content

    if raise_on_error:
        return await api(
            "Gửi tin nhắn chào mừng / tạm biệt thử nghiệm", channel.send(**send_kwargs)
        )

    try:
        return await channel.send(**send_kwargs)
    except (discord.Forbidden, discord.HTTPException) as exc:
        log.warning(
            "Không thể gửi thông điệp %s tới kênh %s ở server %s: %s",
            slot,
            cfg.channel_id,
            guild.id,
            exc,
        )
        return None
