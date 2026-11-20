from __future__ import annotations

import logging
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import BotPresenceConfig
from bot.ui.views import MoonModal
from bot.utils.checks import (
    MoonCog,
    hybrid,
    is_bot_owner,
    require_bot_owner,
)
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    attempt,
    failure,
    lang_of,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

STATUS_MAP: dict[str, discord.Status] = {
    "online": discord.Status.online,
    "idle": discord.Status.idle,
    "dnd": discord.Status.dnd,
    "invisible": discord.Status.invisible,
}
ACTIVITY_MAP: dict[str, discord.ActivityType] = {
    "playing": discord.ActivityType.playing,
    "listening": discord.ActivityType.listening,
    "watching": discord.ActivityType.watching,
    "competing": discord.ActivityType.competing,
}
ACTIVITY_KEYS: tuple[str, ...] = (
    "custom",
    "playing",
    "listening",
    "watching",
    "competing",
    "streaming",
    "none",
)
VALID_STREAM_PREFIXES: tuple[str, ...] = (
    "https://www.twitch.tv/",
    "https://twitch.tv/",
    "https://www.youtube.com/",
    "https://youtu.be/",
)
MAX_ACTIVITY_LEN = 128
MIN_ROTATE_INTERVAL = 15
MAX_ROTATE_INTERVAL = 3600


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


def render_presence_embed(
    config: BotPresenceConfig,
    bot: Moonys,
    lang: str,
    *,
    title_key: str,
    preview_text: str | None = None,
    tone: Tone = Tone.BRAND,
) -> discord.Embed:
    _, _, rendered = build_presence(config, bot, text_override=preview_text)
    status_label = t(lang, f"presence.status.{config.status}")
    activity_label = t(lang, f"presence.activity.{config.activity_type}")
    preview = rendered or t(lang, "presence.preview_none")
    lines = [
        t(lang, "presence.field.status", status=status_label),
        t(lang, "presence.field.activity", activity=activity_label),
        t(lang, "presence.field.preview", preview=preview),
    ]
    if config.activity_text and config.activity_text != rendered:
        lines.append(t(lang, "presence.field.template", template=config.activity_text))
    if config.activity_type == "streaming" and config.stream_url:
        lines.append(t(lang, "presence.field.stream", url=config.stream_url))
    rotate_state = t(
        lang, "presence.rotate_on" if config.rotate_enabled else "presence.rotate_off"
    )
    lines.append(
        t(
            lang,
            "presence.field.rotate",
            state=rotate_state,
            count=len(config.rotate_list),
            interval=config.rotate_interval,
        )
    )
    lines.append("")
    lines.append(t(lang, "presence.field.placeholders"))
    return EmbedFactory.build(t(lang, title_key), "\n".join(lines), tone, lang=lang)


