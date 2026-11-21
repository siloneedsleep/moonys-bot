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
_VALID_THUMBNAIL_MODES = frozenset({"user", "server", "none"})


def built_in_giveaway_presets() -> dict[str, GiveawayTemplateConfig]:
    return {
        "default": GiveawayTemplateConfig(),
        "nitro": GiveawayTemplateConfig(
            outside_text_active="🚀 **NITRO BOOST GIVEAWAY** 🚀",
            outside_text_ended="💎 **NITRO GIVEAWAY ĐÃ KẾT THÚC** 💎",
            embed_color="#FF73FA",
            title_active="💎 Quà tặng Nitro Boost 💎",
            title_ended="💎 Nitro Giveaway đã kết thúc 💎",
            prize_template="✨ **{prize}** ✨",
            host_line="💜 **Tài trợ bởi:** {host}",
            ends_line="⏳ **Kết thúc:** {time}",
            entrants_line="🎟️ **Người tham gia:** {count}",
            winners_line="🏆 **Người trúng Nitro:** {winners}",
            requirements_line="📌 **Điều kiện:** {req}",
            footer_template="💎 Nitro Boost • {winners_count} giải thưởng",
            join_button_emoji="💎",
            join_button_label="Nhận vé Nitro",
            list_button_emoji="📋",
            list_button_label="Danh sách",
            customized=True,
        ),
        "mooncoin": GiveawayTemplateConfig(
            outside_text_active="🪙 **SỰ KIỆN PHÁT MOONCOIN** 🪙",
            outside_text_ended="🌕 **SỰ KIỆN MOONCOIN ĐÃ KẾT THÚC** 🌕",
            embed_color="#F5C542",
            title_active="🌕 Kho Báu MoonCoin 🌕",
            title_ended="🌕 Sự kiện MoonCoin đã kết thúc 🌕",
            prize_template="💰 **{prize}** 💰",
            host_line="👑 **Tổ chức bởi:** {host}",
            ends_line="⏰ **Kết thúc:** {time}",
            entrants_line="🪙 **Người tham gia:** {count}",
            winners_line="🎉 **Chủ nhân giải thưởng:** {winners}",
            requirements_line="🔹 **Điều kiện:** {req}",
            footer_template="🪙 MoonCoin Event • {winners_count} người thắng",
            join_button_emoji="🪙",
            join_button_label="Tham gia ngay",
            list_button_emoji="📋",
            list_button_label="Danh sách",
            customized=True,
        ),
    }


def _coerce_giveaway_template(raw: Any) -> GiveawayTemplateConfig:
    if isinstance(raw, GiveawayTemplateConfig):
        return raw
    if isinstance(raw, dict):
        cleaned = {k: v for k, v in raw.items() if k in _TEMPLATE_FIELDS}
        return GiveawayTemplateConfig(**cleaned)
    return GiveawayTemplateConfig()


@dataclass(slots=True)
class GreeterConfig:
    welcome_1_enabled: bool = False
    welcome_1_channel_id: int | None = None
    welcome_1_use_embed: bool = True
    welcome_1_outside_text: str = "Chào mừng {user} đã đến với **{server}**! 🎉"
    welcome_1_title: str = "✨ CHÀO MỪNG THÀNH VIÊN MỚI ✨"
    welcome_1_description: str = (
        "Xin chào {user}, chào mừng bạn đến với **{server}**!\n"
        "• Bạn là thành viên thứ **#{member_count}** của cộng đồng.\n"
        "• Đừng quên đọc kỹ nội quy và nhận role trước khi trò chuyện nhé!"
    )
    welcome_1_color: str = "#C8B6FF"
    welcome_1_banner_url: str | None = None
    welcome_1_thumbnail_mode: str = "user"
    welcome_1_footer: str = "{server} • Chúc bạn có những phút giây vui vẻ!"

    welcome_2_enabled: bool = False
    welcome_2_channel_id: int | None = None
    welcome_2_use_embed: bool = False
    welcome_2_outside_text: str = (
        "👋 Mọi người ra chào đón thành viên mới {user} nào! "
        "(Thành viên thứ **#{member_count}**)"
    )
    welcome_2_title: str = "👋 THÀNH VIÊN MỚI GIA NHẬP"
    welcome_2_description: str = "Chào {user}, mọi người cùng làm quen với bạn mới nhé!"
    welcome_2_color: str = "#C8B6FF"
    welcome_2_banner_url: str | None = None
    welcome_2_thumbnail_mode: str = "user"

    auto_role_ids: list[int] = field(default_factory=list)

    goodbye_enabled: bool = False
    goodbye_channel_id: int | None = None
    goodbye_use_embed: bool = True
    goodbye_outside_text: str = "👋 **{username}** vừa rời khỏi **{server}**."
    goodbye_title: str = "🍂 TẠM BIỆT THÀNH VIÊN"
    goodbye_description: str = (
        "**{username}** (`{user_id}`) đã rời khỏi **{server}**.\n"
        "• Thời gian gắn bó: {joined_relative}\n"
        "• Thành viên hiện tại: **{member_count}**"
    )
    goodbye_color: str = "#FF8FA3"
    goodbye_banner_url: str | None = None
    goodbye_thumbnail_mode: str = "user"

    def __post_init__(self) -> None:
        self.auto_role_ids = list(dict.fromkeys(int(rid) for rid in self.auto_role_ids))
        for field_name in (
            "welcome_1_channel_id",
            "welcome_2_channel_id",
            "goodbye_channel_id",
        ):
            raw_id = getattr(self, field_name)
            setattr(self, field_name, int(raw_id) if raw_id else None)
        for field_name in (
            "welcome_1_thumbnail_mode",
            "welcome_2_thumbnail_mode",
            "goodbye_thumbnail_mode",
        ):
            raw_mode = str(getattr(self, field_name) or "user").strip().lower()
            setattr(
                self,
                field_name,
                raw_mode if raw_mode in _VALID_THUMBNAIL_MODES else "user",
            )
        for field_name in (
            "welcome_1_banner_url",
            "welcome_2_banner_url",
            "goodbye_banner_url",
        ):
            raw_url = getattr(self, field_name)
            cleaned = str(raw_url).strip() if raw_url else ""
            setattr(self, field_name, cleaned or None)


