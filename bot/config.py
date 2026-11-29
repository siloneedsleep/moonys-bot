import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_PREFIX = "m!"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
ALLOWED_GUILD_ID = 1363104385135153192
DEFAULT_TARGET_GUILD_ID = ALLOWED_GUILD_ID
ALLOWED_GUILD_IDS: frozenset[int] = frozenset({ALLOWED_GUILD_ID})


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    prefix: str
    mongo_uri: str = field(repr=False)
    database: str
    sqlite_path: Path
    dev_guild: int | None
    owner_id: int | None = None
    gemini_api_key: str | None = field(default=None, repr=False)
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_status_model: str = "gemini-3.1-pro-preview"
    gemini_update_model: str | None = None
    vote_anonymous_secret: str | None = field(default=None, repr=False)

    @property
    def dev_guild_id(self) -> int | None:
        return self.dev_guild

    @property
    def target_guild_id(self) -> int:
        return ALLOWED_GUILD_ID

    @property
    def allowed_guild_ids(self) -> frozenset[int]:
        return ALLOWED_GUILD_IDS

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
            os.getenv("GEMINI_API_KEY", "").strip() or None,
            os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL,
            os.getenv("GEMINI_STATUS_MODEL", "").strip() or "gemini-3.1-pro-preview",
            os.getenv("GEMINI_UPDATE_MODEL", "").strip() or None,
            os.getenv("VOTE_ANONYMOUS_SECRET", "").strip() or None,
        )
