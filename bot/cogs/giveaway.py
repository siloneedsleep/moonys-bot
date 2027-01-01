from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import (
    GiveawayData,
    GiveawayTemplateConfig,
    GuildConfig,
    UserEconomy,
    built_in_giveaway_presets,
)
from bot.services.ledger import MAX_AMOUNT, charge
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    sanitize_url,
)
from bot.ui.views import (
    GiveawayEntrantsView,
    MoonModal,
    giveaway_button_items,
    parse_button_emoji,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_event_manager,
    is_guild_owner,
    member_of,
    require_event_manager,
    require_guild_owner,
)
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    attempt,
    failure,
    respond,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes, resolve_single_emoji
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.time_parser import parse_duration

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d+>$")
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
PRESET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
MAX_WINNERS = 50
MAX_BONUS_MULTIPLIER = 20
MAX_GIVEAWAY_PRESETS = 25
ENTRANTS_PER_PAGE = 15
CARD_REFRESH_COALESCE_SECONDS = 1.2
SCHEDULER_IDLE_RECHECK_SECONDS = 30
MEMBER_FETCH_CONCURRENCY = 5


def validate_image_url(url: str | None) -> str | None:
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if (
        len(cleaned) > 500
        or any(ch.isspace() for ch in cleaned)
        or not lower.startswith(("https://", "http://"))
    ):
        raise Problem.from_key("giveaway.err.image_url")
    return cleaned