class PresenceEditModal(MoonModal):
    def __init__(
        self,
        panel: PresencePanelView,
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
        self.rotate_input: discord.ui.TextInput = discord.ui.TextInput(
            default="\n".join(config.rotate_list),
            placeholder=t(lang, "presence.modal.rotate_list_placeholder"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1500,
        )
        self.interval_input: discord.ui.TextInput = discord.ui.TextInput(
            default=str(config.rotate_interval),
            required=False,
            max_length=6,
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
        self.add_item(
            discord.ui.Label(
                text=t(lang, "presence.modal.rotate_list_label"),
                component=self.rotate_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "presence.modal.interval_label"),
                component=self.interval_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await require_bot_owner(self.panel.cog.bot, interaction.user)
        current = await self.panel.cog.bot.db.presence()
        target_activity = self.pending_activity or current.activity_type

        text = self.text_input.value.strip()
        if len(text) > MAX_ACTIVITY_LEN:
            raise Problem.from_key("presence.err.text_length")

        raw_stream = self.stream_input.value.strip()
        stream_url: str | None = None
        if target_activity == "streaming" or raw_stream:
            stream_url = validate_stream_url(raw_stream)

        rotate_lines = [
            line.strip()
            for line in self.rotate_input.value.splitlines()
            if line.strip()
        ]
        if any(len(line) > MAX_ACTIVITY_LEN for line in rotate_lines):
            raise Problem.from_key("presence.err.rotate_line_length")

        raw_interval = self.interval_input.value.strip()
        if raw_interval:
            try:
                interval = int(raw_interval)
            except ValueError as exc:
                raise Problem.from_key("presence.err.rotate_interval") from exc
            if not MIN_ROTATE_INTERVAL <= interval <= MAX_ROTATE_INTERVAL:
                raise Problem.from_key("presence.err.rotate_interval")
        else:
            interval = current.rotate_interval

        rotate_enabled = current.rotate_enabled and bool(rotate_lines)
        updated = await self.panel.cog.bot.db.save_presence(
            activity_type=target_activity,
            activity_text=text,
            stream_url=stream_url,
            rotate_list=rotate_lines,
            rotate_interval=interval,
            rotate_enabled=rotate_enabled,
        )
        await self.panel.cog.apply_presence(updated, force=True)
        await self.panel.refresh(interaction, updated)


class PresenceStatusSelect(discord.ui.Select):
    def __init__(self, current: str, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "presence.select.status_placeholder"),
            min_values=1,
            max_values=1,
            row=0,
            options=[
                discord.SelectOption(
                    label=t(lang, f"presence.status.{key}"),
                    value=key,
                    default=key == current,
                )
                for key in STATUS_MAP
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresencePanelView)
        await require_bot_owner(self.view.cog.bot, interaction.user)
        updated = await self.view.cog.bot.db.save_presence(status=self.values[0])
        await self.view.cog.apply_presence(updated, force=True)
        await self.view.refresh(interaction, updated)


class PresenceActivitySelect(discord.ui.Select):
    def __init__(self, current: str, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "presence.select.activity_placeholder"),
            min_values=1,
            max_values=1,
            row=1,
            options=[
                discord.SelectOption(
                    label=t(lang, f"presence.activity.{key}"),
                    value=key,
                    default=key == current,
                )
                for key in ACTIVITY_KEYS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresencePanelView)
        await require_bot_owner(self.view.cog.bot, interaction.user)
        chosen = self.values[0]
        current = await self.view.cog.bot.db.presence()
        if chosen == "streaming":
            has_valid_url = False
            if current.stream_url:
                try:
                    validate_stream_url(current.stream_url)
                    has_valid_url = True
                except Problem:
                    has_valid_url = False
            if not has_valid_url:
                await api(
                    "Mở bảng sửa trạng thái bot",
                    interaction.response.send_modal(
                        PresenceEditModal(
                            self.view,
                            current,
                            self.view.lang,
                            pending_activity="streaming",
                        )
                    ),
                )
                return
        changes: dict[str, Any] = {"activity_type": chosen}
        if chosen == "none":
            changes["activity_text"] = ""
            changes["rotate_enabled"] = False
        updated = await self.view.cog.bot.db.save_presence(**changes)
        await self.view.cog.apply_presence(updated, force=True)
        await self.view.refresh(interaction, updated)


class PresenceEditButton(discord.ui.Button):
    def __init__(self, lang: str) -> None:
        super().__init__(
            label=t(lang, "presence.btn.edit"),
            style=discord.ButtonStyle.primary,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresencePanelView)
        await require_bot_owner(self.view.cog.bot, interaction.user)
        current = await self.view.cog.bot.db.presence()
        await api(
            "Mở bảng sửa trạng thái bot",
            interaction.response.send_modal(
                PresenceEditModal(self.view, current, self.view.lang)
            ),
        )


class PresenceRotateButton(discord.ui.Button):
    def __init__(self, enabled: bool, lang: str) -> None:
        super().__init__(
            label=t(
                lang,
                "presence.btn.rotate_on" if enabled else "presence.btn.rotate_off",
            ),
            style=(
                discord.ButtonStyle.success
                if enabled
                else discord.ButtonStyle.secondary
            ),
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, PresencePanelView)
        await require_bot_owner(self.view.cog.bot, interaction.user)
        current = await self.view.cog.bot.db.presence()
        target_state = not current.rotate_enabled
        if target_state and not current.rotate_list:
            raise Problem.from_key("presence.err.rotate_empty")
        updated = await self.view.cog.bot.db.save_presence(rotate_enabled=target_state)
        self.view.cog.reset_rotation()
        await self.view.cog.apply_presence(updated, force=True)
        await self.view.refresh(interaction, updated)


class PresencePanelView(discord.ui.View):
    def __init__(
        self,
        cog: Owner,
        config: BotPresenceConfig,
        lang: str = DEFAULT_LANGUAGE,
        *,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.lang = lang
        self.message: discord.Message | None = None
        self.status_select = PresenceStatusSelect(config.status, self.lang)
        self.activity_select = PresenceActivitySelect(config.activity_type, self.lang)
        self.edit_button = PresenceEditButton(self.lang)
        self.rotate_button = PresenceRotateButton(config.rotate_enabled, self.lang)
        self.add_item(self.status_select)
        self.add_item(self.activity_select)
        self.add_item(self.edit_button)
        self.add_item(self.rotate_button)

    def _sync_controls(self, config: BotPresenceConfig) -> None:
        for opt in self.status_select.options:
            opt.default = opt.value == config.status
        for opt in self.activity_select.options:
            opt.default = opt.value == config.activity_type
        self.rotate_button.label = t(
            self.lang,
            "presence.btn.rotate_on"
            if config.rotate_enabled
            else "presence.btn.rotate_off",
        )
        self.rotate_button.style = (
            discord.ButtonStyle.success
            if config.rotate_enabled
            else discord.ButtonStyle.secondary
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await require_bot_owner(self.cog.bot, interaction.user)
        return True

    async def refresh(
        self, interaction: discord.Interaction, config: BotPresenceConfig
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        self._sync_controls(config)
        preview_override = (
            config.rotate_list[0]
            if config.rotate_enabled and config.rotate_list
            else None
        )
        embed = render_presence_embed(
            config,
            self.cog.bot,
            self.lang,
            title_key="presence.panel_title",
            preview_text=preview_override,
            tone=Tone.BRAND,
        )
        if interaction.response.is_done():
            await api(
                "Làm mới bảng trạng thái bot",
                interaction.edit_original_response(embed=embed, view=self),
            )
        else:
            await api(
                "Làm mới bảng trạng thái bot",
                interaction.response.edit_message(embed=embed, view=self),
            )

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng trạng thái bot đã hết hạn", self.message.edit(view=self)
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)


class Owner(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._rotate_index = 0
        self._last_rotate = 0.0
        self._last_applied: tuple[discord.Status, str, str, str | None] | None = None

    def reset_rotation(self) -> None:
        self._rotate_index = 0
        self._last_rotate = 0.0

    async def cog_load(self) -> None:
        if not self.presence_loop.is_running():
            self.presence_loop.start()

    async def cog_unload(self) -> None:
        if self.presence_loop.is_running():
            self.presence_loop.cancel()

    async def apply_presence(
        self,
        config: BotPresenceConfig | None = None,
        *,
        text_override: str | None = None,
        force: bool = False,
    ) -> str:
        cfg = config or await self.bot.db.presence()
        override = text_override
        if override is None and cfg.rotate_enabled and cfg.rotate_list:
            override = cfg.rotate_list[self._rotate_index % len(cfg.rotate_list)]
        status_enum, activity, rendered = build_presence(
            cfg, self.bot, text_override=override
        )
        fingerprint = (status_enum, cfg.activity_type, rendered, cfg.stream_url)
        if not force and fingerprint == self._last_applied:
            return rendered
        await self.bot.change_presence(status=status_enum, activity=activity)
        self._last_applied = fingerprint
        self._last_rotate = monotonic()
        return rendered

    async def tick_presence(self, *, now: float | None = None) -> bool:
        cfg = await self.bot.db.presence()
        if cfg.activity_type == "none":
            return False
        ts = monotonic() if now is None else now
        if cfg.rotate_enabled and cfg.rotate_list:
            interval = max(MIN_ROTATE_INTERVAL, cfg.rotate_interval)
            if self._last_rotate > 0 and ts - self._last_rotate < interval:
                return False
            note = cfg.rotate_list[self._rotate_index % len(cfg.rotate_list)]
            self._rotate_index = (self._rotate_index + 1) % len(cfg.rotate_list)
            before = self._last_applied
            await self.apply_presence(
                cfg, text_override=note, force=len(cfg.rotate_list) > 1
            )
            self._last_rotate = ts
            return self._last_applied != before or len(cfg.rotate_list) > 1
        if any(p in cfg.activity_text for p in ("{servers}", "{users}", "{prefix}")):
            before = self._last_applied
            await self.apply_presence(cfg, force=False)
            return self._last_applied != before
        return False

    @tasks.loop(seconds=15)
    async def presence_loop(self) -> None:
        try:
            await self.tick_presence()
        except Exception:
            log.exception("Presence refresh tick failed")

    @presence_loop.before_loop
    async def _before_presence_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        try:
            await self.apply_presence(force=True)
        except Exception:
            log.exception("Failed to restore saved bot presence on ready")

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.tick_presence()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.tick_presence()

    @hybrid(name="presence")
    @app_commands.default_permissions(administrator=True)
    @is_bot_owner()
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Trực tuyến 🟢", value="online"),
            app_commands.Choice(name="Tạm vắng 🌙", value="idle"),
            app_commands.Choice(name="Không làm phiền ⛔", value="dnd"),
            app_commands.Choice(name="Ẩn danh 👻", value="invisible"),
        ],
        activity_type=[
            app_commands.Choice(name="Ghi chú tùy chỉnh 📝", value="custom"),
            app_commands.Choice(name="Đang chơi 🎮", value="playing"),
            app_commands.Choice(name="Đang nghe 🎧", value="listening"),
            app_commands.Choice(name="Đang xem 👀", value="watching"),
            app_commands.Choice(name="Đang thi đấu 🏆", value="competing"),
            app_commands.Choice(name="Đang phát trực tiếp 🟣", value="streaming"),
            app_commands.Choice(name="Xóa trạng thái ❌", value="none"),
        ],
    )
    @app_commands.describe(
        status="Trạng thái trực tuyến toàn cục của bot",
        activity_type="Loại hoạt động hoặc xóa trạng thái",
        text="Nội dung ghi chú/hoạt động (tối đa 128 ký tự; hỗ trợ {servers}, {users}, {prefix})",
        stream_url="URL Twitch hoặc YouTube (bắt buộc khi chọn Đang phát trực tiếp)",
    )
    async def presence(
        self,
        ctx: commands.Context[Any],
        status: str,
        activity_type: str,
        text: str | None = None,
        stream_url: str | None = None,
    ) -> None:
        """Đặt trạng thái toàn cục, ghi chú tùy chỉnh, hoạt động hoặc link phát trực tiếp của bot."""
        await require_bot_owner(self.bot, ctx.author)
        lang = await lang_of(ctx)

        norm_status = status.strip().lower()
        if norm_status not in STATUS_MAP:
            raise Problem.from_key(
                "presence.err.invalid_status",
                status=status,
                options=", ".join(STATUS_MAP),
            )
        norm_activity = activity_type.strip().lower()
        if norm_activity not in ACTIVITY_KEYS:
            raise Problem.from_key(
                "presence.err.invalid_activity",
                activity=activity_type,
                options=", ".join(ACTIVITY_KEYS),
            )

        clean_text = (text or "").strip()
        if len(clean_text) > MAX_ACTIVITY_LEN:
            raise Problem.from_key("presence.err.text_length")

        valid_url: str | None = None
        if norm_activity == "streaming" or (stream_url and stream_url.strip()):
            valid_url = validate_stream_url(stream_url)

        await acknowledge(ctx, private=True)
        changes: dict[str, Any] = {
            "status": norm_status,
            "activity_type": norm_activity,
            "activity_text": "" if norm_activity == "none" else clean_text,
            "stream_url": valid_url,
            "rotate_enabled": False,
        }
        updated = await self.bot.db.save_presence(**changes)
        self.reset_rotation()
        rendered = await self.apply_presence(updated, force=True)
        embed = render_presence_embed(
            updated,
            self.bot,
            lang,
            title_key="presence.updated_title",
            preview_text=rendered,
            tone=Tone.SUCCESS,
        )
        await api(
            "Gửi tóm tắt trạng thái bot",
            ctx.send(embed=embed, ephemeral=True),
        )

    @hybrid(name="presence-panel")
    @app_commands.default_permissions(administrator=True)
    @is_bot_owner()
    async def presence_panel(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng điều khiển tương tác Trạng thái, Ghi chú & Stream của bot."""
        await require_bot_owner(self.bot, ctx.author)
        lang = await lang_of(ctx)
        current = await self.bot.db.presence()
        preview_override = (
            current.rotate_list[0]
            if current.rotate_enabled and current.rotate_list
            else None
        )
        embed = render_presence_embed(
            current,
            self.bot,
            lang,
            title_key="presence.panel_title",
            preview_text=preview_override,
            tone=Tone.BRAND,
        )
        view = PresencePanelView(self, current, lang=lang)
        message = await api(
            "Gửi bảng điều khiển trạng thái bot",
            ctx.send(embed=embed, view=view, ephemeral=True),
        )
        view.message = message


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Owner(bot))
