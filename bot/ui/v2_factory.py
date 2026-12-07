from __future__ import annotations

from collections.abc import Sequence
from enum import IntEnum
from typing import Any
from urllib.parse import urlparse

import discord
from discord.ext import commands

from bot.utils.discord_io import api, attempt, failure
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t

MAX_V2_COMPONENTS = 40
MAX_V2_TEXT_BUDGET = 3800
DEFAULT_BRAND = "Moonys Community"


class V2Palette(IntEnum):
    BRAND = 0xC8B6FF
    GOLD = 0xF5B041
    LOVE = 0xFF6B8B
    WINTER = 0x74C0FC
    FROST = 0xA5D8FF
    TET_RED = 0xD92B2B
    TET_GOLD = 0xF5B700
    SUCCESS = 0x2ECC71
    WARNING = 0xF1C40F
    DANGER = 0xE74C3C
    SLATE = 0x2B2D31


_TONE_TO_PALETTE: dict[Tone, V2Palette] = {
    Tone.BRAND: V2Palette.BRAND,
    Tone.LOVE: V2Palette.LOVE,
    Tone.GOLD: V2Palette.WARNING,
    Tone.WINTER: V2Palette.WINTER,
    Tone.FROST: V2Palette.FROST,
    Tone.TET_RED: V2Palette.TET_RED,
    Tone.TET_GOLD: V2Palette.TET_GOLD,
    Tone.SUCCESS: V2Palette.SUCCESS,
    Tone.WARN: V2Palette.WARNING,
    Tone.DANGER: V2Palette.DANGER,
}


def palette_for_tone(tone: Tone) -> int:
    return int(_TONE_TO_PALETTE.get(tone, V2Palette.BRAND))


def is_valid_http_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch.isspace() for ch in cleaned):
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def sanitize_url(url: object) -> str | None:
    if not is_valid_http_url(url):
        return None
    assert isinstance(url, str)
    return url.strip()


def user_avatar_url(user: object) -> str | None:
    if user is None:
        return None
    avatar = getattr(user, "display_avatar", None)
    return sanitize_url(getattr(avatar, "url", None))


def guild_icon_url(guild: object) -> str | None:
    if guild is None:
        return None
    icon = getattr(guild, "icon", None)
    return sanitize_url(getattr(icon, "url", None))


def guild_banner_url(guild: object) -> str | None:
    if guild is None:
        return None
    banner = getattr(guild, "banner", None)
    return sanitize_url(getattr(banner, "url", None))


def safe_emoji(raw: object) -> discord.PartialEmoji | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = discord.PartialEmoji.from_str(cleaned)
    except (TypeError, ValueError):
        return None
    if parsed.is_custom_emoji():
        return parsed
    if (
        parsed.name
        and len(parsed.name) <= 16
        and not any(ch.isspace() or ch in "<>:" for ch in parsed.name)
        and not parsed.name.isascii()
    ):
        return parsed
    return None


def clamp_text(text: str, max_len: int) -> str:
    if max_len <= 0 or not text:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    clipped = text[: max_len - 1].rstrip()
    if not clipped:
        clipped = text[: max_len - 1]
    return f"{clipped}…"


def render_progress_bar(
    current: float,
    total: float,
    width: int = 10,
    *,
    filled: str = "▰",
    empty: str = "▱",
) -> str:
    slots = max(1, int(width))
    if total <= 0:
        return empty * slots
    ratio = max(0.0, min(1.0, float(current) / float(total)))
    filled_count = round(ratio * slots)
    return (filled * filled_count) + (empty * (slots - filled_count))


def footer_caption(text: str = "", *, brand: str = DEFAULT_BRAND) -> str:
    cleaned = text.strip()
    if cleaned.startswith("-# "):
        return cleaned
    clean_brand = brand.strip() or DEFAULT_BRAND
    if cleaned:
        return f"-# ✦ {clean_brand} • {cleaned}"
    return f"-# ✦ {clean_brand}"