def validate_emoji(
    raw: str | None,
    default: str,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> str:
    if not (raw or "").strip():
        return default
    cleaned = resolve_single_emoji(raw, guild, bot=bot) or ""
    if CUSTOM_EMOJI_RE.fullmatch(cleaned):
        return cleaned
    if (
        len(cleaned) <= 16
        and not any(ch.isspace() for ch in cleaned)
        and not cleaned.isascii()
    ):
        return cleaned
    raise Problem.from_key("giveaway.err.emoji")


def validate_optional_emoji(
    raw: str | None,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> str | None:
    cleaned = resolve_single_emoji(raw, guild, bot=bot)
    if not cleaned:
        return None
    if parse_button_emoji(cleaned) is None:
        raise Problem.from_key("giveaway.err.emoji")
    return cleaned


def validate_hex_color(raw: str | None, default: str = "#6762D4") -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    match = HEX_COLOR_RE.fullmatch(cleaned)
    if not match:
        raise Problem.from_key("giveaway.err.hex_color")
    return f"#{match.group(1).upper()}"


def parse_hex_color(raw: str | None, fallback: int = Tone.BRAND.value) -> discord.Color:
    cleaned = (raw or "").strip()
    match = HEX_COLOR_RE.fullmatch(cleaned)
    if not match:
        return discord.Color(fallback)
    return discord.Color(int(match.group(1), 16))


def validate_button_label(raw: str) -> str:
    cleaned = raw.strip()
    if not 1 <= len(cleaned) <= 40:
        raise Problem.from_key("giveaway.err.button_label")
    return cleaned


def validate_preset_name(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not PRESET_NAME_RE.fullmatch(cleaned):
        raise Problem.from_key("gconfig.err.preset_name")
    return cleaned


def parse_message_id(raw: str) -> int:
    cleaned = raw.strip()
    if not cleaned.isdigit():
        raise Problem.from_key("giveaway.err.message_id")
    return int(cleaned)


def parse_entrants(raw: Any) -> dict[int, int]:
    parsed: dict[int, int] = {}
    if not isinstance(raw, dict):
        return parsed
    for uid_key, weight in raw.items():
        try:
            uid = int(str(uid_key).strip())
            parsed[uid] = max(1, int(weight))
        except (TypeError, ValueError):
            continue
    return parsed


def pick_weighted_winners(
    entrants: dict[str, int] | dict[int, int],
    count: int,
    rng: random.Random,
    *,
    eligible: set[int] | None = None,
    exclude: set[int] | None = None,
) -> list[int]:
    pool: dict[int, int] = {}
    for uid, weight in parse_entrants(entrants).items():
        if eligible is not None and uid not in eligible:
            continue
        if exclude and uid in exclude:
            continue
        pool[uid] = weight

    winners: list[int] = []
    target = min(max(1, count), len(pool))
    for _ in range(target):
        total = sum(pool.values())
        if total <= 0:
            break
        ticket = rng.randrange(total)
        acc = 0
        chosen = 0
        for uid, weight in pool.items():
            acc += weight
            if ticket < acc:
                chosen = uid
                break
        winners.append(chosen)
        pool.pop(chosen, None)
    return winners


def default_giveaway_template(lang: str = DEFAULT_LANGUAGE) -> GiveawayTemplateConfig:
    return GiveawayTemplateConfig(
        outside_text_active=t(lang, "gconfig.default.outside_active"),
        outside_text_ended=t(lang, "gconfig.default.outside_ended"),
        embed_color="#6762D4",
        title_active=t(lang, "gconfig.default.title_active"),
        title_ended=t(lang, "gconfig.default.title_ended"),
        prize_template=t(lang, "gconfig.default.prize_template"),
        host_line=t(lang, "gconfig.default.host_line"),
        ends_line=t(lang, "gconfig.default.ends_line"),
        ended_status_text=t(lang, "gconfig.default.ended_status_text"),
        entrants_line=t(lang, "gconfig.default.entrants_line"),
        winners_line=t(lang, "gconfig.default.winners_line"),
        requirements_line=t(lang, "gconfig.default.requirements_line"),
        banner_url=None,
        thumbnail_url=None,
        footer_template=t(lang, "gconfig.default.footer_template"),
        footer_icon_url=None,
        join_button_emoji="🎉",
        join_button_label=t(lang, "gconfig.default.join_label"),
        list_button_emoji="📋",
        list_button_label=t(lang, "gconfig.default.list_label"),
        customized=False,
    )


def _legacy_default_template(
    config: GuildConfig | None,
    lang: str = DEFAULT_LANGUAGE,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> GiveawayTemplateConfig:
    if config is not None and config.giveaway_template.customized:
        return config.giveaway_template
    base = default_giveaway_template(lang)
    if config is None:
        return base
    header_emoji = (
        resolve_single_emoji(config.giveaway_header_emoji, guild, bot=bot) or "🎉"
    )
    bullet_emoji = (
        resolve_single_emoji(config.giveaway_bullet_emoji, guild, bot=bot) or "🔹"
    )
    if header_emoji != "🎉":
        base.outside_text_active = t(lang, "giveaway.header.active", emoji=header_emoji)
        base.outside_text_ended = t(lang, "giveaway.header.ended", emoji=header_emoji)
    if bullet_emoji != "🔹":
        base.host_line = base.host_line.replace("🔹", bullet_emoji, 1)
        base.ends_line = base.ends_line.replace("🔹", bullet_emoji, 1)
        base.entrants_line = base.entrants_line.replace("🔹", bullet_emoji, 1)
        base.winners_line = base.winners_line.replace("🔹", bullet_emoji, 1)
        base.requirements_line = base.requirements_line.replace("🔹", bullet_emoji, 1)
    if config.giveaway_banner_url:
        base.banner_url = config.giveaway_banner_url
    if config.giveaway_thumbnail_url:
        base.thumbnail_url = config.giveaway_thumbnail_url
    return base


def resolve_giveaway_preset(
    config: GuildConfig | None,
    lang: str = DEFAULT_LANGUAGE,
    preset_name: str | None = None,
    *,
    strict: bool = False,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> tuple[str, GiveawayTemplateConfig]:
    if config is None:
        return "default", _legacy_default_template(None, lang, guild=guild, bot=bot)
    presets = config.giveaway_presets or built_in_giveaway_presets()
    requested = (preset_name or "").strip().lower()
    if requested:
        chosen = presets.get(requested)
        if chosen is None and requested in ("winter", "tet"):
            chosen = built_in_giveaway_presets().get(requested)
        if chosen is None:
            if strict:
                raise Problem.from_key(
                    "gconfig.err.preset_not_found", name=preset_name or requested
                )
            requested = config.active_giveaway_preset
        else:
            if requested == "default" and not chosen.customized:
                return "default", _legacy_default_template(
                    config, lang, guild=guild, bot=bot
                )
            return requested, chosen
    active = (config.active_giveaway_preset or "default").strip().lower()
    active_tpl = presets.get(active)
    if active_tpl is None and active in ("winter", "tet"):
        active_tpl = built_in_giveaway_presets().get(active)
    if active_tpl is not None:
        if active == "default" and not active_tpl.customized:
            return "default", _legacy_default_template(
                config, lang, guild=guild, bot=bot
            )
        return active, active_tpl
    return "default", _legacy_default_template(config, lang, guild=guild, bot=bot)


def effective_template(
    config: GuildConfig | None,
    lang: str = DEFAULT_LANGUAGE,
    preset_name: str | None = None,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> GiveawayTemplateConfig:
    _, tpl = resolve_giveaway_preset(
        config, lang, preset_name, strict=False, guild=guild, bot=bot
    )
    return tpl


def _safe_sub(template: str, **values: Any) -> str:
    result = template
    for key, value in values.items():
        result = result.replace(f"{{{key}}}", str(value))
    return result


def render_giveaway_header(
    giveaway: GiveawayData,
    config: GuildConfig | None = None,
    lang: str = DEFAULT_LANGUAGE,
    *,
    template: GiveawayTemplateConfig | None = None,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> str:
    tpl = template or effective_template(config, lang, guild=guild, bot=bot)
    raw_header = (
        tpl.outside_text_ended
        if giveaway.status != "active"
        else tpl.outside_text_active
    )
    return resolve_emoji_shortcodes(raw_header, guild, bot=bot)


def _unwrap_button(item: discord.ui.Item[Any]) -> discord.ui.Button[Any]:
    inner = getattr(item, "item", item)
    assert isinstance(inner, discord.ui.Button)
    return inner


def _format_giveaway_detail_lines(
    giveaway: GiveawayData,
    lang: str = DEFAULT_LANGUAGE,
    *,
    config: GuildConfig | None = None,
    template: GiveawayTemplateConfig | None = None,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> list[str]:
    ended = giveaway.status != "active"
    tpl = template or effective_template(config, lang, guild=guild, bot=bot)
    raw_bullet = config.giveaway_bullet_emoji if config else None
    bullet = resolve_single_emoji(raw_bullet, guild, bot=bot) or "🔹"
    parsed_entrants = parse_entrants(giveaway.entrants)
    entrants_count = len(parsed_entrants)
    tickets_count = sum(parsed_entrants.values())

    time_value = tpl.ended_status_text if ended else f"<t:{giveaway.ends_at}:R>"
    count_value = (
        f"{entrants_count:,} ({tickets_count:,})"
        if tickets_count > entrants_count
        else f"{entrants_count:,}"
    )

    lines: list[str] = []
    if tpl.ends_line:
        lines.append(_safe_sub(tpl.ends_line, time=time_value))
    if tpl.host_line:
        lines.append(_safe_sub(tpl.host_line, host=f"<@{giveaway.host_id}>"))
    if tpl.entrants_line:
        lines.append(_safe_sub(tpl.entrants_line, count=count_value))

    if ended and tpl.winners_line:
        if giveaway.winners:
            mentions = ", ".join(f"<@{uid}>" for uid in giveaway.winners)
            payout_note = (
                t(lang, "giveaway.card.payout_note", payout=giveaway.auto_coin_payout)
                if giveaway.paid_out and giveaway.auto_coin_payout
                else ""
            )
            winners_value = f"{mentions}{payout_note}"
        else:
            winners_value = t(lang, "giveaway.no_valid_winners")
        lines.append(_safe_sub(tpl.winners_line, winners=winners_value))

    requirements: list[str] = []
    if giveaway.required_role:
        requirements.append(
            t(lang, "giveaway.card.req_role", role_id=giveaway.required_role)
        )
    if giveaway.min_account_days:
        requirements.append(
            t(lang, "giveaway.card.req_account", days=giveaway.min_account_days)
        )
    if giveaway.min_server_days:
        requirements.append(
            t(lang, "giveaway.card.req_server", days=giveaway.min_server_days)
        )
    if giveaway.entry_cost_mooncoin:
        requirements.append(
            t(lang, "giveaway.card.req_fee", cost=giveaway.entry_cost_mooncoin)
        )
    if requirements and tpl.requirements_line:
        lines.append(_safe_sub(tpl.requirements_line, req=" • ".join(requirements)))

    perks: list[str] = []
    if giveaway.bonus_role and giveaway.bonus_multiplier > 1:
        perks.append(
            t(
                lang,
                "giveaway.card.perk_bonus",
                role_id=giveaway.bonus_role,
                mult=giveaway.bonus_multiplier,
            )
        )
    if giveaway.auto_coin_payout:
        perks.append(
            t(lang, "giveaway.card.perk_payout", payout=giveaway.auto_coin_payout)
        )
    if perks:
        lines.append(
            t(lang, "giveaway.card.perks_line", bullet=bullet, items=" • ".join(perks))
        )
    return [resolve_emoji_shortcodes(line, guild, bot=bot) for line in lines]


def _populate_giveaway_container(
    box: discord.ui.Container,
    giveaway: GiveawayData,
    lang: str = DEFAULT_LANGUAGE,
    *,
    guild: discord.Guild | None = None,
    config: GuildConfig | None = None,
    template: GiveawayTemplateConfig | None = None,
    bot: discord.Client | None = None,
    preview: bool = False,
) -> tuple[discord.ui.ActionRow, str | None, str | None]:
    ended = giveaway.status != "active"
    tpl = template or effective_template(
        config, lang, giveaway.template_name or None, guild=guild, bot=bot
    )
    prize_rendered = resolve_emoji_shortcodes(
        _safe_sub(tpl.prize_template, prize=giveaway.prize).strip()
        or f"**{giveaway.prize}**",
        guild,
        bot=bot,
    )
    custom_title = resolve_emoji_shortcodes(
        (tpl.title_ended if ended else tpl.title_active).strip(),
        guild,
        bot=bot,
    )
    header_displays: list[discord.ui.TextDisplay[Any]]
    if custom_title:
        header_displays = [
            discord.ui.TextDisplay(f"## {custom_title}"),
            discord.ui.TextDisplay(f"### {prize_rendered}"),
        ]
    else:
        header_displays = [discord.ui.TextDisplay(f"## {prize_rendered}")]

    guild_icon = guild_icon_url(guild)
    thumb_url = (
        sanitize_url(giveaway.thumbnail_url)
        or sanitize_url(tpl.thumbnail_url)
        or guild_icon
    )
    if thumb_url:
        box.add_item(
            discord.ui.Section(
                *header_displays,
                accessory=discord.ui.Thumbnail(media=thumb_url),
            )
        )
    else:
        for disp in header_displays:
            box.add_item(disp)

    box.add_item(ComponentV2Factory.separator())
    detail_lines = _format_giveaway_detail_lines(
        giveaway, lang, config=config, template=tpl, guild=guild, bot=bot
    )
    box.add_item(discord.ui.TextDisplay("\n".join(detail_lines) or prize_rendered))

    banner_url = sanitize_url(giveaway.banner_url) or sanitize_url(tpl.banner_url)
    gallery = ComponentV2Factory.media_gallery(banner_url)
    if gallery is not None:
        box.add_item(gallery)

    box.add_item(ComponentV2Factory.separator())
    footer_text = resolve_emoji_shortcodes(
        _safe_sub(tpl.footer_template, winners_count=giveaway.winners_count).strip(),
        guild,
        bot=bot,
    )
    if footer_text:
        box.add_item(discord.ui.TextDisplay(f"-# {footer_text}"))

    count = len(parse_entrants(giveaway.entrants))
    join_item, list_item = giveaway_button_items(
        giveaway.guild_id,
        giveaway.id,
        count=count,
        ended=ended,
        preview=preview,
        lang=lang,
        template=tpl,
        guild_obj=guild,
        bot=bot,
    )
    action_row: discord.ui.ActionRow = discord.ui.ActionRow(join_item, list_item)
    box.add_item(action_row)
    return action_row, thumb_url, banner_url


class GiveawayCardView(discord.ui.LayoutView):
    def __init__(
        self,
        giveaway: GiveawayData,
        lang: str = DEFAULT_LANGUAGE,
        *,
        guild: discord.Guild | None = None,
        config: GuildConfig | None = None,
        template: GiveawayTemplateConfig | None = None,
        bot: discord.Client | None = None,
    ) -> None:
        super().__init__(timeout=None)
        ended = giveaway.status != "active"
        tpl = template or effective_template(
            config, lang, giveaway.template_name or None, guild=guild, bot=bot
        )
        self.outside_text = render_giveaway_header(
            giveaway, config, lang, template=tpl, guild=guild, bot=bot
        ).strip()
        if self.outside_text:
            self.add_item(discord.ui.TextDisplay(self.outside_text))

        fallback_color = int(
            V2Palette.SUCCESS
            if (ended and giveaway.winners)
            else (V2Palette.WARNING if ended else V2Palette.BRAND)
        )
        self.accent_color = (
            parse_hex_color(tpl.embed_color, fallback_color).value
            if (tpl.customized or not ended)
            else fallback_color
        )
        self.container: discord.ui.Container = discord.ui.Container(
            accent_color=self.accent_color
        )
        self.action_row, self.thumbnail_url, self.banner_url = (
            _populate_giveaway_container(
                self.container,
                giveaway,
                lang,
                guild=guild,
                config=config,
                template=tpl,
                bot=bot,
                preview=False,
            )
        )
        self.add_item(self.container)

    @property
    def join_button(self) -> discord.ui.Button[Any]:
        return _unwrap_button(self.action_row.children[0])

    @property
    def list_button(self) -> discord.ui.Button[Any]:
        return _unwrap_button(self.action_row.children[1])

    @property
    def full_text(self) -> str:
        return "\n".join(
            c.content
            for c in self.walk_children()
            if isinstance(c, discord.ui.TextDisplay)
        )


def render_giveaway_card(
    giveaway: GiveawayData,
    lang: str = DEFAULT_LANGUAGE,
    *,
    guild: discord.Guild | None = None,
    config: GuildConfig | None = None,
    template: GiveawayTemplateConfig | None = None,
    bot: discord.Client | None = None,
) -> GiveawayCardView:
    return GiveawayCardView(
        giveaway,
        lang,
        guild=guild,
        config=config,
        template=template,
        bot=bot,
    )


def render_giveaway_embed(
    giveaway: GiveawayData,
    lang: str = DEFAULT_LANGUAGE,
    *,
    guild: discord.Guild | None = None,
    config: GuildConfig | None = None,
    template: GiveawayTemplateConfig | None = None,
    bot: discord.Client | None = None,
) -> discord.Embed:
    ended = giveaway.status != "active"
    tpl = template or effective_template(config, lang, guild=guild, bot=bot)
    prize_rendered = resolve_emoji_shortcodes(
        _safe_sub(tpl.prize_template, prize=giveaway.prize),
        guild,
        bot=bot,
    )
    custom_title = resolve_emoji_shortcodes(
        (tpl.title_ended if ended else tpl.title_active).strip(),
        guild,
        bot=bot,
    )

    lines: list[str] = []
    if custom_title:
        embed_title = custom_title
        if prize_rendered:
            lines.append(prize_rendered)
    else:
        embed_title = prize_rendered or resolve_emoji_shortcodes(
            f"**{giveaway.prize}**", guild, bot=bot
        )
    lines.extend(
        _format_giveaway_detail_lines(
            giveaway, lang, config=config, template=tpl, guild=guild, bot=bot
        )
    )

    fallback_tone = (
        Tone.SUCCESS
        if (ended and giveaway.winners)
        else (Tone.WARN if ended else Tone.BRAND)
    )
    embed = EmbedFactory.build(embed_title, "\n".join(lines), fallback_tone, lang=lang)
    if tpl.customized or not ended:
        embed.color = parse_hex_color(tpl.embed_color, fallback_tone.value)

    guild_icon = guild.icon.url if guild and guild.icon else None
    if guild is not None:
        embed.set_author(name=guild.name, icon_url=guild_icon)

    thumb = giveaway.thumbnail_url or tpl.thumbnail_url
    if thumb:
        embed.set_thumbnail(url=thumb)
    banner = giveaway.banner_url or tpl.banner_url
    if banner:
        embed.set_image(url=banner)

    footer_text = resolve_emoji_shortcodes(
        _safe_sub(tpl.footer_template, winners_count=giveaway.winners_count).strip(),
        guild,
        bot=bot,
    )
    footer_icon = tpl.footer_icon_url or guild_icon
    if footer_text:
        embed.set_footer(text=footer_text[:2048], icon_url=footer_icon)
    else:
        embed.remove_footer()
    if giveaway.ends_at > 0:
        embed.timestamp = datetime.fromtimestamp(giveaway.ends_at, tz=UTC)
    return embed


class GConfigHeaderModal(MoonModal):
    def __init__(
        self, panel: GiveawayConfigView, tpl: GiveawayTemplateConfig, lang: str
    ) -> None:
        super().__init__(title=t(lang, "gconfig.modal.header.title"), timeout=300)
        self.panel = panel
        self.outside_active: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.outside_text_active, required=False, max_length=250
        )
        self.outside_ended: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.outside_text_ended, required=False, max_length=250
        )
        self.title_active: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.title_active, required=False, max_length=200
        )
        self.title_ended: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.title_ended, required=False, max_length=200
        )
        self.prize_template: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.prize_template, required=True, max_length=200
        )
        for key, item in (
            ("gconfig.modal.outside_active", self.outside_active),
            ("gconfig.modal.outside_ended", self.outside_ended),
            ("gconfig.modal.title_active", self.title_active),
            ("gconfig.modal.title_ended", self.title_ended),
            ("gconfig.modal.prize_template", self.prize_template),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.save_changes(
            interaction,
            outside_text_active=self.outside_active.value.strip(),
            outside_text_ended=self.outside_ended.value.strip(),
            title_active=self.title_active.value.strip(),
            title_ended=self.title_ended.value.strip(),
            prize_template=self.prize_template.value.strip() or "**{prize}**",
        )


class GConfigFieldsModal(MoonModal):
    def __init__(
        self, panel: GiveawayConfigView, tpl: GiveawayTemplateConfig, lang: str
    ) -> None:
        super().__init__(title=t(lang, "gconfig.modal.fields.title"), timeout=300)
        self.panel = panel
        self.host_line: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.host_line, required=False, max_length=200
        )
        self.ends_line: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.ends_line, required=False, max_length=200
        )
        self.entrants_line: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.entrants_line, required=False, max_length=200
        )
        self.winners_line: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.winners_line, required=False, max_length=200
        )
        self.footer_template: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.footer_template, required=False, max_length=200
        )
        for key, item in (
            ("gconfig.modal.host_line", self.host_line),
            ("gconfig.modal.ends_line", self.ends_line),
            ("gconfig.modal.entrants_line", self.entrants_line),
            ("gconfig.modal.winners_line", self.winners_line),
            ("gconfig.modal.footer_template", self.footer_template),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.save_changes(
            interaction,
            host_line=self.host_line.value.strip(),
            ends_line=self.ends_line.value.strip(),
            entrants_line=self.entrants_line.value.strip(),
            winners_line=self.winners_line.value.strip(),
            footer_template=self.footer_template.value.strip(),
        )


class GConfigMediaModal(MoonModal):
    def __init__(
        self, panel: GiveawayConfigView, tpl: GiveawayTemplateConfig, lang: str
    ) -> None:
        super().__init__(title=t(lang, "gconfig.modal.media.title"), timeout=300)
        self.panel = panel
        self.banner_url: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.banner_url or "", required=False, max_length=500
        )
        self.thumbnail_url: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.thumbnail_url or "", required=False, max_length=500
        )
        self.embed_color: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.embed_color, required=False, max_length=16
        )
        self.ended_status_text: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.ended_status_text, required=False, max_length=100
        )
        self.footer_icon_url: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.footer_icon_url or "", required=False, max_length=500
        )
        for key, item in (
            ("gconfig.modal.banner_url", self.banner_url),
            ("gconfig.modal.thumbnail_url", self.thumbnail_url),
            ("gconfig.modal.embed_color", self.embed_color),
            ("gconfig.modal.ended_status_text", self.ended_status_text),
            ("gconfig.modal.footer_icon_url", self.footer_icon_url),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.save_changes(
            interaction,
            banner_url=validate_image_url(self.banner_url.value),
            thumbnail_url=validate_image_url(self.thumbnail_url.value),
            embed_color=validate_hex_color(self.embed_color.value),
            ended_status_text=(
                self.ended_status_text.value.strip()
                or t(self.panel.lang, "gconfig.default.ended_status_text")
            ),
            footer_icon_url=validate_image_url(self.footer_icon_url.value),
        )


class GConfigButtonsModal(MoonModal):
    def __init__(
        self, panel: GiveawayConfigView, tpl: GiveawayTemplateConfig, lang: str
    ) -> None:
        super().__init__(title=t(lang, "gconfig.modal.buttons.title"), timeout=300)
        self.panel = panel
        self.join_emoji: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.join_button_emoji or "", required=False, max_length=64
        )
        self.join_label: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.join_button_label, required=True, max_length=40
        )
        self.list_emoji: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.list_button_emoji or "", required=False, max_length=64
        )
        self.list_label: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.list_button_label, required=True, max_length=40
        )
        self.requirements_line: discord.ui.TextInput = discord.ui.TextInput(
            default=tpl.requirements_line, required=False, max_length=200
        )
        for key, item in (
            ("gconfig.modal.join_emoji", self.join_emoji),
            ("gconfig.modal.join_label", self.join_label),
            ("gconfig.modal.list_emoji", self.list_emoji),
            ("gconfig.modal.list_label", self.list_label),
            ("gconfig.modal.requirements_line", self.requirements_line),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.save_changes(
            interaction,
            join_button_emoji=validate_optional_emoji(
                self.join_emoji.value,
                guild=self.panel.guild,
                bot=self.panel.cog.bot,
            ),
            join_button_label=validate_button_label(self.join_label.value),
            list_button_emoji=validate_optional_emoji(
                self.list_emoji.value,
                guild=self.panel.guild,
                bot=self.panel.cog.bot,
            ),
            list_button_label=validate_button_label(self.list_label.value),
            requirements_line=self.requirements_line.value.strip(),
        )


class GConfigSavePresetModal(MoonModal):
    def __init__(self, panel: GiveawayConfigView, lang: str) -> None:
        super().__init__(title=t(lang, "gconfig.modal.preset.title")[:45], timeout=300)
        self.panel = panel
        self.name_input: discord.ui.TextInput = discord.ui.TextInput(
            placeholder=t(lang, "gconfig.modal.preset.placeholder"),
            required=True,
            max_length=24,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "gconfig.modal.preset.label")[:45],
                component=self.name_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        preset_name = validate_preset_name(self.name_input.value)
        await self.panel.save_as_preset(interaction, preset_name)


class _GConfigPresetSelect(discord.ui.Select):
    def __init__(
        self,
        presets: dict[str, GiveawayTemplateConfig],
        selected: str,
        active: str,
        lang: str,
    ) -> None:
        options: list[discord.SelectOption] = []
        for name in list(presets.keys())[:25]:
            badge = "⭐ " if name == active else ""
            options.append(
                discord.SelectOption(
                    label=f"{badge}{name}"[:100],
                    value=name,
                    description=t(
                        lang,
                        "gconfig.preset.active_desc"
                        if name == active
                        else "gconfig.preset.option_desc",
                    )[:100],
                    default=name == selected,
                )
            )
        super().__init__(
            placeholder=t(lang, "gconfig.preset.placeholder")[:150],
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GiveawayConfigView)
        await self.view.switch_preset(interaction, self.values[0])


class _GConfigButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        style: discord.ButtonStyle,
        row: int | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, row=row, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GiveawayConfigView)
        await self.view.handle_action(interaction, self.action)


