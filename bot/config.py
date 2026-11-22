import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

DEFAULT_PREFIX = "m!"
ALLOWED_GUILD_ID = 1363104385135153192
DEFAULT_TARGET_GUILD_ID = ALLOWED_GUILD_ID
ALLOWED_GUILD_IDS: frozenset[int] = frozenset({ALLOWED_GUILD_ID})
DEFAULT_SECURITY_REDIRECT_URI = "https://moonys.siloneedsleep.xyz/callback"


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    prefix: str
    mongo_uri: str
    database: str
    sqlite_path: Path
    dev_guild: int | None
    owner_id: int | None = None
    security_bot_token: str | None = field(default=None, repr=False)
    security_client_id: str | None = None
    security_client_secret: str | None = field(default=None, repr=False)
    security_redirect_uri: str = DEFAULT_SECURITY_REDIRECT_URI
    security_web_host: str = "0.0.0.0"
    security_web_port: int = 8080
    security_restore_guild_id: int | None = None
    security_tls_cert: Path | None = None
    security_tls_key: Path | None = None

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
        security_token = os.getenv("SECURITY_BOT_TOKEN", "").strip() or None
        client_id = os.getenv("SECURITY_CLIENT_ID", "").strip() or None
        client_secret = os.getenv("SECURITY_CLIENT_SECRET", "").strip() or None
        redirect_uri = (
            os.getenv("SECURITY_REDIRECT_URI", "").strip()
            or DEFAULT_SECURITY_REDIRECT_URI
        )
        web_port = int(os.getenv("SECURITY_WEB_PORT", "").strip() or "8080")
        restore_guild = os.getenv("SECURITY_RESTORE_GUILD_ID", "").strip()
        tls_cert = os.getenv("SECURITY_TLS_CERT", "").strip()
        tls_key = os.getenv("SECURITY_TLS_KEY", "").strip()
        if security_token:
            if security_token == token:
                raise ValueError("Moonys BOT và Moonys Security cần hai token riêng.")
            if (
                not client_id
                or not client_id.isascii()
                or not client_id.isdecimal()
                or not client_secret
            ):
                raise ValueError(
                    "Cần SECURITY_CLIENT_ID hợp lệ và SECURITY_CLIENT_SECRET để bật Moonys Security."
                )
            redirect = urlsplit(redirect_uri)
            if (
                redirect.scheme != "https"
                or not redirect.hostname
                or redirect.username is not None
                or redirect.path != "/callback"
                or redirect.query
                or redirect.fragment
            ):
                raise ValueError(
                    "SECURITY_REDIRECT_URI phải là URL HTTPS tới /callback."
                )
            if not 1 <= web_port <= 65535:
                raise ValueError("SECURITY_WEB_PORT phải nằm trong khoảng 1–65535.")
            if bool(tls_cert) != bool(tls_key):
                raise ValueError(
                    "Hãy đặt cả SECURITY_TLS_CERT và SECURITY_TLS_KEY để bật HTTPS."
                )
            if restore_guild and not (
                restore_guild.isascii() and restore_guild.isdecimal()
            ):
                raise ValueError("SECURITY_RESTORE_GUILD_ID phải là ID server Discord.")
        return cls(
            token,
            prefix,
            os.getenv("MONGO_URI", "").strip(),
            os.getenv("MONGO_DATABASE") or "moonys",
            Path(os.getenv("SQLITE_PATH") or "data/moonys.sqlite3"),
            int(dev_guild_raw) if dev_guild_raw else None,
            int(owner_id_raw) if owner_id_raw else None,
            security_token,
            client_id,
            client_secret,
            redirect_uri,
            os.getenv("SECURITY_WEB_HOST", "").strip() or "0.0.0.0",
            web_port,
            int(restore_guild) if restore_guild else None,
            Path(tls_cert) if tls_cert else None,
            Path(tls_key) if tls_key else None,
        )
