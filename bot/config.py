import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_PREFIX = "m!"
DEFAULT_TARGET_GUILD_ID = 1516046884609720350


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    prefix: str
    mongo_uri: str
    database: str
    sqlite_path: Path
    dev_guild: int | None
    owner_id: int | None = None

    @property
    def dev_guild_id(self) -> int | None:
        return self.dev_guild

    @property
    def target_guild_id(self) -> int:
        return int(self.dev_guild or DEFAULT_TARGET_GUILD_ID)

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv()
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise ValueError("Set DISCORD_TOKEN in .env before starting Moonys BOT.")
        dev_guild_raw = os.getenv("DEV_GUILD_ID", "").strip()
        owner_id_raw = os.getenv("OWNER_ID", "").strip()
        prefix_raw = os.getenv("COMMAND_PREFIX", "").strip()
        prefix = (
            DEFAULT_PREFIX
            if not prefix_raw or prefix_raw.lower() == "m?"
            else prefix_raw
        )
        return cls(
            token,
            prefix,
            os.getenv("MONGO_URI", "").strip(),
            os.getenv("MONGO_DATABASE") or "moonys",
            Path(os.getenv("SQLITE_PATH") or "data/moonys.sqlite3"),
            int(dev_guild_raw) if dev_guild_raw else None,
            int(owner_id_raw) if owner_id_raw else None,
        )
