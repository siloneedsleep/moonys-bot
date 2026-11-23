from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.giveaway import parse_hex_color, validate_hex_color, validate_image_url
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, sanitize_url
from bot.ui.views import MoonModal
from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys

MAX_EMBED_FIELDS = 25
PREVIEW_CHAR_BUDGET = 3300


@dataclass(slots=True)
class EmbedFieldDraft:
    name: str
    value: str
    inline: bool = False


@dataclass(slots=True)
class EmbedDraft:
    title: str = ""
    description: str = ""
    outside_content: str = ""
    author_name: str = ""
    author_icon_url: str | None = None
    footer_text: str = ""
    footer_icon_url: str | None = None
    thumbnail_url: str | None = None
    banner_image_url: str | None = None
    embed_color: str = "#6762D4"
    fields: list[EmbedFieldDraft] = field(default_factory=list)

    @property
    def is_untouched(self) -> bool:
        return not any(
            (
                self.title.strip(),
                self.description.strip(),
                self.outside_content.strip(),
                self.author_name.strip(),
                self.footer_text.strip(),
                self.thumbnail_url,
                self.banner_image_url,
                self.fields,
            )
        )

    @property
    def has_publishable_content(self) -> bool:
        return bool(self.title.strip() or self.description.strip())

    def to_embed(
        self,
        lang: str = DEFAULT_LANGUAGE,
        *,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
    ) -> discord.Embed:
        title = resolve_emoji_shortcodes(self.title.strip(), guild, bot=bot)
        desc = resolve_emoji_shortcodes(self.description.strip(), guild, bot=bot)
        embed = EmbedFactory.build(
            title,
            desc,
            Tone.BRAND,
            lang=lang,
        )
        embed.color = parse_hex_color(self.embed_color, Tone.BRAND.value)
        if self.author_name.strip():
            author_name = resolve_emoji_shortcodes(
                self.author_name.strip(), guild, bot=bot
            )
            embed.set_author(
                name=author_name[:256],
                icon_url=self.author_icon_url,
            )
        if self.thumbnail_url:
            embed.set_thumbnail(url=self.thumbnail_url)
        if self.banner_image_url:
            embed.set_image(url=self.banner_image_url)
        for item in self.fields[:MAX_EMBED_FIELDS]:
            field_name = resolve_emoji_shortcodes(item.name, guild, bot=bot)
            field_value = resolve_emoji_shortcodes(item.value, guild, bot=bot)
            embed.add_field(
                name=field_name[:256],
                value=field_value[:1024],
                inline=item.inline,
            )
        if self.footer_text.strip() or self.footer_icon_url:
            footer = (
                resolve_emoji_shortcodes(self.footer_text.strip(), guild, bot=bot)
                if self.footer_text.strip()
                else t(lang, "embed.footer")
            )
            embed.set_footer(
                text=footer[:2048],
                icon_url=self.footer_icon_url,
            )
        return embed


def resolve_builder_url(
    raw: str | None,
    guild: discord.Guild,
    bot_avatar: str | None = None,
) -> str | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if cleaned.lower() == "server":
        return guild.icon.url if guild.icon else bot_avatar
    return validate_image_url(cleaned)


