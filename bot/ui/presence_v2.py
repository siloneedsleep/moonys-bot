from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from bot.database.models import BotPresenceConfig
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import require_bot_owner
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.cogs.owner import Owner
    from bot.main import Moonys

STATUS_MAP: dict[str, discord.Status] = {
    "online": discord.Status.online,
    "idle": discord.Status.idle,
    "dnd": discord.Status.dnd,
    "invisible": discord.Status.invisible,
}
STATUS_ACCENT_COLORS: dict[str, int] = {
    "online": int(V2Palette.SUCCESS),
    "idle": int(V2Palette.WARNING),
    "dnd": int(V2Palette.DANGER),
    "invisible": int(V2Palette.SLATE),
}
STREAMING_ACCENT_COLOR = 0x9146FF

ACTIVITY_MAP: dict[str, discord.ActivityType] = {
    "playing": discord.ActivityType.playing,
    "listening": discord.ActivityType.listening,
    "watching": discord.ActivityType.watching,
    "competing": discord.ActivityType.competing,
}
ACTIVITY_KEYS: tuple[str, ...] = (
    "custom",
    "streaming",
    "playing",
    "listening",
    "watching",
    "competing",
    "none",
)
VALID_STREAM_PREFIXES: tuple[str, ...] = (
    "https://www.twitch.tv/",
    "https://twitch.tv/",
    "https://www.youtube.com/",
    "https://youtube.com/",
    "https://youtu.be/",
)
MAX_ACTIVITY_LEN = 128


def validate_stream_url(url: str | None) -> str:
    cleaned = (url or "").strip()
    lower = cleaned.lower()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise Problem.from_key("presence.err.stream_url")
    for prefix in VALID_STREAM_PREFIXES:
        if lower.startswith(prefix) and len(cleaned) > len(prefix):
            return cleaned
    raise Problem.from_key("presence.err.stream_url")


def render_activity_text(template: str, bot: Moonys) -> str:
    if not template:
        return ""
    servers = len(bot.guilds)
    users = sum((g.member_count or len(g.members)) for g in bot.guilds)
    rendered = (
        template.replace("{servers}", f"{servers:,}")
        .replace("{users}", f"{users:,}")
        .replace("{prefix}", bot.settings.prefix)
    )
    return rendered.strip()[:MAX_ACTIVITY_LEN]


def build_presence(
    config: BotPresenceConfig,
    bot: Moonys,
    *,
    text_override: str | None = None,
) -> tuple[discord.Status, discord.BaseActivity | None, str]:
    status_enum = STATUS_MAP.get(config.status, discord.Status.online)
    raw_text = config.activity_text if text_override is None else text_override
    rendered = render_activity_text(raw_text, bot)

    kind = config.activity_type
    if kind == "none":
        return status_enum, None, ""
    if kind == "custom":
        activity: discord.BaseActivity | None = (
            discord.CustomActivity(name=rendered) if rendered else None
        )
        return status_enum, activity, rendered
    if kind == "streaming":
        if config.stream_url:
            try:
                valid_url = validate_stream_url(config.stream_url)
            except Problem:
                return status_enum, None, ""
            label = rendered or t(DEFAULT_LANGUAGE, "presence.default_stream_title")
            return (
                status_enum,
                discord.Streaming(name=label, url=valid_url),
                label,
            )
        return status_enum, None, ""
    activity_type = ACTIVITY_MAP.get(kind)
    if activity_type is not None and rendered:
        return (
            status_enum,
            discord.Activity(type=activity_type, name=rendered),
            rendered,
        )
    return status_enum, None, rendered


def render_presence_preview(
    config: BotPresenceConfig,
    bot: Moonys,
    lang: str,
    *,
    closed: bool = False,
) -> str:
    _, _, rendered = build_presence(config, bot)
    status_badge = t(lang, f"presence.status.{config.status}")
    activity_badge = t(lang, f"presence.activity.{config.activity_type}")
    preview = rendered or t(lang, "presence.preview_none")
    lines = [
        t(lang, "presence.panel_heading"),
        t(lang, "presence.field.status", status=status_badge),
        t(lang, "presence.field.activity", activity=activity_badge),
        t(lang, "presence.field.preview", preview=preview),
    ]
    if config.activity_text and config.activity_text != rendered:
        lines.append(t(lang, "presence.field.template", template=config.activity_text))
    if config.activity_type == "streaming" and config.stream_url:
        lines.append(t(lang, "presence.field.stream", url=config.stream_url))
    lines.append(t(lang, "presence.field.placeholders"))
    if closed:
        lines.append(t(lang, "presence.closed_note"))
    return "\n".join(lines)


