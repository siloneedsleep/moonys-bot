from bot.config import ALLOWED_GUILD_ID


def is_allowed_guild(guild_id: int) -> bool:
    return guild_id == ALLOWED_GUILD_ID
