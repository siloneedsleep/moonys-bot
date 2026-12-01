from __future__ import annotations

import array
import asyncio
import io
import json
import os
import tempfile
import unittest
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands, voice_recv

from bot.cogs.voice_ai import SOLO_IDLE_TIMEOUT_SECONDS, VoiceAI
from bot.cogs.voice_stay import VoiceStay
from bot.config import DEFAULT_VOICE_AI_MODEL, Settings
from bot.database.adapter import open_repository
from bot.database.models import UserEconomy, VoiceAIConfig
from bot.economy.config import VN_TZ
from bot.main import Moonys
from bot.ui.v2_factory import extract_v2_text
from bot.ui.voice_ai_v2 import VoiceAIStudioView
from bot.utils.discord_io import Problem
from bot.utils.i18n import load_locale
from bot.utils.voice_ai_brain import (
    VoiceAIResponse,
    VoiceConversationMemory,
    analyze_voice_utterance,
    ask_voice_ai_text,
    execute_voice_intent,
    parse_voice_ai_json,
    should_respond_to_utterance,
)
from bot.utils.voice_audio import (
    BYTES_PER_SECOND_48K_STEREO,
    VoicePlaybackQueue,
    VoiceUtterance,
    VoiceUtteranceSink,
    compute_pcm_rms,
    pcm_48k_stereo_to_wav_16k_mono,
    resolve_ffmpeg_executable,
    sanitize_tts_text,
)


