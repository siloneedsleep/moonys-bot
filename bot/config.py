import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    prefix: str
    mongo_uri: str
    database: str
    sqlite_path: Path
    dev_guild: int | None

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv()
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise ValueError("Set DISCORD_TOKEN in .env before starting Moonys BOT.")
        return cls(
            token,
            os.getenv("COMMAND_PREFIX") or "!",
            os.getenv("MONGO_URI", "").strip(),
            os.getenv("MONGO_DATABASE") or "moonys",
            Path(os.getenv("SQLITE_PATH") or "data/moonys.sqlite3"),
            int(os.environ["DEV_GUILD_ID"]) if os.getenv("DEV_GUILD_ID") else None,
        )
