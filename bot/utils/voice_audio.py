from __future__ import annotations

import array
import asyncio
import contextlib
import io
import logging
import math
import re
import shutil
import threading
import time
import wave
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import discord
import edge_tts
import imageio_ffmpeg  # type: ignore[import-untyped]
from discord.ext import voice_recv

try:
    import audioop  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    audioop = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DISCORD_SAMPLE_RATE = 48_000
DISCORD_CHANNELS = 2
SAMPLE_WIDTH_BYTES = 2
BYTES_PER_SECOND_48K_STEREO = DISCORD_SAMPLE_RATE * DISCORD_CHANNELS * SAMPLE_WIDTH_BYTES

TARGET_WAV_RATE = 16_000
TARGET_WAV_CHANNELS = 1

DEFAULT_RMS_THRESHOLD = 350
MIN_SPEECH_SECONDS = 0.6
SILENCE_FLUSH_SECONDS = 1.1
MAX_UTTERANCE_SECONDS = 15.0
USER_COOLDOWN_SECONDS = 3.0
MAX_USER_PCM_BYTES = int(BYTES_PER_SECOND_48K_STEREO * MAX_UTTERANCE_SECONDS)
MAX_TRACKED_SPEAKERS = 16

MAX_TTS_CHARS = 400
MAX_AUTO_TTS_CHARS = 250
MAX_TTS_QUEUE_SIZE = 10

