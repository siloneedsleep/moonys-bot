from __future__ import annotations

import logging
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import BotPresenceConfig
from bot.ui.presence_v2 import (
    ACTIVITY_KEYS,
    ACTIVITY_MAP,
    MAX_ACTIVITY_LEN,
    STATUS_MAP,
    VALID_STREAM_PREFIXES,
    PresenceActionButton,
    PresenceActivitySelect,
    PresenceControlView,
    PresenceEditModal,
    PresenceStatusSelect,
    build_presence,
    render_activity_text,
    render_presence_preview,
    validate_stream_url,
)
from bot.utils.checks import MoonCog, hybrid, is_bot_owner, require_bot_owner
from bot.utils.discord_io import acknowledge, api, lang_of, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

MIN_ROTATE_INTERVAL = 15

__all__ = (
    "ACTIVITY_KEYS",
    "ACTIVITY_MAP",
    "MAX_ACTIVITY_LEN",
    "STATUS_MAP",
    "VALID_STREAM_PREFIXES",
    "Owner",
    "PresenceActionButton",
    "PresenceActivitySelect",
    "PresenceControlView",
    "PresenceEditModal",
    "PresenceStatusSelect",
    "build_presence",
    "render_activity_text",
    "render_presence_preview",
    "validate_stream_url",
)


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

    async def restore_presence(self) -> None:
        try:
            await self.apply_presence(force=True)
        except Exception:
            log.exception("Failed to restore saved bot presence on ready")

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

    @tasks.loop(minutes=5)
    async def presence_loop(self) -> None:
        try:
            await self.tick_presence()
        except Exception:
            log.exception("Presence refresh tick failed")

    @presence_loop.before_loop
    async def _before_presence_loop(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.tick_presence()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.tick_presence()

    @app_commands.command(
        name="presence",
        description="Mở bảng điều khiển Trạng thái, Bong bóng Note & Stream của Moonys BOT.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_bot_owner()
    async def presence(self, interaction: discord.Interaction) -> None:
        await require_bot_owner(self.bot, interaction.user)
        lang = await lang_of(interaction)
        await api(
            "Mở bảng điều khiển trạng thái bot",
            interaction.response.defer(ephemeral=True, thinking=True),
        )
        current = await self.bot.db.presence()
        view = PresenceControlView(
            self,
            current,
            interaction.user.id,
            lang=lang,
        )
        sent = await api(
            "Hiển thị bảng điều khiển trạng thái bot",
            interaction.edit_original_response(view=view),
        )
        view.message = sent

    @hybrid(name="sync")
    @app_commands.default_permissions(administrator=True)
    @is_bot_owner()
    async def sync(self, ctx: commands.Context[Any]) -> None:
        """Đồng bộ toàn bộ lệnh Slash lên Global và dọn lệnh cục bộ cũ."""
        await require_bot_owner(self.bot, ctx.author)
        lang = await lang_of(ctx)
        await acknowledge(ctx, private=True)
        cleared_guilds, synced = await api(
            "Đồng bộ lệnh Slash Global", self.bot.sync_commands()
        )
        guild_note = (
            t(
                lang,
                "sync.guild_cleared",
                guilds=", ".join(f"`{gid}`" for gid in cleared_guilds),
            )
            if cleared_guilds
            else t(lang, "sync.guild_skipped")
        )
        await respond(
            ctx,
            t(lang, "sync.done_title"),
            t(
                lang,
                "sync.done_body",
                count=len(synced),
                guild_note=guild_note,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Owner(bot))