class GiveawayConfigView(discord.ui.LayoutView):
    def __init__(
        self,
        cog: Giveaway,
        guild: discord.Guild,
        host_id: int,
        config: GuildConfig,
        *,
        selected_preset: str | None = None,
        preview_ended: bool = False,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.host_id = host_id
        self.lang = config.language
        self.preview_ended = preview_ended
        self.message: discord.Message | None = None
        self.selected_preset, tpl = resolve_giveaway_preset(
            config, self.lang, selected_preset
        )
        self.outside_text = ""
        self.accent_color = Tone.BRAND.value
        self.thumbnail_url: str | None = None
        self.banner_url: str | None = None
        self.container: discord.ui.Container = discord.ui.Container(
            accent_color=self.accent_color
        )
        self.action_row: discord.ui.ActionRow = discord.ui.ActionRow()
        self._build_items(config, tpl)

    def _sample_giveaway(self) -> GiveawayData:
        now = int(self.cog.clock())
        return GiveawayData(
            guild_id=self.guild.id,
            id=0,
            channel_id=0,
            host_id=self.host_id,
            prize="Discord Nitro Boost",
            winners_count=1,
            ends_at=now + 3600,
            created_at=now,
            entrants={str(self.host_id): 1, "1": 1},
            winners=[self.host_id] if self.preview_ended else [],
            status="ended" if self.preview_ended else "active",
            template_name=self.selected_preset,
        )

    def _build_items(self, config: GuildConfig, tpl: GiveawayTemplateConfig) -> None:
        self.clear_items()
        sample = self._sample_giveaway()
        ended = sample.status != "active"
        self.outside_text = render_giveaway_header(
            sample, config, self.lang, template=tpl, guild=self.guild, bot=self.cog.bot
        ).strip()
        if self.outside_text:
            self.add_item(discord.ui.TextDisplay(self.outside_text))

        fallback_color = int(
            V2Palette.SUCCESS
            if (ended and sample.winners)
            else (V2Palette.WARNING if ended else V2Palette.BRAND)
        )
        self.accent_color = (
            parse_hex_color(tpl.embed_color, fallback_color).value
            if (tpl.customized or not ended)
            else fallback_color
        )
        self.container = discord.ui.Container(accent_color=self.accent_color)
        self.action_row, self.thumbnail_url, self.banner_url = (
            _populate_giveaway_container(
                self.container,
                sample,
                self.lang,
                guild=self.guild,
                config=config,
                template=tpl,
                bot=self.cog.bot,
                preview=True,
            )
        )
        self.container.add_item(ComponentV2Factory.separator())
        self.container.add_item(
            discord.ui.ActionRow(
                _GConfigPresetSelect(
                    {**built_in_giveaway_presets(), **config.giveaway_presets},
                    self.selected_preset,
                    config.active_giveaway_preset,
                    self.lang,
                )
            )
        )
        self.container.add_item(
            discord.ui.ActionRow(
                _GConfigButton(
                    "header",
                    t(self.lang, "gconfig.btn.header"),
                    style=discord.ButtonStyle.primary,
                ),
                _GConfigButton(
                    "fields",
                    t(self.lang, "gconfig.btn.fields"),
                    style=discord.ButtonStyle.primary,
                ),
                _GConfigButton(
                    "media",
                    t(self.lang, "gconfig.btn.media"),
                    style=discord.ButtonStyle.primary,
                ),
                _GConfigButton(
                    "buttons",
                    t(self.lang, "gconfig.btn.buttons"),
                    style=discord.ButtonStyle.secondary,
                ),
            )
        )
        self.container.add_item(
            discord.ui.ActionRow(
                _GConfigButton(
                    "save_preset",
                    t(self.lang, "gconfig.btn.save_preset"),
                    style=discord.ButtonStyle.success,
                ),
                _GConfigButton(
                    "delete_preset",
                    t(self.lang, "gconfig.btn.delete_preset"),
                    style=discord.ButtonStyle.danger,
                    disabled=self.selected_preset == "default",
                ),
                _GConfigButton(
                    "toggle_state",
                    t(
                        self.lang,
                        "gconfig.btn.preview_active"
                        if self.preview_ended
                        else "gconfig.btn.preview_ended",
                    ),
                    style=discord.ButtonStyle.secondary,
                ),
                _GConfigButton(
                    "reset",
                    t(self.lang, "gconfig.btn.reset"),
                    style=discord.ButtonStyle.danger,
                ),
            )
        )
        self.container.add_item(ComponentV2Factory.footer(brand=self.guild.name))
        self.add_item(self.container)

    @property
    def join_button(self) -> discord.ui.Button[Any]:
        return _unwrap_button(self.action_row.children[0])

    @property
    def list_button(self) -> discord.ui.Button[Any]:
        return _unwrap_button(self.action_row.children[1])

    @property
    def full_text(self) -> str:
        return "\n".join(
            c.content
            for c in self.walk_children()
            if isinstance(c, discord.ui.TextDisplay)
        )

    def build_preview(self, config: GuildConfig) -> tuple[str, discord.Embed]:
        sample = self._sample_giveaway()
        _, tpl = resolve_giveaway_preset(
            config,
            self.lang,
            self.selected_preset,
            guild=self.guild,
            bot=self.cog.bot,
        )
        header = render_giveaway_header(
            sample, config, self.lang, template=tpl, guild=self.guild, bot=self.cog.bot
        )
        embed = render_giveaway_embed(
            sample,
            self.lang,
            guild=self.guild,
            config=config,
            template=tpl,
            bot=self.cog.bot,
        )
        return header, embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await require_event_manager(self.cog.bot, self.guild, interaction.user)
        return True

    async def switch_preset(
        self, interaction: discord.Interaction, preset_name: str
    ) -> None:
        await require_event_manager(self.cog.bot, self.guild, interaction.user)
        if interaction.message is not None:
            self.message = interaction.message
        config = await self.cog.bot.db.config(self.guild.id)
        merged_presets = {**built_in_giveaway_presets(), **config.giveaway_presets}
        if preset_name not in merged_presets:
            raise Problem.from_key("gconfig.err.preset_not_found", name=preset_name)
        self.selected_preset = preset_name
        updated = await self.cog.bot.db.configure(
            self.guild.id,
            giveaway_presets=merged_presets,
            active_giveaway_preset=preset_name,
        )
        await self.refresh(interaction, updated)

    async def save_as_preset(
        self, interaction: discord.Interaction, preset_name: str
    ) -> None:
        await require_event_manager(self.cog.bot, self.guild, interaction.user)
        if interaction.message is not None:
            self.message = interaction.message
        config = await self.cog.bot.db.config(self.guild.id)
        self.lang = config.language
        presets = dict(config.giveaway_presets)
        if preset_name not in presets and len(presets) >= MAX_GIVEAWAY_PRESETS:
            raise Problem.from_key(
                "gconfig.err.preset_limit", limit=MAX_GIVEAWAY_PRESETS
            )
        _, current_tpl = resolve_giveaway_preset(
            config, self.lang, self.selected_preset
        )
        saved_tpl = replace(current_tpl, customized=True)
        presets[preset_name] = saved_tpl
        self.selected_preset = preset_name
        changes: dict[str, Any] = {
            "giveaway_presets": presets,
            "active_giveaway_preset": preset_name,
        }
        if preset_name == "default":
            changes["giveaway_template"] = saved_tpl
        updated = await self.cog.bot.db.configure(self.guild.id, **changes)
        await self.refresh(interaction, updated)

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        await require_event_manager(self.cog.bot, self.guild, interaction.user)
        if interaction.message is not None:
            self.message = interaction.message
        config = await self.cog.bot.db.config(self.guild.id)
        self.lang = config.language
        _, tpl = resolve_giveaway_preset(config, self.lang, self.selected_preset)

        if action == "header":
            await api(
                "Mở bảng chỉnh tiêu đề Giveaway",
                interaction.response.send_modal(
                    GConfigHeaderModal(self, tpl, self.lang)
                ),
            )
        elif action == "fields":
            await api(
                "Mở bảng chỉnh dòng chi tiết Giveaway",
                interaction.response.send_modal(
                    GConfigFieldsModal(self, tpl, self.lang)
                ),
            )
        elif action == "media":
            await api(
                "Mở bảng chỉnh ảnh & màu Giveaway",
                interaction.response.send_modal(
                    GConfigMediaModal(self, tpl, self.lang)
                ),
            )
        elif action == "buttons":
            await api(
                "Mở bảng chỉnh nút bấm Giveaway",
                interaction.response.send_modal(
                    GConfigButtonsModal(self, tpl, self.lang)
                ),
            )
        elif action == "save_preset":
            await api(
                "Mở bảng lưu Template Giveaway mới",
                interaction.response.send_modal(
                    GConfigSavePresetModal(self, self.lang)
                ),
            )
        elif action == "delete_preset":
            if self.selected_preset == "default":
                raise Problem.from_key("gconfig.err.delete_default")
            presets = dict(config.giveaway_presets)
            presets.pop(self.selected_preset, None)
            self.selected_preset = "default"
            updated = await self.cog.bot.db.configure(
                self.guild.id,
                giveaway_presets=presets,
                active_giveaway_preset="default",
            )
            await self.refresh(interaction, updated)
        elif action == "toggle_state":
            self.preview_ended = not self.preview_ended
            await self.refresh(interaction, config)
        elif action == "reset":
            presets = dict(config.giveaway_presets)
            defaults = built_in_giveaway_presets()
            if self.selected_preset in defaults and self.selected_preset != "default":
                reset_tpl = defaults[self.selected_preset]
            else:
                reset_tpl = default_giveaway_template(self.lang)
            presets[self.selected_preset] = reset_tpl
            changes: dict[str, Any] = {"giveaway_presets": presets}
            if self.selected_preset == "default":
                changes.update(
                    giveaway_template=reset_tpl,
                    giveaway_banner_url=None,
                    giveaway_thumbnail_url=None,
                    giveaway_header_emoji="🎉",
                    giveaway_bullet_emoji="🔹",
                )
            updated = await self.cog.bot.db.configure(self.guild.id, **changes)
            await self.refresh(interaction, updated)

    async def save_changes(
        self, interaction: discord.Interaction, **updates: Any
    ) -> None:
        await require_event_manager(self.cog.bot, self.guild, interaction.user)
        config = await self.cog.bot.db.config(self.guild.id)
        self.lang = config.language
        _, current_tpl = resolve_giveaway_preset(
            config, self.lang, self.selected_preset
        )
        new_tpl = replace(current_tpl, customized=True, **updates)
        presets = dict(config.giveaway_presets)
        presets[self.selected_preset] = new_tpl
        changes: dict[str, Any] = {
            "giveaway_presets": presets,
            "active_giveaway_preset": self.selected_preset,
        }
        if self.selected_preset == "default":
            changes["giveaway_template"] = new_tpl
        updated = await self.cog.bot.db.configure(self.guild.id, **changes)
        await self.refresh(interaction, updated)

    async def refresh(
        self, interaction: discord.Interaction, config: GuildConfig
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        self.lang = config.language
        self.selected_preset, tpl = resolve_giveaway_preset(
            config, self.lang, self.selected_preset
        )
        self._build_items(config, tpl)
        if interaction.response.is_done():
            await api(
                "Làm mới xem trước cấu hình Giveaway",
                interaction.edit_original_response(view=self),
            )
        else:
            await api(
                "Làm mới xem trước cấu hình Giveaway",
                interaction.response.edit_message(view=self),
            )

    async def on_timeout(self) -> None:
        for child in self.walk_children():
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng cấu hình Giveaway đã hết hạn", self.message.edit(view=self)
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)


class Giveaway(MoonCog):
    def __init__(self, bot: Moonys, clock: Callable[[], float] = time.time) -> None:
        super().__init__(bot)
        self.clock = clock
        self.random = random.SystemRandom()
        self._next_due_at: int | None = None
        self._last_card_edit: dict[tuple[int, int], float] = {}
        self._pending_cards: dict[
            tuple[int, int],
            tuple[discord.Guild, GiveawayData, GuildConfig, discord.Message | None],
        ] = {}
        self._card_refresh_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}

    async def cog_load(self) -> None:
        if not self.check_giveaways.is_running():
            self.check_giveaways.start()

    async def cog_unload(self) -> None:
        if self.check_giveaways.is_running():
            self.check_giveaways.cancel()
        for task in list(self._card_refresh_tasks.values()):
            if not task.done():
                task.cancel()
        self._card_refresh_tasks.clear()
        self._pending_cards.clear()

    def _note_upcoming(self, ends_at: int) -> None:
        if self._next_due_at is None or ends_at < self._next_due_at:
            self._next_due_at = ends_at

    @tasks.loop(seconds=1)
    async def check_giveaways(self) -> None:
        now = int(self.clock())
        if self._next_due_at is not None and now < self._next_due_at:
            return
        try:
            await self.process_due(sync_next=True)
        except Exception:
            log.exception("Giveaway scheduler tick failed")
            self._next_due_at = now + 5

    @check_giveaways.before_loop
    async def _before_check_giveaways(self) -> None:
        await self.bot.wait_until_ready()

    async def process_due(self, *, sync_next: bool = False) -> int:
        now = int(self.clock())
        cutoff = now + SCHEDULER_IDLE_RECHECK_SECONDS if sync_next else now
        rows = await self.bot.db.due(GiveawayData, cutoff)
        processed = 0
        next_due: int | None = None
        for row in rows:
            giveaway = GiveawayData(**row)
            if giveaway.ends_at > now:
                if next_due is None or giveaway.ends_at < next_due:
                    next_due = giveaway.ends_at
                continue
            guild = self.bot.get_guild(giveaway.guild_id)
            if guild is None:
                continue
            try:
                ended = await self.finalize(guild, giveaway.id, scheduled=True)
                if ended is not None:
                    processed += 1
            except Problem as exc:
                log.warning(
                    "Could not finalize giveaway %s in guild %s: %s",
                    giveaway.id,
                    guild.id,
                    exc,
                )
        if sync_next:
            self._next_due_at = (
                next_due
                if next_due is not None
                else now + SCHEDULER_IDLE_RECHECK_SECONDS
            )
        return processed

    async def _require_manager(self, ctx: commands.Context) -> discord.Member:
        member = member_of(ctx)
        await require_event_manager(self.bot, guild_of(ctx), member)
        return member

    async def _verified_eligible_ids(
        self, guild: discord.Guild, entrants: dict[str, int]
    ) -> set[int]:
        eligible: set[int] = set()
        uncached: list[int] = []
        for uid in parse_entrants(entrants):
            member = guild.get_member(uid)
            if member is not None:
                if not member.bot:
                    eligible.add(uid)
            else:
                uncached.append(uid)

        if not uncached:
            return eligible

        sem = asyncio.Semaphore(MEMBER_FETCH_CONCURRENCY)

        async def _check_uncached(uid: int) -> int | None:
            async with sem:
                try:
                    fetched = await guild.fetch_member(uid)
                    return None if fetched.bot else uid
                except discord.NotFound:
                    return None
                except (discord.HTTPException, AttributeError):
                    return uid

        results = await asyncio.gather(*(_check_uncached(uid) for uid in uncached))
        for verified_uid in results:
            if verified_uid is not None:
                eligible.add(verified_uid)
        return eligible

    async def _enter_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        giveaway_id: int,
        *,
        allow_toggle_leave: bool,
    ) -> tuple[GiveawayData, str, int, int | None]:
        if member.bot:
            raise Problem.from_key("giveaway.err.bots_banned")

        uid_key = str(member.id)
        role_ids = {r.id for r in member.roles}
        now_dt = discord.utils.utcnow()

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):

            async def mutate(
                tx: Transaction,
            ) -> tuple[GiveawayData, str, int, int | None]:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if (
                    current is None
                    or current.status != "active"
                    or current.ends_at <= int(self.clock())
                ):
                    raise Problem.from_key("giveaway.err.ended")

                if uid_key in current.entrants:
                    if allow_toggle_leave and current.entry_cost_mooncoin == 0:
                        current.entrants.pop(uid_key, None)
                        await tx.put(current)
                        return current, "left", 0, None
                    tickets = current.entrants[uid_key]
                    raise Problem.from_key(
                        "giveaway.err.already_joined", tickets=tickets
                    )

                if current.required_role and current.required_role not in role_ids:
                    raise Problem.from_key(
                        "giveaway.err.need_role", role_id=current.required_role
                    )

                if current.min_account_days > 0:
                    account_days = (now_dt - member.created_at).total_seconds() / 86400
                    if account_days < current.min_account_days:
                        raise Problem.from_key(
                            "giveaway.err.account_age", days=current.min_account_days
                        )

                if current.min_server_days > 0:
                    if member.joined_at is None:
                        raise Problem.from_key("giveaway.err.server_join_unknown")
                    server_days = (now_dt - member.joined_at).total_seconds() / 86400
                    if server_days < current.min_server_days:
                        raise Problem.from_key(
                            "giveaway.err.server_days", days=current.min_server_days
                        )

                weight = (
                    current.bonus_multiplier
                    if current.bonus_role
                    and current.bonus_role in role_ids
                    and current.bonus_multiplier > 1
                    else 1
                )

                balance: int | None = None
                if current.entry_cost_mooncoin > 0:
                    wallet = await tx.get(UserEconomy, guild.id, member.id)
                    charge(wallet, current.entry_cost_mooncoin)
                    await tx.put(wallet)
                    balance = wallet.balance

                current.entrants[uid_key] = weight
                await tx.put(current)
                return current, "joined", weight, balance

            return await self.bot.db.mutate(guild.id, (member.id,), mutate)

    async def _flush_scheduled_card(self, key: tuple[int, int], delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            pending = self._pending_cards.pop(key, None)
            if pending is None:
                return
            guild, giveaway, config, message = pending
            self._last_card_edit[key] = time.monotonic()
            await self._refresh_card(guild, giveaway, config, message=message)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Coalesced giveaway card refresh failed for %s", key)
        finally:
            self._card_refresh_tasks.pop(key, None)
            if key in self._pending_cards and key not in self._card_refresh_tasks:
                self._card_refresh_tasks[key] = asyncio.create_task(
                    self._flush_scheduled_card(key, CARD_REFRESH_COALESCE_SECONDS)
                )

    def _cancel_scheduled_card(self, guild_id: int, giveaway_id: int) -> None:
        key = (guild_id, giveaway_id)
        self._pending_cards.pop(key, None)
        task = self._card_refresh_tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        self._last_card_edit.pop(key, None)

    async def _update_card_fast(
        self,
        guild: discord.Guild,
        giveaway: GiveawayData,
        config: GuildConfig,
        *,
        message: discord.Message | None = None,
    ) -> None:
        key = (guild.id, giveaway.id)
        now = time.monotonic()
        elapsed = now - self._last_card_edit.get(key, -1e9)
        if (
            elapsed >= CARD_REFRESH_COALESCE_SECONDS
            and key not in self._card_refresh_tasks
        ):
            self._last_card_edit[key] = now
            await self._refresh_card(guild, giveaway, config, message=message)
            return
        self._pending_cards[key] = (guild, giveaway, config, message)
        if key not in self._card_refresh_tasks:
            delay = max(0.05, CARD_REFRESH_COALESCE_SECONDS - elapsed)
            self._card_refresh_tasks[key] = asyncio.create_task(
                self._flush_scheduled_card(key, delay)
            )

    async def _refresh_card(
        self,
        guild: discord.Guild,
        giveaway: GiveawayData,
        config: GuildConfig,
        *,
        message: discord.Message | None = None,
    ) -> None:
        lang = config.language
        tpl = effective_template(config, lang, giveaway.template_name or None)
        card_view = render_giveaway_card(
            giveaway,
            lang,
            guild=guild,
            config=config,
            template=tpl,
            bot=self.bot,
        )

        target_msg = message
        if target_msg is None:
            channel = guild.get_channel(giveaway.channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    target_msg = await api(
                        "Tải tin nhắn Giveaway", channel.fetch_message(giveaway.id)
                    )
                except Problem as exc:
                    log.warning("Could not fetch giveaway %s: %s", giveaway.id, exc)
                    return
        if target_msg is not None:
            await attempt(
                "Cập nhật thẻ Giveaway",
                target_msg.edit(view=card_view),
            )

    @hybrid(name="gconfig")
    @is_event_manager()
    async def gconfig(self, ctx: commands.Context) -> None:
        """Tùy chỉnh giao diện Giveaway, emoji, GIF banner, màu sắc và nút bấm."""
        await acknowledge(ctx, True)
        guild = guild_of(ctx)
        await require_event_manager(self.bot, guild, ctx.author)
        config = await self.bot.db.config(guild.id)
        view = GiveawayConfigView(self, guild, ctx.author.id, config)
        message = await api(
            "Gửi xem trước cấu hình Giveaway",
            ctx.send(view=view, ephemeral=True),
        )
        view.message = message

    event_manager_group = app_commands.Group(
        name="event-manager",
        description="Quản lý quyền Event Manager tổ chức Giveaway.",
        guild_only=True,
    )

    @event_manager_group.command(
        name="add",
        description="Cấp quyền Event Manager (quản lý Giveaway) cho Role hoặc thành viên.",
    )
    @is_guild_owner()
    @app_commands.describe(
        role="Role được cấp quyền Event Manager (tùy chọn)",
        user="Thành viên được cấp quyền Event Manager (tùy chọn)",
    )
    async def add_event_manager(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        user: discord.Member | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)
        if role is None and user is None:
            raise Problem.from_key("event_manager.err.target_required")
        if role is not None and role.is_default():
            raise Problem.from_key("event_manager.err.everyone_role")
        if user is not None and user.bot:
            raise Problem.from_key("event_manager.err.bot_user")

        await acknowledge(interaction, private=True)
        added: list[str] = []
        existing: list[str] = []
        async with self.bot.locks.for_key(("event_manager", guild.id)):
            config = await self.bot.db.config(guild.id)
            roles = list(config.event_manager_role_ids)
            users = list(config.event_manager_user_ids)
            updates: dict[str, Any] = {}
            if role is not None:
                if role.id in roles:
                    existing.append(role.mention)
                else:
                    roles.append(role.id)
                    updates["event_manager_role_ids"] = roles
                    added.append(role.mention)
            if user is not None:
                if user.id in users:
                    existing.append(user.mention)
                else:
                    users.append(user.id)
                    updates["event_manager_user_ids"] = users
                    added.append(user.mention)
            if updates:
                await self.bot.db.configure(guild.id, **updates)

        if not added:
            await respond(
                interaction,
                t(lang, "event_manager.added_title"),
                t(lang, "event_manager.already_present", targets=", ".join(existing)),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return
        note = (
            t(lang, "event_manager.already_note", targets=", ".join(existing))
            if existing
            else ""
        )
        await respond(
            interaction,
            t(lang, "event_manager.added_title"),
            t(lang, "event_manager.added_body", targets=", ".join(added), note=note),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @event_manager_group.command(
        name="remove",
        description="Gỡ quyền Event Manager (quản lý Giveaway) khỏi Role hoặc thành viên.",
    )
    @is_guild_owner()
    @app_commands.describe(
        role="Role cần gỡ quyền Event Manager (tùy chọn)",
        user="Thành viên cần gỡ quyền Event Manager (tùy chọn)",
    )
    async def remove_event_manager(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        user: discord.Member | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)
        if role is None and user is None:
            raise Problem.from_key("event_manager.err.target_required")

        await acknowledge(interaction, private=True)
        removed: list[str] = []
        missing: list[str] = []
        async with self.bot.locks.for_key(("event_manager", guild.id)):
            config = await self.bot.db.config(guild.id)
            roles = list(config.event_manager_role_ids)
            users = list(config.event_manager_user_ids)
            updates: dict[str, Any] = {}
            if role is not None:
                if role.id in roles:
                    roles.remove(role.id)
                    updates["event_manager_role_ids"] = roles
                    removed.append(role.mention)
                else:
                    missing.append(role.mention)
            if user is not None:
                if user.id in users:
                    users.remove(user.id)
                    updates["event_manager_user_ids"] = users
                    removed.append(user.mention)
                else:
                    missing.append(user.mention)
            if updates:
                await self.bot.db.configure(guild.id, **updates)

        if not removed:
            await respond(
                interaction,
                t(lang, "event_manager.removed_title"),
                t(lang, "event_manager.not_found", targets=", ".join(missing)),
                Tone.WARN,
                private=True,
                lang=lang,
            )
            return
        note = (
            t(lang, "event_manager.missing_note", targets=", ".join(missing))
            if missing
            else ""
        )
        await respond(
            interaction,
            t(lang, "event_manager.removed_title"),
            t(
                lang,
                "event_manager.removed_body",
                targets=", ".join(removed),
                note=note,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @event_manager_group.command(
        name="list",
        description="Xem danh sách Role và thành viên được cấp quyền Event Manager.",
    )
    @is_guild_owner()
    async def event_managers(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, private=True)
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        roles_text = "\n".join(
            f"• <@&{rid}> (`{rid}`)" for rid in config.event_manager_role_ids
        ) or t(lang, "event_manager.empty")
        users_text = "\n".join(
            f"• <@{uid}> (`{uid}`)" for uid in config.event_manager_user_ids
        ) or t(lang, "event_manager.empty")
        bot_owner_line = (
            t(lang, "whitelist.bot_owner_line", owner_bot_id=self.bot.settings.owner_id)
            if self.bot.settings.owner_id
            else ""
        )
        await respond(
            interaction,
            t(lang, "event_manager.list_title"),
            t(
                lang,
                "event_manager.list_body",
                owner_id=guild.owner_id or 0,
                bot_owner_line=bot_owner_line,
                role_count=len(config.event_manager_role_ids),
                roles=roles_text,
                user_count=len(config.event_manager_user_ids),
                users=users_text,
            ),
            Tone.BRAND,
            private=True,
            lang=lang,
        )

    @hybrid()
    @is_event_manager()
    @app_commands.describe(
        prize="Tên phần thưởng giveaway",
        duration="Thời lượng (VD: 30s, 10m, 2h, 1d, 1d12h)",
        winners="Số lượng người chiến thắng (1-50)",
        channel="Kênh đăng giveaway (mặc định là kênh hiện tại)",
        required_role="Role bắt buộc phải có để tham gia",
        min_account_days="Tuổi tài khoản Discord tối thiểu (ngày)",
        min_server_days="Số ngày ở trong server tối thiểu",
        entry_cost_mooncoin="Phí tham gia bằng MoonCoin",
        bonus_role="Role được nhân thêm phiếu rút thăm",
        bonus_multiplier="Hệ số nhân phiếu cho bonus_role (1-20)",
        auto_coin_payout="Số MoonCoin tự động cộng cho mỗi người thắng",
        banner_url="URL ảnh/GIF banner chân trang ghi đè (tùy chọn)",
        thumbnail_url="URL ảnh thumbnail ghi đè (tùy chọn)",
        template="Tên Template Giveaway đã lưu (bỏ trống sẽ dùng mẫu đang kích hoạt)",
    )
    async def gcreate(
        self,
        ctx: commands.Context,
        prize: str,
        duration: str,
        winners: int = 1,
        channel: discord.TextChannel | None = None,
        required_role: discord.Role | None = None,
        min_account_days: int = 0,
        min_server_days: int = 0,
        entry_cost_mooncoin: int = 0,
        bonus_role: discord.Role | None = None,
        bonus_multiplier: int = 1,
        auto_coin_payout: int = 0,
        banner_url: str | None = None,
        thumbnail_url: str | None = None,
        template: str | None = None,
    ) -> None:
        """Tạo giveaway lưu database tự động kết thúc và trả thưởng."""
        await acknowledge(ctx, True)
        host = await self._require_manager(ctx)
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        chosen_template_name, tpl = resolve_giveaway_preset(
            config, lang, template, strict=bool(template and template.strip())
        )

        prize_text = prize.strip()
        if not 1 <= len(prize_text) <= 250:
            raise Problem.from_key("giveaway.err.prize_length")
        seconds = parse_duration(duration)
        if not 1 <= winners <= MAX_WINNERS:
            raise Problem.from_key(
                "giveaway.err.winners_range", max_winners=MAX_WINNERS
            )
        if not 0 <= min_account_days <= 3650 or not 0 <= min_server_days <= 3650:
            raise Problem.from_key("giveaway.err.days_range")
        if not 0 <= entry_cost_mooncoin <= MAX_AMOUNT:
            raise Problem.from_key(
                "giveaway.err.entry_cost_range", max_amount=MAX_AMOUNT
            )
        if not 0 <= auto_coin_payout <= MAX_AMOUNT:
            raise Problem.from_key("giveaway.err.payout_range", max_amount=MAX_AMOUNT)
        if not 1 <= bonus_multiplier <= MAX_BONUS_MULTIPLIER:
            raise Problem.from_key(
                "giveaway.err.bonus_range", max_bonus=MAX_BONUS_MULTIPLIER
            )
        if bonus_multiplier > 1 and bonus_role is None:
            raise Problem.from_key("giveaway.err.bonus_role_needed")
        if required_role and required_role.is_default():
            raise Problem.from_key("giveaway.err.required_role_everyone")
        if bonus_role and bonus_role.is_default():
            raise Problem.from_key("giveaway.err.bonus_role_everyone")

        valid_banner = validate_image_url(banner_url)
        valid_thumb = validate_image_url(thumbnail_url)

        target_channel = channel or ctx.channel
        if not isinstance(target_channel, discord.TextChannel):
            raise Problem.from_key("giveaway.err.text_channel")
        if target_channel.id == config.trap:
            raise Problem.from_key("giveaway.err.in_trap")

        now = int(self.clock())
        draft = GiveawayData(
            guild_id=guild.id,
            id=0,
            channel_id=target_channel.id,
            host_id=host.id,
            prize=prize_text,
            winners_count=winners,
            ends_at=now + seconds,
            created_at=now,
            required_role=required_role.id if required_role else 0,
            min_account_days=min_account_days,
            min_server_days=min_server_days,
            entry_cost_mooncoin=entry_cost_mooncoin,
            bonus_role=bonus_role.id if bonus_role else 0,
            bonus_multiplier=bonus_multiplier if bonus_role else 1,
            auto_coin_payout=auto_coin_payout,
            banner_url=valid_banner,
            thumbnail_url=valid_thumb,
            template_name=chosen_template_name,
        )
        # Send the Components V2 card once (buttons resolve message.id when id=0); skip extra edit and emoji reactions.
        card_view = render_giveaway_card(
            draft, lang, guild=guild, config=config, template=tpl, bot=self.bot
        )
        message = await api(
            "Đăng tin nhắn Giveaway",
            target_channel.send(view=card_view),
        )
        draft.id = message.id
        try:
            await self.bot.db.save(draft)
        except Exception:
            await attempt("Xóa tin Giveaway chưa hoàn tất", message.delete())
            raise
        self._note_upcoming(draft.ends_at)

        await respond(
            ctx,
            t(lang, "giveaway.created_title"),
            t(
                lang,
                "giveaway.created_body",
                prize=draft.prize,
                channel=target_channel.mention,
                id=draft.id,
                ends_at=draft.ends_at,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @gcreate.autocomplete("template")
    async def gcreate_template_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        config = await self.bot.db.config(interaction.guild.id)
        query = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        preset_names = list(config.giveaway_presets)
        for builtin_key in ("winter", "tet"):
            if builtin_key not in preset_names:
                preset_names.append(builtin_key)
        for name in preset_names:
            if query and query not in name.lower():
                continue
            label = (
                f"⭐ {name} (đang kích hoạt)"
                if name == config.active_giveaway_preset
                else name
            )
            choices.append(app_commands.Choice(name=label[:100], value=name))
        return choices[:25]

    @hybrid()
    @is_event_manager()
    @app_commands.describe(message_id="ID tin nhắn giveaway cần kết thúc ngay")
    async def gend(self, ctx: commands.Context, message_id: str) -> None:
        """Kết thúc ngay một giveaway đang chạy và quay chọn người thắng."""
        await acknowledge(ctx, True)
        await self._require_manager(ctx)
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        giveaway_id = parse_message_id(message_id)
        ended = await self.finalize(guild, giveaway_id, scheduled=False)
        assert ended is not None
        winners_text = (
            ", ".join(f"<@{uid}>" for uid in ended.winners)
            if ended.winners
            else t(lang, "giveaway.no_valid_winners")
        )
        await respond(
            ctx,
            t(lang, "giveaway.ended_title"),
            t(
                lang,
                "giveaway.ended_body",
                prize=ended.prize,
                id=ended.id,
                winners=winners_text,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    @is_event_manager()
    @app_commands.describe(
        message_id="ID tin nhắn giveaway đã kết thúc",
        winners="Số lượng người thắng mới (tùy chọn)",
    )
    async def greroll(
        self,
        ctx: commands.Context,
        message_id: str,
        winners: int | None = None,
    ) -> None:
        """Quay chọn lại người thắng mới cho giveaway đã kết thúc."""
        await acknowledge(ctx, True)
        await self._require_manager(ctx)
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        giveaway_id = parse_message_id(message_id)
        if winners is not None and not 1 <= winners <= MAX_WINNERS:
            raise Problem.from_key(
                "giveaway.err.winners_range", max_winners=MAX_WINNERS
            )

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            existing = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if existing is None:
                raise Problem.from_key("giveaway.err.not_found")
            if existing.status == "active":
                raise Problem.from_key("giveaway.err.still_running")
            if not existing.entrants:
                raise Problem.from_key("giveaway.err.no_entrants")

            eligible = await self._verified_eligible_ids(guild, existing.entrants)
            count = winners or existing.winners_count
            previous = set(existing.winners)
            picked = pick_weighted_winners(
                existing.entrants,
                count,
                self.random,
                eligible=eligible,
                exclude=previous,
            )
            if len(picked) < count:
                fallback = pick_weighted_winners(
                    existing.entrants,
                    count - len(picked),
                    self.random,
                    eligible=eligible,
                    exclude=set(picked),
                )
                picked.extend(fallback)
            if not picked:
                raise Problem.from_key("giveaway.err.no_eligible")

            async def update(tx: Transaction) -> GiveawayData:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status == "active":
                    raise Problem.from_key("giveaway.err.cannot_reroll")
                current.winners = picked
                await tx.put(current)
                return current

            updated = await self.bot.db.run(update)

        self._cancel_scheduled_card(guild.id, updated.id)
        mentions = ", ".join(f"<@{uid}>" for uid in updated.winners)
        note = (
            t(lang, "giveaway.reroll_payout_note")
            if updated.paid_out and updated.auto_coin_payout
            else ""
        )
        channel = guild.get_channel(updated.channel_id)
        post_tasks: list[Any] = [self._refresh_card(guild, updated, config)]
        if isinstance(channel, discord.TextChannel):
            post_tasks.append(
                attempt(
                    "Thông báo kết quả quay lại Giveaway",
                    channel.send(
                        content=mentions,
                        embed=EmbedFactory.build(
                            t(lang, "giveaway.reroll_post_title"),
                            t(
                                lang,
                                "giveaway.reroll_post_body",
                                prize=resolve_emoji_shortcodes(
                                    updated.prize, guild, bot=self.bot
                                ),
                                mentions=mentions,
                                note=note,
                            ),
                            Tone.SUCCESS,
                            lang=lang,
                        ),
                        allowed_mentions=discord.AllowedMentions(users=True),
                    ),
                )
            )
        await asyncio.gather(*post_tasks)
        await respond(
            ctx,
            t(lang, "giveaway.reroll_title"),
            t(
                lang,
                "giveaway.reroll_body",
                prize=updated.prize,
                id=updated.id,
                mentions=mentions,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    @is_event_manager()
    async def glist(self, ctx: commands.Context) -> None:
        """Xem danh sách tất cả giveaway đang diễn ra trong server."""
        await self._require_manager(ctx)
        await acknowledge(ctx, False)
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        rows = await self.bot.db.ranked(GiveawayData, guild.id, 100)
        active = [GiveawayData(**row) for row in rows if row.get("status") == "active"]
        active.sort(key=lambda g: g.ends_at)
        if not active:
            await respond(
                ctx,
                t(lang, "giveaway.list_title"),
                t(lang, "giveaway.list_empty"),
                Tone.BRAND,
                lang=lang,
            )
            return
        lines: list[str] = []
        for index, item in enumerate(active[:20], 1):
            link = (
                f"https://discord.com/channels/{guild.id}/{item.channel_id}/{item.id}"
            )
            extras: list[str] = []
            if item.entry_cost_mooncoin:
                extras.append(
                    t(lang, "giveaway.list_fee", cost=item.entry_cost_mooncoin)
                )
            if item.auto_coin_payout:
                extras.append(
                    t(lang, "giveaway.list_payout", payout=item.auto_coin_payout)
                )
            extra_text = f" • {', '.join(extras)}" if extras else ""
            lines.append(
                t(
                    lang,
                    "giveaway.list_item",
                    index=index,
                    prize=item.prize,
                    link=link,
                    id=item.id,
                    entrants=len(parse_entrants(item.entrants)),
                    winners=item.winners_count,
                    ends_at=item.ends_at,
                    extras=extra_text,
                )
            )
        await respond(
            ctx,
            t(lang, "giveaway.list_title"),
            "\n\n".join(lines),
            Tone.BRAND,
            lang=lang,
        )

    async def handle_list(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None:
        await acknowledge(interaction, private=True)
        config, giveaway = await asyncio.gather(
            self.bot.db.config(guild.id),
            self.bot.db.find(GiveawayData, guild.id, giveaway_id),
        )
        lang = config.language
        if giveaway is None:
            raise Problem.from_key("giveaway.err.not_found")
        parsed = parse_entrants(giveaway.entrants)
        title = t(lang, "giveaway.list_modal.title", prize=giveaway.prize)
        if not parsed:
            await respond(
                interaction,
                title,
                t(lang, "giveaway.list_modal.empty"),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        ordered = sorted(parsed.items(), key=lambda pair: (-pair[1], pair[0]))
        total_entrants = len(ordered)
        total_tickets = sum(weight for _, weight in ordered)
        summary = t(
            lang,
            "giveaway.list_modal.summary",
            entrants=total_entrants,
            tickets=total_tickets,
        )

        pages: list[discord.Embed] = []
        for start in range(0, total_entrants, ENTRANTS_PER_PAGE):
            chunk = ordered[start : start + ENTRANTS_PER_PAGE]
            rows = [
                t(
                    lang,
                    "giveaway.list_modal.row",
                    index=idx,
                    uid=uid,
                    weight=weight,
                    chance=f"{(weight / total_tickets) * 100:.1f}",
                )
                for idx, (uid, weight) in enumerate(chunk, start + 1)
            ]
            body = f"{summary}\n\n" + "\n".join(rows)
            pages.append(EmbedFactory.build(title, body, Tone.BRAND, lang=lang))

        if len(pages) == 1:
            if interaction.response.is_done():
                await api(
                    "Gửi danh sách người tham gia Giveaway",
                    interaction.followup.send(embed=pages[0], ephemeral=True),
                )
            else:
                await api(
                    "Gửi danh sách người tham gia Giveaway",
                    interaction.response.send_message(embed=pages[0], ephemeral=True),
                )
            return

        view = GiveawayEntrantsView(
            interaction.user.id, pages, lang=lang, interaction=interaction
        )
        if interaction.response.is_done():
            sent = await api(
                "Gửi danh sách người tham gia có phân trang",
                interaction.followup.send(
                    embed=pages[0], view=view, ephemeral=True, wait=True
                ),
            )
            view.message = sent
        else:
            await api(
                "Gửi danh sách người tham gia có phân trang",
                interaction.response.send_message(
                    embed=pages[0], view=view, ephemeral=True
                ),
            )

    async def handle_join(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None:
        await acknowledge(interaction, private=True)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await api(
                "Tải thông tin thành viên", guild.fetch_member(interaction.user.id)
            )
        )

        updated, outcome, weight, remaining_balance = await self._enter_member(
            guild, member, giveaway_id, allow_toggle_leave=True
        )

        entrants_count = len(parse_entrants(updated.entrants))
        if outcome == "left":
            await respond(
                interaction,
                t(lang, "giveaway.left_title"),
                t(
                    lang,
                    "giveaway.left_body",
                    prize=updated.prize,
                    entrants=entrants_count,
                ),
                Tone.WARN,
                private=True,
                lang=lang,
            )
        else:
            details = [
                t(
                    lang,
                    "giveaway.joined_body",
                    prize=updated.prize,
                    weight=weight,
                    entrants=entrants_count,
                )
            ]
            if updated.entry_cost_mooncoin and remaining_balance is not None:
                details.append(
                    t(
                        lang,
                        "giveaway.joined_fee",
                        cost=updated.entry_cost_mooncoin,
                        balance=remaining_balance,
                    )
                )
            await respond(
                interaction,
                t(lang, "giveaway.joined_title"),
                "\n".join(details),
                Tone.SUCCESS,
                private=True,
                lang=lang,
            )

        await self._update_card_fast(
            guild, updated, config, message=interaction.message
        )

    async def finalize(
        self,
        guild: discord.Guild,
        giveaway_id: int,
        *,
        scheduled: bool = False,
    ) -> GiveawayData | None:
        config = await self.bot.db.config(guild.id)
        lang = config.language
        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            existing = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if existing is None or existing.status != "active":
                if scheduled:
                    return None
                raise Problem.from_key("giveaway.err.not_active")

            eligible = await self._verified_eligible_ids(guild, existing.entrants)

            async def complete(tx: Transaction) -> GiveawayData | None:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status != "active":
                    if scheduled:
                        return None
                    raise Problem.from_key("giveaway.err.not_active")
                fresh_ids = set(parse_entrants(current.entrants)) - set(
                    parse_entrants(existing.entrants)
                )
                picked = pick_weighted_winners(
                    current.entrants,
                    current.winners_count,
                    self.random,
                    eligible=eligible | fresh_ids,
                )
                current.winners = picked
                current.status = "ended"
                if current.auto_coin_payout > 0 and picked and not current.paid_out:
                    for winner_id in picked:
                        wallet = await tx.get(UserEconomy, guild.id, winner_id)
                        wallet.balance += current.auto_coin_payout
                        await tx.put(wallet)
                    current.paid_out = True
                await tx.put(current)
                return current

            ended = await self.bot.db.mutate(guild.id, tuple(parse_entrants(existing.entrants)), complete)
            if ended is None:
                return None

        self._cancel_scheduled_card(guild.id, ended.id)
        post_tasks: list[Any] = [self._refresh_card(guild, ended, config)]
        channel = guild.get_channel(ended.channel_id)
        if isinstance(channel, discord.TextChannel):
            if ended.winners:
                mentions = ", ".join(f"<@{uid}>" for uid in ended.winners)
                payout_line = (
                    t(lang, "giveaway.announce_payout", payout=ended.auto_coin_payout)
                    if ended.paid_out and ended.auto_coin_payout
                    else ""
                )
                post_tasks.append(
                    attempt(
                        "Công bố người thắng Giveaway",
                        channel.send(
                            content=mentions,
                            embed=EmbedFactory.build(
                                t(lang, "giveaway.announce_title"),
                                t(
                                    lang,
                                    "giveaway.announce_body",
                                    prize=resolve_emoji_shortcodes(
                                        ended.prize, guild, bot=self.bot
                                    ),
                                    mentions=mentions,
                                    payout_line=payout_line,
                                ),
                                Tone.SUCCESS,
                                lang=lang,
                            ),
                            allowed_mentions=discord.AllowedMentions(users=True),
                        ),
                    )
                )
            else:
                post_tasks.append(
                    attempt(
                        "Thông báo Giveaway không có người tham gia",
                        channel.send(
                            embed=EmbedFactory.build(
                                t(lang, "giveaway.announce_empty_title"),
                                t(
                                    lang,
                                    "giveaway.announce_empty_body",
                                    prize=resolve_emoji_shortcodes(
                                        ended.prize, guild, bot=self.bot
                                    ),
                                ),
                                Tone.WARN,
                                lang=lang,
                            )
                        ),
                    )
                )
        await asyncio.gather(*post_tasks)
        return ended


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Giveaway(bot))
