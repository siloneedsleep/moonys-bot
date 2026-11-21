from dataclasses import dataclass, field, fields
from typing import Any, ClassVar, Literal

from bot.utils.i18n import DEFAULT_LANGUAGE, normalize_lang


@dataclass(slots=True)
class GiveawayTemplateConfig:
    outside_text_active: str = "🎉 **Giveaway đang diễn ra** 🎉"
    outside_text_ended: str = "🎊 **Giveaway đã kết thúc** 🎊"
    embed_color: str = "#6762D4"
    title_active: str = "✨ Giveaway bắt đầu ✨"
    title_ended: str = "✨ Giveaway đã kết thúc ✨"
    prize_template: str = "**{prize}**"
    host_line: str = "🔹 **Tổ chức bởi:** {host}"
    ends_line: str = "🔹 **Kết thúc:** {time}"
    ended_status_text: str = "`Đã kết thúc`"
    entrants_line: str = "🔹 **Người tham gia:** {count}"
    winners_line: str = "🔹 **Người chiến thắng:** {winners}"
    requirements_line: str = "🔹 **Điều kiện:** {req}"
    banner_url: str | None = None
    thumbnail_url: str | None = None
    footer_template: str = "Ꮺ ָ࣪ ˖ {winners_count} người thắng"
    footer_icon_url: str | None = None
    join_button_emoji: str | None = "🎉"
    join_button_label: str = "Tham gia"
    list_button_emoji: str | None = "📋"
    list_button_label: str = "Danh sách"
    customized: bool = False


_TEMPLATE_FIELDS = frozenset(f.name for f in fields(GiveawayTemplateConfig))


@dataclass(slots=True)
class Record:
    bucket: ClassVar[str]
    guild_id: int
    id: int = 0

    @property
    def rank(self) -> int:
        return 0


@dataclass(slots=True)
class GuildConfig(Record):
    bucket: ClassVar[str] = "config"
    trap: int = 0
    trap_warning: int = 0
    logs: int = 0
    alerts: int = 0
    room: int = 0
    quarantine_role: int = 0
    staff_roles: list[int] = field(default_factory=list)
    trusted_roles: list[int] = field(default_factory=list)
    whitelisted_user_ids: list[int] = field(default_factory=list)
    trusted_bot_ids: list[int] = field(default_factory=list)
    event_manager_role_ids: list[int] = field(default_factory=list)
    event_manager_user_ids: list[int] = field(default_factory=list)
    anti_nuke_punishment: Literal["strip", "ban"] = "strip"
    channels: list[int] = field(default_factory=list)
    mode: Literal["BLACKLIST", "WHITELIST"] = "BLACKLIST"
    economy: bool = True
    marriage: bool = True
    join_limit: int = 5
    join_window: int = 10
    age_days: int = 7
    nuke_limit: int = 3
    language: str = DEFAULT_LANGUAGE
    giveaway_banner_url: str | None = None
    giveaway_thumbnail_url: str | None = None
    giveaway_header_emoji: str = "🎉"
    giveaway_bullet_emoji: str = "🔹"
    giveaway_template: GiveawayTemplateConfig = field(
        default_factory=GiveawayTemplateConfig
    )

    def __post_init__(self) -> None:
        self.language = normalize_lang(self.language)
        self.anti_nuke_punishment = (
            "ban"
            if str(self.anti_nuke_punishment).strip().lower() == "ban"
            else "strip"
        )
        self.whitelisted_user_ids = list(
            dict.fromkeys(int(uid) for uid in self.whitelisted_user_ids)
        )
        self.trusted_bot_ids = list(
            dict.fromkeys(int(uid) for uid in self.trusted_bot_ids)
        )
        self.event_manager_role_ids = list(
            dict.fromkeys(int(rid) for rid in self.event_manager_role_ids)
        )
        self.event_manager_user_ids = list(
            dict.fromkeys(int(uid) for uid in self.event_manager_user_ids)
        )
        if isinstance(self.giveaway_template, dict):
            cleaned = {
                k: v for k, v in self.giveaway_template.items() if k in _TEMPLATE_FIELDS
            }
            self.giveaway_template = GiveawayTemplateConfig(**cleaned)
        elif self.giveaway_template is None:
            self.giveaway_template = GiveawayTemplateConfig()


