from __future__ import annotations

import logging
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import BotPresenceConfig, BotSettings
from bot.ui.gemini_keys_v2 import GeminiKeysPanelView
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
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_owner,
    is_owner_bot_user,
    require_bot_owner,
)
from bot.utils.discord_io import RankDenied, acknowledge, api, lang_of, respond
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
    @is_bot_owner()
    async def presence(self, interaction: discord.Interaction) -> None:
        await require_bot_owner(self.bot, interaction.user, interaction.guild)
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

    @hybrid(name="sync", with_app_command=False)
    @is_bot_owner()
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="check — Kiểm tra trạng thái cây lệnh Slash", value="check"),
            app_commands.Choice(name="guild — Đồng bộ nhanh về máy chủ hiện tại", value="guild"),
            app_commands.Choice(name="global — Đồng bộ toàn cục & dọn lệnh cục bộ cũ", value="global"),
        ]
    )
    @app_commands.describe(
        mode="Chế độ đồng bộ: check (kiểm tra), guild (máy chủ hiện tại), hoặc global (toàn cục)"
    )
    async def sync(
        self,
        ctx: commands.Context[Any],
        mode: Literal["check", "guild", "global"] = "global",
    ) -> None:
        """Kiểm tra hoặc đồng bộ toàn bộ lệnh Slash (check / guild / global)."""
        await require_bot_owner(self.bot, ctx.author, ctx.guild)
        lang = await lang_of(ctx)
        normalized = str(mode or "global").strip().lower()
        if normalized == "check":
            global_cmds = self.bot.tree.get_commands()
            guild_cmds = (
                self.bot.tree.get_commands(guild=discord.Object(id=ctx.guild.id))
                if ctx.guild is not None
                else []
            )
            non_guild_only = [
                f"`/{cmd.name}`"
                for cmd in global_cmds
                if not getattr(cmd, "guild_only", False)
            ]
            note = (
                ", ".join(non_guild_only[:10])
                if non_guild_only
                else t(lang, "sync.check_all_guild_only")
            )
            await respond(
                ctx,
                t(lang, "sync.check_title"),
                t(
                    lang,
                    "sync.check_body",
                    count=len(global_cmds),
                    guild_count=len(guild_cmds),
                    note=note,
                ),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return
        if normalized == "guild":
            guild = guild_of(ctx)
            await acknowledge(ctx, private=True)
            target = discord.Object(id=guild.id)
            self.bot.tree.copy_global_to(guild=target)
            synced = await api(
                "Đồng bộ lệnh Slash máy chủ",
                self.bot.tree.sync(guild=target),
            )
            await respond(
                ctx,
                t(lang, "sync.guild_done_title"),
                t(
                    lang,
                    "sync.guild_done_body",
                    count=len(synced),
                    guild=guild.name,
                    guild_id=guild.id,
                ),
                Tone.SUCCESS,
                private=True,
                lang=lang,
            )
            return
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

    async def _require_real_owner(self, ctx: commands.Context[Any]) -> None:
        if not await is_owner_bot_user(self.bot, ctx.author):
            raise RankDenied("Owner BOT")

    @hybrid(name="addown", with_app_command=False)
    async def addown(
        self, ctx: commands.Context[Any], member: discord.Member
    ) -> None:
        """Cấp hoặc thu hồi quyền Owner phụ (full quyền như Owner BOT & Server)."""
        await self._require_real_owner(ctx)
        if member.bot:
            await respond(
                ctx,
                "Owner phụ",
                "Không thể cấp quyền Owner cho bot.",
                Tone.WARN,
                private=True,
            )
            return

        async def change(tx: Transaction) -> bool:
            settings = await tx.get(BotSettings, 0)
            ids = set(settings.deputy_owner_ids)
            added = member.id not in ids
            if added:
                ids.add(member.id)
            else:
                ids.discard(member.id)
            settings.deputy_owner_ids = sorted(ids)
            await tx.put(settings)
            return added

        added = await self.bot.db.mutate(0, (0,), change)
        body = (
            f"{member.mention} đã được cấp quyền **Owner phụ** (full quyền như Owner BOT & Owner Server)."
            if added
            else f"Đã thu hồi quyền **Owner phụ** của {member.mention}."
        )
        await respond(
            ctx,
            "Owner phụ",
            body,
            Tone.SUCCESS if added else Tone.WARN,
            private=True,
        )

    @hybrid(name="tuchuc", with_app_command=False)
    async def tuchuc(self, ctx: commands.Context[Any]) -> None:
        """Từ chức: gỡ toàn bộ quyền Owner của mọi người (kể cả Owner BOT)."""
        await self._require_real_owner(ctx)
        await self._set_resigned(True)
        await respond(
            ctx,
            "Từ chức",
            "Đã gỡ **toàn bộ quyền Owner** (Owner BOT, Owner Server, Owner phụ). "
            "Dùng `mkhoiphuc` để khôi phục.",
            Tone.WARN,
            private=True,
        )

    @hybrid(name="khoiphuc", with_app_command=False)
    async def khoiphuc(self, ctx: commands.Context[Any]) -> None:
        """Khôi phục quyền Owner sau khi từ chức."""
        await self._require_real_owner(ctx)
        await self._set_resigned(False)
        await respond(
            ctx,
            "Khôi phục quyền",
            "Đã khôi phục toàn bộ quyền Owner.",
            Tone.SUCCESS,
            private=True,
        )

    async def _set_resigned(self, value: bool) -> None:
        async def change(tx: Transaction) -> None:
            settings = await tx.get(BotSettings, 0)
            settings.owners_resigned = value
            await tx.put(settings)

        await self.bot.db.mutate(0, (0,), change)

    @hybrid(name="geminikeys", aliases=["gkeys"], with_app_command=False)
    @is_bot_owner()
    async def geminikeys(self, ctx: commands.Context[Any]) -> None:
        """Xem trạng thái xoay vòng Gemini API Key, nạp lại tệp khóa hoặc xóa lỗi."""
        await require_bot_owner(self.bot, ctx.author, ctx.guild)
        lang = await lang_of(ctx)
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)
        snapshot = await self.bot.gemini_pool.snapshot()
        view = GeminiKeysPanelView(
            self.bot,
            ctx.guild,
            ctx.author.id,
            self.bot.gemini_pool,
            snapshot,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Mở bảng quản lý khóa Gemini",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Owner(bot))