class PresenceEditModal(MoonModal):
    def __init__(
        self,
        panel: PresenceControlView,
        config: BotPresenceConfig,
        lang: str,
        *,
        pending_activity: str | None = None,
    ) -> None:
        super().__init__(title=t(lang, "presence.modal.title"), timeout=300)
        self.panel = panel
        self.pending_activity = pending_activity
        self.text_input: discord.ui.TextInput = discord.ui.TextInput(
            default=config.activity_text,
            placeholder=t(lang, "presence.modal.text_placeholder"),
            required=False,
            max_length=MAX_ACTIVITY_LEN,
        )
        self.stream_input: discord.ui.TextInput = discord.ui.TextInput(
            default=config.stream_url or "",
            placeholder=t(lang, "presence.modal.stream_placeholder"),
            required=pending_activity == "streaming",
            max_length=250,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "presence.modal.text_label"),
                component=self.text_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "presence.modal.stream_label"),
                component=self.stream_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        current = await self.panel.cog.bot.db.presence()
        text = self.text_input.value.strip()
        if len(text) > MAX_ACTIVITY_LEN:
            raise Problem.from_key("presence.err.text_length")

        raw_stream = self.stream_input.value.strip()
        if self.pending_activity is not None:
            target_activity = self.pending_activity
        elif current.activity_type == "none":
            target_activity = (
                "streaming" if raw_stream else ("custom" if text else "none")
            )
        else:
            target_activity = current.activity_type

        stream_url: str | None = None
        if target_activity == "streaming" or raw_stream:
            stream_url = validate_stream_url(raw_stream)

        updated = await self.panel.cog.bot.db.save_presence(
            activity_type=target_activity,
            activity_text=text,
            stream_url=stream_url,
            rotate_enabled=False,
        )
        self.panel.cog.reset_rotation()
        await self.panel.cog.apply_presence(updated, force=True)
        await self.panel.refresh(interaction, updated)


