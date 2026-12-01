from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from bot.database.models import VoiceAIConfig
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    guild_icon_url,
    private_notice,
    user_avatar_url,
)
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.cogs.voice_ai import VoiceAI


@dataclass(slots=True, frozen=True)
class VoiceStudioSnapshot:
    connected: bool
    channel_mention: str
    recv_active: bool
    speaking: bool
    pending_queue: int
    degraded_reason: str | None = None
    status_note: str | None = None


class _ListenModeSelect(discord.ui.Select[Any]):
    def __init__(self, studio: VoiceAIStudioView) -> None:
        self.studio = studio
        lang = studio.lang
        cur = studio.config.listen_mode
        options = [
            discord.SelectOption(
                label=t(lang, "voiceai.opt.mode.wake_only"),
                value="wake_only",
                emoji="🎙️",
                description=t(lang, "voiceai.opt.mode.wake_only_desc"),
                default=cur == "wake_only",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.mode.continuous"),
                value="continuous",
                emoji="🗣️",
                description=t(lang, "voiceai.opt.mode.continuous_desc"),
                default=cur == "continuous",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.mode.tts_only"),
                value="tts_only",
                emoji="🔇",
                description=t(lang, "voiceai.opt.mode.tts_only_desc"),
                default=cur == "tts_only",
            ),
        ]
        super().__init__(
            placeholder=t(lang, "voiceai.placeholder.mode"),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.studio.cog.handle_studio_mode_change(
            interaction, self.studio, self.values[0]
        )


class _VoiceNameSelect(discord.ui.Select[Any]):
    def __init__(self, studio: VoiceAIStudioView) -> None:
        self.studio = studio
        lang = studio.lang
        cur = studio.config.voice_name
        options = [
            discord.SelectOption(
                label=t(lang, "voiceai.opt.voice.hoaimy"),
                value="vi-VN-HoaiMyNeural",
                emoji="🇻🇳",
                description=t(lang, "voiceai.opt.voice.hoaimy_desc"),
                default=cur == "vi-VN-HoaiMyNeural",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.voice.namminh"),
                value="vi-VN-NamMinhNeural",
                emoji="🇻🇳",
                description=t(lang, "voiceai.opt.voice.namminh_desc"),
                default=cur == "vi-VN-NamMinhNeural",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.voice.aria"),
                value="en-US-AriaNeural",
                emoji="🇺🇸",
                description=t(lang, "voiceai.opt.voice.aria_desc"),
                default=cur == "en-US-AriaNeural",
            ),
        ]
        super().__init__(
            placeholder=t(lang, "voiceai.placeholder.voice"),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.studio.cog.handle_studio_voice_change(
            interaction, self.studio, self.values[0]
        )


class _PersonaSelect(discord.ui.Select[Any]):
    def __init__(self, studio: VoiceAIStudioView) -> None:
        self.studio = studio
        lang = studio.lang
        cur = studio.config.persona
        options = [
            discord.SelectOption(
                label=t(lang, "voiceai.opt.persona.friendly"),
                value="friendly",
                emoji="✨",
                description=t(lang, "voiceai.opt.persona.friendly_desc"),
                default=cur == "friendly",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.persona.jarvis"),
                value="jarvis",
                emoji="🤖",
                description=t(lang, "voiceai.opt.persona.jarvis_desc"),
                default=cur == "jarvis",
            ),
            discord.SelectOption(
                label=t(lang, "voiceai.opt.persona.sarcastic"),
                value="sarcastic",
                emoji="😈",
                description=t(lang, "voiceai.opt.persona.sarcastic_desc"),
                default=cur == "sarcastic",
            ),
        ]
        super().__init__(
            placeholder=t(lang, "voiceai.placeholder.persona"),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.studio.cog.handle_studio_persona_change(
            interaction, self.studio, self.values[0]
        )


class _StudioActionButton(discord.ui.Button[Any]):
    def __init__(
        self,
        studio: VoiceAIStudioView,
        action_key: str,
        *,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style, disabled=disabled)
        self.studio = studio
        self.action_key = action_key

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.studio.cog.handle_studio_action(
            interaction, self.studio, self.action_key
        )


def voice_label(voice_name: str, lang: str = DEFAULT_LANGUAGE) -> str:
    mapping = {
        "vi-VN-HoaiMyNeural": "voiceai.voice_label.hoaimy",
        "vi-VN-NamMinhNeural": "voiceai.voice_label.namminh",
        "en-US-AriaNeural": "voiceai.voice_label.aria",
    }
    return t(lang, mapping.get(voice_name, "voiceai.voice_label.hoaimy"))


def persona_label(persona: str, lang: str = DEFAULT_LANGUAGE) -> str:
    mapping = {
        "friendly": "voiceai.persona_label.friendly",
        "jarvis": "voiceai.persona_label.jarvis",
        "sarcastic": "voiceai.persona_label.sarcastic",
    }
    return t(lang, mapping.get(persona, "voiceai.persona_label.friendly"))


def listen_mode_label(mode: str, lang: str = DEFAULT_LANGUAGE) -> str:
    mapping = {
        "wake_only": "voiceai.mode_label.wake_only",
        "continuous": "voiceai.mode_label.continuous",
        "tts_only": "voiceai.mode_label.tts_only",
    }
    return t(lang, mapping.get(mode, "voiceai.mode_label.wake_only"))


class VoiceAIStudioView(BaseV2LayoutView):
    def __init__(
        self,
        cog: VoiceAI,
        guild: discord.Guild,
        author_id: int,
        config: VoiceAIConfig,
        snapshot: VoiceStudioSnapshot,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=300.0)
        self.cog = cog
        self.guild = guild
        self.config = config
        self.snapshot = snapshot
        self._rebuild()

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        del item
        from bot.utils.discord_io import Problem

        original = getattr(error, "original", error)
        text = (
            original.render(self.lang)
            if isinstance(original, Problem)
            else t(self.lang, "errors.unhandled")
        )
        await private_notice(interaction, text, danger=True)

    def _rebuild(self) -> None:
        self.clear_items()
        lang = self.lang
        snap = self.snapshot
        cfg = self.config

        if snap.connected:
            capture_tag = (
                t(lang, "voiceai.status.capture_on")
                if snap.recv_active and cfg.listen_mode != "tts_only"
                else t(lang, "voiceai.status.capture_tts_only")
            )
            conn_line = t(
                lang,
                "voiceai.status.connected",
                channel=snap.channel_mention,
                capture=capture_tag,
            )
        else:
            conn_line = t(lang, "voiceai.status.disconnected")

        auto_tts_state = (
            t(lang, "voiceai.state.on")
            if cfg.auto_tts_enabled
            else t(lang, "voiceai.state.off")
        )
        queue_line = (
            t(lang, "voiceai.status.queue_speaking", count=snap.pending_queue)
            if snap.speaking
            else t(lang, "voiceai.status.queue_idle", count=snap.pending_queue)
        )

        overview_block = "\n".join(
            [
                conn_line,
                t(
                    lang,
                    "voiceai.status.listen_and_autotts",
                    mode=listen_mode_label(cfg.listen_mode, lang),
                    auto_tts=auto_tts_state,
                ),
                t(
                    lang,
                    "voiceai.status.voice_and_persona",
                    voice=voice_label(cfg.voice_name, lang),
                    persona=persona_label(cfg.persona, lang),
                ),
                queue_line,
            ]
        )
        sections: list[str] = [overview_block]
        if snap.degraded_reason:
            sections.append(
                t(lang, "voiceai.status.degraded_warning", reason=snap.degraded_reason)
            )
        if snap.status_note:
            sections.append(f"💡 {snap.status_note}")

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(_ListenModeSelect(self)),
            discord.ui.ActionRow(_VoiceNameSelect(self)),
            discord.ui.ActionRow(_PersonaSelect(self)),
            discord.ui.ActionRow(
                _StudioActionButton(
                    self,
                    "join",
                    label=t(lang, "voiceai.btn.join"),
                    emoji="🎧",
                    style=discord.ButtonStyle.success,
                ),
                _StudioActionButton(
                    self,
                    "toggle_autotts",
                    label=t(lang, "voiceai.btn.autotts"),
                    emoji="📢",
                    style=(
                        discord.ButtonStyle.primary
                        if cfg.auto_tts_enabled
                        else discord.ButtonStyle.secondary
                    ),
                ),
                _StudioActionButton(
                    self,
                    "stop_speaking",
                    label=t(lang, "voiceai.btn.stop"),
                    emoji="⏹️",
                    style=discord.ButtonStyle.secondary,
                ),
                _StudioActionButton(
                    self,
                    "leave",
                    label=t(lang, "voiceai.btn.leave"),
                    emoji="👋",
                    style=discord.ButtonStyle.danger,
                    disabled=not snap.connected,
                ),
            ),
        ]

        container = ComponentV2Factory.build_container(
            title=t(lang, "voiceai.studio.title"),
            emoji="🎙️",
            subtitle=t(lang, "voiceai.studio.subtitle"),
            sections=sections,
            thumbnail_url=guild_icon_url(self.guild),
            action_rows=rows,
            accent_color=V2Palette.BRAND,
            footer_text=t(lang, "voiceai.studio.footer"),
            brand=self.guild.name,
        )
        self.add_item(container)

    def refresh_state(
        self,
        config: VoiceAIConfig,
        snapshot: VoiceStudioSnapshot,
    ) -> None:
        self.config = config
        self.snapshot = snapshot
        self._rebuild()


def build_tts_queued_card(
    guild: discord.Guild,
    speaker: discord.abc.User,
    channel_mention: str,
    spoken_text: str,
    voice_name: str,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "voiceai.tts.title"),
        emoji="🔊",
        sections=[
            t(
                lang,
                "voiceai.tts.body",
                channel=channel_mention,
                voice=voice_label(voice_name, lang),
                text=clamp_text(spoken_text, 350),
            )
        ],
        thumbnail_url=user_avatar_url(speaker),
        accent_color=V2Palette.BRAND,
        footer_text=t(lang, "voiceai.tts.footer", user=speaker.display_name),
        brand=guild.name,
        lang=lang,
    )


def build_askvoice_reply_card(
    guild: discord.Guild,
    speaker: discord.abc.User,
    question: str,
    answer: str,
    channel_mention: str | None,
    persona: str,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    voice_line = (
        t(lang, "voiceai.ask.speaking_in", channel=channel_mention)
        if channel_mention
        else t(lang, "voiceai.ask.text_only")
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "voiceai.ask.title"),
        emoji="🤖",
        subtitle=f"{persona_label(persona, lang)} • {voice_line}",
        sections=[
            t(lang, "voiceai.ask.question", question=clamp_text(question, 350)),
            t(lang, "voiceai.ask.answer", answer=clamp_text(answer, 600)),
        ],
        thumbnail_url=user_avatar_url(speaker),
        accent_color=V2Palette.BRAND,
        footer_text=t(lang, "voiceai.tts.footer", user=speaker.display_name),
        brand=guild.name,
        lang=lang,
    )


def build_live_transcript_card(
    guild: discord.Guild,
    speaker: discord.abc.User,
    transcript: str,
    reply_text: str,
    persona: str,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "voiceai.transcript.title"),
        emoji="🎙️",
        subtitle=persona_label(persona, lang),
        sections=[
            t(
                lang,
                "voiceai.transcript.heard",
                speaker=speaker.display_name,
                transcript=clamp_text(transcript, 350),
            ),
            t(
                lang,
                "voiceai.transcript.replied",
                reply=clamp_text(reply_text, 450),
            ),
        ],
        thumbnail_url=user_avatar_url(speaker),
        accent_color=V2Palette.BRAND,
        footer_text=t(lang, "voiceai.studio.footer"),
        brand=guild.name,
        lang=lang,
    )