@dataclass(slots=True)
class UserEconomy(Record):
    bucket: ClassVar[str] = "wallet"
    balance: int = 0
    inventory: dict[str, int] = field(default_factory=dict)
    timers: dict[str, int] = field(default_factory=dict)
    streak: int = 0
    jobs: int = 0
    couple: int = 0
    color_role: int = 0

    @property
    def rank(self) -> int:
        return self.balance


@dataclass(slots=True)
class CoupleData(Record):
    bucket: ClassVar[str] = "couple"
    partners: list[int] = field(default_factory=list)
    married_at: int = 0
    love_points: int = 0
    last_love: int = -1
    streak: int = 0
    bank: int = 0
    tier: int = 0

    @property
    def rank(self) -> int:
        return self.love_points


@dataclass(slots=True)
class LockdownSnapshot(Record):
    bucket: ClassVar[str] = "panic"
    incident: int = 0
    permissions: int = 0
    verification: int = 0
    invites_disabled: bool = False
    channels: dict[str, dict[str, int | bool]] = field(default_factory=dict)
    reason: str = ""
    phase: str = "locking"
    announced: bool = False


@dataclass(slots=True)
class Case(Record):
    bucket: ClassVar[str] = "case"
    roles: list[int] = field(default_factory=list)
    quarantine_role: int = 0
    room: int = 0
    thread: int = 0
    panel: int = 0
    reason: str = ""
    phase: str = "opening"
    decided_by: int = 0


@dataclass(slots=True)
class Appeal(Record):
    bucket: ClassVar[str] = "appeal"
    incident: int = 0
    expires: int = 0
    submitted: bool = False


@dataclass(slots=True)
class GiveawayData(Record):
    bucket: ClassVar[str] = "giveaway"
    channel_id: int = 0
    host_id: int = 0
    prize: str = ""
    winners_count: int = 1
    ends_at: int = 0
    created_at: int = 0
    required_role: int = 0
    min_account_days: int = 0
    min_server_days: int = 0
    entry_cost_mooncoin: int = 0
    bonus_role: int = 0
    bonus_multiplier: int = 1
    auto_coin_payout: int = 0
    banner_url: str | None = None
    thumbnail_url: str | None = None
    entrants: dict[str, int] = field(default_factory=dict)
    winners: list[int] = field(default_factory=list)
    status: str = "active"
    paid_out: bool = False

    @property
    def rank(self) -> int:
        # Active giveaways store ends_at in score so the scheduler fetches due records in one indexed query.
        return self.ends_at if self.status == "active" else 0


_VALID_PRESENCE_STATUSES = frozenset({"online", "idle", "dnd", "invisible"})
_VALID_ACTIVITY_TYPES = frozenset(
    {"custom", "playing", "listening", "watching", "competing", "streaming", "none"}
)


@dataclass(slots=True)
class BotPresenceConfig(Record):
    bucket: ClassVar[str] = "bot_presence"
    status: str = "online"
    activity_type: str = "custom"
    activity_text: str = ""
    stream_url: str | None = None
    rotate_enabled: bool = False
    rotate_list: list[str] = field(default_factory=list)
    rotate_interval: int = 30

    def __post_init__(self) -> None:
        raw_status = str(self.status or "online").strip().lower()
        self.status = raw_status if raw_status in _VALID_PRESENCE_STATUSES else "online"
        raw_type = str(self.activity_type or "custom").strip().lower()
        self.activity_type = raw_type if raw_type in _VALID_ACTIVITY_TYPES else "custom"
        self.activity_text = str(self.activity_text or "").strip()[:128]
        cleaned_url = (self.stream_url or "").strip()
        self.stream_url = cleaned_url or None


@dataclass(slots=True)
class ServerBackupSnapshot(Record):
    bucket: ClassVar[str] = "backup"
    created_at: int = 0
    guild_name: str = ""
    roles: list[dict[str, Any]] = field(default_factory=list)
    categories: list[dict[str, Any]] = field(default_factory=list)
    channels: list[dict[str, Any]] = field(default_factory=list)
