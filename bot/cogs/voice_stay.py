from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import (
    DEFAULT_VOICE_STAY_CHANNEL_ID,
    DEFAULT_VOICE_STAY_GUILD_ID,
    GuildConfig,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, api
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

VoiceRoom = discord.VoiceChannel | discord.StageChannel
STARTUP_DELAY_SECONDS = 3.0
RECONNECT_DELAY_SECONDS = 3.0
BACKOFF_STEPS: tuple[float, ...] = (1.0, 2.0, 4.0)


class VoiceStay(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._reconnecting_guilds: set[int] = set()
        self._suppressed_guilds: set[int] = set()

    @contextlib.contextmanager
    def suppress_reconnect(self, guild_id: int) -> Iterator[None]:
        self._suppressed_guilds.add(guild_id)
        try:
            yield
        finally:
            self._suppressed_guilds.discard(guild_id)

    def is_reconnect_suppressed(self, guild_id: int) -> bool:
        return guild_id in self._suppressed_guilds

    def _is_voice_occupied_by_other_feature(self, guild: discord.Guild) -> bool:
        vc = guild.voice_client
        vc_connected = isinstance(vc, discord.VoiceClient) and vc.is_connected()
        for cog_name in ("VoiceAI", "Music", "NightRadio"):
            cog = self.bot.get_cog(cog_name)
            if cog is None:
                continue
            managing = getattr(cog, "is_managing_voice", None)
            if (
                callable(managing)
                and bool(managing(guild.id))
                and (vc_connected or cog_name != "VoiceAI")
            ):
                return True
            active_check = getattr(cog, "has_active_session", None)
            if callable(active_check) and bool(active_check(guild.id)):
                return True
        return bool(
            vc_connected
            and isinstance(vc, discord.VoiceClient)
            and (vc.is_playing() or vc.is_paused())
        )

    def _resolve_target_channel_id(
        self, guild_id: int, config: GuildConfig
    ) -> int | None:
        if config.voice_stay_channel_id:
            return config.voice_stay_channel_id
        if guild_id == DEFAULT_VOICE_STAY_GUILD_ID and config.voice_stay_enabled:
            return DEFAULT_VOICE_STAY_CHANNEL_ID
        return None

    def _needs_state_sync(
        self, guild: discord.Guild, config: GuildConfig
    ) -> bool:
        me = guild.me
        voice_state = me.voice if me is not None else None
        if voice_state is None:
            return False
        return (
            bool(voice_state.self_mute) != bool(config.voice_stay_mute)
            or bool(voice_state.self_deaf) != bool(config.voice_stay_deaf)
        )

    async def cog_load(self) -> None:
        if not self.voice_watchdog.is_running():
            self.voice_watchdog.start()

    async def cog_unload(self) -> None:
        if self.voice_watchdog.is_running():
            self.voice_watchdog.cancel()

    async def ensure_voice_connection(
        self,
        guild: discord.Guild,
        channel: VoiceRoom,
        *,
        mute: bool,
        deaf: bool,
    ) -> discord.VoiceProtocol:
        async with self.bot.locks.for_key(("voice_stay", guild.id)):
            vc = guild.voice_client
            if isinstance(vc, discord.VoiceClient):
                if vc.is_connected():
                    if vc.channel is None or vc.channel.id != channel.id:
                        await vc.move_to(channel)
                    await guild.change_voice_state(
                        channel=channel,
                        self_mute=mute,
                        self_deaf=deaf,
                    )
                    return vc
                try:
                    await vc.disconnect(force=True)
                except (discord.HTTPException, discord.ClientException):
                    pass
            return await channel.connect(
                self_mute=mute,
                self_deaf=deaf,
                reconnect=True,
            )

    async def _reconnect_with_backoff(
        self,
        guild: discord.Guild,
        config: GuildConfig | None = None,
        *,
        initial_delay: float = RECONNECT_DELAY_SECONDS,
    ) -> bool:
        if guild.id in self._reconnecting_guilds or guild.id in self._suppressed_guilds:
            return False
        self._reconnecting_guilds.add(guild.id)
        try:
            if initial_delay > 0:
                await asyncio.sleep(initial_delay)
            if (
                guild.id in self._suppressed_guilds
                or self._is_voice_occupied_by_other_feature(guild)
            ):
                return False
            latest = (
                config
                if initial_delay == 0 and config is not None
                else await self.bot.db.config(guild.id)
            )
            target_id = self._resolve_target_channel_id(guild.id, latest)
            if not latest.voice_stay_enabled or not target_id:
                return False
            channel = guild.get_channel(target_id)
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                await self.bot.db.configure(
                    guild.id,
                    voice_stay_enabled=False,
                    voice_stay_channel_id=None,
                )
                return False
            me = guild.me
            if me is not None:
                perms = channel.permissions_for(me)
                if not (perms.view_channel and perms.connect):
                    log.warning(
                        "Thiếu quyền xem/kết nối phòng thoại 24/7 (%s) tại server %s.",
                        target_id,
                        guild.id,
                    )
                    return False

            for attempt_idx, retry_delay in enumerate((*BACKOFF_STEPS, 0.0), start=1):
                if (
                    guild.id in self._suppressed_guilds
                    or self._is_voice_occupied_by_other_feature(guild)
                ):
                    return False
                current_cfg = await self.bot.db.config(guild.id)
                current_target_id = self._resolve_target_channel_id(
                    guild.id, current_cfg
                )
                if not current_cfg.voice_stay_enabled or not current_target_id:
                    return False
                try:
                    await self.ensure_voice_connection(
                        guild,
                        channel,
                        mute=current_cfg.voice_stay_mute,
                        deaf=current_cfg.voice_stay_deaf,
                    )
                    return True
                except (
                    discord.HTTPException,
                    discord.ClientException,
                    TimeoutError,
                ) as exc:
                    log.warning(
                        "Kết nối lại phòng thoại 24/7 thất bại (lần %s) tại server %s: %s",
                        attempt_idx,
                        guild.id,
                        exc,
                    )
                    if retry_delay > 0:
                        await asyncio.sleep(retry_delay)
            return False
        finally:
            self._reconnecting_guilds.discard(guild.id)

    async def check_all_guilds(self) -> int:
        reconnected = 0
        for guild in list(self.bot.guilds):
            if guild.id in self._suppressed_guilds:
                continue
            if self._is_voice_occupied_by_other_feature(guild):
                continue
            config = await self.bot.db.config(guild.id)
            target_id = self._resolve_target_channel_id(guild.id, config)
            if not config.voice_stay_enabled or not target_id:
                continue
            vc = guild.voice_client
            connected_right_channel = (
                isinstance(vc, discord.VoiceClient)
                and vc.is_connected()
                and vc.channel is not None
                and vc.channel.id == target_id
            )
            state_ok = connected_right_channel and not self._needs_state_sync(
                guild, config
            )
            if not state_ok and await self._reconnect_with_backoff(
                guild, config, initial_delay=0.0
            ):
                reconnected += 1
        return reconnected

    @tasks.loop(seconds=30)
    async def voice_watchdog(self) -> None:
        try:
            await self.check_all_guilds()
        except Exception:
            log.exception("Voice 24/7 watchdog iteration failed")

    @voice_watchdog.before_loop
    async def _before_watchdog(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(STARTUP_DELAY_SECONDS)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await asyncio.sleep(STARTUP_DELAY_SECONDS)
        await self.check_all_guilds()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if self.bot.user is None or member.id != self.bot.user.id:
            return
        guild = member.guild
        if guild.id in self._suppressed_guilds:
            return
        if self._is_voice_occupied_by_other_feature(guild):
            return
        config = await self.bot.db.config(guild.id)
        target_id = self._resolve_target_channel_id(guild.id, config)
        if not config.voice_stay_enabled or not target_id:
            return

        disconnected = after.channel is None
        moved_away = after.channel is not None and after.channel.id != target_id
        state_drifted = after.channel is not None and (
            bool(after.self_mute) != bool(config.voice_stay_mute)
            or bool(after.self_deaf) != bool(config.voice_stay_deaf)
        )
        if not (disconnected or moved_away or state_drifted):
            return

        await self._reconnect_with_backoff(
            guild,
            config,
            initial_delay=RECONNECT_DELAY_SECONDS,
        )

    @hybrid(
        name="treoroom",
        aliases=["treo", "treovoice", "join247", "247"],
        with_app_command=False,
    )
    @is_guild_owner()
    @app_commands.describe(
        channel="Phòng thoại muốn treo bot 24/7 (bỏ trống sẽ vào phòng cố định mặc định)",
        mute="Tự tắt Mic của bot khi treo phòng (mặc định: Bật)",
        deaf="Tự tắt Loa của bot khi treo phòng (mặc định: Bật)",
    )
    async def treoroom(
        self,
        ctx: commands.Context[Any],
        channel: discord.VoiceChannel | discord.StageChannel | None = None,
        mute: bool = True,
        deaf: bool = True,
    ) -> None:
        """Treo Moonys BOT 24/7 trong phòng thoại kèm tự động kết nối lại khi rớt mạng."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)

        target_channel: VoiceRoom | None = channel
        if target_channel is None:
            pinned = guild.get_channel(DEFAULT_VOICE_STAY_CHANNEL_ID)
            if isinstance(pinned, (discord.VoiceChannel, discord.StageChannel)):
                target_channel = pinned
        if target_channel is None and isinstance(ctx.author, discord.Member):
            voice_state = ctx.author.voice
            if voice_state is not None and isinstance(
                voice_state.channel, (discord.VoiceChannel, discord.StageChannel)
            ):
                target_channel = voice_state.channel

        if target_channel is None:
            raise Problem.from_key("voice.err.no_channel")

        me = guild.me
        if me is not None:
            perms = target_channel.permissions_for(me)
            if not (perms.view_channel and perms.connect):
                raise Problem.from_key(
                    "voice.err.no_permission", channel=target_channel.mention
                )

        await acknowledge(ctx)
        await api(
            "Kết nối phòng thoại 24/7",
            self.ensure_voice_connection(guild, target_channel, mute=mute, deaf=deaf),
        )
        await self.bot.db.configure(
            guild.id,
            voice_stay_enabled=True,
            voice_stay_channel_id=target_channel.id,
            voice_stay_mute=mute,
            voice_stay_deaf=deaf,
        )
        mute_label = t(lang, "voice.state_muted" if mute else "voice.state_unmuted")
        deaf_label = t(lang, "voice.state_deaf" if deaf else "voice.state_undeaf")
        view = ComponentV2Factory.build_card(
            title=t(lang, "voice.joined_title"),
            sections=[
                t(
                    lang,
                    "voice.joined_body",
                    channel=target_channel.mention,
                    channel_id=target_channel.id,
                    mute=mute_label,
                    deaf=deaf_label,
                )
            ],
            accent_color=V2Palette.SUCCESS,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view)

    @hybrid(
        name="roiroom",
        aliases=["roi", "roivoice", "leave247"],
        with_app_command=False,
    )
    @is_guild_owner()
    async def roiroom(self, ctx: commands.Context[Any]) -> None:
        """Tắt chế độ treo phòng 24/7 và ngắt kết nối Moonys BOT khỏi phòng thoại."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        config = await self.bot.db.config(guild.id)
        vc = guild.voice_client
        if not config.voice_stay_enabled and vc is None:
            raise Problem.from_key("voice.err.not_active")

        prev_channel_id = config.voice_stay_channel_id or (
            vc.channel.id
            if isinstance(vc, discord.VoiceClient) and vc.channel is not None
            else None
        )
        await acknowledge(ctx)
        await self.bot.db.configure(
            guild.id,
            voice_stay_enabled=False,
            voice_stay_channel_id=None,
        )
        async with self.bot.locks.for_key(("voice_stay", guild.id)):
            current_vc = guild.voice_client
            if current_vc is not None:
                await api(
                    "Ngắt kết nối phòng thoại",
                    current_vc.disconnect(force=True),
                )

        channel_ref = (
            f"<#{prev_channel_id}>"
            if prev_channel_id
            else t(lang, "voice.unknown_channel")
        )
        view = ComponentV2Factory.build_card(
            title=t(lang, "voice.left_title"),
            sections=[t(lang, "voice.left_body", channel=channel_ref)],
            accent_color=V2Palette.BRAND,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(VoiceStay(bot))
