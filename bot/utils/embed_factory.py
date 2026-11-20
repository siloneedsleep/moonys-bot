from enum import Enum

import discord


class Tone(Enum):
    BRAND = 0x6762D4
    LOVE = 0xEF75A6
    SUCCESS = 0x42966A
    WARN = 0xD89A32
    DANGER = 0xD64550


class EmbedFactory:
    @staticmethod
    def build(title: str, description: str, tone: Tone = Tone.BRAND) -> discord.Embed:
        embed = discord.Embed(
            title=title[:256],
            description=description[:4096],
            color=tone.value,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text="Moonys BOT")
        return embed