_GREETER_FIELDS = frozenset(f.name for f in fields(GreeterConfig))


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
    giveaway_presets: dict[str, GiveawayTemplateConfig] = field(default_factory=dict)
    active_giveaway_preset: str = "default"
    greeter: GreeterConfig = field(default_factory=GreeterConfig)
    voice_stay_enabled: bool = False
    voice_stay_channel_id: int | None = None
    voice_stay_mute: bool = True
    voice_stay_deaf: bool = True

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
        self.giveaway_template = _coerce_giveaway_template(self.giveaway_template)
        raw_presets = (
            self.giveaway_presets if isinstance(self.giveaway_presets, dict) else {}
        )
        if not raw_presets:
            presets = built_in_giveaway_presets()
            if self.giveaway_template.customized:
                presets["default"] = self.giveaway_template
            self.giveaway_presets = presets
        else:
            coerced: dict[str, GiveawayTemplateConfig] = {}
            for key, val in raw_presets.items():
                name = str(key).strip().lower()
                if name:
                    coerced[name] = _coerce_giveaway_template(val)
            if "default" not in coerced:
                coerced["default"] = self.giveaway_template
            self.giveaway_presets = coerced
        active = str(self.active_giveaway_preset or "default").strip().lower()
        self.active_giveaway_preset = (
            active if active in self.giveaway_presets else "default"
        )
        if isinstance(self.greeter, dict):
            cleaned_greeter = {
                k: v for k, v in self.greeter.items() if k in _GREETER_FIELDS
            }
            self.greeter = GreeterConfig(**cleaned_greeter)
        elif self.greeter is None:
            self.greeter = GreeterConfig()
        self.voice_stay_enabled = bool(self.voice_stay_enabled)
        self.voice_stay_channel_id = (
            int(self.voice_stay_channel_id) if self.voice_stay_channel_id else None
        )
        self.voice_stay_mute = bool(self.voice_stay_mute)
        self.voice_stay_deaf = bool(self.voice_stay_deaf)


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
    template_name: str = ""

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


@dataclass(slots=True)
class UserAFKData(Record):
    bucket: ClassVar[str] = "afk"
    user_id: int = 0
    reason: str = "Đang bận việc cá nhân"
    since_ts: int = 0
    mentions: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.id == 0 and self.user_id:
            self.id = int(self.user_id)
        elif self.user_id == 0 and self.id:
            self.user_id = int(self.id)
        self.reason = str(self.reason or "Đang bận việc cá nhân").strip()[:200]
        self.since_ts = int(self.since_ts or 0)
        if not isinstance(self.mentions, list):
            self.mentions = []


@dataclass(slots=True)
class UserWarning:
    warn_id: str
    moderator_id: int
    reason: str
    created_at: int


_WARNING_FIELDS = frozenset(f.name for f in fields(UserWarning))


@dataclass(slots=True)
class UserWarningsRecord(Record):
    bucket: ClassVar[str] = "warnings"
    warnings: list[UserWarning] = field(default_factory=list)

    def __post_init__(self) -> None:
        coerced: list[UserWarning] = []
        for entry in self.warnings or []:
            if isinstance(entry, UserWarning):
                coerced.append(entry)
            elif isinstance(entry, dict):
                cleaned = {k: v for k, v in entry.items() if k in _WARNING_FIELDS}
                if len(cleaned) == len(_WARNING_FIELDS):
                    coerced.append(UserWarning(**cleaned))
        self.warnings = coerced