_USER_MENTION_RE = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")
_CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_~]+:\d+>")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_MARKDOWN_SYM_RE = re.compile(r"[*_~`|>#]+")
_WHITESPACE_RE = re.compile(r"\s+")


def resolve_ffmpeg_executable() -> str:
    system_path = shutil.which("ffmpeg")
    if system_path:
        return system_path
    return str(imageio_ffmpeg.get_ffmpeg_exe())


def compute_pcm_rms(pcm: bytes, sample_width: int = SAMPLE_WIDTH_BYTES) -> int:
    if not pcm or sample_width <= 0:
        return 0
    usable_len = len(pcm) - (len(pcm) % sample_width)
    if usable_len <= 0:
        return 0
    view = pcm if usable_len == len(pcm) else pcm[:usable_len]
    if audioop is not None:
        return int(audioop.rms(view, sample_width))
    if sample_width != 2:
        return 0
    samples = array.array("h")
    samples.frombytes(view)
    if not samples:
        return 0
    mean_sq = sum(int(s) * int(s) for s in samples) / len(samples)
    return int(math.sqrt(mean_sq))


def pcm_48k_stereo_to_wav_16k_mono(pcm: bytes) -> bytes:
    frame_bytes = DISCORD_CHANNELS * SAMPLE_WIDTH_BYTES
    usable_len = len(pcm) - (len(pcm) % frame_bytes)
    aligned = pcm[:usable_len] if usable_len > 0 else b""

    if not aligned:
        mono_16k = b""
    elif audioop is not None:
        mono_48k = audioop.tomono(aligned, SAMPLE_WIDTH_BYTES, 0.5, 0.5)
        mono_16k, _ = audioop.ratecv(
            mono_48k,
            SAMPLE_WIDTH_BYTES,
            TARGET_WAV_CHANNELS,
            DISCORD_SAMPLE_RATE,
            TARGET_WAV_RATE,
            None,
        )
    else:
        stereo = array.array("h")
        stereo.frombytes(aligned)
        # Exact 3:1 decimation from 48kHz stereo pairs (6 int16 values per 16kHz sample).
        mono_samples = array.array(
            "h",
            (
                int((int(stereo[idx]) + int(stereo[idx + 1])) // 2)
                for idx in range(0, len(stereo) - 1, 6)
            ),
        )
        mono_16k = mono_samples.tobytes()

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(TARGET_WAV_CHANNELS)
        wav_file.setsampwidth(SAMPLE_WIDTH_BYTES)
        wav_file.setframerate(TARGET_WAV_RATE)
        wav_file.writeframes(mono_16k)
    return buf.getvalue()


def sanitize_tts_text(
    text: str,
    guild: discord.Guild | None = None,
    *,
    max_len: int = MAX_TTS_CHARS,
) -> str:
    if not text or max_len <= 0:
        return ""

    def _replace_user(match: re.Match[str]) -> str:
        uid = int(match.group(1))
        member = guild.get_member(uid) if guild is not None else None
        return member.display_name if member is not None else "người dùng"

    def _replace_role(match: re.Match[str]) -> str:
        rid = int(match.group(1))
        role = guild.get_role(rid) if guild is not None else None
        return role.name if role is not None else "vai trò"

    def _replace_channel(match: re.Match[str]) -> str:
        cid = int(match.group(1))
        channel = guild.get_channel(cid) if guild is not None else None
        name = getattr(channel, "name", None)
        return str(name) if name else "kênh"

    cleaned = _CODE_BLOCK_RE.sub(" ", text)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _USER_MENTION_RE.sub(_replace_user, cleaned)
    cleaned = _ROLE_MENTION_RE.sub(_replace_role, cleaned)
    cleaned = _CHANNEL_MENTION_RE.sub(_replace_channel, cleaned)
    cleaned = _CUSTOM_EMOJI_RE.sub(" ", cleaned)
    cleaned = _MARKDOWN_SYM_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()

    if len(cleaned) > max_len:
        if max_len == 1:
            return cleaned[:1]
        clipped = cleaned[: max_len - 1].rstrip()
        cleaned = f"{clipped}…" if clipped else cleaned[:max_len]
    return cleaned


@dataclass(slots=True, frozen=True)
class VoiceUtterance:
    guild_id: int
    user_id: int
    speaker_name: str
    wav_bytes: bytes
    duration_seconds: float


@dataclass(slots=True)
class _SpeakerBuffer:
    speaker_name: str
    started_at: float
    last_voice_at: float
    speech_seconds: float = 0.0
    total_bytes: int = 0
    chunks: list[bytes] = field(default_factory=list)


UtteranceCallback = Callable[[VoiceUtterance], Coroutine[Any, Any, None]]


class VoiceUtteranceSink(voice_recv.AudioSink):
    def __init__(
        self,
        guild_id: int,
        loop: asyncio.AbstractEventLoop,
        on_utterance: UtteranceCallback,
        *,
        rms_threshold: int = DEFAULT_RMS_THRESHOLD,
        min_speech_seconds: float = MIN_SPEECH_SECONDS,
        silence_flush_seconds: float = SILENCE_FLUSH_SECONDS,
        max_duration_seconds: float = MAX_UTTERANCE_SECONDS,
        cooldown_seconds: float = USER_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.guild_id = guild_id
        self.loop = loop
        self.on_utterance = on_utterance
        self.rms_threshold = max(50, int(rms_threshold))
        self.min_speech_seconds = float(min_speech_seconds)
        self.silence_flush_seconds = float(silence_flush_seconds)
        self.max_duration_seconds = float(max_duration_seconds)
        self.cooldown_seconds = float(cooldown_seconds)
        self.clock = clock
        self.max_pcm_bytes = max(
            BYTES_PER_SECOND_48K_STEREO,
            int(BYTES_PER_SECOND_48K_STEREO * self.max_duration_seconds),
        )
        self._lock = threading.RLock()
        self._buffers: dict[int, _SpeakerBuffer] = {}
        self._cooldowns: dict[int, float] = {}
        self._closed = False

    def wants_opus(self) -> bool:
        return False

    def _schedule_utterances(self, items: list[VoiceUtterance]) -> None:
        if not items or self._closed or self.loop.is_closed():
            return
        for utterance in items:
            try:
                self.loop.call_soon_threadsafe(
                    self._spawn_utterance_task, utterance
                )
            except RuntimeError:
                return

    def _spawn_utterance_task(self, utterance: VoiceUtterance) -> None:
        if self._closed:
            return
        task: asyncio.Task[None] = self.loop.create_task(self.on_utterance(utterance))
        task.add_done_callback(_log_task_exception)

    def _finalize_buffer_locked(
        self, user_id: int, buf: _SpeakerBuffer, now: float
    ) -> VoiceUtterance | None:
        self._buffers.pop(user_id, None)
        if buf.speech_seconds < self.min_speech_seconds or not buf.chunks:
            buf.chunks.clear()
            return None
        if now < self._cooldowns.get(user_id, 0.0):
            buf.chunks.clear()
            return None
        raw_pcm = b"".join(buf.chunks)
        buf.chunks.clear()
        self._cooldowns[user_id] = now + self.cooldown_seconds
        if len(self._cooldowns) > 256:
            expired = [uid for uid, ts in self._cooldowns.items() if ts <= now]
            for uid in expired:
                self._cooldowns.pop(uid, None)
        wav_bytes = pcm_48k_stereo_to_wav_16k_mono(raw_pcm)
        duration = len(raw_pcm) / float(BYTES_PER_SECOND_48K_STEREO)
        return VoiceUtterance(
            guild_id=self.guild_id,
            user_id=user_id,
            speaker_name=buf.speaker_name,
            wav_bytes=wav_bytes,
            duration_seconds=duration,
        )

    def feed_pcm(
        self,
        user_id: int,
        speaker_name: str,
        pcm: bytes,
        *,
        is_bot: bool = False,
        now: float | None = None,
    ) -> VoiceUtterance | None:
        if is_bot or not pcm or self._closed:
            return None
        ts = self.clock() if now is None else now
        rms = compute_pcm_rms(pcm)
        frame_seconds = len(pcm) / float(BYTES_PER_SECOND_48K_STEREO)
        is_voiced = rms >= self.rms_threshold

        with self._lock:
            if ts < self._cooldowns.get(user_id, 0.0):
                return None

            buf = self._buffers.get(user_id)
            if buf is None:
                if not is_voiced:
                    return None
                if len(self._buffers) >= MAX_TRACKED_SPEAKERS:
                    oldest_uid = min(
                        self._buffers, key=lambda uid: self._buffers[uid].last_voice_at
                    )
                    evicted = self._buffers.pop(oldest_uid, None)
                    if evicted is not None:
                        evicted.chunks.clear()
                buf = _SpeakerBuffer(
                    speaker_name=speaker_name or f"User {user_id}",
                    started_at=ts,
                    last_voice_at=ts,
                )
                self._buffers[user_id] = buf
            elif speaker_name:
                buf.speaker_name = speaker_name

            remaining_cap = self.max_pcm_bytes - buf.total_bytes
            if remaining_cap > 0:
                clipped = pcm if len(pcm) <= remaining_cap else pcm[:remaining_cap]
                buf.chunks.append(clipped)
                buf.total_bytes += len(clipped)

            if is_voiced:
                buf.speech_seconds += frame_seconds
                buf.last_voice_at = ts

            total_elapsed = max(
                ts - buf.started_at + frame_seconds,
                buf.total_bytes / float(BYTES_PER_SECOND_48K_STEREO),
            )
            silence_elapsed = ts - buf.last_voice_at

            if (
                total_elapsed >= self.max_duration_seconds
                or buf.total_bytes >= self.max_pcm_bytes
                or silence_elapsed >= self.silence_flush_seconds
            ):
                return self._finalize_buffer_locked(user_id, buf, ts)
            return None

    def flush_expired(self, now: float | None = None) -> list[VoiceUtterance]:
        if self._closed:
            return []
        ts = self.clock() if now is None else now
        flushed: list[VoiceUtterance] = []
        with self._lock:
            for uid, buf in list(self._buffers.items()):
                total_elapsed = ts - buf.started_at
                silence_elapsed = ts - buf.last_voice_at
                if (
                    silence_elapsed >= self.silence_flush_seconds
                    or total_elapsed >= self.max_duration_seconds
                ):
                    item = self._finalize_buffer_locked(uid, buf, ts)
                    if item is not None:
                        flushed.append(item)
        return flushed

    def write(self, user: Any, data: voice_recv.VoiceData) -> None:
        if user is None or getattr(user, "bot", False):
            return
        uid = getattr(user, "id", None)
        if not isinstance(uid, int):
            return
        pcm = getattr(data, "pcm", b"")
        if not pcm:
            return
        speaker_name = (
            getattr(user, "display_name", None)
            or getattr(user, "name", None)
            or f"User {uid}"
        )
        utterance = self.feed_pcm(uid, str(speaker_name), pcm, is_bot=False)
        if utterance is not None:
            self._schedule_utterances([utterance])

    @voice_recv.AudioSink.listener()
    def on_voice_member_disconnect(
        self, member: discord.Member | None, ssrc: int | None
    ) -> None:
        del ssrc
        if member is None:
            return
        with self._lock:
            buf = self._buffers.pop(member.id, None)
            if buf is not None:
                buf.chunks.clear()

    def cleanup(self) -> None:
        with self._lock:
            self._closed = True
            for buf in self._buffers.values():
                buf.chunks.clear()
            self._buffers.clear()


def _log_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("Voice AI utterance callback failed: %s", exc, exc_info=exc)


@dataclass(slots=True, frozen=True)
class SpeechQueueItem:
    text: str
    voice_name: str
    rate: str = "+0%"


async def synthesize_tts_bytes(
    text: str,
    voice_name: str = "vi-VN-HoaiMyNeural",
    rate: str = "+0%",
) -> bytes:
    communicate = edge_tts.Communicate(text, voice=voice_name, rate=rate)
    audio_buf = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            raw_data = chunk.get("data")
            if isinstance(raw_data, (bytes, bytearray)):
                audio_buf.write(raw_data)
    return audio_buf.getvalue()


def stop_voice_playback_only(vc: discord.VoiceProtocol | None) -> None:
    if vc is None:
        return
    stop_playing = getattr(vc, "stop_playing", None)
    if callable(stop_playing):
        stop_playing()
        return
    if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
        vc.stop()


class VoicePlaybackQueue:
    def __init__(
        self,
        guild_id: int,
        voice_client_getter: Callable[[], discord.VoiceClient | None],
        *,
        synthesizer: Callable[[str, str, str], Awaitable[bytes]] = synthesize_tts_bytes,
        max_queue_size: int = MAX_TTS_QUEUE_SIZE,
    ) -> None:
        self.guild_id = guild_id
        self._get_vc = voice_client_getter
        self._synthesizer = synthesizer
        self._queue: asyncio.Queue[SpeechQueueItem] = asyncio.Queue(
            maxsize=max_queue_size
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._current_done: asyncio.Event | None = None
        self._speaking = False
        self._closed = False

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def enqueue(
        self,
        text: str,
        voice_name: str = "vi-VN-HoaiMyNeural",
        rate: str = "+0%",
    ) -> bool:
        if self._closed:
            return False
        clipped = text.strip()[:MAX_TTS_CHARS]
        if not clipped:
            return False
        item = SpeechQueueItem(text=clipped, voice_name=voice_name, rate=rate)
        if self._queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
                self._queue.task_done()
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            return False
        self._ensure_worker()
        return True

    def _ensure_worker(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(
                self._worker_loop(), name=f"voice-tts-queue:{self.guild_id}"
            )

    def _drain_pending(self) -> int:
        removed = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                removed += 1
            except asyncio.QueueEmpty:
                break
        return removed

    def stop_speaking(self) -> int:
        flushed = self._drain_pending()
        vc = self._get_vc()
        stop_voice_playback_only(vc)
        if self._current_done is not None:
            self._current_done.set()
        self._speaking = False
        return flushed

    async def close(self) -> None:
        self._closed = True
        self.stop_speaking()
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        self._worker_task = None

    async def _play_audio_bytes(
        self, vc: discord.VoiceClient, audio_bytes: bytes
    ) -> None:
        if not audio_bytes or not vc.is_connected():
            return
        if not discord.opus.is_loaded():
            with contextlib.suppress(Exception):
                discord.opus._load_default()

        ffmpeg_exe = resolve_ffmpeg_executable()
        loop = asyncio.get_running_loop()
        done_event = asyncio.Event()
        self._current_done = done_event

        def _after_play(error: Exception | None) -> None:
            if error is not None:
                log.warning(
                    "FFmpeg playback error in guild %s: %s", self.guild_id, error
                )
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(done_event.set)

        source: discord.AudioSource | None = None
        try:
            if vc.is_playing() or vc.is_paused():
                stop_voice_playback_only(vc)
            try:
                source = discord.FFmpegPCMAudio(
                    io.BytesIO(audio_bytes),
                    pipe=True,
                    executable=ffmpeg_exe,
                )
                self._speaking = True
                vc.play(source, after=_after_play)
            except discord.opus.OpusNotLoaded:
                if source is not None:
                    source.cleanup()
                source = discord.FFmpegOpusAudio(
                    io.BytesIO(audio_bytes),
                    pipe=True,
                    executable=ffmpeg_exe,
                )
                self._speaking = True
                vc.play(source, after=_after_play)
            await asyncio.wait_for(done_event.wait(), timeout=45.0)
        except TimeoutError:
            stop_voice_playback_only(vc)
        finally:
            self._speaking = False
            self._current_done = None
            if source is not None:
                with contextlib.suppress(Exception):
                    source.cleanup()

    async def _worker_loop(self) -> None:
        while not self._closed:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=30.0)
            except TimeoutError:
                if self._queue.empty():
                    return
                continue
            except asyncio.CancelledError:
                return

            try:
                vc = self._get_vc()
                if vc is None or not vc.is_connected():
                    continue
                audio_bytes = await self._synthesizer(
                    item.text, item.voice_name, item.rate
                )
                vc = self._get_vc()
                if vc is not None and vc.is_connected() and audio_bytes:
                    await self._play_audio_bytes(vc, audio_bytes)
            except asyncio.CancelledError:
                raise
            except (
                discord.DiscordException,
                aiohttp.ClientError,
                edge_tts.exceptions.EdgeTTSException,
                OSError,
                RuntimeError,
                ValueError,
            ) as exc:
                log.warning(
                    "TTS synthesis/playback failed in guild %s: %s",
                    self.guild_id,
                    exc,
                )
            finally:
                with contextlib.suppress(ValueError):
                    self._queue.task_done()