def extract_v2_text(view: discord.ui.LayoutView) -> str:
    parts = [
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    ]
    return "\n".join(parts)


def disable_view_items(view: discord.ui.LayoutView) -> None:
    interactive = (
        discord.ui.Button,
        discord.ui.Select,
        discord.ui.UserSelect,
        discord.ui.RoleSelect,
        discord.ui.ChannelSelect,
        discord.ui.MentionableSelect,
    )
    for child in view.walk_children():
        if isinstance(child, interactive):
            child.disabled = True


def _item_component_count(item: discord.ui.Item[Any]) -> int:
    if isinstance(item, discord.ui.ActionRow):
        return 1 + len(item.children)
    if isinstance(item, discord.ui.Section):
        return 2 + len(item.children)
    return 1


class BaseV2LayoutView(discord.ui.LayoutView):
    def __init__(
        self,
        *,
        author_id: int | None = None,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float | None = 180.0,
        message: discord.Message | None = None,
        interaction: discord.Interaction | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.lang = lang
        self.message = message
        self.interaction = interaction
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is None or interaction.user.id == self.author_id:
            return True
        embed = EmbedFactory.build(
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            Tone.WARN,
            lang=self.lang,
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass
        return False

    async def on_timeout(self) -> None:
        if self.done:
            return
        disable_view_items(self)
        if self.message is not None:
            await attempt("Khóa giao diện hết hạn", self.message.edit(view=self))
        elif self.interaction is not None:
            await attempt(
                "Khóa giao diện hết hạn",
                self.interaction.edit_original_response(view=self),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await failure(interaction, error)


class ComponentV2Factory:
    GOLD: int = 0xF1C40F
    WINTER: int = 0x74C0FC
    FROST: int = 0xA5D8FF
    TET_RED: int = 0xD92B2B
    TET_GOLD: int = 0xF5B700

    @staticmethod
    def separator(
        *, large: bool = False, visible: bool = True
    ) -> discord.ui.Separator[Any]:
        spacing = (
            discord.SeparatorSpacing.large if large else discord.SeparatorSpacing.small
        )
        return discord.ui.Separator(visible=visible, spacing=spacing)

    @staticmethod
    def footer(
        text: str = "", *, brand: str = DEFAULT_BRAND
    ) -> discord.ui.TextDisplay[Any]:
        return discord.ui.TextDisplay(clamp_text(footer_caption(text, brand=brand), 240))

    @staticmethod
    def header(
        title: str,
        *,
        emoji: str = "",
        subtitle: str | None = None,
        thumbnail_url: str | None = None,
        accessory: discord.ui.Item[Any] | None = None,
    ) -> list[discord.ui.Item[Any]]:
        clean_title = title.strip()
        clean_emoji = emoji.strip()
        if clean_title.startswith("#"):
            heading_text = clean_title
        elif clean_emoji and not clean_title.startswith(clean_emoji):
            heading_text = f"## {clean_emoji} {clean_title}"
        else:
            heading_text = f"## {clean_title}" if clean_title else ""

        displays: list[discord.ui.TextDisplay[Any]] = []
        if heading_text:
            displays.append(discord.ui.TextDisplay(clamp_text(heading_text, 300)))
        if subtitle and subtitle.strip():
            displays.append(discord.ui.TextDisplay(clamp_text(subtitle.strip(), 350)))

        if not displays:
            return []
        if accessory is not None:
            return [discord.ui.Section(*displays, accessory=accessory)]
        valid_thumb = sanitize_url(thumbnail_url)
        if valid_thumb is not None:
            return [
                discord.ui.Section(
                    *displays,
                    accessory=discord.ui.Thumbnail(media=valid_thumb),
                )
            ]
        return list(displays)

    @staticmethod
    def media_gallery(*urls: str | None) -> discord.ui.MediaGallery[Any] | None:
        valid = [clean for url in urls if (clean := sanitize_url(url)) is not None]
        if not valid:
            return None
        return discord.ui.MediaGallery(
            *(discord.MediaGalleryItem(media=item) for item in valid[:10])
        )

    @staticmethod
    def _budget_sections(
        raw_sections: Sequence[str], remaining_chars: int, max_slots: int
    ) -> list[str]:
        non_empty = [s.strip() for s in raw_sections if s and s.strip()]
        if not non_empty or remaining_chars <= 0 or max_slots <= 0:
            return []
        if len(non_empty) > max_slots:
            keep = max_slots - 1
            merged_tail = "\n\n".join(non_empty[keep:])
            non_empty = [*non_empty[:keep], merged_tail] if keep > 0 else [merged_tail]

        accepted: list[str] = []
        left = remaining_chars
        for block in non_empty:
            newline_reserve = 1 if accepted else 0
            if left - newline_reserve < 4:
                break
            clipped = clamp_text(block, left - newline_reserve)
            if not clipped:
                continue
            accepted.append(clipped)
            left -= len(clipped) + newline_reserve
        return accepted

    @classmethod
    def build_container(
        cls,
        *,
        title: str = "",
        emoji: str = "",
        subtitle: str | None = None,
        sections: Sequence[str] = (),
        thumbnail_url: str | None = None,
        accessory: discord.ui.Item[Any] | None = None,
        banner_url: str | None = None,
        action_rows: Sequence[discord.ui.ActionRow[Any]] = (),
        accent_color: int | V2Palette = V2Palette.BRAND,
        footer_text: str | None = "",
        brand: str = DEFAULT_BRAND,
        include_header_divider: bool = True,
        include_controls_divider: bool = True,
        max_text_budget: int = MAX_V2_TEXT_BUDGET,
        max_components: int = MAX_V2_COMPONENTS,
    ) -> discord.ui.Container[Any]:
        header_items = cls.header(
            title,
            emoji=emoji,
            subtitle=subtitle,
            thumbnail_url=thumbnail_url,
            accessory=accessory,
        )
        gallery = cls.media_gallery(banner_url)
        footer_item = (
            cls.footer(footer_text, brand=brand) if footer_text is not None else None
        )

        rows = [row for row in action_rows if len(row.children) > 0]

        header_chars = 0
        for item in header_items:
            if isinstance(item, discord.ui.Section):
                header_chars += sum(
                    len(child.content)
                    for child in item.children
                    if isinstance(child, discord.ui.TextDisplay)
                )
            elif isinstance(item, discord.ui.TextDisplay):
                header_chars += len(item.content)

        footer_chars = len(footer_item.content) if footer_item is not None else 0
        separator_estimate = (1 if (header_items and include_header_divider) else 0) + (
            1 if (rows and include_controls_divider) else 0
        )
        fixed_count = (
            1
            + sum(_item_component_count(item) for item in header_items)
            + separator_estimate
            + (1 if gallery is not None else 0)
            + sum(_item_component_count(row) for row in rows)
            + (1 if footer_item is not None else 0)
        )
        body_slots = max(1, max_components - fixed_count)
        body_budget = max(0, max_text_budget - header_chars - footer_chars - 8)
        body_texts = cls._budget_sections(sections, body_budget, body_slots)

        box: discord.ui.Container[Any] = discord.ui.Container(
            accent_color=int(accent_color)
        )
        for item in header_items:
            box.add_item(item)
        if header_items and include_header_divider and (body_texts or gallery is not None):
            box.add_item(cls.separator())
        for text_block in body_texts:
            box.add_item(discord.ui.TextDisplay(text_block))
        if gallery is not None:
            box.add_item(gallery)
        if rows:
            if include_controls_divider and (header_items or body_texts or gallery is not None):
                box.add_item(cls.separator())
            for row in rows:
                box.add_item(row)
        if footer_item is not None:
            box.add_item(footer_item)
        return box

    @classmethod
    def build_card(
        cls,
        *,
        title: str = "",
        emoji: str = "",
        subtitle: str | None = None,
        sections: Sequence[str] = (),
        thumbnail_url: str | None = None,
        accessory: discord.ui.Item[Any] | None = None,
        banner_url: str | None = None,
        action_rows: Sequence[discord.ui.ActionRow[Any]] = (),
        accent_color: int | V2Palette = V2Palette.BRAND,
        footer_text: str | None = "",
        brand: str = DEFAULT_BRAND,
        outside_text: str | None = None,
        timeout: float | None = None,
        author_id: int | None = None,
        lang: str = DEFAULT_LANGUAGE,
        include_header_divider: bool = True,
        include_controls_divider: bool = True,
        max_text_budget: int = MAX_V2_TEXT_BUDGET,
    ) -> BaseV2LayoutView:
        view = BaseV2LayoutView(author_id=author_id, lang=lang, timeout=timeout)
        outside = clamp_text(outside_text.strip(), 600) if outside_text and outside_text.strip() else ""
        reserve_components = 1 if outside else 0
        reserve_chars = (len(outside) + 1) if outside else 0
        if outside:
            view.add_item(discord.ui.TextDisplay(outside))
        container = cls.build_container(
            title=title,
            emoji=emoji,
            subtitle=subtitle,
            sections=sections,
            thumbnail_url=thumbnail_url,
            accessory=accessory,
            banner_url=banner_url,
            action_rows=action_rows,
            accent_color=accent_color,
            footer_text=footer_text,
            brand=brand,
            include_header_divider=include_header_divider,
            include_controls_divider=include_controls_divider,
            max_text_budget=max(0, max_text_budget - reserve_chars),
            max_components=MAX_V2_COMPONENTS - reserve_components,
        )
        view.add_item(container)
        return view

    @staticmethod
    async def send_v2(
        target: commands.Context[Any] | discord.Interaction | discord.abc.Messageable,
        view: discord.ui.LayoutView,
        *,
        private: bool = False,
        allowed_mentions: discord.AllowedMentions | None = None,
        files: list[discord.File] | None = None,
        delete_after: float | None = None,
        action: str = "Gửi thẻ giao diện",
    ) -> discord.Message | None:
        kwargs: dict[str, Any] = {"view": view}
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions
        if files:
            kwargs["files"] = files

        if isinstance(target, discord.Interaction):
            kwargs["ephemeral"] = private
            sender = (
                target.followup.send
                if target.response.is_done()
                else target.response.send_message
            )
            sent = await api(action, sender(**kwargs))
        elif isinstance(target, commands.Context):
            if private:
                kwargs["ephemeral"] = True
            elif delete_after is not None:
                kwargs["delete_after"] = delete_after
            sent = await api(action, target.send(**kwargs))
        else:
            if delete_after is not None:
                kwargs["delete_after"] = delete_after
            sent = await api(action, target.send(**kwargs))

        if isinstance(view, BaseV2LayoutView) and isinstance(sent, discord.Message):
            view.message = sent
        return sent if isinstance(sent, discord.Message) else None

    @staticmethod
    async def edit_v2(
        interaction: discord.Interaction,
        view: discord.ui.LayoutView,
        *,
        allowed_mentions: discord.AllowedMentions | None = None,
        attachments: Sequence[discord.Attachment | discord.File] | None = None,
        action: str = "Cập nhật thẻ giao diện",
    ) -> Any:
        kwargs: dict[str, Any] = {"view": view}
        if attachments is not None:
            kwargs["attachments"] = list(attachments)
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions
        if interaction.response.is_done():
            return await api(action, interaction.edit_original_response(**kwargs))
        return await api(action, interaction.response.edit_message(**kwargs))


async def private_notice(interaction: discord.Interaction, text: str, *, danger: bool = False) -> None:
    view = ComponentV2Factory.build_card(title="🌙 Moonys", sections=[text],
        accent_color=V2Palette.DANGER if danger else V2Palette.BRAND)
    sender = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await sender(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