def _format_preview_text(
    draft: EmbedDraft,
    lang: str,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> str:
    blocks: list[str] = []
    if draft.outside_content.strip():
        outside = resolve_emoji_shortcodes(
            draft.outside_content.strip(), guild, bot=bot
        )
        blocks.append(
            t(
                lang,
                "embed_builder.preview_outside",
                text=outside[:200],
            )
        )
    if draft.author_name.strip():
        author_name = resolve_emoji_shortcodes(
            draft.author_name.strip(), guild, bot=bot
        )
        blocks.append(
            t(lang, "embed_builder.preview_author", name=author_name)
        )
    if draft.title.strip():
        title = resolve_emoji_shortcodes(draft.title.strip(), guild, bot=bot)
        blocks.append(f"## {title}")
    if draft.description.strip():
        desc = resolve_emoji_shortcodes(draft.description.strip(), guild, bot=bot)
        blocks.append(desc)
    if draft.fields:
        field_lines: list[str] = []
        for item in draft.fields[:MAX_EMBED_FIELDS]:
            inline_tag = t(lang, "embed_builder.preview_inline") if item.inline else ""
            fname = resolve_emoji_shortcodes(item.name, guild, bot=bot)
            fval = resolve_emoji_shortcodes(item.value, guild, bot=bot)
            field_lines.append(f"**{fname}**{inline_tag}\n{fval}")
        blocks.append("\n\n".join(field_lines))
    if draft.footer_text.strip():
        footer = resolve_emoji_shortcodes(draft.footer_text.strip(), guild, bot=bot)
        blocks.append(
            t(lang, "embed_builder.preview_footer", text=footer)
        )
    combined = "\n\n".join(blocks)
    if len(combined) > PREVIEW_CHAR_BUDGET:
        return combined[: PREVIEW_CHAR_BUDGET - 3].rstrip() + "..."
    return combined or t(lang, "embed_builder.guide")


class EmbedContentModal(MoonModal):
    def __init__(self, builder: EmbedBuilderView, lang: str) -> None:
        super().__init__(
            title=t(lang, "embed_builder.modal.content.title"), timeout=300
        )
        self.builder = builder
        self.title_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.title,
            required=False,
            max_length=256,
        )
        self.desc_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.description,
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=4000,
        )
        self.outside_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.outside_content,
            required=False,
            max_length=2000,
        )
        for key, item in (
            ("embed_builder.modal.title_label", self.title_input),
            ("embed_builder.modal.desc_label", self.desc_input),
            ("embed_builder.modal.outside_label", self.outside_input),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.authorize(interaction)
        self.builder.draft.title = self.title_input.value.strip()
        self.builder.draft.description = self.desc_input.value.strip()
        self.builder.draft.outside_content = self.outside_input.value.strip()
        await self.builder.refresh(interaction)


class EmbedMetaModal(MoonModal):
    def __init__(self, builder: EmbedBuilderView, lang: str) -> None:
        super().__init__(title=t(lang, "embed_builder.modal.meta.title"), timeout=300)
        self.builder = builder
        self.author_name: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.author_name,
            required=False,
            max_length=256,
        )
        icon_placeholder = t(lang, "embed_builder.modal.icon_placeholder")
        self.author_icon: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.author_icon_url or "",
            placeholder=icon_placeholder,
            required=False,
            max_length=500,
        )
        self.footer_text: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.footer_text,
            required=False,
            max_length=2048,
        )
        self.footer_icon: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.footer_icon_url or "",
            placeholder=icon_placeholder,
            required=False,
            max_length=500,
        )
        for key, item in (
            ("embed_builder.modal.author_name", self.author_name),
            ("embed_builder.modal.author_icon", self.author_icon),
            ("embed_builder.modal.footer_text", self.footer_text),
            ("embed_builder.modal.footer_icon", self.footer_icon),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.authorize(interaction)
        bot_avatar = self.builder.bot_avatar_url
        author_icon = resolve_builder_url(
            self.author_icon.value, self.builder.guild, bot_avatar
        )
        footer_icon = resolve_builder_url(
            self.footer_icon.value, self.builder.guild, bot_avatar
        )
        self.builder.draft.author_name = self.author_name.value.strip()
        self.builder.draft.author_icon_url = author_icon
        self.builder.draft.footer_text = self.footer_text.value.strip()
        self.builder.draft.footer_icon_url = footer_icon
        await self.builder.refresh(interaction)


class EmbedMediaModal(MoonModal):
    def __init__(self, builder: EmbedBuilderView, lang: str) -> None:
        super().__init__(title=t(lang, "embed_builder.modal.media.title"), timeout=300)
        self.builder = builder
        self.thumbnail_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.thumbnail_url or "",
            placeholder=t(lang, "embed_builder.modal.icon_placeholder"),
            required=False,
            max_length=500,
        )
        self.banner_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.banner_image_url or "",
            placeholder="https://... (.png, .jpg, .gif)",
            required=False,
            max_length=500,
        )
        self.color_input: discord.ui.TextInput = discord.ui.TextInput(
            default=builder.draft.embed_color,
            placeholder="#6762D4",
            required=False,
            max_length=16,
        )
        for key, item in (
            ("embed_builder.modal.thumbnail_url", self.thumbnail_input),
            ("embed_builder.modal.banner_url", self.banner_input),
            ("embed_builder.modal.color", self.color_input),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.authorize(interaction)
        bot_avatar = self.builder.bot_avatar_url
        thumb = resolve_builder_url(
            self.thumbnail_input.value, self.builder.guild, bot_avatar
        )
        banner = validate_image_url(self.banner_input.value)
        color = validate_hex_color(self.color_input.value)
        self.builder.draft.thumbnail_url = thumb
        self.builder.draft.banner_image_url = banner
        self.builder.draft.embed_color = color
        await self.builder.refresh(interaction)


class EmbedFieldModal(MoonModal):
    def __init__(self, builder: EmbedBuilderView, lang: str) -> None:
        super().__init__(title=t(lang, "embed_builder.modal.fields.title"), timeout=300)
        self.builder = builder
        self.field_name: discord.ui.TextInput = discord.ui.TextInput(
            required=False,
            max_length=256,
        )
        self.field_value: discord.ui.TextInput = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1024,
        )
        self.field_inline: discord.ui.TextInput = discord.ui.TextInput(
            default="false",
            required=False,
            max_length=10,
        )
        self.clear_input: discord.ui.TextInput = discord.ui.TextInput(
            required=False,
            max_length=16,
        )
        for key, item in (
            ("embed_builder.modal.field_name", self.field_name),
            ("embed_builder.modal.field_value", self.field_value),
            ("embed_builder.modal.field_inline", self.field_inline),
            ("embed_builder.modal.field_clear", self.clear_input),
        ):
            self.add_item(discord.ui.Label(text=t(lang, key), component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.authorize(interaction)
        clear_cmd = self.clear_input.value.strip().lower()
        if clear_cmd in ("clear", "xóa", "xoa", "yes", "có", "co"):
            self.builder.draft.fields.clear()
            await self.builder.refresh(interaction)
            return

        name = self.field_name.value.strip()
        value = self.field_value.value.strip()
        if not name or not value:
            raise Problem.from_key("embed_builder.err.field_required")

        raw_inline = (self.field_inline.value or "false").strip().lower()
        if raw_inline in ("true", "1", "yes", "có", "co"):
            inline = True
        elif raw_inline in ("false", "0", "no", "không", "khong", ""):
            inline = False
        else:
            raise Problem.from_key("embed_builder.err.inline_value")

        existing = next(
            (f for f in self.builder.draft.fields if f.name.lower() == name.lower()),
            None,
        )
        if existing is not None:
            existing.name = name
            existing.value = value
            existing.inline = inline
        else:
            if len(self.builder.draft.fields) >= MAX_EMBED_FIELDS:
                raise Problem.from_key("embed_builder.err.field_limit")
            self.builder.draft.fields.append(
                EmbedFieldDraft(name=name, value=value, inline=inline)
            )
        await self.builder.refresh(interaction)


class EmbedBuilderSelect(discord.ui.Select):
    def __init__(self, lang: str) -> None:
        options = [
            discord.SelectOption(
                label=t(lang, f"embed_builder.opt.{key}.label")[:100],
                description=t(lang, f"embed_builder.opt.{key}.desc")[:100],
                value=key,
            )
            for key in ("content", "meta", "media", "fields", "preset_rules")
        ]
        super().__init__(
            placeholder=t(lang, "embed_builder.select_placeholder"),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, EmbedBuilderView)
        await self.view.handle_select(interaction, self.values[0])


class EmbedBuilderButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, EmbedBuilderView)
        if self.action == "send":
            await self.view.publish(interaction)
        else:
            await self.view.cancel(interaction)


class _ClosedBuilderView(discord.ui.LayoutView):
    def __init__(self, message_text: str, accent_color: int) -> None:
        super().__init__(timeout=None)
        box: discord.ui.Container = discord.ui.Container(accent_color=accent_color)
        box.add_item(discord.ui.TextDisplay(message_text))
        self.add_item(box)


class EmbedBuilderView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        owner_id: int,
        target_channel: discord.TextChannel | discord.Thread,
        *,
        draft: EmbedDraft | None = None,
        lang: str = DEFAULT_LANGUAGE,
        message: discord.Message | None = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.owner_id = owner_id
        self.target_channel = target_channel
        self.draft = draft or EmbedDraft()
        self.lang = lang
        self.message = message
        self.done = False
        self._lock = asyncio.Lock()

        accent = parse_hex_color(self.draft.embed_color, V2Palette.BRAND).value
        box: discord.ui.Container = discord.ui.Container(accent_color=accent)

        if self.draft.is_untouched:
            box.add_item(discord.ui.TextDisplay(t(lang, "embed_builder.guide")))
        else:
            preview_text = _format_preview_text(self.draft, lang, guild=guild, bot=bot)
            valid_thumb = sanitize_url(self.draft.thumbnail_url)
            if valid_thumb is not None:
                box.add_item(
                    discord.ui.Section(
                        discord.ui.TextDisplay(preview_text),
                        accessory=discord.ui.Thumbnail(media=valid_thumb),
                    )
                )
            else:
                box.add_item(discord.ui.TextDisplay(preview_text))
            gallery = ComponentV2Factory.media_gallery(self.draft.banner_image_url)
            if gallery is not None:
                box.add_item(gallery)

        box.add_item(ComponentV2Factory.separator())
        box.add_item(
            discord.ui.TextDisplay(
                t(
                    lang,
                    "embed_builder.target_channel",
                    channel=target_channel.mention,
                    color=self.draft.embed_color,
                    fields=len(self.draft.fields),
                )
            )
        )
        self.select = EmbedBuilderSelect(lang)
        self.send_button = EmbedBuilderButton(
            "send",
            t(lang, "embed_builder.btn.send"),
            emoji="✅",
            style=discord.ButtonStyle.success,
        )
        self.cancel_button = EmbedBuilderButton(
            "cancel",
            t(lang, "embed_builder.btn.cancel"),
            emoji="❌",
            style=discord.ButtonStyle.secondary,
        )
        box.add_item(discord.ui.ActionRow(self.select))
        box.add_item(discord.ui.ActionRow(self.send_button, self.cancel_button))
        box.add_item(ComponentV2Factory.footer(brand=guild.name))
        self.add_item(box)

    @property
    def bot_avatar_url(self) -> str | None:
        return self.bot.user.display_avatar.url if self.bot.user is not None else None

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, self.guild, interaction.user)
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("embed_builder.err.owner_only")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def handle_select(
        self, interaction: discord.Interaction, choice: str
    ) -> None:
        await self.authorize(interaction)
        if choice == "content":
            await api(
                "Mở bảng chỉnh Tiêu đề & Mô tả",
                interaction.response.send_modal(EmbedContentModal(self, self.lang)),
            )
        elif choice == "meta":
            await api(
                "Mở bảng chỉnh Author & Footer",
                interaction.response.send_modal(EmbedMetaModal(self, self.lang)),
            )
        elif choice == "media":
            await api(
                "Mở bảng chỉnh Thumbnail & Banner",
                interaction.response.send_modal(EmbedMediaModal(self, self.lang)),
            )
        elif choice == "fields":
            await api(
                "Mở bảng thêm/sửa Field",
                interaction.response.send_modal(EmbedFieldModal(self, self.lang)),
            )
        elif choice == "preset_rules":
            await self.apply_rules_preset(interaction)

    async def apply_rules_preset(self, interaction: discord.Interaction) -> None:
        bot_avatar = self.bot_avatar_url
        self.draft.author_name = t(
            self.lang, "rules.embed.author", guild=self.guild.name.upper()
        )
        self.draft.author_icon_url = None
        self.draft.title = t(self.lang, "rules.embed.title")
        self.draft.description = t(self.lang, "rules.embed.description")
        self.draft.outside_content = ""
        self.draft.thumbnail_url = (
            self.guild.icon.url if self.guild.icon else bot_avatar
        )
        self.draft.footer_text = t(
            self.lang, "rules.embed.footer", guild=self.guild.name
        )
        self.draft.footer_icon_url = bot_avatar
        self.draft.embed_color = "#6762D4"
        self.draft.fields.clear()
        await self.refresh(interaction)

    async def refresh(self, interaction: discord.Interaction) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        if not interaction.response.is_done():
            await api("Xác nhận trình thiết kế Embed", interaction.response.defer())
        refreshed = EmbedBuilderView(
            self.bot,
            self.guild,
            self.owner_id,
            self.target_channel,
            draft=self.draft,
            lang=self.lang,
            message=self.message,
        )
        updated = await api(
            "Cập nhật xem trước Embed",
            interaction.edit_original_response(view=refreshed),
        )
        if updated is not None:
            refreshed.message = updated
        self.done = True
        self.stop()

    async def publish(self, interaction: discord.Interaction) -> None:
        await self.authorize(interaction)
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            if not self.draft.has_publishable_content:
                raise Problem.from_key("embed_builder.err.empty")
            if not interaction.response.is_done():
                await api("Xác nhận gửi Embed", interaction.response.defer())
            final_embed = self.draft.to_embed(self.lang, guild=self.guild, bot=self.bot)
            send_kwargs: dict[str, Any] = {
                "embed": final_embed,
                "allowed_mentions": discord.AllowedMentions(
                    everyone=False, roles=False, users=True
                ),
            }
            if self.draft.outside_content.strip():
                outside = resolve_emoji_shortcodes(
                    self.draft.outside_content.strip(), self.guild, bot=self.bot
                )
                send_kwargs["content"] = outside[:2000]
            sent = await api(
                "Gửi Embed tới kênh đích", self.target_channel.send(**send_kwargs)
            )
            self.done = True
            self.stop()
            closed = _ClosedBuilderView(
                t(
                    self.lang,
                    "embed_builder.sent_done",
                    channel=self.target_channel.mention,
                    url=sent.jump_url,
                ),
                V2Palette.SUCCESS,
            )
            await api(
                "Xác nhận đã gửi Embed",
                interaction.edit_original_response(view=closed),
            )

    async def cancel(self, interaction: discord.Interaction) -> None:
        await self.authorize(interaction)
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            self.done = True
            self.stop()
            if not interaction.response.is_done():
                await api("Xác nhận hủy thiết lập Embed", interaction.response.defer())
            closed = _ClosedBuilderView(
                t(self.lang, "embed_builder.cancelled"), V2Palette.WARNING
            )
            await api(
                "Cập nhật hủy thiết lập Embed",
                interaction.edit_original_response(view=closed),
            )

    async def on_timeout(self) -> None:
        if self.done:
            return
        self.select.disabled = True
        self.send_button.disabled = True
        self.cancel_button.disabled = True
        if self.message is not None:
            await attempt("Khóa trình tạo Embed hết hạn", self.message.edit(view=self))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)
