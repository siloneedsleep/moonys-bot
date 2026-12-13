from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks, voice_recv

from bot.database.models import VoiceAIConfig
from bot.services.gemini_service import GeminiError
from bot.ui.v2_factory import ComponentV2Factory, clamp_text, private_notice
from bot.ui.voice_ai_v2 import (
    VoiceAIStudioView,
    VoiceStudioSnapshot,
    build_askvoice_reply_card,
    build_live_transcript_card,
    build_tts_queued_card,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_owner_id,
    is_owner_equivalent,
    member_of,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t
from bot.utils.voice_ai_brain import (
    VoiceConversationMemory,
    analyze_voice_utterance,
    ask_voice_ai_text,
    execute_voice_intent,
    should_respond_to_utterance,
)
from bot.utils.voice_audio import (
    MAX_AUTO_TTS_CHARS,
    MAX_TTS_CHARS,
    VoicePlaybackQueue,
    VoiceUtterance,
    VoiceUtteranceSink,
    sanitize_tts_text,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

VoiceRoom = discord.VoiceChannel | discord.StageChannel
SOLO_IDLE_TIMEOUT_SECONDS = 600.0
VAD_SWEEP_INTERVAL_SECONDS = 0.25
TTS_COMMAND_COOLDOWN_SECONDS = 3.0


@contextlib.contextmanager
def _null_suppress() -> Iterator[None]:
    yield


def _voice_channel_mention(vc: discord.VoiceProtocol | None) -> str:
    ch = getattr(vc, "channel", None)
    if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
        return ch.mention
    return "—"


class VoiceAI(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.monotonic
        self.memory = VoiceConversationMemory()
        self._queues: dict[int, VoicePlaybackQueue] = {}
        self._sinks: dict[int, VoiceUtteranceSink] = {}
        self._degraded_reasons: dict[int, str] = {}
        self._managed_guilds: set[int] = set()
        self._solo_since: dict[int, float] = {}
        self._tts_last_used: dict[tuple[int, int], float] = {}
        self._vad_task: asyncio.Task[None] | None = None

    def is_managing_voice(self, guild_id: int) -> bool:
        return guild_id in self._managed_guilds

    async def cog_load(self) -> None:
        if not self.idle_watchdog.is_running():
            self.idle_watchdog.start()

    def _ensure_vad_sweep(self) -> None:
        if self._sinks and (self._vad_task is None or self._vad_task.done()):
            self._vad_task = asyncio.create_task(
                self._vad_flush_loop(), name="voice-ai-vad-sweep"
            )

    async def cog_unload(self) -> None:
        if self.idle_watchdog.is_running():
            self.idle_watchdog.cancel()
        if self._vad_task is not None and not self._vad_task.done():
            self._vad_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._vad_task
        self._vad_task = None
        for guild_id in list(set(self._queues) | set(self._sinks)):
            await self._teardown_guild_audio(guild_id)
        self._managed_guilds.clear()
        self._solo_since.clear()

    def _voice_stay_suppressor(self, guild_id: int) -> contextlib.AbstractContextManager[None]:
        stay = self.bot.get_cog("VoiceStay")
        suppress = getattr(stay, "suppress_reconnect", None)
        if callable(suppress):
            cm: contextlib.AbstractContextManager[None] = suppress(guild_id)
            return cm
        return _null_suppress()

    def _is_voice_stay_suppressed(self, guild_id: int) -> bool:
        stay = self.bot.get_cog("VoiceStay")
        checker = getattr(stay, "is_reconnect_suppressed", None)
        return bool(checker(guild_id)) if callable(checker) else False

    def get_playback_queue(self, guild: discord.Guild) -> VoicePlaybackQueue:
        queue = self._queues.get(guild.id)
        if queue is None:
            def _vc_getter() -> discord.VoiceClient | None:
                vc = guild.voice_client
                return vc if isinstance(vc, discord.VoiceClient) else None

            queue = VoicePlaybackQueue(guild.id, _vc_getter)
            self._queues[guild.id] = queue
        return queue

    async def _vad_flush_loop(self) -> None:
        try:
            while self._sinks:
                await asyncio.sleep(VAD_SWEEP_INTERVAL_SECONDS)
                if not self._sinks:
                    return
                now = self.clock()
                for sink in list(self._sinks.values()):
                    flushed = sink.flush_expired(now)
                    for utterance in flushed:
                        task = asyncio.create_task(self._handle_utterance(utterance))
                        task.add_done_callback(self._ignore_bg_error)
        except asyncio.CancelledError:
            return

    @staticmethod
    def _ignore_bg_error(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.warning("Voice AI background task error: %s", exc, exc_info=exc)

    def _detach_sink(self, guild_id: int, vc: discord.VoiceProtocol | None = None) -> None:
        sink = self._sinks.pop(guild_id, None)
        if vc is not None and isinstance(vc, voice_recv.VoiceRecvClient):
            with contextlib.suppress(Exception):
                if vc.is_listening():
                    vc.stop_listening()
        if sink is not None:
            with contextlib.suppress(Exception):
                sink.cleanup()

    async def _teardown_guild_audio(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        vc = guild.voice_client if guild is not None else None
        self._detach_sink(guild_id, vc)
        queue = self._queues.pop(guild_id, None)
        if queue is not None:
            await queue.close()

    def _attach_sink(
        self, guild: discord.Guild, vc: voice_recv.VoiceRecvClient, lang: str
    ) -> bool:
        self._detach_sink(guild.id, vc)
        loop = asyncio.get_running_loop()
        sink = VoiceUtteranceSink(
            guild.id,
            loop,
            self._handle_utterance,
            clock=self.clock,
        )

        def _on_reader_after(error: Exception | None) -> None:
            if error is None:
                return
            log.warning(
                "VoiceRecv reader stopped with error in guild %s (%s); degrading to TTS-only",
                guild.id,
                error,
            )
            self._degraded_reasons[guild.id] = t(lang, "voiceai.degraded.recv_runtime")
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._detach_sink, guild.id, None)

        try:
            vc.listen(sink, after=_on_reader_after)
        except (
            discord.DiscordException,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            NotImplementedError,
        ) as exc:
            log.warning(
                "Failed to attach VoiceRecv sink in guild %s (%s); degrading to TTS-only",
                guild.id,
                exc,
            )
            sink.cleanup()
            self._degraded_reasons[guild.id] = t(lang, "voiceai.degraded.recv_init")
            return False

        self._sinks[guild.id] = sink
        self._degraded_reasons.pop(guild.id, None)
        self._ensure_vad_sweep()
        return True

    async def ensure_voice_ai_connection(
        self,
        guild: discord.Guild,
        channel: VoiceRoom,
        config: VoiceAIConfig,
        *,
        lang: str = "vi",
    ) -> discord.VoiceClient:
        me = guild.me
        if me is not None:
            perms = channel.permissions_for(me)
            if not (perms.view_channel and perms.connect):
                raise Problem.from_key(
                    "voice.err.no_permission", channel=channel.mention
                )

        need_recv = config.listen_mode != "tts_only"
        desired_deaf = not need_recv

        async with self.bot.locks.for_key(("voice_stay", guild.id)):
            with self._voice_stay_suppressor(guild.id):
                vc = guild.voice_client
                if need_recv:
                    if isinstance(vc, voice_recv.VoiceRecvClient) and vc.is_connected():
                        if vc.channel is None or vc.channel.id != channel.id:
                            await vc.move_to(channel)
                        await guild.change_voice_state(
                            channel=channel, self_mute=False, self_deaf=False
                        )
                        if not vc.is_listening() or guild.id not in self._sinks:
                            self._attach_sink(guild, vc, lang)
                        self._managed_guilds.add(guild.id)
                        self._refresh_solo_state(guild, channel)
                        return vc

                    if vc is not None:
                        self._detach_sink(guild.id, vc)
                        with contextlib.suppress(discord.DiscordException, OSError):
                            await vc.disconnect(force=True)

                    try:
                        recv_vc = await channel.connect(
                            cls=voice_recv.VoiceRecvClient,
                            self_mute=False,
                            self_deaf=False,
                            reconnect=True,
                        )
                        self._attach_sink(guild, recv_vc, lang)
                        self._managed_guilds.add(guild.id)
                        self._refresh_solo_state(guild, channel)
                        return recv_vc
                    except (
                        discord.DiscordException,
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        NotImplementedError,
                    ) as exc:
                        log.warning(
                            "VoiceRecvClient connect failed in guild %s (%s); "
                            "falling back to standard discord.VoiceClient (tts_only)",
                            guild.id,
                            exc,
                        )
                        broken = guild.voice_client
                        if broken is not None:
                            with contextlib.suppress(discord.DiscordException, OSError):
                                await broken.disconnect(force=True)
                        self._degraded_reasons[guild.id] = t(
                            lang, "voiceai.degraded.connect_fallback"
                        )
                        fallback_vc = await channel.connect(
                            cls=discord.VoiceClient,
                            self_mute=False,
                            self_deaf=True,
                            reconnect=True,
                        )
                        self._managed_guilds.add(guild.id)
                        self._refresh_solo_state(guild, channel)
                        return fallback_vc

                # tts_only mode
                self._degraded_reasons.pop(guild.id, None)
                if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                    self._detach_sink(guild.id, vc)
                    if vc.channel is None or vc.channel.id != channel.id:
                        await vc.move_to(channel)
                    await guild.change_voice_state(
                        channel=channel, self_mute=False, self_deaf=desired_deaf
                    )
                    self._managed_guilds.add(guild.id)
                    self._refresh_solo_state(guild, channel)
                    return vc

                if vc is not None:
                    self._detach_sink(guild.id, vc)
                    with contextlib.suppress(discord.DiscordException, OSError):
                        await vc.disconnect(force=True)

                std_vc = await channel.connect(
                    cls=discord.VoiceClient,
                    self_mute=False,
                    self_deaf=True,
                    reconnect=True,
                )
                self._managed_guilds.add(guild.id)
                self._refresh_solo_state(guild, channel)
                return std_vc

    def _refresh_solo_state(
        self, guild: discord.Guild, channel: VoiceRoom | None
    ) -> None:
        if channel is None:
            self._solo_since.pop(guild.id, None)
            return
        has_humans = any(not m.bot for m in getattr(channel, "members", ()))
        if has_humans:
            self._solo_since.pop(guild.id, None)
        else:
            self._solo_since.setdefault(guild.id, self.clock())

    async def _can_control_active_voice(
        self, guild: discord.Guild, member: discord.Member
    ) -> bool:
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or vc.channel is None:
            return True
        if member.voice is not None and member.voice.channel == vc.channel:
            return True
        if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
            return True
        if await is_owner_equivalent(self.bot, guild, member):
            return True
        humans_in_bot_room = [m for m in vc.channel.members if not m.bot]
        return len(humans_in_bot_room) == 0

    def build_snapshot(
        self,
        guild: discord.Guild,
        *,
        status_note: str | None = None,
    ) -> VoiceStudioSnapshot:
        vc = guild.voice_client
        connected = (
            isinstance(vc, discord.VoiceClient)
            and vc.is_connected()
            and vc.channel is not None
        )
        channel_mention = _voice_channel_mention(vc) if connected else "—"
        recv_active = (
            connected
            and isinstance(vc, voice_recv.VoiceRecvClient)
            and vc.is_listening()
            and guild.id in self._sinks
        )
        queue = self._queues.get(guild.id)
        pending = queue.pending_count if queue is not None else 0
        speaking = (
            (queue.is_speaking if queue is not None else False)
            or (isinstance(vc, discord.VoiceClient) and vc.is_playing())
        )
        return VoiceStudioSnapshot(
            connected=connected,
            channel_mention=channel_mention,
            recv_active=recv_active,
            speaking=speaking,
            pending_queue=pending,
            degraded_reason=self._degraded_reasons.get(guild.id),
            status_note=status_note,
        )

    async def _handle_utterance(self, utterance: VoiceUtterance) -> None:
        guild = self.bot.get_guild(utterance.guild_id)
        if guild is None:
            return
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or vc.channel is None:
            return
        config = await self.bot.db.get_voice_ai_config(guild.id)
        if config.listen_mode == "tts_only":
            return

        async with self.bot.locks.for_key(("voice_ai_utterance", guild.id)):
            history = self.memory.get_history(guild.id)
            try:
                ai_resp = await analyze_voice_utterance(
                    utterance.wav_bytes,
                    utterance.speaker_name,
                    config,
                    history,
                    model=self.bot.settings.voice_ai_model,
                    pool=self.bot.gemini_pool,
                    fallback_model=self.bot.settings.voice_ai_fallback_model,
                    speaker_user_id=utterance.user_id,
                    bot=self.bot,
                )
            except GeminiError as exc:
                log.warning(
                    "Voice AI Gemini analysis skipped in guild %s (%s)",
                    guild.id,
                    exc.key,
                )
                return

            if not should_respond_to_utterance(ai_resp, config):
                return

            speaker: discord.Member | discord.User | None = guild.get_member(
                utterance.user_id
            ) or self.bot.get_user(utterance.user_id)
            if speaker is None:
                return

            voice_channel = (
                vc.channel
                if isinstance(vc.channel, (discord.VoiceChannel, discord.StageChannel))
                else None
            )
            spoken_reply = await execute_voice_intent(
                self.bot, guild, voice_channel, speaker, ai_resp
            )
            clean_tts = sanitize_tts_text(spoken_reply, guild, max_len=MAX_TTS_CHARS)
            if not clean_tts:
                return

            self.memory.append_turn(
                guild.id, utterance.speaker_name, ai_resp.transcript, clean_tts
            )
            queue = self.get_playback_queue(guild)
            queue.enqueue(clean_tts, voice_name=config.voice_name)

            if config.transcript_log_enabled and voice_channel is not None:
                lang = await guild_lang(self.bot, guild.id)
                card = build_live_transcript_card(
                    guild,
                    speaker,
                    ai_resp.transcript,
                    clean_tts,
                    config.persona,
                    lang=lang,
                )
                with contextlib.suppress(discord.HTTPException):
                    await voice_channel.send(
                        view=card,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

    @tasks.loop(seconds=20.0)
    async def idle_watchdog(self) -> None:
        now = self.clock()
        for guild in list(self.bot.guilds):
            vc = guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or vc.channel is None:
                self._solo_since.pop(guild.id, None)
                continue
            guild_cfg = await self.bot.db.config(guild.id)
            if guild_cfg.voice_stay_enabled:
                self._solo_since.pop(guild.id, None)
                continue
            has_humans = any(not m.bot for m in getattr(vc.channel, "members", ()))
            if has_humans:
                self._solo_since.pop(guild.id, None)
                continue
            since = self._solo_since.setdefault(guild.id, now)
            if now - since >= SOLO_IDLE_TIMEOUT_SECONDS:
                self._solo_since.pop(guild.id, None)
                self._managed_guilds.discard(guild.id)
                self._degraded_reasons.pop(guild.id, None)
                await self._teardown_guild_audio(guild.id)
                async with self.bot.locks.for_key(("voice_stay", guild.id)):
                    cur_vc = guild.voice_client
                    if cur_vc is not None:
                        with contextlib.suppress(discord.DiscordException, OSError):
                            await cur_vc.disconnect(force=True)

    @idle_watchdog.before_loop
    async def _before_idle_watchdog(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if after.channel is None and not self._is_voice_stay_suppressed(guild.id):
                self._managed_guilds.discard(guild.id)
                self._solo_since.pop(guild.id, None)
                await self._teardown_guild_audio(guild.id)
            return

        if before.channel == after.channel:
            return
        vc = guild.voice_client
        if (
            isinstance(vc, discord.VoiceClient)
            and vc.is_connected()
            and isinstance(vc.channel, (discord.VoiceChannel, discord.StageChannel))
        ):
            self._refresh_solo_state(guild, vc.channel)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        guild = message.guild
        vc = guild.voice_client
        if not isinstance(vc, discord.VoiceClient) or not vc.is_connected() or vc.channel is None:
            return
        if message.channel.id != vc.channel.id:
            return

        raw_content = message.content.strip()
        if not raw_content or raw_content.startswith("/"):
            return
        if raw_content.lower().startswith(self.bot.settings.prefix.lower()):
            return
        prefixes = await self.bot.get_prefix(message)
        prefix_tuple = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
        if message.content.startswith(prefix_tuple):
            ctx = await self.bot.get_context(message)
            if ctx.valid:
                return

        config = await self.bot.db.get_voice_ai_config(guild.id)
        if not config.auto_tts_enabled:
            return

        cleaned = sanitize_tts_text(raw_content, guild, max_len=200)
        if not cleaned:
            return

        if is_bot_owner_id(message.author.id, bot=self.bot):
            speaker_name = "Papa"
        else:
            speaker_name = (
                sanitize_tts_text(message.author.display_name, guild, max_len=40)
                or "Thành viên"
            )
        spoken_line = clamp_text(f"{speaker_name} nói: {cleaned}", MAX_AUTO_TTS_CHARS)
        queue = self.get_playback_queue(guild)
        queue.enqueue(spoken_line, voice_name=config.voice_name)

    async def handle_studio_mode_change(
        self,
        interaction: discord.Interaction,
        studio: VoiceAIStudioView,
        new_mode: str,
    ) -> None:
        guild = studio.guild
        lang = studio.lang
        if isinstance(interaction.user, discord.Member) and not await self._can_control_active_voice(
            guild, interaction.user
        ):
            await private_notice(
                interaction, t(lang, "voiceai.err.control_other_room"), danger=True
            )
            return

        await interaction.response.defer()
        config = await self.bot.db.update_voice_ai_config(guild.id, listen_mode=new_mode)
        vc = guild.voice_client
        if (
            isinstance(vc, discord.VoiceClient)
            and vc.is_connected()
            and isinstance(vc.channel, (discord.VoiceChannel, discord.StageChannel))
        ):
            await self.ensure_voice_ai_connection(guild, vc.channel, config, lang=lang)

        snap = self.build_snapshot(
            guild, status_note=t(lang, "voiceai.note.mode_saved")
        )
        studio.refresh_state(config, snap)
        await ComponentV2Factory.edit_v2(
            interaction, studio, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_studio_voice_change(
        self,
        interaction: discord.Interaction,
        studio: VoiceAIStudioView,
        new_voice: str,
    ) -> None:
        guild = studio.guild
        lang = studio.lang
        if isinstance(interaction.user, discord.Member) and not await self._can_control_active_voice(
            guild, interaction.user
        ):
            await private_notice(
                interaction, t(lang, "voiceai.err.control_other_room"), danger=True
            )
            return

        await interaction.response.defer()
        config = await self.bot.db.update_voice_ai_config(
            guild.id, voice_name=new_voice
        )
        snap = self.build_snapshot(
            guild, status_note=t(lang, "voiceai.note.voice_saved")
        )
        studio.refresh_state(config, snap)
        await ComponentV2Factory.edit_v2(
            interaction, studio, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_studio_persona_change(
        self,
        interaction: discord.Interaction,
        studio: VoiceAIStudioView,
        new_persona: str,
    ) -> None:
        guild = studio.guild
        lang = studio.lang
        if isinstance(interaction.user, discord.Member) and not await self._can_control_active_voice(
            guild, interaction.user
        ):
            await private_notice(
                interaction, t(lang, "voiceai.err.control_other_room"), danger=True
            )
            return

        await interaction.response.defer()
        config = await self.bot.db.update_voice_ai_config(
            guild.id, persona=new_persona
        )
        snap = self.build_snapshot(
            guild, status_note=t(lang, "voiceai.note.persona_saved")
        )
        studio.refresh_state(config, snap)
        await ComponentV2Factory.edit_v2(
            interaction, studio, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_studio_action(
        self,
        interaction: discord.Interaction,
        studio: VoiceAIStudioView,
        action_key: str,
    ) -> None:
        guild = studio.guild
        lang = studio.lang
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else guild.get_member(interaction.user.id)
        )
        if member is None:
            await private_notice(interaction, t(lang, "checks.guild_only"), danger=True)
            return

        if not await self._can_control_active_voice(guild, member):
            await private_notice(
                interaction, t(lang, "voiceai.err.control_other_room"), danger=True
            )
            return

        config = await self.bot.db.get_voice_ai_config(guild.id)
        note: str | None = None

        if action_key == "join":
            voice_state = member.voice
            target_ch = voice_state.channel if voice_state is not None else None
            if not isinstance(target_ch, (discord.VoiceChannel, discord.StageChannel)):
                await private_notice(
                    interaction, t(lang, "voiceai.err.user_not_in_voice"), danger=True
                )
                return
            await interaction.response.defer()
            await self.ensure_voice_ai_connection(guild, target_ch, config, lang=lang)
            note = t(lang, "voiceai.note.joined", channel=target_ch.mention)

        elif action_key == "toggle_autotts":
            await interaction.response.defer()
            config = await self.bot.db.update_voice_ai_config(
                guild.id, auto_tts_enabled=not config.auto_tts_enabled
            )
            note = t(
                lang,
                "voiceai.note.autotts_on"
                if config.auto_tts_enabled
                else "voiceai.note.autotts_off",
            )

        elif action_key == "stop_speaking":
            await interaction.response.defer()
            queue = self._queues.get(guild.id)
            if queue is not None:
                queue.stop_speaking()
            note = t(lang, "voiceai.note.stopped_tts")

        elif action_key == "leave":
            await interaction.response.defer()
            self._managed_guilds.discard(guild.id)
            self._solo_since.pop(guild.id, None)
            self._degraded_reasons.pop(guild.id, None)
            await self._teardown_guild_audio(guild.id)
            guild_cfg = await self.bot.db.config(guild.id)
            if guild_cfg.voice_stay_enabled and guild_cfg.voice_stay_channel_id:
                stay_cog = self.bot.get_cog("VoiceStay")
                ensure_conn = getattr(stay_cog, "ensure_voice_connection", None)
                stay_ch = guild.get_channel(guild_cfg.voice_stay_channel_id)
                if callable(ensure_conn) and isinstance(
                    stay_ch, (discord.VoiceChannel, discord.StageChannel)
                ):
                    await ensure_conn(
                        guild,
                        stay_ch,
                        mute=guild_cfg.voice_stay_mute,
                        deaf=guild_cfg.voice_stay_deaf,
                    )
                note = t(lang, "voiceai.note.left_keep_247")
            else:
                async with self.bot.locks.for_key(("voice_stay", guild.id)):
                    cur_vc = guild.voice_client
                    if cur_vc is not None:
                        with contextlib.suppress(discord.DiscordException, OSError):
                            await cur_vc.disconnect(force=True)
                note = t(lang, "voiceai.note.left")
        else:
            return

        snap = self.build_snapshot(guild, status_note=note)
        studio.refresh_state(config, snap)
        await ComponentV2Factory.edit_v2(
            interaction, studio, allowed_mentions=discord.AllowedMentions.none()
        )

    @hybrid("UTILITY", name="voiceai", aliases=["vai", "jarvis"], with_app_command=False)
    async def voiceai(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng điều khiển trợ lý giọng nói AI & đọc văn bản Neural TTS."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        config = await self.bot.db.get_voice_ai_config(guild.id)
        snapshot = self.build_snapshot(guild)
        view = VoiceAIStudioView(
            self, guild, member.id, config, snapshot, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Mở bảng điều khiển Voice AI",
        )

    @hybrid("UTILITY", name="noi", aliases=["speak", "tts"], with_app_command=False)
    @commands.cooldown(1, 4.0, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 4.0, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.describe(
        text="Nội dung văn bản muốn Moonys đọc trong phòng thoại"
    )
    async def noi(self, ctx: commands.Context[Any], *, text: str) -> None:
        """Đọc văn bản bằng giọng Neural TTS ngay trong phòng thoại bạn đang đứng."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)

        voice_state = member.voice
        target_ch = voice_state.channel if voice_state is not None else None
        if not isinstance(target_ch, (discord.VoiceChannel, discord.StageChannel)):
            raise Problem.from_key("voiceai.err.user_not_in_voice")

        if not await self._can_control_active_voice(guild, member):
            other_ref = _voice_channel_mention(guild.voice_client)
            raise Problem.from_key("voiceai.err.bot_in_other_channel", channel=other_ref)

        now = self.clock()
        cd_key = (guild.id, member.id)
        elapsed = now - self._tts_last_used.get(cd_key, -TTS_COMMAND_COOLDOWN_SECONDS)
        if elapsed < TTS_COMMAND_COOLDOWN_SECONDS:
            wait_sec = max(1, round(TTS_COMMAND_COOLDOWN_SECONDS - elapsed))
            raise Problem.from_key("errors.cooldown", seconds=str(wait_sec))

        clean_text = sanitize_tts_text(text, guild, max_len=MAX_TTS_CHARS)
        if not clean_text:
            raise Problem.from_key("voiceai.err.empty_tts")

        self._tts_last_used[cd_key] = now
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()

        config = await self.bot.db.get_voice_ai_config(guild.id)
        await self.ensure_voice_ai_connection(guild, target_ch, config, lang=lang)
        queue = self.get_playback_queue(guild)
        queue.enqueue(clean_text, voice_name=config.voice_name)

        card = build_tts_queued_card(
            guild,
            member,
            target_ch.mention,
            clean_text,
            config.voice_name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            card,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi thông báo đọc TTS",
        )

    @hybrid("UTILITY", name="askvoice", aliases=["hoivoice", "hỏi"], with_app_command=False)
    @commands.cooldown(1, 6.0, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 6.0, key=lambda i: (i.guild_id, i.user.id))
    @app_commands.describe(
        question="Câu hỏi hoặc yêu cầu muốn hỏi trợ lý giọng nói Moonys"
    )
    async def askvoice(self, ctx: commands.Context[Any], *, question: str) -> None:
        """Hỏi trợ lý AI Moonys và nghe câu trả lời trực tiếp trong phòng thoại."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)

        clean_question = question.strip()[:500]
        if not clean_question:
            raise Problem.from_key("ask.empty")

        voice_state = member.voice
        target_ch = (
            voice_state.channel
            if voice_state is not None
            and isinstance(
                voice_state.channel, (discord.VoiceChannel, discord.StageChannel)
            )
            else None
        )
        if target_ch is None:
            raise Problem.from_key("voiceai.err.user_not_in_voice")

        if not await self._can_control_active_voice(guild, member):
            other_ref = _voice_channel_mention(guild.voice_client)
            raise Problem.from_key("voiceai.err.bot_in_other_channel", channel=other_ref)

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()
        else:
            await ctx.typing()

        config = await self.bot.db.get_voice_ai_config(guild.id)
        history = self.memory.get_history(guild.id)
        try:
            ai_resp = await ask_voice_ai_text(
                clean_question,
                member.display_name,
                config,
                history,
                model=self.bot.settings.voice_ai_model,
                pool=self.bot.gemini_pool,
                fallback_model=self.bot.settings.voice_ai_fallback_model,
                speaker_user_id=member.id,
                bot=self.bot,
            )
        except GeminiError as exc:
            raise Problem.from_key(exc.key) from exc

        spoken_answer = await execute_voice_intent(
            self.bot, guild, target_ch, member, ai_resp
        )
        clean_tts = sanitize_tts_text(spoken_answer, guild, max_len=MAX_TTS_CHARS)
        if clean_tts:
            self.memory.append_turn(
                guild.id, member.display_name, clean_question, clean_tts
            )
            await self.ensure_voice_ai_connection(guild, target_ch, config, lang=lang)
            queue = self.get_playback_queue(guild)
            queue.enqueue(clean_tts, voice_name=config.voice_name)

        reply_card = build_askvoice_reply_card(
            guild,
            member,
            clean_question,
            clean_tts or spoken_answer,
            target_ch.mention,
            config.persona,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            reply_card,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi phản hồi hỏi đáp Voice AI",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(VoiceAI(bot))
