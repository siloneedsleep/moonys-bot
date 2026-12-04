from __future__ import annotations

from enum import Enum

import discord

from bot.utils.i18n import DEFAULT_LANGUAGE, t


class Tone(Enum):
    BRAND = 0x6762D4
    LOVE = 0xEF75A6
    GOLD = 0xF1C40F
    WINTER = 0x74C0FC
    FROST = 0xA5D8FF
    TET_RED = 0xD92B2B
    TET_GOLD = 0xF5B700
    SUCCESS = 0x42966A
    WARN = 0xD89A32
    DANGER = 0xD64550


class EmbedFactory:
    WINTER: int = 0x74C0FC
    FROST: int = 0xA5D8FF
    TET_RED: int = 0xD92B2B
    TET_GOLD: int = 0xF5B700
    @staticmethod
    def build(
        title: str,
        description: str,
        tone: Tone = Tone.BRAND,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> discord.Embed:
        embed = discord.Embed(
            title=title[:256],
            description=description[:4096],
            color=tone.value,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text=t(lang, "embed.footer"))
        return embed