def _make_pcm_chunk(duration_sec: float, amplitude: int = 4000) -> bytes:
    total_frames = int(48_000 * duration_sec)
    samples = array.array(
        "h",
        (amplitude if (idx // 24) % 2 == 0 else -amplitude for idx in range(total_frames * 2)),
    )
    return samples.tobytes()


class VoiceAIUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_env_and_sqlite_persistence_roundtrip(self) -> None:
        with (
            patch("bot.config.load_dotenv"),
            patch.dict(os.environ, {"DISCORD_TOKEN": "tok"}, clear=True),
        ):
            default_settings = Settings.load()
            self.assertEqual(default_settings.voice_ai_model, DEFAULT_VOICE_AI_MODEL)

        with (
            patch("bot.config.load_dotenv"),
            patch.dict(
                os.environ,
                {"DISCORD_TOKEN": "tok", "VOICE_AI_MODEL": "gemini-2.5-flash-preview"},
                clear=True,
            ),
        ):
            custom_settings = Settings.load()
            self.assertEqual(custom_settings.voice_ai_model, "gemini-2.5-flash-preview")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "voice_test.sqlite3"
            repo = await open_repository(
                Settings("tok", "m!", "", "test", db_path, None)
            )
            try:
                default_cfg = await repo.get_voice_ai_config(999)
                self.assertEqual(default_cfg.guild_id, 999)
                self.assertEqual(default_cfg.listen_mode, "wake_only")
                self.assertEqual(default_cfg.voice_name, "vi-VN-HoaiMyNeural")
                self.assertEqual(default_cfg.persona, "friendly")
                self.assertFalse(default_cfg.auto_tts_enabled)
                self.assertTrue(default_cfg.transcript_log_enabled)
                self.assertEqual(
                    default_cfg.wake_words, ["moonys", "mú nì", "mu ni", "trợ lý"]
                )

                updated = await repo.update_voice_ai_config(
                    999,
                    listen_mode="continuous",
                    voice_name="vi-VN-NamMinhNeural",
                    persona="jarvis",
                    auto_tts_enabled=True,
                    transcript_log_enabled=False,
                    wake_words=["Jarvis", "Moonys"],
                )
                self.assertEqual(updated.listen_mode, "continuous")
                self.assertEqual(updated.voice_name, "vi-VN-NamMinhNeural")
                self.assertEqual(updated.persona, "jarvis")
                self.assertTrue(updated.auto_tts_enabled)
                self.assertFalse(updated.transcript_log_enabled)
                self.assertEqual(updated.wake_words, ["jarvis", "moonys"])
            finally:
                await repo.close()

            reopened = await open_repository(
                Settings("tok", "m!", "", "test", db_path, None)
            )
            try:
                loaded = await reopened.get_voice_ai_config(999)
                self.assertEqual(loaded.listen_mode, "continuous")
                self.assertEqual(loaded.voice_name, "vi-VN-NamMinhNeural")
                self.assertEqual(loaded.persona, "jarvis")
                self.assertTrue(loaded.auto_tts_enabled)
                self.assertFalse(loaded.transcript_log_enabled)
                self.assertEqual(loaded.wake_words, ["jarvis", "moonys"])

                # Backward-compatible deserialization with legacy/extra fields and invalid enum values
                await reopened.tx.connection.execute(  # type: ignore[attr-defined]
                    "INSERT OR REPLACE INTO records VALUES (?,?,?,?,?)",
                    (
                        VoiceAIConfig.bucket,
                        888,
                        0,
                        0,
                        json.dumps(
                            {
                                "guild_id": 888,
                                "listen_mode": "unknown_mode",
                                "voice_name": "invalid-voice",
                                "persona": "unknown_persona",
                                "legacy_removed_field": "ignored",
                            }
                        ),
                    ),
                )
                await reopened.tx.connection.commit()  # type: ignore[attr-defined]
                legacy_cfg = await reopened.get_voice_ai_config(888)
                self.assertEqual(legacy_cfg.listen_mode, "wake_only")
                self.assertEqual(legacy_cfg.voice_name, "vi-VN-HoaiMyNeural")
                self.assertEqual(legacy_cfg.persona, "friendly")
                self.assertEqual(
                    legacy_cfg.wake_words, ["moonys", "mú nì", "mu ni", "trợ lý"]
                )
            finally:
                await reopened.close()

    def test_ffmpeg_resolver_prefers_system_then_bundled_fallback(self) -> None:
        with patch("bot.utils.voice_audio.shutil.which", return_value="/usr/bin/ffmpeg"):
            self.assertEqual(resolve_ffmpeg_executable(), "/usr/bin/ffmpeg")

        with (
            patch("bot.utils.voice_audio.shutil.which", return_value=None),
            patch(
                "bot.utils.voice_audio.imageio_ffmpeg.get_ffmpeg_exe",
                return_value="/opt/imageio/ffmpeg-linux64",
            ),
        ):
            self.assertEqual(resolve_ffmpeg_executable(), "/opt/imageio/ffmpeg-linux64")

    async def test_vad_energy_wav_conversion_silence_flush_and_cooldown(self) -> None:
        silence_pcm = bytes(BYTES_PER_SECOND_48K_STEREO // 10)
        voiced_pcm = _make_pcm_chunk(0.2, amplitude=5000)
        self.assertEqual(compute_pcm_rms(silence_pcm), 0)
        self.assertGreater(compute_pcm_rms(voiced_pcm), 4000)

        one_sec_pcm = _make_pcm_chunk(1.0, amplitude=3500)
        wav_bytes = pcm_48k_stereo_to_wav_16k_mono(one_sec_pcm)
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            self.assertEqual(reader.getnchannels(), 1)
            self.assertEqual(reader.getsampwidth(), 2)
            self.assertEqual(reader.getframerate(), 16_000)
            self.assertAlmostEqual(reader.getnframes(), 16_000, delta=16)

        now = 100.0
        delivered: list[VoiceUtterance] = []

        async def _on_utterance(item: VoiceUtterance) -> None:
            delivered.append(item)

        sink = VoiceUtteranceSink(
            guild_id=10,
            loop=asyncio.get_running_loop(),
            on_utterance=_on_utterance,
            clock=lambda: now,
        )

        # Bots are strictly ignored
        self.assertIsNone(
            sink.feed_pcm(500, "BotUser", voiced_pcm, is_bot=True, now=now)
        )

        # Short blip (< 0.6s) followed by >= 1.1s silence is discarded
        self.assertIsNone(sink.feed_pcm(41, "An", voiced_pcm, now=now))
        now += 1.5
        self.assertEqual(sink.flush_expired(now), [])

        # Valid 0.8s speech followed by 1.2s silence flushes compact WAV
        for _ in range(4):
            self.assertIsNone(sink.feed_pcm(41, "An", voiced_pcm, now=now))
            now += 0.2
        now += 1.2
        flushed = sink.flush_expired(now)
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].user_id, 41)
        self.assertEqual(flushed[0].speaker_name, "An")
        self.assertGreater(len(flushed[0].wav_bytes), 20_000)

        # Immediate speech within 3.0s per-user cooldown is ignored
        now += 1.0
        for _ in range(4):
            self.assertIsNone(sink.feed_pcm(41, "An", voiced_pcm, now=now))
            now += 0.2
        self.assertEqual(sink.flush_expired(now + 1.5), [])

        # After cooldown expires, max 15s duration cap auto-flushes immediately
        now += 5.0
        flushed_cap: VoiceUtterance | None = None
        one_sec = _make_pcm_chunk(1.0, amplitude=4500)
        for _ in range(16):
            res = sink.feed_pcm(41, "An", one_sec, now=now)
            now += 1.0
            if res is not None:
                flushed_cap = res
                break
        self.assertIsNotNone(flushed_cap)
        assert flushed_cap is not None
        self.assertLessEqual(flushed_cap.duration_seconds, 15.01)
        sink.cleanup()

    async def test_gemini_json_parsing_wake_filtering_memory_and_intents(self) -> None:
        cfg_wake = VoiceAIConfig(guild_id=10, listen_mode="wake_only")
        cfg_cont = VoiceAIConfig(guild_id=10, listen_mode="continuous")
        cfg_tts = VoiceAIConfig(guild_id=10, listen_mode="tts_only")

        chatter = parse_voice_ai_json(
            '```json\n{"wake_detected": false, "transcript": "Hôm nay ăn gì anh em", '
            '"intent": "chat", "intent_arg": "", "reply_text": "**Ăn phở** https://example.com"}\n```',
            cfg_wake,
        )
        self.assertFalse(chatter.wake_detected)
        self.assertEqual(chatter.reply_text, "Ăn phở")
        self.assertFalse(should_respond_to_utterance(chatter, cfg_wake))
        self.assertTrue(should_respond_to_utterance(chatter, cfg_cont))
        self.assertFalse(should_respond_to_utterance(chatter, cfg_tts))

        # Local wake-word boost detects "mú nì" even if model returned wake_detected=false
        wake_hit = parse_voice_ai_json(
            '{"wake_detected": false, "transcript": "Ê Mú nì ơi mấy giờ rồi", '
            '"intent": "time", "intent_arg": "", "reply_text": "Để mình xem giờ"}',
            cfg_wake,
        )
        self.assertTrue(wake_hit.wake_detected)
        self.assertTrue(should_respond_to_utterance(wake_hit, cfg_wake))

        # Rolling conversation memory: max 6 turns & 10-min TTL
        clock_val = 10.0
        mem = VoiceConversationMemory(clock=lambda: clock_val)
        for idx in range(8):
            mem.append_turn(10, "Minh", f"Câu {idx}", f"Đáp {idx}")
        hist = mem.get_history(10)
        self.assertEqual(len(hist), 6)
        self.assertEqual(hist[0]["user"], "Câu 2")
        self.assertEqual(hist[-1]["assistant"], "Đáp 7")
        clock_val += 601.0
        self.assertEqual(mem.get_history(10), [])

    def test_tts_text_sanitization_mentions_urls_emojis_and_caps(self) -> None:
        guild = MagicMock(spec=discord.Guild)
        member = MagicMock(spec=discord.Member)
        member.display_name = "Hoàng Long"
        role = MagicMock(spec=discord.Role)
        role.name = "Quản Trị"
        channel = MagicMock(spec=discord.TextChannel)
        channel.name = "sảnh-chính"
        guild.get_member.side_effect = lambda uid: member if uid == 41 else None
        guild.get_role.side_effect = lambda rid: role if rid == 101 else None
        guild.get_channel.side_effect = lambda cid: channel if cid == 201 else None

        raw = (
            "Chào <@!41> và <@&101> tại <#201>! <:pepe_happy:1234567890> "
            "<a:party_blob:987654321> Xem link https://discord.com/invite/abc "
            "và **chúc vui vẻ** ```code block``` nhé!"
        )
        cleaned = sanitize_tts_text(raw, guild)
        self.assertEqual(
            cleaned,
            "Chào Hoàng Long và Quản Trị tại sảnh-chính! Xem link và chúc vui vẻ nhé!",
        )
        self.assertNotIn("1234567890", cleaned)
        self.assertNotIn("https://", cleaned)

        self.assertEqual(
            sanitize_tts_text("https://example.com <:emo:111>", guild), ""
        )
        long_text = "xin chào " * 100
        self.assertLessEqual(len(sanitize_tts_text(long_text, guild, max_len=400)), 400)
        self.assertLessEqual(len(sanitize_tts_text(long_text, guild, max_len=250)), 250)

    async def test_playback_queue_interruption_and_cleanup(self) -> None:
        vc = MagicMock(spec=voice_recv.VoiceRecvClient)
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        vc.stop_playing = MagicMock()
        vc.stop = MagicMock()

        play_started = asyncio.Event()

        def _fake_play(source: Any, *, after: Any = None) -> None:
            del source, after
            vc.is_playing.return_value = True
            play_started.set()

        vc.play = MagicMock(side_effect=_fake_play)

        async def _fake_synth(text: str, voice: str, rate: str) -> bytes:
            del text, voice, rate
            return b"FAKE_MP3_BYTES"

        queue = VoicePlaybackQueue(
            guild_id=10,
            voice_client_getter=lambda: vc,
            synthesizer=_fake_synth,
        )
        with (
            patch("bot.utils.voice_audio.discord.opus.is_loaded", return_value=True),
            patch(
                "bot.utils.voice_audio.resolve_ffmpeg_executable",
                return_value="ffmpeg",
            ),
            patch("bot.utils.voice_audio.discord.FFmpegPCMAudio") as mock_ffmpeg,
        ):
            mock_source = MagicMock()
            mock_ffmpeg.return_value = mock_source

            self.assertTrue(queue.enqueue("Câu một đang đọc"))
            self.assertTrue(queue.enqueue("Câu hai đang chờ"))
            self.assertTrue(queue.enqueue("Câu ba đang chờ"))
            await asyncio.wait_for(play_started.wait(), timeout=2.0)
            self.assertEqual(queue.pending_count, 2)
            self.assertTrue(queue.is_speaking)

            # Instant interruption flushes pending items and calls stop_playing() (NOT vc.stop())
            removed = queue.stop_speaking()
            self.assertEqual(removed, 2)
            self.assertEqual(queue.pending_count, 0)
            vc.stop_playing.assert_called()
            vc.stop.assert_not_called()

            await queue.close()
            mock_source.cleanup.assert_called()

    def test_locale_vi_en_strict_key_parity(self) -> None:
        vi = load_locale("vi")
        en = load_locale("en")
        self.assertEqual(set(vi.keys()), set(en.keys()))
        for key in (
            "voiceai.studio.title",
            "voiceai.btn.join",
            "voiceai.btn.autotts",
            "voiceai.btn.stop",
            "voiceai.btn.leave",
            "help.cmd.voiceai",
            "help.cmd.noi",
            "help.cmd.askvoice",
        ):
            self.assertIn(key, vi)
            self.assertIn(key, en)
            self.assertTrue(vi[key].strip())
            self.assertTrue(en[key].strip())


class VoiceAICogIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                gemini_api_key="test-gemini-key",
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

        self.bot._connection.user = discord.ClientUser(
            state=self.bot._connection,
            data={
                "id": "500",
                "username": "Moonys",
                "discriminator": "0",
                "avatar": None,
                "bot": True,
            },
        )
        self.guild = discord.Guild(
            state=self.bot._connection,
            data={
                "id": "100",
                "name": "Moonys Voice Server",
                "owner_id": "99",
                "member_count": 3,
                "members": [
                    {
                        "user": {
                            "id": "500",
                            "username": "Moonys",
                            "discriminator": "0",
                            "avatar": None,
                            "bot": True,
                        },
                        "roles": [],
                        "flags": 0,
                    },
                    {
                        "user": {
                            "id": "41",
                            "username": "linh",
                            "global_name": "Khánh Linh",
                            "discriminator": "0",
                            "avatar": None,
                            "bot": False,
                        },
                        "roles": [],
                        "flags": 0,
                    },
                    {
                        "user": {
                            "id": "99",
                            "username": "owner",
                            "discriminator": "0",
                            "avatar": None,
                            "bot": False,
                        },
                        "roles": [],
                        "flags": 0,
                    },
                ],
                "roles": [
                    {
                        "id": "100",
                        "name": "@everyone",
                        "permissions": str(discord.Permissions.all().value),
                    }
                ],
                "channels": [
                    {
                        "id": "201",
                        "type": 0,
                        "name": "chat-chung",
                        "position": 0,
                        "permission_overwrites": [],
                    },
                    {
                        "id": "301",
                        "type": 2,
                        "name": "Phòng Thoại 1",
                        "position": 1,
                        "bitrate": 64000,
                        "user_limit": 0,
                        "permission_overwrites": [],
                    },
                ],
            },
        )
        self.bot._connection._guilds[self.guild.id] = self.guild

    async def test_live_intents_music_event_commands_studio_autotts_and_treoroom_sync(
        self,
    ) -> None:
        cog = self.bot.cog(VoiceAI)
        stay_cog = self.bot.cog(VoiceStay)
        member = self.guild.get_member(41)
        assert member is not None
        voice_ch = self.guild.get_channel(301)
        assert isinstance(voice_ch, discord.VoiceChannel)

        # Seed speaker MoonCoin balance
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=member.id, wallet=12_500, bank=7_500)
        )

        # 1. Built-in live intents: time, balance, server_info, and decoupled music event
        fixed_dt = datetime(2026, 12, 1, 18, 5, tzinfo=VN_TZ)
        time_reply = await execute_voice_intent(
            self.bot,
            self.guild,
            voice_ch,
            member,
            VoiceAIResponse(True, "Mấy giờ rồi", "time", "", ""),
            now_dt=fixed_dt,
        )
        self.assertIn("18 giờ 05 phút", time_reply)

        bal_reply = await execute_voice_intent(
            self.bot,
            self.guild,
            voice_ch,
            member,
            VoiceAIResponse(True, "Mình còn bao nhiêu tiền", "balance", "", ""),
        )
        self.assertIn("12.500", bal_reply)
        self.assertIn("7.500", bal_reply)
        self.assertIn("20.000", bal_reply)

        srv_reply = await execute_voice_intent(
            self.bot,
            self.guild,
            voice_ch,
            member,
            VoiceAIResponse(True, "Server có bao nhiêu người", "server_info", "", ""),
        )
        self.assertIn("Moonys Voice Server", srv_reply)
        self.assertIn("3", srv_reply)

        dispatched: list[tuple[Any, ...]] = []
        orig_dispatch = self.bot.dispatch

        def _spy_dispatch(event: str, *args: Any) -> None:
            if event == "moonys_voice_music_intent":
                dispatched.append(args)
            orig_dispatch(event, *args)

        with patch.object(self.bot, "dispatch", side_effect=_spy_dispatch):
            music_reply = await execute_voice_intent(
                self.bot,
                self.guild,
                voice_ch,
                member,
                VoiceAIResponse(
                    True, "Mở bài Nơi Này Có Anh", "music_play", "Nơi Này Có Anh", ""
                ),
            )
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][3], "music_play")
        self.assertEqual(dispatched[0][4], "Nơi Này Có Anh")
        self.assertIn("Nơi Này Có Anh", music_reply)

        # 2. VoiceStay (/treoroom) upgrade to VoiceRecvClient without reconnect fight
        await self.bot.db.configure(
            self.guild.id, voice_stay_enabled=True, voice_stay_channel_id=voice_ch.id
        )
        old_std_vc = MagicMock(spec=discord.VoiceClient)
        old_std_vc.is_connected.return_value = True
        old_std_vc.channel = voice_ch

        async def _check_suppressed_on_disconnect(*, force: bool = False) -> None:
            self.assertTrue(force)
            self.assertTrue(stay_cog.is_reconnect_suppressed(self.guild.id))

        old_std_vc.disconnect = AsyncMock(side_effect=_check_suppressed_on_disconnect)

        new_recv_vc = MagicMock(spec=voice_recv.VoiceRecvClient)
        new_recv_vc.is_connected.return_value = True
        new_recv_vc.is_listening.return_value = True
        new_recv_vc.is_playing.return_value = False
        new_recv_vc.channel = voice_ch
        new_recv_vc.listen = MagicMock()

        active_vc_holder: list[Any] = [old_std_vc]
        with (
            patch.object(
                discord.Guild,
                "voice_client",
                new_callable=lambda: property(lambda _: active_vc_holder[0]),
            ),
            patch.object(
                discord.VoiceChannel,
                "connect",
                AsyncMock(
                    side_effect=lambda **_kw: (
                        active_vc_holder.__setitem__(0, new_recv_vc) or new_recv_vc
                    )
                ),
            ) as mock_connect,
        ):
            cfg = await self.bot.db.get_voice_ai_config(self.guild.id)
            upgraded = await cog.ensure_voice_ai_connection(
                self.guild, voice_ch, cfg, lang="vi"
            )
            self.assertIs(upgraded, new_recv_vc)
            old_std_vc.disconnect.assert_awaited_once_with(force=True)
            self.assertIs(
                mock_connect.await_args.kwargs["cls"], voice_recv.VoiceRecvClient
            )
            new_recv_vc.listen.assert_called_once()

        # 3. Graceful fallback to standard discord.VoiceClient when VoiceRecvClient fails
        fallback_vc = MagicMock(spec=discord.VoiceClient)
        fallback_vc.is_connected.return_value = True
        fallback_vc.is_playing.return_value = False
        fallback_vc.channel = voice_ch

        async def _connect_with_recv_error(**kwargs: Any) -> Any:
            if kwargs.get("cls") is voice_recv.VoiceRecvClient:
                raise RuntimeError("DAVE E2EE transport unsupported")
            active_vc_holder[0] = fallback_vc
            return fallback_vc

        active_vc_holder[0] = None
        with (
            patch.object(
                discord.Guild,
                "voice_client",
                new_callable=lambda: property(lambda _: active_vc_holder[0]),
            ),
            patch.object(
                discord.VoiceChannel,
                "connect",
                AsyncMock(side_effect=_connect_with_recv_error),
            ),
        ):
            degraded_vc = await cog.ensure_voice_ai_connection(
                self.guild, voice_ch, cfg, lang="vi"
            )
            self.assertIs(degraded_vc, fallback_vc)
            snap = cog.build_snapshot(self.guild)
            self.assertIsNotNone(snap.degraded_reason)

            # /voiceai renders BRAND Components V2 Studio card including fallback warning
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = self.bot
            ctx.guild = self.guild
            ctx.author = member
            ctx.interaction = None
            ctx.send = AsyncMock()
            await cog.voiceai.callback(cog, ctx)
            studio_view = ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(studio_view, VoiceAIStudioView)
            studio_text = extract_v2_text(studio_view)
            self.assertIn("MOONYS VOICE AI STUDIO", studio_text)
            self.assertIn("Hoài My", studio_text)
            self.assertIn("E2EE", studio_text)

        # 4. /noi, /askvoice, Auto-TTS on_message, and Live Transcript card
        fake_voice_state = SimpleNamespace(channel=voice_ch)
        enqueued_items: list[tuple[str, str]] = []
        fake_queue = MagicMock(spec=VoicePlaybackQueue)
        fake_queue.pending_count = 0
        fake_queue.is_speaking = False
        fake_queue.enqueue.side_effect = (
            lambda txt, voice_name="vi-VN-HoaiMyNeural", rate="+0%": (
                enqueued_items.append((txt, voice_name)) or True
            )
        )
        cog._queues[self.guild.id] = fake_queue

        with (
            patch.object(
                discord.Member, "voice", new_callable=lambda: property(lambda _: fake_voice_state)
            ),
            patch.object(
                discord.Guild,
                "voice_client",
                new_callable=lambda: property(lambda _: new_recv_vc),
            ),
            patch.object(
                cog, "ensure_voice_ai_connection", AsyncMock(return_value=new_recv_vc)
            ),
            patch.object(discord.VoiceChannel, "send", AsyncMock()) as mock_vc_send,
            patch(
                "bot.cogs.voice_ai.ask_voice_ai_text",
                AsyncMock(
                    return_value=VoiceAIResponse(
                        True,
                        "Chào Moonys",
                        "chat",
                        "",
                        "Chào Khánh Linh, chúc bạn một buổi tối vui vẻ nhé!",
                    )
                ),
            ),
            patch(
                "bot.cogs.voice_ai.analyze_voice_utterance",
                AsyncMock(
                    return_value=VoiceAIResponse(
                        True,
                        "Moonys ơi kể chuyện vui đi",
                        "chat",
                        "",
                        "Hôm nay trời đẹp quá, cùng nghe nhạc thư giãn nhé!",
                    )
                ),
            ),
        ):
            noi_ctx = MagicMock(spec=commands.Context)
            noi_ctx.bot = self.bot
            noi_ctx.guild = self.guild
            noi_ctx.author = member
            noi_ctx.interaction = None
            noi_ctx.send = AsyncMock()

            cog.clock = lambda: 500.0
            await cog.noi.callback(
                cog, noi_ctx, text="Xin chào <@41> https://example.com <:hi:123>"
            )
            self.assertEqual(enqueued_items[-1][0], "Xin chào Khánh Linh")

            # Cooldown blocks immediate repeat
            with self.assertRaises(Problem):
                await cog.noi.callback(cog, noi_ctx, text="Lặp lại ngay")

            cog.clock = lambda: 510.0
            ask_ctx = MagicMock(spec=commands.Context)
            ask_ctx.bot = self.bot
            ask_ctx.guild = self.guild
            ask_ctx.author = member
            ask_ctx.interaction = None
            ask_ctx.typing = AsyncMock()
            ask_ctx.send = AsyncMock()
            await cog.askvoice.callback(cog, ask_ctx, question="Chào Moonys")
            self.assertIn("Chào Khánh Linh", enqueued_items[-1][0])

            # Spoken utterance triggers TTS + Live Transcript card in voice channel
            await cog._handle_utterance(
                VoiceUtterance(
                    guild_id=self.guild.id,
                    user_id=member.id,
                    speaker_name=member.display_name,
                    wav_bytes=b"RIFF_FAKE_WAV",
                    duration_seconds=1.5,
                )
            )
            mock_vc_send.assert_awaited_once()
            transcript_text = extract_v2_text(mock_vc_send.await_args.kwargs["view"])
            self.assertIn("Moonys ơi kể chuyện vui đi", transcript_text)
            self.assertIn("Hôm nay trời đẹp quá", transcript_text)

            # Auto-TTS Chat Reader reads human chat in voice channel & skips commands/links
            await self.bot.db.update_voice_ai_config(
                self.guild.id, auto_tts_enabled=True
            )
            before_len = len(enqueued_items)

            cmd_msg = MagicMock(spec=discord.Message)
            cmd_msg.author = member
            cmd_msg.guild = self.guild
            cmd_msg.channel = voice_ch
            cmd_msg.content = "m!bal"
            await cog.on_message(cmd_msg)
            self.assertEqual(len(enqueued_items), before_len)

            link_msg = MagicMock(spec=discord.Message)
            link_msg.author = member
            link_msg.guild = self.guild
            link_msg.channel = voice_ch
            link_msg.content = "https://discord.gg/moonys"
            await cog.on_message(link_msg)
            self.assertEqual(len(enqueued_items), before_len)

            chat_msg = MagicMock(spec=discord.Message)
            chat_msg.author = member
            chat_msg.guild = self.guild
            chat_msg.channel = voice_ch
            chat_msg.content = "mình đang vào game nè anh em"
            await cog.on_message(chat_msg)
            self.assertEqual(len(enqueued_items), before_len + 1)
            self.assertEqual(
                enqueued_items[-1][0],
                "Khánh Linh nói: mình đang vào game nè anh em",
            )

        # 5. 10-minute solo-idle auto-disconnect skips when /treoroom is active, disconnects when off
        solo_vc = MagicMock(spec=discord.VoiceClient)
        solo_vc.is_connected.return_value = True
        solo_vc.channel = voice_ch
        solo_vc.disconnect = AsyncMock()

        with (
            patch.object(
                discord.Guild,
                "voice_client",
                new_callable=lambda: property(lambda _: solo_vc),
            ),
            patch.object(
                discord.VoiceChannel,
                "members",
                new_callable=lambda: property(lambda _: [self.guild.get_member(500)]),
            ),
        ):
            t_now = 1000.0
            cog.clock = lambda: t_now
            # While voice_stay_enabled=True, never disconnects even after 20 minutes solo
            await cog.idle_watchdog.coro(cog)
            t_now += SOLO_IDLE_TIMEOUT_SECONDS + 600.0
            await cog.idle_watchdog.coro(cog)
            solo_vc.disconnect.assert_not_awaited()

            # Once /treoroom is disabled, disconnects cleanly after 10 minutes solo
            await self.bot.db.configure(
                self.guild.id, voice_stay_enabled=False, voice_stay_channel_id=None
            )
            await cog.idle_watchdog.coro(cog)
            solo_vc.disconnect.assert_not_awaited()
            t_now += SOLO_IDLE_TIMEOUT_SECONDS + 5.0
            await cog.idle_watchdog.coro(cog)
            solo_vc.disconnect.assert_awaited_once_with(force=True)

    async def test_analyze_voice_utterance_and_ask_text_http_contract(self) -> None:
        cfg = VoiceAIConfig(guild_id=100, persona="jarvis")
        fake_json = json.dumps(
            {
                "wake_detected": True,
                "transcript": "Jarvis kiểm tra hệ thống",
                "intent": "chat",
                "intent_arg": "",
                "reply_text": "Tất cả hệ thống của Moonys đều hoạt động ổn định thưa bạn.",
            },
            ensure_ascii=False,
        )
        api_payload = {
            "candidates": [
                {"content": {"parts": [{"text": fake_json}]}, "finishReason": "STOP"}
            ]
        }

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value=api_payload)
        mock_post_cm = MagicMock()
        mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_post_cm.__aexit__ = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.post = MagicMock(return_value=mock_post_cm)
        mock_session_cm = MagicMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "bot.utils.gemini_pool.aiohttp.ClientSession",
            return_value=mock_session_cm,
        ):
            res_audio = await analyze_voice_utterance(
                b"RIFF_WAV_DATA",
                "Khánh Linh",
                cfg,
                [],
                api_key="test-key",
                model="gemini-2.5-flash",
            )
            self.assertTrue(res_audio.wake_detected)
            self.assertEqual(res_audio.transcript, "Jarvis kiểm tra hệ thống")
            sent_json = mock_session.post.call_args.kwargs["json"]
            inline_part = sent_json["contents"][-1]["parts"][0]["inlineData"]
            self.assertEqual(inline_part["mimeType"], "audio/wav")

            res_text = await ask_voice_ai_text(
                "Kiểm tra hệ thống",
                "Khánh Linh",
                cfg,
                [],
                api_key="test-key",
            )
            self.assertTrue(res_text.wake_detected)
            self.assertIn("ổn định", res_text.reply_text)