class PresenceStatusSelect(discord.ui.Select):
    def __init__(self, current: str, lang: str, *, disabled: bool = False) -> None:
        super().__init__(
            placeholder=t(lang, "presence.select.status_placeholder"),
            min_values=1,
            max_values=1,
            disabled=disabled,
            options=[
                discord.SelectOption(
                    label=t(lang, f"presence.status_opt.{key}")[:100],
                    value=key,
                    default=key == current,
                )
                for key in STATUS_MAP
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresenceControlView)
        await self.view.authorize(interaction)
        updated = await self.view.cog.bot.db.save_presence(status=self.values[0])
        await self.view.cog.apply_presence(updated, force=True)
        await self.view.refresh(interaction, updated)


class PresenceActivitySelect(discord.ui.Select):
    def __init__(self, current: str, lang: str, *, disabled: bool = False) -> None:
        super().__init__(
            placeholder=t(lang, "presence.select.activity_placeholder"),
            min_values=1,
            max_values=1,
            disabled=disabled,
            options=[
                discord.SelectOption(
                    label=t(lang, f"presence.activity.{key}")[:100],
                    value=key,
                    default=key == current,
                )
                for key in ACTIVITY_KEYS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresenceControlView)
        await self.view.authorize(interaction)
        chosen = self.values[0]
        if chosen == "none":
            changes: dict[str, Any] = {
                "activity_type": "none",
                "activity_text": "",
                "rotate_enabled": False,
            }
            updated = await self.view.cog.bot.db.save_presence(**changes)
            self.view.cog.reset_rotation()
            await self.view.cog.apply_presence(updated, force=True)
            await self.view.refresh(interaction, updated)
            return

        current = await self.view.cog.bot.db.presence()
        await api(
            "Mở bảng chỉnh Note & Link Stream",
            interaction.response.send_modal(
                PresenceEditModal(
                    self.view,
                    current,
                    self.view.lang,
                    pending_activity=chosen,
                )
            ),
        )


class PresenceActionButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresenceControlView)
        await self.view.authorize(interaction)
        if self.action == "edit":
            current = await self.view.cog.bot.db.presence()
            pending = "custom" if current.activity_type == "none" else None
            await api(
                "Mở bảng chỉnh Note & Link Stream",
                interaction.response.send_modal(
                    PresenceEditModal(
                        self.view,
                        current,
                        self.view.lang,
                        pending_activity=pending,
                    )
                ),
            )
        else:
            await self.view.close_panel(interaction)


class PresenceControlView(discord.ui.LayoutView):
    def __init__(
        self,
        cog: Owner,
        config: BotPresenceConfig,
        owner_id: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
        message: discord.Message | None = None,
        closed: bool = False,
        timeout: float | None = 600.0,
    ) -> None:
        super().__init__(timeout=None if closed else timeout)
        self.cog = cog
        self.owner_id = owner_id
        self.lang = lang
        self.message = message
        self.done = closed

        accent = (
            STREAMING_ACCENT_COLOR
            if config.activity_type == "streaming" and config.stream_url
            else STATUS_ACCENT_COLORS.get(config.status, int(V2Palette.BRAND))
        )
        box: discord.ui.Container = discord.ui.Container(accent_color=accent)
        box.add_item(
            discord.ui.TextDisplay(
                render_presence_preview(config, cog.bot, lang, closed=closed)
            )
        )
        box.add_item(ComponentV2Factory.separator())

        self.status_select = PresenceStatusSelect(config.status, lang, disabled=closed)
        self.activity_select = PresenceActivitySelect(
            config.activity_type, lang, disabled=closed
        )
        self.edit_button = PresenceActionButton(
            "edit",
            t(lang, "presence.btn.edit"),
            emoji="✏️",
            style=discord.ButtonStyle.primary,
            disabled=closed,
        )
        self.close_button = PresenceActionButton(
            "close",
            t(lang, "presence.btn.close"),
            emoji="✖️",
            style=discord.ButtonStyle.secondary,
            disabled=closed,
        )
        box.add_item(discord.ui.ActionRow(self.status_select))
        box.add_item(discord.ui.ActionRow(self.activity_select))
        box.add_item(discord.ui.ActionRow(self.edit_button, self.close_button))
        box.add_item(ComponentV2Factory.footer())
        self.add_item(box)

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_bot_owner(self.cog.bot, interaction.user, interaction.guild)
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("presence.err.owner_only")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self, interaction: discord.Interaction, config: BotPresenceConfig
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        if not interaction.response.is_done():
            await api(
                "Xác nhận bảng điều khiển trạng thái", interaction.response.defer()
            )
        refreshed = PresenceControlView(
            self.cog,
            config,
            self.owner_id,
            lang=self.lang,
            message=self.message,
        )
        updated = await api(
            "Làm mới bảng điều khiển trạng thái bot",
            interaction.edit_original_response(view=refreshed),
        )
        if updated is not None:
            refreshed.message = updated
        self.done = True
        self.stop()

    async def close_panel(self, interaction: discord.Interaction) -> None:
        await self.authorize(interaction)
        if not interaction.response.is_done():
            await api("Xác nhận đóng bảng trạng thái", interaction.response.defer())
        current = await self.cog.bot.db.presence()
        closed_view = PresenceControlView(
            self.cog,
            current,
            self.owner_id,
            lang=self.lang,
            closed=True,
        )
        self.done = True
        self.stop()
        await api(
            "Đóng bảng điều khiển trạng thái bot",
            interaction.edit_original_response(view=closed_view),
        )

    async def on_timeout(self) -> None:
        if self.done:
            return
        self.status_select.disabled = True
        self.activity_select.disabled = True
        self.edit_button.disabled = True
        self.close_button.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng điều khiển trạng thái bot hết hạn",
                self.message.edit(view=self),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)
