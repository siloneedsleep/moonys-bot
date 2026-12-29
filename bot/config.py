import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_PREFIX = "m!"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_VOICE_AI_MODEL = "gemini-2.5-flash"
DEFAULT_VOICE_AI_FALLBACK_MODEL = "gemini-2.5-flash-lite"
DEFAULT_GEMINI_KEYS_FILE = "gemini_keys.txt"
ALLOWED_GUILD_ID = 1363104385135153192
DEFAULT_TARGET_GUILD_ID = ALLOWED_GUILD_ID
ALLOWED_GUILD_IDS: frozenset[int] = frozenset({ALLOWED_GUILD_ID})
BUG_REPORT_FALLBACK_CHANNEL_ID: int = 1578032712822825140
DEFAULT_LEVEL_UP_CHANNEL_ID: int = 1576965922059718727
DEFAULT_LOAN_REMINDER_CHANNEL_ID: int = 1579511565865197701
DEFAULT_DONATE_ROLE_ID: int = 1587494563503935529
DEFAULT_DONATE_THANK_CHANNEL_ID: int = 1587496222694973510
DEFAULT_DONATE_MIN_AMOUNT_VND: int = 50_000

ROLE_BQT_ID: int = 1574580603096014910
ROLE_MANAGER_ID: int = 1574379377607704719
ROLE_DEVELOPER_ID: int = 1574379371177705653
ROLE_STAFF_ID: int = 1574379422499217428

BUILTIN_BOT_ADMIN_ROLE_IDS: frozenset[int] = frozenset(
    {ROLE_BQT_ID, ROLE_DEVELOPER_ID}
)
BUILTIN_EVENT_MANAGER_ROLE_IDS: frozenset[int] = frozenset(
    {ROLE_BQT_ID, ROLE_DEVELOPER_ID, ROLE_MANAGER_ID}
)
BUILTIN_STAFF_ROLE_IDS: frozenset[int] = frozenset(
    {ROLE_BQT_ID, ROLE_DEVELOPER_ID, ROLE_MANAGER_ID, ROLE_STAFF_ID}
)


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
    voice_ai_model: str = DEFAULT_VOICE_AI_MODEL
    voice_ai_fallback_model: str = DEFAULT_VOICE_AI_FALLBACK_MODEL
    gemini_keys_file: Path = field(default_factory=lambda: Path(DEFAULT_GEMINI_KEYS_FILE))
    bug_report_fallback_channel_id: int = BUG_REPORT_FALLBACK_CHANNEL_ID
    level_up_channel_id: int = DEFAULT_LEVEL_UP_CHANNEL_ID
    loan_reminder_channel_id: int = DEFAULT_LOAN_REMINDER_CHANNEL_ID
    sepay_bank_code: str = ""
    sepay_account_number: str = ""
    sepay_account_name: str = ""
    donate_role_id: int = DEFAULT_DONATE_ROLE_ID
    donate_thank_channel_id: int = DEFAULT_DONATE_THANK_CHANNEL_ID
    donate_min_amount_vnd: int = DEFAULT_DONATE_MIN_AMOUNT_VND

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
        fallback_ch_raw = os.getenv("BUG_REPORT_FALLBACK_CHANNEL_ID", "").strip()
        fallback_ch_id = (
            int(fallback_ch_raw)
            if fallback_ch_raw.isdigit() and int(fallback_ch_raw) > 0
            else BUG_REPORT_FALLBACK_CHANNEL_ID
        )
        level_up_ch_raw = os.getenv("LEVEL_UP_CHANNEL_ID", "").strip()
        level_up_ch_id = (
            int(level_up_ch_raw)
            if level_up_ch_raw.isdigit() and int(level_up_ch_raw) > 0
            else DEFAULT_LEVEL_UP_CHANNEL_ID
        )
        loan_rem_ch_raw = os.getenv("LOAN_REMINDER_CHANNEL_ID", "").strip()
        loan_rem_ch_id = (
            int(loan_rem_ch_raw)
            if loan_rem_ch_raw.isdigit() and int(loan_rem_ch_raw) > 0
            else DEFAULT_LOAN_REMINDER_CHANNEL_ID
        )
        donate_role_raw = os.getenv("DONATE_ROLE_ID", "").strip()
        donate_role_id = (
            int(donate_role_raw)
            if donate_role_raw.isdigit() and int(donate_role_raw) > 0
            else DEFAULT_DONATE_ROLE_ID
        )
        donate_ch_raw = os.getenv("DONATE_THANK_CHANNEL_ID", "").strip()
        donate_thank_ch_id = (
            int(donate_ch_raw)
            if donate_ch_raw.isdigit() and int(donate_ch_raw) > 0
            else DEFAULT_DONATE_THANK_CHANNEL_ID
        )
        donate_min_raw = os.getenv("DONATE_MIN_AMOUNT_VND", "").strip()
        donate_min_amount = (
            int(donate_min_raw)
            if donate_min_raw.isdigit()
            else DEFAULT_DONATE_MIN_AMOUNT_VND
        )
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
            os.getenv("VOICE_AI_MODEL", "").strip() or DEFAULT_VOICE_AI_MODEL,
            os.getenv("VOICE_AI_FALLBACK_MODEL", "").strip()
            or DEFAULT_VOICE_AI_FALLBACK_MODEL,
            Path(os.getenv("GEMINI_KEYS_FILE", "").strip() or DEFAULT_GEMINI_KEYS_FILE),
            fallback_ch_id,
            level_up_ch_id,
            loan_rem_ch_id,
            os.getenv("SEPAY_BANK_CODE", "").strip(),
            os.getenv("SEPAY_ACCOUNT_NUMBER", "").strip(),
            os.getenv("SEPAY_ACCOUNT_NAME", "").strip(),
            donate_role_id,
            donate_thank_ch_id,
            donate_min_amount,
        )
