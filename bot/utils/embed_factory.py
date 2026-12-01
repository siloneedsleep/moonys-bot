from __future__ import annotations

from enum import Enum

import discord

from bot.utils.i18n import DEFAULT_LANGUAGE, t


class Tone(Enum):
    BRAND = 0x6762D4
    LOVE = 0xEF75A6
    GOLD = 0xF1C40F
    SUCCESS = 0x42966A
    WARN = 0xD89A32
    DANGER = 0xD64550


class EmbedFactory:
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
