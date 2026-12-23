import hashlib
import re
import secrets
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any, ClassVar, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot.config import DEFAULT_LEVEL_UP_CHANNEL_ID
from bot.utils.i18n import DEFAULT_LANGUAGE, normalize_lang

REDEEM_CODE_RE = re.compile(r"^[A-Z0-9_-]{3,32}$")
INFINITE_RANK_SCORE = 1 << 60
DEFAULT_VOICE_STAY_GUILD_ID = 1516046884609720350
DEFAULT_VOICE_STAY_CHANNEL_ID = 1574379625646133370


def normalize_redeem_code(raw: str) -> str:
    return str(raw or "").strip().upper()


def redeem_code_key(code: str) -> int:
    normalized = normalize_redeem_code(code)
    digest = hashlib.sha256(normalized.encode("utf-8")).digest()
    val = int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF
    return val or 1


def loan_record_key(loan_id: str) -> int:
    cleaned = str(loan_id or "").strip().lower()
    if 1 <= len(cleaned) <= 10 and all(ch in "0123456789abcdef" for ch in cleaned):
        parsed = int(cleaned, 16)
        if parsed > 0:
            return parsed
    digest = hashlib.sha256(cleaned.encode("utf-8")).digest()
    val = int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF_FFFF_FFFF
    return val or 1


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
        "winter": GiveawayTemplateConfig(
            outside_text_active="❄️ **WINTER GIVEAWAY** ❄️",
            outside_text_ended="☃️ **WINTER GIVEAWAY ĐÃ KẾT THÚC** ☃️",
            embed_color="#74C0FC",
            title_active="❄️ WINTER GIVEAWAY ❄️",
            title_ended="❄️ Winter Giveaway đã kết thúc ❄️",
            prize_template="🎁 **{prize}** 🎁",
            host_line="❅ **Tổ chức bởi:** {host}",
            ends_line="❅ **Kết thúc:** {time}",
            entrants_line="❅ **Người tham gia:** {count}",
            winners_line="❅ **Người chiến thắng:** {winners}",
            requirements_line="❅ **Điều kiện:** {req}",
            footer_template="❄️ Winter Wonderland • {winners_count} người thắng",
            join_button_emoji="❄️",
            join_button_label="Tham gia ngay",
            list_button_emoji="📋",
            list_button_label="Danh sách",
            customized=True,
        ),
        "tet": GiveawayTemplateConfig(
            outside_text_active="🧧 **TẾT GIVEAWAY 2027** 🧧",
            outside_text_ended="🌸 **TẾT GIVEAWAY 2027 ĐÃ KẾT THÚC** 🌸",
            embed_color="#D92B2B",
            title_active="🧧 TẾT GIVEAWAY 2027 🧧",
            title_ended="🧧 Tết Giveaway 2027 đã kết thúc 🧧",
            prize_template="🌸 **{prize}** 🌸",
            host_line="🏮 **Tổ chức bởi:** {host}",
            ends_line="🏮 **Kết thúc:** {time}",
            entrants_line="🏮 **Người tham gia:** {count}",
            winners_line="🏮 **Chủ nhân lộc xuân:** {winners}",
            requirements_line="🏮 **Điều kiện:** {req}",
            footer_template="🧧 Xuân Đinh Mùi 2027 • {winners_count} người thắng",
            join_button_emoji="🧧",
            join_button_label="Nhận Lộc Xuân",
            list_button_emoji="🏮",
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
class BirthdayConfig:
    enabled: bool = True
    channel_id: int | None = None
    birthday_role_id: int | None = None
    reward_mooncoin: int = 5000
    timezone: str = "Asia/Ho_Chi_Minh"
    announce_hour: int = 0
    ping_everyone: bool = False
    outside_text: str = "🎂 Chúc mừng sinh nhật {user}!"
    embed_title: str = "🎉 HAPPY BIRTHDAY {username}!"
    embed_description: str = (
        "Chúc {user} bước sang tuổi mới thật nhiều sức khỏe, niềm vui và may mắn "
        "tại **{server}**! {age_text}\n\n"
        "🎁 **Quà sinh nhật từ Moonys:** `+{reward}` MoonCoin"
    )
    embed_color: str = "#FFB7C5"
    embed_banner_url: str | None = None

    def __post_init__(self) -> None:
        self.enabled = bool(self.enabled)
        self.channel_id = int(self.channel_id) if self.channel_id else None
        self.birthday_role_id = (
            int(self.birthday_role_id) if self.birthday_role_id else None
        )
        try:
            reward = int(self.reward_mooncoin)
        except (TypeError, ValueError):
            reward = 5000
        self.reward_mooncoin = max(0, min(reward, 100_000_000_000))
        self.timezone = (
            str(self.timezone or "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
        )
        try:
            hour = int(self.announce_hour)
        except (TypeError, ValueError):
            hour = 0
        self.announce_hour = max(0, min(hour, 23))
        self.ping_everyone = bool(self.ping_everyone)
        self.outside_text = str(self.outside_text or "").strip()[:1500]
        self.embed_title = str(self.embed_title or "").strip()[:256]
        self.embed_description = str(self.embed_description or "").strip()[:3500]
        raw_color = str(self.embed_color or "#FFB7C5").strip()
        self.embed_color = raw_color or "#FFB7C5"
        raw_banner = str(self.embed_banner_url).strip() if self.embed_banner_url else ""
        self.embed_banner_url = raw_banner or None


_BIRTHDAY_CONFIG_FIELDS = frozenset(f.name for f in fields(BirthdayConfig))


@dataclass(slots=True)
class Record:
    bucket: ClassVar[str]
    guild_id: int
    id: int = 0

    @property
    def rank(self) -> int:
        return 0


@dataclass(slots=True)
class BoosterConfig(Record):
    bucket: ClassVar[str] = "booster_config"
    enabled: bool = False
    channel_id: int | None = None
    title: str = "💖 CẢM ƠN BOOSTER ĐÃ TIẾP SỨC CHO {server}!"
    description: str = "Cảm ơn {user} đã đồng hành và tiếp sức cho **{server}**! 💖"
    accent_color: int = 0xF47FFF
    banner_url: str | None = None
    thumbnail_mode: str = "member"
    reward_mooncoin: int = 0
    reward_xp: int = 0
    ping_booster: bool = True
    dm_thank_you: bool = False


@dataclass(slots=True)
class LevelingConfig(Record):
    bucket: ClassVar[str] = "leveling_config"
    enabled: bool = True
    xp_per_message_min: int = 15
    xp_per_message_max: int = 25
    message_cooldown_seconds: int = 60
    voice_xp_per_minute: int = 10
    chat_enabled: bool = True
    voice_enabled: bool = True
    booster_xp_multiplier: float = 1.5
    level_up_template: str = "🎉 Chúc mừng {user} đã thăng lên **Level {level}**!"
    level_up_channel_id: int | None = DEFAULT_LEVEL_UP_CHANNEL_ID
    announce_level_up: bool = True
    ignored_channel_ids: list[int] = field(default_factory=list)
    ignored_role_ids: list[int] = field(default_factory=list)
    role_rewards: dict[int, int] = field(default_factory=dict)
    stack_role_rewards: bool = True
    xp_multiplier_roles: dict[int, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.role_rewards = {int(level): int(role) for level, role in self.role_rewards.items()}
        self.xp_multiplier_roles = {int(role): float(multiplier) for role, multiplier in self.xp_multiplier_roles.items()}
        if self.level_up_channel_id is not None:
            parsed = int(self.level_up_channel_id)
            self.level_up_channel_id = parsed if parsed > 0 else DEFAULT_LEVEL_UP_CHANNEL_ID


@dataclass(slots=True)
class UserLevelData(Record):
    bucket: ClassVar[str] = "user_level_data"
    xp: int = 0
    level: int = 0
    infinite_exp: bool = False
    total_messages: int = 0
    voice_minutes: int = 0
    card_accent_hex: str = "#C8B6FF"
    card_bg_url: str | None = None
    last_message_at: float = 0
    last_voice_bucket: int = -1

    def __post_init__(self) -> None:
        self.infinite_exp = bool(self.infinite_exp)

    @property
    def rank(self) -> int:
        return INFINITE_RANK_SCORE if self.infinite_exp else max(0, self.xp)


@dataclass(slots=True)
class AuditLogConfig(Record):
    bucket: ClassVar[str] = "audit_log_config"
    enabled: bool = False
    master_log_channel_id: int | None = None
    message_log_channel_id: int | None = None
    member_log_channel_id: int | None = None
    voice_log_channel_id: int | None = None
    server_log_channel_id: int | None = None
    ignored_channel_ids: list[int] = field(default_factory=list)
    ignore_bots: bool = True


@dataclass(slots=True)
class NoteReminder:
    note_id: str
    user_id: int
    guild_id: int | None
    content: str
    trigger_at: float
    created_at: float
    status: str = "pending"
    claim_token: str = ""
    claim_until: float = 0


@dataclass(slots=True)
class UserNotes(Record):
    """Reminders are indexed per user; rank is the next due time globally."""

    bucket: ClassVar[str] = "user_notes"
    notes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def rank(self) -> int:
        due = [
            float(note.get("claim_until", 0)) if note.get("status") == "sending"
            else float(note.get("trigger_at", 0))
            for note in self.notes if note.get("status") in ("pending", "sending")
        ]
        return max(1, int(min(due))) if due else 0


@dataclass(slots=True)
class PickRoleEntry:
    role_id: int
    label: str = ""
    emoji: str = ""


@dataclass(slots=True)
class PickRolePanel(Record):
    bucket: ClassVar[str] = "pick_role_panel"
    channel_id: int = 0
    message_id: int = 0
    title: str = "Chọn vai trò"
    description: str = "Chọn vai trò bạn muốn nhận."
    accent_color: int = 0xC8B6FF
    thumbnail_url: str = ""
    banner_url: str = ""
    ui_style: str = "buttons"
    selection_mode: str = "multiple"
    required_role_id: int = 0
    entries: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class TicketCategoryItem:
    key: str
    label: str
    description: str = ""
    emoji: str | None = None
    button_style: str = "secondary"
    channel_prefix: str = "ticket"
    ping_role_ids: list[int] = field(default_factory=list)
    welcome_message: str = ""
    modal_question_1: str = "Tiêu đề / Tóm tắt vấn đề của bạn"
    modal_question_2: str = "Mô tả chi tiết (kèm ID, thời gian hoặc bằng chứng nếu có)"


def default_ticket_categories() -> list[TicketCategoryItem]:
    return [
        TicketCategoryItem("support", "Hỗ trợ chung", "Liên hệ đội ngũ hỗ trợ", "🛠️", channel_prefix="hotro"),
        TicketCategoryItem("report", "Báo cáo vi phạm / Scam", "Báo cáo vấn đề cần xử lý", "🚨", channel_prefix="baocao"),
        TicketCategoryItem("giveaway", "Nhận giải Giveaway / Sự kiện", "Hỗ trợ nhận giải", "🎉", channel_prefix="nhangiai"),
        TicketCategoryItem("partner", "Hợp tác / Khiếu nại", "Liên hệ hợp tác hoặc khiếu nại", "🤝", channel_prefix="hoptac"),
    ]


@dataclass(slots=True)
class TicketConfig(Record):
    bucket: ClassVar[str] = "ticket_config"
    enabled: bool = True
    category_id: int | None = None
    closed_category_id: int | None = None
    log_channel_id: int | None = None
    staff_role_ids: list[int] = field(default_factory=list)
    panel_channel_id: int | None = None
    panel_message_id: int | None = None
    panel_title: str = "🎫 TRUNG TÂM HỖ TRỢ MOONYS"
    panel_description: str = "Chọn đúng danh mục bên dưới để mở kênh hỗ trợ riêng tư với đội ngũ Staff. Vui lòng mô tả rõ vấn đề để được xử lý nhanh nhất!"
    panel_accent_color: int = 0xC8B6FF
    panel_thumbnail_url: str | None = "server"
    panel_banner_url: str | None = None
    panel_ui_style: str = "select"
    ticket_counter: int = 0
    max_open_per_user: int = 2
    auto_close_inactive_hours: int = 0
    blacklisted_user_ids: list[int] = field(default_factory=list)
    categories: list[TicketCategoryItem] = field(default_factory=default_ticket_categories)

    def __post_init__(self) -> None:
        self.categories = [TicketCategoryItem(**entry) if isinstance(entry, dict) else entry for entry in self.categories] or default_ticket_categories()


@dataclass(slots=True)
class TicketRecord(Record):
    bucket: ClassVar[str] = "ticket_record"
    ticket_number: int = 0
    channel_id: int = 0
    control_message_id: int | None = None
    opener_id: int = 0
    claimed_by_id: int | None = None
    category_key: str = ""
    subject: str = ""
    details: str = ""
    status: str = "open"
    added_user_ids: list[int] = field(default_factory=list)
    created_at: float = 0
    claimed_at: float | None = None
    closed_at: float | None = None
    closed_by_id: int | None = None
    close_reason: str | None = None
    rating: int | None = None
    rating_comment: str | None = None
    transcript_saved: bool = False

    @property
    def ticket_id(self) -> str:
        return f"{self.id:010x}"


@dataclass(slots=True)
class TempVoiceConfig(Record):
    bucket: ClassVar[str] = "temp_voice_config"
    enabled: bool = True
    hub_channel_id: int | None = None
    category_id: int | None = None
    default_name_template: str = "🔊 Phòng của {user}"
    default_user_limit: int = 0
    default_bitrate: int = 64000
    default_locked: bool = False
    default_hidden: bool = False
    max_rooms_per_guild: int = 25
    blacklisted_user_ids: list[int] = field(default_factory=list)


@dataclass(slots=True)
class TempVoiceRoom(Record):
    bucket: ClassVar[str] = "temp_voice_room"
    owner_id: int = 0
    control_message_id: int | None = None
    name: str = ""
    user_limit: int = 0
    bitrate: int = 64000
    locked: bool = False
    hidden: bool = False
    permitted_user_ids: list[int] = field(default_factory=list)
    blocked_user_ids: list[int] = field(default_factory=list)
    created_at: float = 0
    owner_left_at: float | None = None

    @property
    def channel_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return 1


@dataclass(slots=True)
class TempVoiceUserPreset(Record):
    bucket: ClassVar[str] = "temp_voice_preset"
    room_name: str | None = None
    user_limit: int = 0
    bitrate: int = 64000
    locked: bool = False
    hidden: bool = False
    trusted_user_ids: list[int] = field(default_factory=list)
    blocked_user_ids: list[int] = field(default_factory=list)

    @property
    def user_id(self) -> int:
        return self.id


@dataclass(slots=True)
class ConfessionConfig(Record):
    bucket: ClassVar[str] = "confession_config"
    enabled: bool = True
    public_channel_id: int | None = None
    review_channel_id: int | None = None
    staff_role_ids: list[int] = field(default_factory=list)
    panel_channel_id: int | None = None
    panel_message_id: int | None = None
    panel_title: str = "💌 HÒM THƯ CONFESSION ẨN DANH"
    panel_description: str = "Danh tính không hiển thị công khai; bot lưu ID để kiểm duyệt. Vui lòng tuân thủ nội quy và tránh chia sẻ thông tin riêng tư."
    panel_accent_color: int = 0xC8B6FF
    panel_thumbnail_url: str | None = "server"
    panel_banner_url: str | None = None
    counter: int = 0
    require_approval: bool = True
    allow_replies: bool = True
    allow_images: bool = True
    cooldown_seconds: int = 120
    min_account_days: int = 3
    banned_user_ids: list[int] = field(default_factory=list)
    blocked_words: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ConfessionEntry(Record):
    bucket: ClassVar[str] = "confession_entry"
    number: int | None = None
    author_id: int = 0
    author_hash: str = ""
    content: str = ""
    image_url: str | None = None
    status: str = "pending"
    public_message_id: int | None = None
    public_channel_id: int | None = None
    thread_id: int | None = None
    review_message_id: int | None = None
    review_channel_id: int | None = None
    reviewer_id: int | None = None
    reject_reason: str | None = None
    reply_count: int = 0
    reply_sequence: int = 0
    created_at: float = 0
    reviewed_at: float | None = None
    publishing: bool = False

    @property
    def confession_id(self) -> str:
        return f"{self.id:010x}"


@dataclass(slots=True)
class ConfessionReply(Record):
    bucket: ClassVar[str] = "confession_reply"
    confession_id: str = ""
    reply_number: int = 0
    author_id: int = 0
    author_hash: str = ""
    is_op: bool = False
    content: str = ""
    message_id: int | None = None
    created_at: float = 0

    @property
    def reply_id(self) -> str:
        return f"{self.id:010x}"


DEFAULT_BOT_LOCK_REASON = "Hệ thống đang bảo trì & nâng cấp tính năng mới"
DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID = 1576602259356262440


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
    join_limit: int = 8
    join_window: int = 15
    age_days: int = 7
    nuke_limit: int = 3
    anti_raid_enabled: bool = True
    anti_nuke_enabled: bool = True
    anti_scam_enabled: bool = True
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
    winter_preset_seeded: bool = False
    greeter: GreeterConfig = field(default_factory=GreeterConfig)
    birthday: BirthdayConfig = field(default_factory=BirthdayConfig)
    voice_stay_enabled: bool = False
    voice_stay_channel_id: int | None = None
    voice_stay_mute: bool = True
    voice_stay_deaf: bool = True
    verify_initialized: bool = False
    verify_member_role_id: int | None = None
    verify_channel_id: int | None = None
    verify_message_id: int | None = None
    verify_exempt_channel_ids: list[int] = field(default_factory=list)
    verify_mode: str = "button"
    verify_lock_new_channels: bool = True
    bot_commands_locked: bool = False
    bot_lock_reason: str = DEFAULT_BOT_LOCK_REASON
    bot_lock_notice_channel_id: int = DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
    web_locked: bool = False
    web_lock_reason: str = DEFAULT_BOT_LOCK_REASON
    web_locked_by: int | None = None
    web_locked_at: str | None = None
    gambling_max_bet: int = 100_000

    def __post_init__(self) -> None:
        self.language = normalize_lang(self.language)
        try:
            parsed_max_bet = int(self.gambling_max_bet)
        except (TypeError, ValueError):
            parsed_max_bet = 100_000
        self.gambling_max_bet = max(50, min(parsed_max_bet, 10_000_000))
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
            self.winter_preset_seeded = True
        else:
            coerced: dict[str, GiveawayTemplateConfig] = {}
            for key, val in raw_presets.items():
                name = str(key).strip().lower()
                if name:
                    coerced[name] = _coerce_giveaway_template(val)
            if "default" not in coerced:
                coerced["default"] = self.giveaway_template
            if not self.winter_preset_seeded:
                coerced.setdefault("winter", built_in_giveaway_presets()["winter"])
                self.winter_preset_seeded = True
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
        if isinstance(self.birthday, dict):
            cleaned_birthday = {
                k: v for k, v in self.birthday.items() if k in _BIRTHDAY_CONFIG_FIELDS
            }
            self.birthday = BirthdayConfig(**cleaned_birthday)
        elif self.birthday is None:
            self.birthday = BirthdayConfig()
        self.voice_stay_enabled = bool(self.voice_stay_enabled)
        self.voice_stay_channel_id = (
            int(self.voice_stay_channel_id) if self.voice_stay_channel_id else None
        )
        self.voice_stay_mute = bool(self.voice_stay_mute)
        self.voice_stay_deaf = bool(self.voice_stay_deaf)
        self.verify_initialized = bool(self.verify_initialized)
        self.verify_member_role_id = (
            int(self.verify_member_role_id) if self.verify_member_role_id else None
        )
        self.verify_channel_id = (
            int(self.verify_channel_id) if self.verify_channel_id else None
        )
        self.verify_message_id = (
            int(self.verify_message_id) if self.verify_message_id else None
        )
        self.verify_exempt_channel_ids = list(
            dict.fromkeys(int(cid) for cid in self.verify_exempt_channel_ids if cid)
        )
        mode = str(self.verify_mode or "button").strip().lower()
        self.verify_mode = "captcha" if mode == "captcha" else "button"
        self.verify_lock_new_channels = bool(self.verify_lock_new_channels)
        self.bot_commands_locked = bool(self.bot_commands_locked)
        self.bot_lock_reason = (
            str(self.bot_lock_reason or DEFAULT_BOT_LOCK_REASON).strip()[:500]
            or DEFAULT_BOT_LOCK_REASON
        )
        try:
            notice_cid = int(
                self.bot_lock_notice_channel_id or DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
            )
        except (TypeError, ValueError):
            notice_cid = DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
        self.bot_lock_notice_channel_id = (
            notice_cid if notice_cid > 0 else DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
        )
        self.web_locked = bool(self.web_locked)
        self.web_lock_reason = (
            str(self.web_lock_reason or DEFAULT_BOT_LOCK_REASON).strip()[:500]
            or DEFAULT_BOT_LOCK_REASON
        )
        try:
            self.web_locked_by = (
                int(self.web_locked_by) if self.web_locked_by else None
            )
        except (TypeError, ValueError):
            self.web_locked_by = None
        raw_web_locked_at = (
            str(self.web_locked_at).strip()[:64]
            if self.web_locked_at is not None
            else ""
        )
        self.web_locked_at = raw_web_locked_at or None

    @property
    def security_log_channel_id(self) -> int:
        return self.logs

    @property
    def staff_alerts_channel_id(self) -> int:
        return self.alerts

    @property
    def honeypot_channel_id(self) -> int:
        return self.trap

    @property
    def quarantine_channel_id(self) -> int:
        return self.room

    @property
    def quarantine_role_id(self) -> int:
        return self.quarantine_role


@dataclass(slots=True)
class VerifyChannelSnapshot(Record):
    bucket: ClassVar[str] = "verify_channel"
    role_id: int = 0
    everyone_view: bool | None = None
    member_view: bool | None = None


@dataclass(slots=True)
class BotSettings(Record):
    bucket: ClassVar[str] = "bot_settings"
    bot_admin_ids: list[int] = field(default_factory=list)
    deputy_owner_ids: list[int] = field(default_factory=list)
    owners_resigned: bool = False

    def __post_init__(self) -> None:
        self.bot_admin_ids = list(dict.fromkeys(int(x) for x in (self.bot_admin_ids or [])))
        self.deputy_owner_ids = list(
            dict.fromkeys(int(x) for x in (self.deputy_owner_ids or []))
        )
        self.owners_resigned = bool(self.owners_resigned)


@dataclass(slots=True)
class UserEconomy(Record):
    bucket: ClassVar[str] = "wallet"
    balance: int = 0
    wallet: int = 0
    infinite_balance: bool = False
    infinite_exp: bool = False
    bank: int = 0
    essence: int = 0
    lootboxes: int = 0
    weapon_crates: int = 0
    weapon_shards: int = 0
    xp: int = 0
    level: int = 1
    xp_day_vn: str = ""
    xp_today: int = 0
    chat_first_day_vn: str = ""
    xp_banned_until: int = 0
    last_xp_at: float = 0.0
    last_say_at: float = 0.0
    daily_day_vn: str = ""
    daily_streak: int = 0
    hunt_boxes_day_vn: str = ""
    hunt_boxes_today: int = 0
    battle_crates_day_vn: str = ""
    battle_crates_today: int = 0
    give_day_vn: str = ""
    give_sent_today: int = 0
    give_recv_today: int = 0
    cookies_received: int = 0
    cookie_sent_day_vn: str = ""
    work_xp: int = 0
    work_level: int = 1
    luck_points: int = 0
    game_token: str = ""
    cookies: int = 0
    quest_date: str = ""
    quests: list[str] = field(default_factory=list)
    activity: dict[str, int] = field(default_factory=dict)
    quest_claims: list[str] = field(default_factory=list)
    daily_given_amount: int = 0
    daily_received_amount: int = 0
    daily_limit_date: str = ""
    inventory: dict[str, int] = field(default_factory=dict)
    pending_drops: dict[str, dict[str, int]] = field(default_factory=dict)
    timers: dict[str, int] = field(default_factory=dict)
    streak: int = 0
    jobs: int = 0
    couple: int = 0
    color_role: int = 0

    def __post_init__(self) -> None:
        self.infinite_balance = bool(self.infinite_balance)
        self.infinite_exp = bool(self.infinite_exp)
        for signed_field in ("balance", "wallet"):
            sv = getattr(self, signed_field)
            try:
                sv_int = int(sv)
            except (TypeError, ValueError):
                sv_int = 0
            setattr(self, signed_field, sv_int)
        for f in (
            "bank",
            "essence",
            "lootboxes",
            "weapon_crates",
            "weapon_shards",
            "xp",
            "xp_today",
            "xp_banned_until",
            "work_xp",
            "daily_streak",
            "streak",
            "hunt_boxes_today",
            "battle_crates_today",
            "give_sent_today",
            "give_recv_today",
            "cookies_received",
            "cookies",
            "luck_points",
            "daily_given_amount",
            "daily_received_amount",
            "jobs",
        ):
            v = getattr(self, f)
            try:
                v = int(v)
            except (TypeError, ValueError):
                v = 0
            setattr(self, f, max(0, v))
        try:
            lvl = int(self.level)
        except (TypeError, ValueError):
            lvl = 1
        self.level = max(1, lvl)
        try:
            wlvl = int(self.work_level)
        except (TypeError, ValueError):
            wlvl = 1
        self.work_level = max(1, wlvl)
        try:
            self.last_xp_at = max(0.0, float(self.last_xp_at or 0.0))
        except (TypeError, ValueError):
            self.last_xp_at = 0.0
        try:
            self.last_say_at = max(0.0, float(self.last_say_at or 0.0))
        except (TypeError, ValueError):
            self.last_say_at = 0.0
        for sf in (
            "xp_day_vn",
            "chat_first_day_vn",
            "daily_day_vn",
            "hunt_boxes_day_vn",
            "battle_crates_day_vn",
            "give_day_vn",
            "cookie_sent_day_vn",
            "daily_limit_date",
            "quest_date",
            "game_token",
        ):
            setattr(self, sf, str(getattr(self, sf) or ""))

        if self.wallet == 0 and self.balance != 0:
            self.wallet = self.balance
        elif self.balance == 0 and self.wallet != 0:
            self.balance = self.wallet

        if self.daily_streak == 0 and self.streak:
            self.daily_streak = self.streak
        elif self.streak == 0 and self.daily_streak:
            self.streak = self.daily_streak

        if self.cookies_received == 0 and self.cookies:
            self.cookies_received = self.cookies
        elif self.cookies == 0 and self.cookies_received:
            self.cookies = self.cookies_received

        if not self.give_day_vn and self.daily_limit_date:
            self.give_day_vn = self.daily_limit_date
        elif not self.daily_limit_date and self.give_day_vn:
            self.daily_limit_date = self.give_day_vn

        if self.give_sent_today == 0 and self.daily_given_amount:
            self.give_sent_today = self.daily_given_amount
        elif self.daily_given_amount == 0 and self.give_sent_today:
            self.daily_given_amount = self.give_sent_today

        if self.give_recv_today == 0 and self.daily_received_amount:
            self.give_recv_today = self.daily_received_amount
        elif self.daily_received_amount == 0 and self.give_recv_today:
            self.daily_received_amount = self.give_recv_today

        cleaned_inv: dict[str, int] = {}
        for k, qty in (self.inventory or {}).items():
            try:
                iv = int(qty)
            except (TypeError, ValueError):
                continue
            if iv >= 0:
                cleaned_inv[str(k)] = iv
        self.inventory = cleaned_inv

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return INFINITE_RANK_SCORE if self.infinite_balance else self.wallet


_USER_ECONOMY_FIELDS = frozenset(f.name for f in fields(UserEconomy))


@dataclass(slots=True)
class CoupleData(Record):
    bucket: ClassVar[str] = "couple"
    partners: list[int] = field(default_factory=list)
    married_at: int = 0
    love_points: int = 0
    last_love: int = -1
    last_love_at: float = 0.0
    streak: int = 0
    bank: int = 0
    tier: int = 0
    ring: str = "ring"
    ring_customized: bool = False

    def __post_init__(self) -> None:
        raw_ring = str(self.ring or "ring").strip()
        if raw_ring in ("owner_bot", "👑 Nhẫn Owner BOT"):
            self.ring = "owner_bot"
        else:
            self.ring = raw_ring or "ring"
        self.ring_customized = bool(self.ring_customized)
        try:
            self.last_love_at = max(0.0, float(self.last_love_at or 0.0))
        except (TypeError, ValueError):
            self.last_love_at = 0.0

    @property
    def house_tier(self) -> int:
        return self.tier

    @property
    def love_streak(self) -> int:
        return self.streak

    @property
    def rank(self) -> int:
        return self.love_points


_COUPLE_FIELDS = frozenset(f.name for f in fields(CoupleData))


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
    ends_at: int = 0
    global_role_changed: bool = True


@dataclass(slots=True)
class QuarantineSnapshot(Record):
    bucket: ClassVar[str] = "case"
    roles: list[int] = field(default_factory=list)
    quarantine_role: int = 0
    room: int = 0
    thread: int = 0
    panel: int = 0
    reason: str = ""
    phase: str = "opening"
    decided_by: int = 0
    full_isolation: bool = False
    member_views: dict[str, bool | None] = field(default_factory=dict)


Case = QuarantineSnapshot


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


AutoResponderMatchMode = Literal["exact", "contains", "startswith", "regex"]
_VALID_AUTORESPONDER_MODES = frozenset({"exact", "contains", "startswith", "regex"})


@dataclass(slots=True)
class AutoResponderRule:
    rule_id: str
    guild_id: int
    trigger: str
    match_mode: AutoResponderMatchMode = "contains"
    response_text: str = ""
    use_embed: bool = False
    embed_title: str | None = None
    embed_color: str = "#C8B6FF"
    embed_image_url: str | None = None
    reply_to_message: bool = True
    delete_trigger: bool = False
    cooldown_seconds: int = 5
    allowed_channel_ids: list[int] = field(default_factory=list)
    enabled: bool = True

    def __post_init__(self) -> None:
        self.rule_id = str(self.rule_id).strip().lower()
        self.guild_id = int(self.guild_id)
        self.trigger = str(self.trigger or "").strip()
        raw_mode = str(self.match_mode or "contains").strip().lower()
        self.match_mode = (
            raw_mode  # type: ignore[assignment]
            if raw_mode in _VALID_AUTORESPONDER_MODES
            else "contains"
        )
        self.response_text = str(self.response_text or "")
        self.use_embed = bool(self.use_embed)
        raw_title = str(self.embed_title).strip() if self.embed_title else ""
        self.embed_title = raw_title[:256] or None
        raw_color = str(self.embed_color or "#C8B6FF").strip()
        self.embed_color = raw_color or "#C8B6FF"
        raw_img = str(self.embed_image_url).strip() if self.embed_image_url else ""
        self.embed_image_url = raw_img or None
        self.reply_to_message = bool(self.reply_to_message)
        self.delete_trigger = bool(self.delete_trigger)
        try:
            cooldown = int(self.cooldown_seconds)
        except (TypeError, ValueError):
            cooldown = 5
        self.cooldown_seconds = max(0, min(cooldown, 86400))
        self.allowed_channel_ids = list(
            dict.fromkeys(int(cid) for cid in (self.allowed_channel_ids or []) if cid)
        )
        self.enabled = bool(self.enabled)


_AUTORESPONDER_RULE_FIELDS = frozenset(f.name for f in fields(AutoResponderRule))


@dataclass(slots=True)
class AutoResponderStore(Record):
    bucket: ClassVar[str] = "autoresponder"
    rules: list[AutoResponderRule] = field(default_factory=list)

    def __post_init__(self) -> None:
        coerced: list[AutoResponderRule] = []
        for entry in self.rules or []:
            if isinstance(entry, AutoResponderRule):
                coerced.append(entry)
            elif isinstance(entry, dict):
                cleaned = {
                    k: v for k, v in entry.items() if k in _AUTORESPONDER_RULE_FIELDS
                }
                if {"rule_id", "guild_id", "trigger"}.issubset(cleaned):
                    coerced.append(AutoResponderRule(**cleaned))
        self.rules = coerced


@dataclass(slots=True)
class TrollRule:
    rule_id: str
    guild_id: int
    trigger: str
    match_mode: AutoResponderMatchMode = "contains"
    response_text: str = ""
    use_embed: bool = True
    embed_title: str | None = None
    embed_image_url: str | None = None
    delete_trigger: bool = False
    cooldown_seconds: int = 5
    enabled: bool = True
    target_user_id: int | None = None

    def __post_init__(self) -> None:
        self.rule_id = str(self.rule_id).strip().lower()
        self.guild_id = int(self.guild_id)
        self.trigger = str(self.trigger or "").strip()
        raw_mode = str(self.match_mode or "contains").strip().lower()
        self.match_mode = (
            raw_mode  # type: ignore[assignment]
            if raw_mode in _VALID_AUTORESPONDER_MODES
            else "contains"
        )
        self.response_text = str(self.response_text or "")
        self.use_embed = bool(self.use_embed)
        raw_title = str(self.embed_title).strip() if self.embed_title else ""
        self.embed_title = raw_title[:256] or None
        raw_img = str(self.embed_image_url).strip() if self.embed_image_url else ""
        self.embed_image_url = raw_img or None
        self.delete_trigger = bool(self.delete_trigger)
        try:
            cooldown = int(self.cooldown_seconds)
        except (TypeError, ValueError):
            cooldown = 5
        self.cooldown_seconds = max(0, min(cooldown, 86400))
        self.enabled = bool(self.enabled)
        try:
            parsed_target = int(self.target_user_id) if self.target_user_id else 0
        except (TypeError, ValueError):
            parsed_target = 0
        self.target_user_id = parsed_target if parsed_target > 0 else None


_TROLL_RULE_FIELDS = frozenset(f.name for f in fields(TrollRule))


@dataclass(slots=True)
class TrollRuleStore(Record):
    bucket: ClassVar[str] = "troll_rules"
    rules: list[TrollRule] = field(default_factory=list)

    def __post_init__(self) -> None:
        coerced: list[TrollRule] = []
        for entry in self.rules or []:
            if isinstance(entry, TrollRule):
                coerced.append(entry)
            elif isinstance(entry, dict):
                cleaned = {
                    k: v for k, v in entry.items() if k in _TROLL_RULE_FIELDS
                }
                if {"rule_id", "guild_id", "trigger"}.issubset(cleaned):
                    coerced.append(TrollRule(**cleaned))
        self.rules = coerced


_TROLL_RULE_STORE_FIELDS = frozenset(f.name for f in fields(TrollRuleStore))


@dataclass(slots=True)
class UserBirthday(Record):
    bucket: ClassVar[str] = "birthday"
    user_id: int = 0
    day: int = 1
    month: int = 1
    year: int | None = None
    last_celebrated_year: int | None = None
    active_birthday_role_until: int | None = None

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = self.user_id = int(self.user_id or self.id)
        self.day = int(self.day)
        self.month = int(self.month)
        self.year = int(self.year) if self.year else None
        self.last_celebrated_year = (
            int(self.last_celebrated_year) if self.last_celebrated_year else None
        )
        self.active_birthday_role_until = (
            int(self.active_birthday_role_until)
            if self.active_birthday_role_until
            else None
        )

    @property
    def rank(self) -> int:
        # Store active_birthday_role_until in score so expired birthday roles can be fetched via due().
        return int(self.active_birthday_role_until or 0)


_GUILD_CONFIG_FIELDS = frozenset(f.name for f in fields(GuildConfig))


@dataclass(slots=True)
class UserAnimal:
    guild_id: int
    user_id: int
    animal_id: str
    rarity: str
    count: int = 0
    locked: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        self.animal_id = str(self.animal_id).strip().lower()
        self.rarity = str(self.rarity).strip().lower()
        try:
            self.count = max(0, int(self.count))
        except (TypeError, ValueError):
            self.count = 0
        self.locked = bool(self.locked)


@dataclass(slots=True)
class UserInventoryItem:
    guild_id: int
    user_id: int
    item_id: str
    quantity: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        self.item_id = str(self.item_id).strip().lower()
        try:
            self.quantity = max(0, int(self.quantity))
        except (TypeError, ValueError):
            self.quantity = 0
        if not isinstance(self.metadata, dict):
            self.metadata = {}


@dataclass(slots=True)
class HuntbotState(Record):
    bucket: ClassVar[str] = "huntbot_state"
    efficiency: int = 0
    duration: int = 0
    cost: int = 0
    gain: int = 0
    experience: int = 0
    radar: int = 0
    run_started_at: int = 0
    run_ends_at: int = 0
    run_animals: int = 0
    run_cost_paid: int = 0
    run_seed: int = 0

    def __post_init__(self) -> None:
        self.efficiency = min(max(0, int(self.efficiency or 0)), 215)
        self.duration = min(max(0, int(self.duration or 0)), 235)
        self.cost = min(max(0, int(self.cost or 0)), 5)
        self.gain = min(max(0, int(self.gain or 0)), 200)
        self.experience = min(max(0, int(self.experience or 0)), 200)
        self.radar = min(max(0, int(self.radar or 0)), 999)
        for f in ("run_started_at", "run_ends_at", "run_animals", "run_cost_paid", "run_seed"):
            try:
                setattr(self, f, max(0, int(getattr(self, f) or 0)))
            except (TypeError, ValueError):
                setattr(self, f, 0)

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return self.run_ends_at


@dataclass(slots=True)
class DailyQuestProgress(Record):
    bucket: ClassVar[str] = "daily_quest"
    day_vn: str = ""
    tasks: list[dict[str, Any]] = field(default_factory=list)
    checklist_flags: dict[str, bool] = field(
        default_factory=lambda: {
            "daily": False,
            "say": False,
            "hunt": False,
            "cookie": False,
            "quest": False,
        }
    )
    checklist_claimed: bool = False

    def __post_init__(self) -> None:
        self.day_vn = str(self.day_vn or "")
        if not isinstance(self.tasks, list):
            self.tasks = []
        raw_flags = self.checklist_flags if isinstance(self.checklist_flags, dict) else {}
        self.checklist_flags = {
            key: bool(raw_flags.get(key, False))
            for key in ("daily", "say", "hunt", "cookie", "quest")
        }
        self.checklist_claimed = bool(self.checklist_claimed)

    @property
    def user_id(self) -> int:
        return self.id


@dataclass(slots=True)
class EconomyLedger(Record):
    bucket: ClassVar[str] = "economy_ledger"
    user_id: int = 0
    delta: int = 0
    account: Literal["wallet", "bank"] = "wallet"
    reason: str = ""
    balance_after: int = 0
    ts: int = 0

    def __post_init__(self) -> None:
        self.user_id = int(self.user_id or 0)
        self.delta = int(self.delta or 0)
        self.account = "bank" if str(self.account) == "bank" else "wallet"
        self.reason = str(self.reason or "")[:120]
        self.balance_after = int(self.balance_after or 0)
        self.ts = max(0, int(self.ts or 0))

    @property
    def rank(self) -> int:
        return max(1, self.ts)


@dataclass(slots=True)
class LotteryPool(Record):
    bucket: ClassVar[str] = "lottery"
    round_id: int = 1
    entries: dict[str, int] = field(default_factory=dict)
    total_pool: int = 0
    closes: int = 0
    ends_at: int = 0
    drawn: bool = False
    last_winner: int = 0
    last_prize: int = 0

    def __post_init__(self) -> None:
        self.round_id = max(1, int(self.round_id or 1))
        self.closes = max(0, int(self.closes or 0))
        self.ends_at = max(0, int(self.ends_at or 0))
        if self.ends_at == 0 and self.closes > 0:
            self.ends_at = self.closes
        elif self.closes == 0 and self.ends_at > 0:
            self.closes = self.ends_at
        self.drawn = bool(self.drawn)
        self.last_winner = max(0, int(self.last_winner or 0))
        self.last_prize = max(0, int(self.last_prize or 0))
        cleaned: dict[str, int] = {}
        for uid, amount in (self.entries or {}).items():
            try:
                val = int(amount)
            except (TypeError, ValueError):
                continue
            if val > 0:
                cleaned[str(uid)] = val
        self.entries = cleaned
        self.total_pool = sum(cleaned.values())

    @property
    def rank(self) -> int:
        return self.closes if not self.drawn else 0


LotteryRound = LotteryPool


@dataclass(slots=True)
class UserZooData(Record):
    bucket: ClassVar[str] = "zoo"
    animals: dict[str, int] = field(default_factory=dict)
    locked_animals: list[str] = field(default_factory=list)
    caught_history: dict[str, int] = field(default_factory=dict)
    zoo_points: int = 0
    essence: int = 0
    lootboxes: int = 0
    weapon_crates: int = 0
    weapon_shards: int = 0
    weapons: dict[str, int] = field(default_factory=dict)
    equipped: dict[str, str] = field(default_factory=dict)
    next_weapon: int = 1
    team: list[str] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    pet_xp: dict[str, int] = field(default_factory=dict)
    autohunt_ready: int = 0
    autohunt_minutes: int = 0
    autohunt_seed: int = 0

    def __post_init__(self) -> None:
        cleaned_animals: dict[str, int] = {}
        for k, count in (self.animals or {}).items():
            try:
                iv = int(count)
            except (TypeError, ValueError):
                continue
            if iv >= 0:
                cleaned_animals[str(k)] = iv
        self.animals = cleaned_animals
        self.locked_animals = list(
            dict.fromkeys(str(k).strip().lower() for k in (self.locked_animals or []) if str(k).strip())
        )
        for f in ("zoo_points", "essence", "lootboxes", "weapon_crates", "weapon_shards"):
            try:
                setattr(self, f, max(0, int(getattr(self, f) or 0)))
            except (TypeError, ValueError):
                setattr(self, f, 0)

    @property
    def rank(self) -> int:
        return self.zoo_points


_LOTTERY_FIELDS = frozenset(f.name for f in fields(LotteryPool))
_ZOO_FIELDS = frozenset(f.name for f in fields(UserZooData))
_HUNTBOT_FIELDS = frozenset(f.name for f in fields(HuntbotState))
_QUEST_FIELDS = frozenset(f.name for f in fields(DailyQuestProgress))
_LEDGER_FIELDS = frozenset(f.name for f in fields(EconomyLedger))


@dataclass(slots=True)
class BossRaid(Record):
    bucket: ClassVar[str] = "boss"
    hp: int = 1000
    damage: dict[str, int] = field(default_factory=dict)
    round_id: int = 1


@dataclass(slots=True)
class ActionCounts(Record):
    bucket: ClassVar[str] = "action_counts"
    counts: dict[str, int] = field(default_factory=dict)
    ready: int = 0


@dataclass(slots=True)
class UpdateProgressRecord(Record):
    """A restart-safe update announcement and its scheduled completion."""

    bucket: ClassVar[str] = "update_progress"
    channel_id: int = 0
    message_id: int = 0
    creator_id: int = 0
    release_name: str = ""
    body_markdown: str = ""
    banner_url: str | None = None
    notify_role_id: int | None = None
    started_at: float = 0
    end_at: float = 0
    status: str = "running"
    render_pending: bool = False
    stopped_at: float | None = None

    @property
    def tracker_id(self) -> str:
        return f"{self.id:010x}"

    @property
    def rank(self) -> int:
        return max(1, int(self.end_at)) if self.status == "running" or self.render_pending else 0


@dataclass(slots=True)
class UpdateDraft(Record):
    """A restart-safe /update draft keyed by an 8-hex draft_id."""

    bucket: ClassVar[str] = "update_draft"
    draft_id: str = ""
    owner_id: int = 0
    version_title: str = ""
    raw_changes: str = ""
    notes: str = ""
    manual_body: str | None = None
    duration_seconds: int = 60
    target_channel_id: int | None = None
    ping_role_id: int | None = None
    banner_url: str | None = None
    created_at: float = 0.0

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        cleaned_id = str(self.draft_id or "").strip().lower()
        if len(cleaned_id) == 8 and all(ch in "0123456789abcdef" for ch in cleaned_id):
            self.draft_id = cleaned_id
            if not self.id:
                self.id = int(cleaned_id, 16)
        else:
            self.id = int(self.id or 0) & 0xFFFFFFFF
            self.draft_id = f"{self.id:08x}"
        self.owner_id = int(self.owner_id or 0)
        self.version_title = str(self.version_title or "")[:180]
        self.raw_changes = str(self.raw_changes or "")[:2600]
        self.notes = str(self.notes or "")[:1000]
        self.manual_body = (
            str(self.manual_body)[:2600] if self.manual_body is not None else None
        )
        self.duration_seconds = max(15, int(self.duration_seconds or 60))
        self.target_channel_id = (
            int(self.target_channel_id) if self.target_channel_id else None
        )
        self.ping_role_id = int(self.ping_role_id) if self.ping_role_id else None
        self.banner_url = str(self.banner_url) if self.banner_url else None
        self.created_at = float(self.created_at or 0.0)

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at))


_UPDATE_DRAFT_FIELDS = frozenset(f.name for f in fields(UpdateDraft))


@dataclass(slots=True)
class VotePollRecord(Record):
    """Votes retain voter IDs privately to enforce one ballot per member."""

    bucket: ClassVar[str] = "vote_poll"
    channel_id: int = 0
    message_id: int = 0
    creator_id: int = 0
    question: str = ""
    description: str = ""
    options: list[dict[str, str]] = field(default_factory=list)
    votes: dict[str, list[int]] = field(default_factory=dict)
    multiple: bool = False
    anonymous: bool = False
    banner_url: str | None = None
    created_at: float = 0
    end_at: float | None = None
    closed: bool = False
    render_pending: bool = False
    revision: int = 0

    @property
    def poll_id(self) -> str:
        return f"{self.id:010x}"

    @property
    def rank(self) -> int:
        if self.render_pending:
            return 1
        return max(1, int(self.end_at)) if not self.closed and self.end_at is not None else 0


VALID_VOICE_LISTEN_MODES: frozenset[str] = frozenset({"wake_only", "continuous", "tts_only"})
VALID_VOICE_NAMES: frozenset[str] = frozenset(
    {"vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural", "en-US-AriaNeural"}
)
VALID_VOICE_PERSONAS: frozenset[str] = frozenset({"friendly", "jarvis", "sarcastic"})
DEFAULT_WAKE_WORDS: tuple[str, ...] = ("moonys", "mú nì", "mu ni", "trợ lý")


@dataclass(slots=True)
class VoiceAIConfig(Record):
    bucket: ClassVar[str] = "voice_ai_config"
    listen_mode: str = "wake_only"
    voice_name: str = "vi-VN-HoaiMyNeural"
    persona: str = "friendly"
    auto_tts_enabled: bool = False
    transcript_log_enabled: bool = True
    wake_words: list[str] = field(default_factory=lambda: list(DEFAULT_WAKE_WORDS))

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        raw_mode = str(self.listen_mode or "wake_only").strip().lower()
        self.listen_mode = raw_mode if raw_mode in VALID_VOICE_LISTEN_MODES else "wake_only"
        raw_voice = str(self.voice_name or "vi-VN-HoaiMyNeural").strip()
        self.voice_name = (
            raw_voice if raw_voice in VALID_VOICE_NAMES else "vi-VN-HoaiMyNeural"
        )
        raw_persona = str(self.persona or "friendly").strip().lower()
        self.persona = raw_persona if raw_persona in VALID_VOICE_PERSONAS else "friendly"
        self.auto_tts_enabled = bool(self.auto_tts_enabled)
        self.transcript_log_enabled = bool(self.transcript_log_enabled)
        cleaned_words: list[str] = []
        if isinstance(self.wake_words, (list, tuple)):
            for item in self.wake_words:
                word = str(item or "").strip().lower()[:40]
                if word and word not in cleaned_words:
                    cleaned_words.append(word)
        self.wake_words = cleaned_words[:16] if cleaned_words else list(DEFAULT_WAKE_WORDS)


_VOICE_AI_CONFIG_FIELDS = frozenset(f.name for f in fields(VoiceAIConfig))


@dataclass(slots=True)
class WinterConfig(Record):
    bucket: ClassVar[str] = "winter_config"
    enabled: bool = True
    winter_theme_enabled: bool = True
    announcement_channel_id: int | None = None
    event_role_id: int | None = None
    snowman_snowflakes: int = 0
    snowman_level: int = 1
    season_closed: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.enabled = bool(self.enabled)
        self.winter_theme_enabled = bool(self.winter_theme_enabled)
        self.season_closed = bool(self.season_closed)
        self.announcement_channel_id = (
            int(self.announcement_channel_id)
            if self.announcement_channel_id
            else None
        )
        self.event_role_id = int(self.event_role_id) if self.event_role_id else None
        try:
            snowflakes = int(self.snowman_snowflakes or 0)
        except (TypeError, ValueError):
            snowflakes = 0
        self.snowman_snowflakes = max(0, snowflakes)
        try:
            level = int(self.snowman_level or 1)
        except (TypeError, ValueError):
            level = 1
        self.snowman_level = min(10, max(1, level))


@dataclass(slots=True)
class UserWinterData(Record):
    bucket: ClassVar[str] = "user_winter_data"
    snowflakes: int = 0
    snowflakes_donated: int = 0
    snowballs_thrown: int = 0
    snowballs_hit: int = 0
    snowballs_received: int = 0
    giftbox_streak: int = 0
    last_giftbox_at: float | None = None
    vip_frost_frame: bool = False
    winter_luck_charms: int = 0
    bought_event_role: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        for attr in (
            "snowflakes",
            "snowflakes_donated",
            "snowballs_thrown",
            "snowballs_hit",
            "snowballs_received",
            "giftbox_streak",
            "winter_luck_charms",
        ):
            try:
                val = int(getattr(self, attr) or 0)
            except (TypeError, ValueError):
                val = 0
            setattr(self, attr, max(0, val))
        self.vip_frost_frame = bool(self.vip_frost_frame)
        self.bought_event_role = bool(self.bought_event_role)
        if self.last_giftbox_at is not None:
            try:
                self.last_giftbox_at = float(self.last_giftbox_at)
            except (TypeError, ValueError):
                self.last_giftbox_at = None

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return max(0, (self.snowflakes_donated * 10_000) + self.snowballs_hit)


_WINTER_CONFIG_FIELDS = frozenset(f.name for f in fields(WinterConfig))
_USER_WINTER_FIELDS = frozenset(f.name for f in fields(UserWinterData))

VALID_BUG_REPORT_STATUSES: frozenset[str] = frozenset({"pending", "accepted", "rejected"})


@dataclass(slots=True)
class BugReport(Record):
    bucket: ClassVar[str] = "bug_report"
    report_id: str = ""
    guild_name: str = ""
    origin_channel_id: int = 0
    reporter_id: int = 0
    reporter_name: str = ""
    reporter_avatar_url: str | None = None
    target: str = ""
    description: str = ""
    screenshot_url: str | None = None
    status: str = "pending"
    owner_note: str | None = None
    created_at: float = 0.0
    resolved_at: float | None = None

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        raw_rid = str(self.report_id or "").strip().upper()
        hex_part = raw_rid.removeprefix("BUG-")
        if len(hex_part) == 6 and all(ch in "0123456789ABCDEF" for ch in hex_part):
            parsed_id = int(hex_part, 16)
            if not self.id:
                self.id = parsed_id
            self.report_id = f"BUG-{hex_part}"
        else:
            self.id = int(self.id or 0) & 0xFFFFFF
            self.report_id = f"BUG-{self.id:06X}"
        self.guild_name = str(self.guild_name or "")[:120]
        self.origin_channel_id = int(self.origin_channel_id or 0)
        self.reporter_id = int(self.reporter_id or 0)
        self.reporter_name = str(self.reporter_name or "")[:100]
        self.reporter_avatar_url = (
            str(self.reporter_avatar_url).strip() if self.reporter_avatar_url else None
        )
        self.target = str(self.target or "").strip()[:100]
        self.description = str(self.description or "").strip()[:1500]
        self.screenshot_url = (
            str(self.screenshot_url).strip() if self.screenshot_url else None
        )
        norm_status = str(self.status or "pending").strip().lower()
        self.status = (
            norm_status if norm_status in VALID_BUG_REPORT_STATUSES else "pending"
        )
        self.owner_note = (
            str(self.owner_note).strip()[:500]
            if self.owner_note is not None and str(self.owner_note).strip()
            else None
        )
        self.created_at = float(self.created_at or 0.0)
        if self.resolved_at is not None:
            try:
                self.resolved_at = float(self.resolved_at)
            except (TypeError, ValueError):
                self.resolved_at = None

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at))


_BUG_REPORT_FIELDS = frozenset(f.name for f in fields(BugReport))


@dataclass(slots=True)
class SecretSantaConfig(Record):
    bucket: ClassVar[str] = "secret_santa_config"
    drawn: bool = False
    drawn_at: float | None = None
    round_id: int = 1

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.drawn = bool(self.drawn)
        self.round_id = max(1, int(self.round_id or 1))
        if self.drawn_at is not None:
            try:
                self.drawn_at = float(self.drawn_at)
            except (TypeError, ValueError):
                self.drawn_at = None


@dataclass(slots=True)
class SecretSantaEntry(Record):
    bucket: ClassVar[str] = "secret_santa_entry"
    wish_note: str = ""
    gift_amount: int = 0
    matched_receiver_id: int | None = None
    delivered: bool = False
    created_at: float = 0.0

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.wish_note = str(self.wish_note or "").strip()[:300]
        try:
            amt = int(self.gift_amount or 0)
        except (TypeError, ValueError):
            amt = 0
        self.gift_amount = max(0, amt)
        self.matched_receiver_id = (
            int(self.matched_receiver_id) if self.matched_receiver_id else None
        )
        self.delivered = bool(self.delivered)
        self.created_at = float(self.created_at or 0.0)

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at or 1))


@dataclass(slots=True)
class UserQuestTracker(Record):
    bucket: ClassVar[str] = "user_quests_v2"
    day_vn: str = ""
    objectives: list[dict[str, Any]] = field(default_factory=list)
    last_voice_bucket: int = -1

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.day_vn = str(self.day_vn or "")
        if not isinstance(self.objectives, list):
            self.objectives = []
        try:
            self.last_voice_bucket = int(self.last_voice_bucket)
        except (TypeError, ValueError):
            self.last_voice_bucket = -1

    @property
    def user_id(self) -> int:
        return self.id


@dataclass(slots=True)
class NewYearConfig(Record):
    bucket: ClassVar[str] = "new_year_config"
    announce_channel_id: int | None = None
    wish_channel_id: int | None = None
    pioneer_role_id: int | None = None
    chest_active_until: float = 0.0
    chest_message_id: int | None = None
    auto_dropped_2027: bool = False
    claimed_user_ids: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.announce_channel_id = (
            int(self.announce_channel_id) if self.announce_channel_id else None
        )
        self.wish_channel_id = (
            int(self.wish_channel_id) if self.wish_channel_id else None
        )
        self.pioneer_role_id = (
            int(self.pioneer_role_id) if self.pioneer_role_id else None
        )
        try:
            self.chest_active_until = max(0.0, float(self.chest_active_until or 0.0))
        except (TypeError, ValueError):
            self.chest_active_until = 0.0
        self.chest_message_id = (
            int(self.chest_message_id) if self.chest_message_id else None
        )
        self.auto_dropped_2027 = bool(self.auto_dropped_2027)
        self.claimed_user_ids = list(
            dict.fromkeys(int(uid) for uid in (self.claimed_user_ids or []) if uid)
        )

    @property
    def rank(self) -> int:
        return 1 if (self.announce_channel_id and not self.auto_dropped_2027) else 0


@dataclass(slots=True)
class NewYearWish(Record):
    bucket: ClassVar[str] = "new_year_wish"
    content: str = ""
    visibility: str = "public"
    created_at: float = 0.0

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.content = str(self.content or "").strip()[:800]
        vis = str(self.visibility or "public").strip().lower()
        self.visibility = "private" if vis == "private" else "public"
        self.created_at = float(self.created_at or 0.0)

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at or 1))


_SECRET_SANTA_CONFIG_FIELDS = frozenset(f.name for f in fields(SecretSantaConfig))
_SECRET_SANTA_ENTRY_FIELDS = frozenset(f.name for f in fields(SecretSantaEntry))
_USER_QUEST_TRACKER_FIELDS = frozenset(f.name for f in fields(UserQuestTracker))
_NEW_YEAR_CONFIG_FIELDS = frozenset(f.name for f in fields(NewYearConfig))
_NEW_YEAR_WISH_FIELDS = frozenset(f.name for f in fields(NewYearWish))

VALID_TET_BUFF_TYPES: frozenset[str] = frozenset({"xp_boost", "work_boost"})
TET_INGREDIENT_KEYS: tuple[str, ...] = (
    "la_dong",
    "gao_nep",
    "lat_tre",
    "dau_xanh",
    "thit_mo",
)


@dataclass(slots=True)
class TetConfig(Record):
    bucket: ClassVar[str] = "tet_config"
    enabled: bool = True
    tet_theme_enabled: bool = False
    announcement_channel_id: int | None = None
    baucua_min_bet: int = 100
    baucua_max_bet: int = 50_000
    tet_vip_role_id: int | None = None
    tet_ingredient_drops_enabled: bool = True
    tet_unlock_at: float | None = None

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.enabled = bool(self.enabled)
        self.tet_theme_enabled = bool(self.tet_theme_enabled)
        self.announcement_channel_id = (
            int(self.announcement_channel_id)
            if self.announcement_channel_id
            else None
        )
        self.tet_vip_role_id = (
            int(self.tet_vip_role_id) if self.tet_vip_role_id else None
        )
        self.tet_ingredient_drops_enabled = bool(self.tet_ingredient_drops_enabled)
        if self.tet_unlock_at is not None:
            try:
                parsed_unlock = float(self.tet_unlock_at)
                self.tet_unlock_at = parsed_unlock if parsed_unlock > 0 else None
            except (TypeError, ValueError):
                self.tet_unlock_at = None
        try:
            min_bet = int(self.baucua_min_bet)
        except (TypeError, ValueError):
            min_bet = 100
        try:
            max_bet = int(self.baucua_max_bet)
        except (TypeError, ValueError):
            max_bet = 50_000
        self.baucua_min_bet = max(1, min_bet)
        self.baucua_max_bet = max(self.baucua_min_bet, max_bet)


@dataclass(slots=True)
class UserTetInventory(Record):
    bucket: ClassVar[str] = "user_tet_inventory"
    ingredients: dict[str, int] = field(
        default_factory=lambda: {key: 0 for key in TET_INGREDIENT_KEYS}
    )
    hop_mut: int = 0
    banh_chung: int = 0
    mam_co: int = 0
    raffle_tickets: int = 0
    chef_points: int = 0
    last_chat_drop_at: float = 0.0
    last_activity_drop_at: float = 0.0
    vip_role_claimed: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        raw_ing = self.ingredients if isinstance(self.ingredients, dict) else {}
        cleaned_ing: dict[str, int] = {}
        for key in TET_INGREDIENT_KEYS:
            try:
                cleaned_ing[key] = max(0, int(raw_ing.get(key, 0) or 0))
            except (TypeError, ValueError):
                cleaned_ing[key] = 0
        self.ingredients = cleaned_ing
        for attr in (
            "hop_mut",
            "banh_chung",
            "mam_co",
            "raffle_tickets",
            "chef_points",
        ):
            try:
                val = int(getattr(self, attr) or 0)
            except (TypeError, ValueError):
                val = 0
            setattr(self, attr, max(0, val))
        for ts_attr in ("last_chat_drop_at", "last_activity_drop_at"):
            try:
                ts_val = float(getattr(self, ts_attr) or 0.0)
            except (TypeError, ValueError):
                ts_val = 0.0
            setattr(self, ts_attr, max(0.0, ts_val))
        self.vip_role_claimed = bool(self.vip_role_claimed)

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return max(0, self.chef_points)


def _clean_int_list(raw: Any, *, unique: bool = True) -> list[int]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        try:
            val = int(item)
        except (TypeError, ValueError):
            continue
        if val <= 0:
            continue
        if unique and val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out


@dataclass(slots=True)
class TetSpecialEventState(Record):
    bucket: ClassVar[str] = "tet_special_events"
    arg_active: bool = False
    arg_code: str = ""
    arg_npc_keyword: str = ""
    arg_npc_reply_clue: str = ""
    arg_web_clue: str = ""
    arg_hints: list[str] = field(default_factory=list)
    arg_hints_sent: int = 0
    arg_winners: list[int] = field(default_factory=list)
    arg_channel_id: int | None = None
    arg_role_id: int | None = None
    xongdat_active: bool = False
    xongdat_started_at: float | None = None
    xongdat_ends_at: float | None = None
    xongdat_role_id: int | None = None
    xongdat_winners: list[int] = field(default_factory=list)
    xongdat_free_lixi_used: list[int] = field(default_factory=list)
    xongdat_chat_completed: list[int] = field(default_factory=list)
    seduyen_free_ring_active: bool = False
    uno_2v2_teams: list[dict[str, Any]] = field(default_factory=list)
    blind_boxes: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        self.arg_active = bool(self.arg_active)
        self.arg_code = normalize_redeem_code(self.arg_code)
        self.arg_npc_keyword = str(self.arg_npc_keyword or "").strip()[:120]
        self.arg_npc_reply_clue = str(self.arg_npc_reply_clue or "").strip()[:300]
        self.arg_web_clue = str(self.arg_web_clue or "").strip()[:400]
        raw_hints = self.arg_hints if isinstance(self.arg_hints, list) else []
        self.arg_hints = [
            str(h).strip()[:300] for h in raw_hints[:10] if str(h).strip()
        ]
        self.arg_hints_sent = max(0, int(self.arg_hints_sent or 0))
        self.arg_winners = _clean_int_list(self.arg_winners)
        self.arg_channel_id = (
            int(self.arg_channel_id) if self.arg_channel_id else None
        )
        self.arg_role_id = int(self.arg_role_id) if self.arg_role_id else None

        self.xongdat_active = bool(self.xongdat_active)
        for ts_attr in ("xongdat_started_at", "xongdat_ends_at"):
            raw_ts = getattr(self, ts_attr)
            if raw_ts is not None:
                try:
                    parsed = float(raw_ts)
                    setattr(self, ts_attr, parsed if parsed > 0 else None)
                except (TypeError, ValueError):
                    setattr(self, ts_attr, None)
        self.xongdat_role_id = (
            int(self.xongdat_role_id) if self.xongdat_role_id else None
        )
        self.xongdat_winners = _clean_int_list(self.xongdat_winners)[:3]
        self.xongdat_free_lixi_used = _clean_int_list(self.xongdat_free_lixi_used)
        self.xongdat_chat_completed = _clean_int_list(self.xongdat_chat_completed)

        self.seduyen_free_ring_active = bool(self.seduyen_free_ring_active)
        raw_teams = self.uno_2v2_teams if isinstance(self.uno_2v2_teams, list) else []
        cleaned_teams: list[dict[str, Any]] = []
        for entry in raw_teams:
            if not isinstance(entry, dict):
                continue
            cap = int(entry.get("captain_id", 0) or 0)
            part = int(entry.get("partner_id", 0) or 0)
            if cap <= 0 or part <= 0:
                continue
            cleaned_teams.append(
                {
                    "team_id": str(entry.get("team_id") or f"{cap}_{part}"),
                    "captain_id": cap,
                    "partner_id": part,
                    "team_name": str(entry.get("team_name") or "").strip()[:80],
                    "registered_at": float(entry.get("registered_at", 0.0) or 0.0),
                }
            )
        self.uno_2v2_teams = cleaned_teams

        raw_boxes = self.blind_boxes if isinstance(self.blind_boxes, list) else []
        cleaned_boxes: list[dict[str, Any]] = []
        for box in raw_boxes:
            if not isinstance(box, dict):
                continue
            bid = str(box.get("box_id") or "").strip()
            if not bid:
                continue
            ptype = str(box.get("prize_type") or "mooncoin").strip().lower()
            if ptype not in {"nitro", "mooncoin", "nit_mute"}:
                ptype = "mooncoin"
            cleaned_boxes.append(
                {
                    "box_id": bid[:32],
                    "label": str(box.get("label") or "🎁 Túi Mù Thần Tài")[:100],
                    "owner_id": int(box.get("owner_id", 0) or 0),
                    "paid_price": max(0, int(box.get("paid_price", 0) or 0)),
                    "prize_type": ptype,
                    "prize_amount": max(0, int(box.get("prize_amount", 0) or 0)),
                    "opened": bool(box.get("opened", False)),
                }
            )
        self.blind_boxes = cleaned_boxes
        try:
            self.updated_at = max(0.0, float(self.updated_at or 0.0))
        except (TypeError, ValueError):
            self.updated_at = 0.0


@dataclass(slots=True)
class UserTetData(Record):
    bucket: ClassVar[str] = "user_tet_data"
    last_fortune_date: str | None = None
    active_buff_type: str | None = None
    active_buff_percent: int = 0
    active_buff_until: float | None = None
    lixi_sent_total: int = 0
    lixi_received_total: int = 0
    baucua_wins: int = 0
    baucua_net_profit: int = 0

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.id = int(self.id or 0)
        raw_date = str(self.last_fortune_date or "").strip()
        self.last_fortune_date = raw_date or None
        raw_buff = str(self.active_buff_type or "").strip().lower()
        self.active_buff_type = (
            raw_buff if raw_buff in VALID_TET_BUFF_TYPES else None
        )
        try:
            pct = int(self.active_buff_percent or 0)
        except (TypeError, ValueError):
            pct = 0
        self.active_buff_percent = (
            min(25, max(10, pct)) if self.active_buff_type is not None and pct > 0 else 0
        )
        if self.active_buff_percent == 0:
            self.active_buff_type = None
        if self.active_buff_until is not None and self.active_buff_type is not None:
            try:
                self.active_buff_until = float(self.active_buff_until)
            except (TypeError, ValueError):
                self.active_buff_until = None
                self.active_buff_type = None
                self.active_buff_percent = 0
        else:
            self.active_buff_until = None

        for non_neg in ("lixi_sent_total", "lixi_received_total", "baucua_wins"):
            try:
                val = int(getattr(self, non_neg) or 0)
            except (TypeError, ValueError):
                val = 0
            setattr(self, non_neg, max(0, val))
        try:
            self.baucua_net_profit = int(self.baucua_net_profit or 0)
        except (TypeError, ValueError):
            self.baucua_net_profit = 0

    @property
    def user_id(self) -> int:
        return self.id

    @property
    def rank(self) -> int:
        return max(0, self.lixi_sent_total + max(0, self.baucua_net_profit))


@dataclass(slots=True)
class LixiEnvelope(Record):
    bucket: ClassVar[str] = "lixi_envelope"
    envelope_id: str = ""
    channel_id: int = 0
    message_id: int | None = None
    sender_id: int = 0
    total_amount: int = 0
    remaining_amount: int = 0
    max_claims: int = 1
    note: str = ""
    claimed_by: dict[str, int] = field(default_factory=dict)
    expires_at: float = 0.0
    closed: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        cleaned_id = str(self.envelope_id or "").strip().lower()
        if len(cleaned_id) == 10 and all(c in "0123456789abcdef" for c in cleaned_id):
            parsed_key = int(cleaned_id, 16)
            if not self.id:
                self.id = parsed_key
            self.envelope_id = cleaned_id
        else:
            self.id = int(self.id or 0) & 0xFFFFFFFFFF
            self.envelope_id = f"{self.id:010x}"
        self.channel_id = int(self.channel_id or 0)
        self.message_id = int(self.message_id) if self.message_id else None
        self.sender_id = int(self.sender_id or 0)
        self.total_amount = max(0, int(self.total_amount or 0))
        self.remaining_amount = max(0, int(self.remaining_amount or 0))
        self.max_claims = max(1, int(self.max_claims or 1))
        self.note = str(self.note or "").strip()[:300]
        cleaned_claims: dict[str, int] = {}
        for uid_raw, amt_raw in (self.claimed_by or {}).items():
            try:
                amt_val = int(amt_raw)
            except (TypeError, ValueError):
                continue
            if amt_val > 0:
                cleaned_claims[str(uid_raw)] = amt_val
        self.claimed_by = cleaned_claims
        try:
            self.expires_at = max(0.0, float(self.expires_at or 0.0))
        except (TypeError, ValueError):
            self.expires_at = 0.0
        self.closed = bool(self.closed)

    @property
    def rank(self) -> int:
        if self.closed or self.remaining_amount <= 0 or self.expires_at <= 0:
            return 0
        return max(1, int(self.expires_at))


@dataclass(slots=True)
class RedeemCode(Record):
    bucket: ClassVar[str] = "redeem_code"
    code: str = ""
    mooncoin: int = 0
    xp: int = 0
    snowflakes: int = 0
    max_uses: int = 1
    used_count: int = 0
    claimed_by: list[int] = field(default_factory=list)
    expires_at: float | None = None
    note: str | None = None
    created_by: int = 0
    created_at: float = 0.0
    active: bool = True

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.code = normalize_redeem_code(self.code)
        if self.code:
            self.id = redeem_code_key(self.code)
        else:
            self.id = int(self.id or 0)
        self.mooncoin = max(0, int(self.mooncoin or 0))
        self.xp = max(0, int(self.xp or 0))
        self.snowflakes = max(0, int(self.snowflakes or 0))
        self.max_uses = 0 if self.max_uses is None else max(0, int(self.max_uses))
        self.used_count = max(0, int(self.used_count or 0))
        seen: set[int] = set()
        cleaned_claimers: list[int] = []
        for raw_uid in self.claimed_by or ():
            try:
                uid = int(raw_uid)
            except (TypeError, ValueError):
                continue
            if uid > 0 and uid not in seen:
                seen.add(uid)
                cleaned_claimers.append(uid)
        self.claimed_by = cleaned_claimers
        if self.expires_at is not None:
            try:
                parsed_exp = float(self.expires_at)
                self.expires_at = parsed_exp if parsed_exp > 0 else None
            except (TypeError, ValueError):
                self.expires_at = None
        raw_note = str(self.note or "").strip()[:200]
        self.note = raw_note or None
        self.created_by = int(self.created_by or 0)
        try:
            self.created_at = max(0.0, float(self.created_at or 0.0))
        except (TypeError, ValueError):
            self.created_at = 0.0
        self.active = bool(self.active)

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at)) if self.active else 0


@dataclass(slots=True)
class UserLoan(Record):
    bucket: ClassVar[str] = "user_loan"
    loan_id: str = ""
    user_id: int = 0
    principal: int = 0
    remaining: int = 0
    reason: str | None = None
    created_at: float = 0.0
    due_at: float = 0.0
    warned_24h: bool = False
    status: Literal["active", "overdue", "repaid"] = "active"

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        cleaned_id = str(self.loan_id or "").strip().lower()
        if not cleaned_id:
            if int(self.id or 0) > 0:
                cleaned_id = f"{int(self.id):08x}"
            else:
                cleaned_id = secrets.token_hex(4)
        self.loan_id = cleaned_id
        self.id = int(self.id) if int(self.id or 0) > 0 else loan_record_key(cleaned_id)
        self.user_id = int(self.user_id or 0)
        self.principal = max(0, int(self.principal or 0))
        self.remaining = max(0, int(self.remaining or 0))
        raw_reason = str(self.reason or "").strip()[:200]
        self.reason = raw_reason or None
        try:
            self.created_at = max(0.0, float(self.created_at or 0.0))
        except (TypeError, ValueError):
            self.created_at = 0.0
        try:
            self.due_at = max(0.0, float(self.due_at or 0.0))
        except (TypeError, ValueError):
            self.due_at = 0.0
        self.warned_24h = bool(self.warned_24h)
        raw_status = str(self.status or "active").strip().lower()
        if raw_status == "overdue":
            self.status = "overdue"
        elif raw_status == "repaid":
            self.status = "repaid"
            self.remaining = 0
        else:
            self.status = "active"

    @property
    def rank(self) -> int:
        if self.status in ("active", "overdue"):
            return max(1, int(self.due_at or self.created_at or 1))
        return 0


DEFAULT_BOT_BAN_REASON = "Vi phạm quy định sử dụng Moonys BOT"
BotBanScope = Literal["economy", "full"]


@dataclass(slots=True)
class UserBotBan(Record):
    bucket: ClassVar[str] = "user_bot_ban"
    user_id: int = 0
    scope: BotBanScope = "full"
    reason: str = DEFAULT_BOT_BAN_REASON
    banned_by: int = 0
    created_at: float = 0.0
    expires_at: float | None = None
    active: bool = True

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        resolved_uid = int(self.user_id or self.id or 0)
        self.user_id = resolved_uid
        self.id = resolved_uid
        raw_scope = str(self.scope or "full").strip().lower()
        self.scope = "economy" if raw_scope == "economy" else "full"
        cleaned_reason = str(self.reason or "").strip()[:300]
        self.reason = cleaned_reason or DEFAULT_BOT_BAN_REASON
        self.banned_by = int(self.banned_by or 0)
        try:
            self.created_at = max(0.0, float(self.created_at or 0.0))
        except (TypeError, ValueError):
            self.created_at = 0.0
        if self.expires_at is not None:
            try:
                parsed_exp = float(self.expires_at)
                self.expires_at = parsed_exp if parsed_exp > 0 else None
            except (TypeError, ValueError):
                self.expires_at = None
        self.active = bool(self.active)

    @property
    def rank(self) -> int:
        return max(1, int(self.created_at or 1)) if self.active else 0


TetEventKey = Literal["daugia", "arg", "xongdat", "seduyen"]
TET_EVENT_KEYS: tuple[TetEventKey, ...] = ("daugia", "arg", "xongdat", "seduyen")


def tet_vn_tz() -> tzinfo:
    try:
        return ZoneInfo("Asia/Ho_Chi_Minh")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=7))


@dataclass(slots=True)
class TetScheduledEvent:
    guild_id: int
    event_key: TetEventKey = "daugia"
    title: str = ""
    description: str = ""
    start_at: float = 0.0
    end_at: float = 0.0
    channel_id: int | None = None
    reminded_5m: bool = False
    started_notified: bool = False
    enabled: bool = True

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        raw_key = str(self.event_key or "daugia").strip().lower()
        if raw_key == "arg":
            self.event_key = "arg"
        elif raw_key == "xongdat":
            self.event_key = "xongdat"
        elif raw_key == "seduyen":
            self.event_key = "seduyen"
        else:
            self.event_key = "daugia"
        self.title = str(self.title or "").strip()[:120]
        self.description = str(self.description or "").strip()[:400]
        self.start_at = max(0.0, float(self.start_at or 0.0))
        self.end_at = max(self.start_at, float(self.end_at or self.start_at))
        self.channel_id = (
            int(self.channel_id)
            if self.channel_id is not None and int(self.channel_id) > 0
            else None
        )
        self.reminded_5m = bool(self.reminded_5m)
        self.started_notified = bool(self.started_notified)
        self.enabled = bool(self.enabled)


@dataclass(slots=True)
class TetEventReminder:
    guild_id: int
    event_key: TetEventKey = "daugia"
    user_id: int = 0
    subscribed_at: float = 0.0
    notified_5m: bool = False

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        raw_key = str(self.event_key or "daugia").strip().lower()
        if raw_key == "arg":
            self.event_key = "arg"
        elif raw_key == "xongdat":
            self.event_key = "xongdat"
        elif raw_key == "seduyen":
            self.event_key = "seduyen"
        else:
            self.event_key = "daugia"
        self.user_id = int(self.user_id or 0)
        self.subscribed_at = max(0.0, float(self.subscribed_at or 0.0))
        self.notified_5m = bool(self.notified_5m)


def default_tet_2027_schedules(guild_id: int) -> list[TetScheduledEvent]:
    tz = tet_vn_tz()
    gid = int(guild_id)
    return [
        TetScheduledEvent(
            guild_id=gid,
            event_key="daugia",
            title="🎭 Phiên Chợ Túi Mù & Đấu Giá Ngược",
            description="Tối 28 Tết • Đấu giá ngược Thẻ Xóa Nợ, Cosplay Staff, Role Riêng & khui Túi Mù Thần Tài Live.",
            start_at=datetime(2027, 2, 4, 20, 30, 0, tzinfo=tz).timestamp(),
            end_at=datetime(2027, 2, 4, 22, 0, 0, tzinfo=tz).timestamp(),
        ),
        TetScheduledEvent(
            guild_id=gid,
            event_key="arg",
            title="🕵️ Điệp Vụ Giải Cứu Giao Thừa (ARG)",
            description="Đêm 29 Tết • Săn mật mã giải cứu Đồng Hồ Giao Thừa qua tin ghim, Moonys AI (/ask) và Web Tết Hub.",
            start_at=datetime(2027, 2, 5, 23, 0, 0, tzinfo=tz).timestamp(),
            end_at=datetime(2027, 2, 6, 0, 0, 0, tzinfo=tz).timestamp(),
        ),
        TetScheduledEvent(
            guild_id=gid,
            event_key="xongdat",
            title="✨ Ai Là Thần Tài Xông Đất? (Đua 10 Phút)",
            description="00:00 Mùng 1 Tết • Đua tốc độ 10 phút hoàn thành 3 thử thách solo nhận danh hiệu Top 3 Thần Tài 2027.",
            start_at=datetime(2027, 2, 6, 0, 0, 0, tzinfo=tz).timestamp(),
            end_at=datetime(2027, 2, 6, 0, 10, 0, tzinfo=tz).timestamp(),
        ),
        TetScheduledEvent(
            guild_id=gid,
            event_key="seduyen",
            title="💘 Se Duyên Đầu Xuân & Giải Đấu UNO 2v2",
            description="Tối Mùng 2 Tết • Tài trợ nhẫn cưới miễn phí & giải đấu cặp đôi UNO 2v2 trên Voice.",
            start_at=datetime(2027, 2, 7, 20, 0, 0, tzinfo=tz).timestamp(),
            end_at=datetime(2027, 2, 7, 22, 30, 0, tzinfo=tz).timestamp(),
        ),
    ]


_TET_CONFIG_FIELDS = frozenset(f.name for f in fields(TetConfig))
_USER_TET_FIELDS = frozenset(f.name for f in fields(UserTetData))
_USER_TET_INVENTORY_FIELDS = frozenset(f.name for f in fields(UserTetInventory))
_TET_SPECIAL_EVENT_FIELDS = frozenset(f.name for f in fields(TetSpecialEventState))
_LIXI_ENVELOPE_FIELDS = frozenset(f.name for f in fields(LixiEnvelope))
_REDEEM_CODE_FIELDS = frozenset(f.name for f in fields(RedeemCode))
_USER_LOAN_FIELDS = frozenset(f.name for f in fields(UserLoan))
_USER_BOT_BAN_FIELDS = frozenset(f.name for f in fields(UserBotBan))


GACHA_SAFE_ALPHABET: str = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
GachaItemType = Literal["owo_card", "vnd_card", "ticket", "role_voucher", "buff"]
GachaKeyType = Literal["owo", "vnd"]
GachaKeyStatus = Literal["unused", "claimed"]
GachaPayoutStatus = Literal["pending", "paid"]

GACHA_REDEEM_KEY_RE = re.compile(
    r"^MNY-(?:OWO|VND)-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6,10}$"
)


def generate_gacha_redeem_code(key_type: GachaKeyType, length: int = 6) -> str:
    prefix = "MNY-VND" if key_type == "vnd" else "MNY-OWO"
    size = max(6, min(10, int(length)))
    suffix = "".join(secrets.choice(GACHA_SAFE_ALPHABET) for _ in range(size))
    return f"{prefix}-{suffix}"


def default_gacha_card_pools() -> dict[str, list[dict[str, Any]]]:
    return {
        "owo_mini": [
            {"id": "owo_2k", "label": "2,000 OwO", "amount": 2_000, "weight": 50.0, "color": "#94A3B8", "is_jackpot": False},
            {"id": "owo_5k", "label": "5,000 OwO", "amount": 5_000, "weight": 30.0, "color": "#38BDF8", "is_jackpot": False},
            {"id": "owo_10k", "label": "10,000 OwO", "amount": 10_000, "weight": 15.0, "color": "#A855F7", "is_jackpot": False},
            {"id": "owo_15k", "label": "15,000 OwO", "amount": 15_000, "weight": 5.0, "color": "#F59E0B", "is_jackpot": True},
        ],
        "owo_mid": [
            {"id": "owo_8k", "label": "8,000 OwO", "amount": 8_000, "weight": 45.0, "color": "#38BDF8", "is_jackpot": False},
            {"id": "owo_15k", "label": "15,000 OwO", "amount": 15_000, "weight": 30.0, "color": "#818CF8", "is_jackpot": False},
            {"id": "owo_30k", "label": "30,000 OwO", "amount": 30_000, "weight": 17.0, "color": "#A855F7", "is_jackpot": False},
            {"id": "owo_50k", "label": "50,000 OwO", "amount": 50_000, "weight": 8.0, "color": "#F59E0B", "is_jackpot": True},
        ],
        "owo_high": [
            {"id": "owo_15k", "label": "15,000 OwO", "amount": 15_000, "weight": 45.0, "color": "#38BDF8", "is_jackpot": False},
            {"id": "owo_30k", "label": "30,000 OwO", "amount": 30_000, "weight": 30.0, "color": "#A855F7", "is_jackpot": False},
            {"id": "owo_60k", "label": "60,000 OwO", "amount": 60_000, "weight": 17.0, "color": "#EC4899", "is_jackpot": False},
            {"id": "owo_120k", "label": "120,000 OwO", "amount": 120_000, "weight": 8.0, "color": "#F59E0B", "is_jackpot": True},
        ],
        "owo_vip": [
            {"id": "owo_15k", "label": "15,000 OwO", "amount": 15_000, "weight": 45.0, "color": "#64748B", "is_jackpot": False},
            {"id": "owo_30k", "label": "30,000 OwO", "amount": 30_000, "weight": 30.0, "color": "#38BDF8", "is_jackpot": False},
            {"id": "owo_60k", "label": "60,000 OwO", "amount": 60_000, "weight": 15.0, "color": "#A855F7", "is_jackpot": False},
            {"id": "owo_120k", "label": "120,000 OwO", "amount": 120_000, "weight": 7.0, "color": "#EC4899", "is_jackpot": False},
            {"id": "owo_250k", "label": "250,000 OwO", "amount": 250_000, "weight": 2.5, "color": "#F97316", "is_jackpot": True},
            {"id": "owo_500k", "label": "500,000 OwO", "amount": 500_000, "weight": 0.5, "color": "#FACC15", "is_jackpot": True},
        ],
        "vnd_10k": [
            {"id": "vnd_10k", "label": "10,000 VND", "amount": 10_000, "weight": 100.0, "color": "#10B981", "is_jackpot": True},
        ],
    }


def default_gacha_tiers() -> list[dict[str, Any]]:
    pools = default_gacha_card_pools()
    return [
        {
            "tier": 1,
            "name": "Hũ Tân Thủ",
            "emoji": "🌱",
            "price": 50_000,
            "ticket_item_id": "ticket_tier_1",
            "entries": [
                {
                    "id": "t1_trash_coin",
                    "kind": "coin_refund",
                    "label": "Đồ banner lỏ (Hoàn 10,000 – 20,000 MC)",
                    "weight": 65.0,
                    "min": 10_000,
                    "max": 20_000,
                    "step": 2_000,
                    "is_jackpot": False,
                },
                {
                    "id": "t1_exp_snow",
                    "kind": "exp_snow",
                    "label": "EXP nhỏ (150 – 400 EXP) + Bông tuyết (10 – 25)",
                    "weight": 20.0,
                    "min": 150,
                    "max": 400,
                    "step": 50,
                    "snow_min": 10,
                    "snow_max": 25,
                    "snow_step": 5,
                    "is_jackpot": False,
                },
                {
                    "id": "t1_buff_nick",
                    "kind": "inventory",
                    "label": "Bùa x2 Work/Daily 1h",
                    "weight": 10.0,
                    "item_id": "buff_x2_1h",
                    "item_name": "⚡ Bùa x2 Work/Daily (1h)",
                    "item_type": "buff",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t1_miss",
                    "kind": None,
                    "label": "Chúc may mắn lần sau (Có cái nịt)",
                    "weight": 5.0,
                    "is_jackpot": False,
                },
            ],
        },
        {
            "tier": 2,
            "name": "Hũ Nguyệt Quang",
            "emoji": "🌙",
            "price": 250_000,
            "ticket_item_id": "ticket_tier_2",
            "entries": [
                {
                    "id": "t2_trash_coin",
                    "kind": "coin_refund",
                    "label": "Đồ banner lỏ (Hoàn 40,000 – 90,000 MC)",
                    "weight": 75.0,
                    "min": 40_000,
                    "max": 90_000,
                    "step": 5_000,
                    "is_jackpot": False,
                },
                {
                    "id": "t2_buff_ticket3",
                    "kind": "inventory",
                    "label": "Vé Quay Bậc 3 Miễn Phí",
                    "weight": 14.0,
                    "item_id": "ticket_tier_3",
                    "item_name": "🎫 Vé Quay Bậc 3 Miễn Phí",
                    "item_type": "ticket",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t2_role_7d",
                    "kind": "inventory",
                    "label": "Phiếu Role Theo Mùa (7 ngày)",
                    "weight": 5.0,
                    "item_id": "role_seasonal_7d",
                    "item_name": "🏷️ Phiếu Role Theo Mùa (7 ngày)",
                    "item_type": "role_voucher",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t2_owo_mini",
                    "kind": "inventory",
                    "label": "Thẻ OwO Mini",
                    "weight": 2.0,
                    "item_id": "owo_mini",
                    "item_name": "💳 Thẻ OwO Mini (2k–15k OwO)",
                    "item_type": "owo_card",
                    "reward_pool": pools["owo_mini"],
                    "is_jackpot": True,
                },
                {
                    "id": "t2_miss",
                    "kind": None,
                    "label": "Chúc may mắn lần sau (Có cái nịt)",
                    "weight": 4.0,
                    "is_jackpot": False,
                },
            ],
        },
        {
            "tier": 3,
            "name": "Hũ Tinh Tú",
            "emoji": "✨",
            "price": 1_000_000,
            "ticket_item_id": "ticket_tier_3",
            "entries": [
                {
                    "id": "t3_trash_coin",
                    "kind": "coin_refund",
                    "label": "Đồ banner lỏ (Hoàn 150,000 – 350,000 MC)",
                    "weight": 80.0,
                    "min": 150_000,
                    "max": 350_000,
                    "step": 25_000,
                    "is_jackpot": False,
                },
                {
                    "id": "t3_shard5",
                    "kind": "inventory",
                    "label": "Mảnh Vé Bậc 5 (3 mảnh ghép 1 vé)",
                    "weight": 10.0,
                    "item_id": "shard_tier_5",
                    "item_name": "🧩 Mảnh Vé Bậc 5",
                    "item_type": "ticket",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t3_role_14d",
                    "kind": "inventory",
                    "label": "Phiếu Role Custom (14 ngày)",
                    "weight": 3.0,
                    "item_id": "role_custom_14d",
                    "item_name": "🎨 Phiếu Role Custom (14 ngày)",
                    "item_type": "role_voucher",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t3_owo_mid",
                    "kind": "inventory",
                    "label": "Thẻ OwO Trung Cấp",
                    "weight": 4.0,
                    "item_id": "owo_mid",
                    "item_name": "💎 Thẻ OwO Trung Cấp (8k–50k OwO)",
                    "item_type": "owo_card",
                    "reward_pool": pools["owo_mid"],
                    "is_jackpot": True,
                },
                {
                    "id": "t3_miss",
                    "kind": None,
                    "label": "Chúc may mắn lần sau (Có cái nịt)",
                    "weight": 3.0,
                    "is_jackpot": False,
                },
            ],
        },
        {
            "tier": 4,
            "name": "Hũ Hắc Nguyệt",
            "emoji": "🌑",
            "price": 3_500_000,
            "ticket_item_id": "ticket_tier_4",
            "entries": [
                {
                    "id": "t4_trash_coin",
                    "kind": "coin_refund",
                    "label": "Đồ banner lỏ (Hoàn 400,000 – 900,000 MC)",
                    "weight": 83.0,
                    "min": 400_000,
                    "max": 900_000,
                    "step": 50_000,
                    "is_jackpot": False,
                },
                {
                    "id": "t4_ticket_t5",
                    "kind": "inventory",
                    "label": "Vé Quay Bậc 5 Miễn Phí",
                    "weight": 6.0,
                    "item_id": "ticket_tier_5",
                    "item_name": "🎟️ Vé Quay Bậc 5 Miễn Phí",
                    "item_type": "ticket",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t4_role_30d",
                    "kind": "inventory",
                    "label": "Phiếu Role Custom (30 ngày)",
                    "weight": 4.0,
                    "item_id": "role_custom_30d",
                    "item_name": "👑 Phiếu Role Custom (30 ngày)",
                    "item_type": "role_voucher",
                    "reward_pool": [],
                    "is_jackpot": False,
                },
                {
                    "id": "t4_owo_high",
                    "kind": "inventory",
                    "label": "Thẻ OwO Cao Cấp",
                    "weight": 4.5,
                    "item_id": "owo_high",
                    "item_name": "🔮 Thẻ OwO Cao Cấp (15k–120k OwO)",
                    "item_type": "owo_card",
                    "reward_pool": pools["owo_high"],
                    "is_jackpot": True,
                },
                {
                    "id": "t4_miss",
                    "kind": None,
                    "label": "Chúc may mắn lần sau (Có cái nịt)",
                    "weight": 2.5,
                    "is_jackpot": False,
                },
            ],
        },
        {
            "tier": 5,
            "name": "Hũ Tối Thượng",
            "emoji": "🌌",
            "price": 10_000_000,
            "ticket_item_id": "ticket_tier_5",
            "entries": [
                {
                    "id": "t5_trash_coin",
                    "kind": "coin_refund",
                    "label": "Đồ banner lỏ (Hoàn 500,000 – 1,500,000 MC + EXP)",
                    "weight": 90.0,
                    "min": 500_000,
                    "max": 1_500_000,
                    "step": 100_000,
                    "exp_min": 500,
                    "exp_max": 1_500,
                    "exp_step": 250,
                    "is_jackpot": False,
                },
                {
                    "id": "t5_owo_vip",
                    "kind": "inventory",
                    "label": "Thẻ OwO Random VIP",
                    "weight": 5.0,
                    "item_id": "owo_vip",
                    "item_name": "🌟 Thẻ OwO Random VIP (15k–500k OwO)",
                    "item_type": "owo_card",
                    "reward_pool": pools["owo_vip"],
                    "is_jackpot": True,
                },
                {
                    "id": "t5_vnd_10k",
                    "kind": "inventory",
                    "label": "Thẻ VND 10,000đ",
                    "weight": 3.0,
                    "item_id": "vnd_10k",
                    "item_name": "💵 Thẻ VND 10,000đ",
                    "item_type": "vnd_card",
                    "reward_pool": pools["vnd_10k"],
                    "fallback_item_id": "owo_vip",
                    "fallback_item_name": "🌟 Thẻ OwO Random VIP (15k–500k OwO)",
                    "fallback_item_type": "owo_card",
                    "fallback_reward_pool": pools["owo_vip"],
                    "is_jackpot": True,
                },
                {
                    "id": "t5_miss",
                    "kind": None,
                    "label": "Chúc may mắn lần sau (Có cái nịt)",
                    "weight": 2.0,
                    "is_jackpot": False,
                },
            ],
        },
    ]


def _ensure_utc_datetime(raw: Any, *, fallback: datetime | None = None) -> datetime:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return datetime.fromtimestamp(float(raw), tz=UTC)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            return (
                parsed.astimezone(UTC)
                if parsed.tzinfo
                else parsed.replace(tzinfo=UTC)
            )
        except ValueError:
            pass
    return fallback if fallback is not None else datetime.now(UTC)


@dataclass(slots=True)
class GachaConfig:
    guild_id: int
    vnd_stock_remaining: int = 5
    payout_log_channel_id: int | None = None
    tiers: list[dict[str, Any]] = field(default_factory=default_gacha_tiers)

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        try:
            self.vnd_stock_remaining = max(0, int(self.vnd_stock_remaining))
        except (TypeError, ValueError):
            self.vnd_stock_remaining = 5
        if self.payout_log_channel_id is not None:
            try:
                cid = int(self.payout_log_channel_id)
                self.payout_log_channel_id = cid if cid > 0 else None
            except (TypeError, ValueError):
                self.payout_log_channel_id = None
        if not isinstance(self.tiers, list) or len(self.tiers) != 5:
            self.tiers = default_gacha_tiers()

    def get_tier(self, tier_num: int) -> dict[str, Any]:
        for spec in self.tiers:
            if int(spec.get("tier", 0)) == int(tier_num):
                return spec
        return self.tiers[0]


@dataclass(slots=True)
class GachaInventoryItem:
    guild_id: int
    user_id: int
    item_id: str
    item_name: str
    item_type: GachaItemType
    source_tier: int = 1
    quantity: int = 0
    reward_pool: list[dict[str, Any]] = field(default_factory=list)
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        self.item_id = str(self.item_id).strip().lower()
        self.item_name = str(self.item_name).strip() or self.item_id
        raw_type = str(self.item_type).strip().lower()
        if raw_type in ("owo_card", "vnd_card", "ticket", "role_voucher", "buff"):
            self.item_type = raw_type  # type: ignore[assignment]
        else:
            self.item_type = "buff"
        self.source_tier = max(1, min(5, int(self.source_tier or 1)))
        self.quantity = max(0, int(self.quantity or 0))
        self.reward_pool = (
            [dict(entry) for entry in self.reward_pool if isinstance(entry, dict)]
            if isinstance(self.reward_pool, list)
            else []
        )
        self.updated_at = _ensure_utc_datetime(self.updated_at)


@dataclass(slots=True)
class GachaRedeemKey:
    code: str
    guild_id: int
    user_id: int
    key_type: GachaKeyType
    card_id: str
    title: str
    source_tier: int
    tier_label: str
    reward_pool: list[dict[str, Any]] = field(default_factory=list)
    status: GachaKeyStatus = "unused"
    is_test_mode: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    claimed_at: datetime | None = None
    expires_at: datetime = field(
        default_factory=lambda: datetime.now(UTC) + timedelta(days=7)
    )

    def __post_init__(self) -> None:
        self.code = str(self.code).strip().upper()
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        self.key_type = "vnd" if str(self.key_type).strip().lower() == "vnd" else "owo"
        self.card_id = str(self.card_id).strip().lower()
        self.title = str(self.title).strip()
        self.source_tier = max(1, min(5, int(self.source_tier or 1)))
        self.tier_label = str(self.tier_label).strip()
        self.reward_pool = (
            [dict(entry) for entry in self.reward_pool if isinstance(entry, dict)]
            if isinstance(self.reward_pool, list)
            else []
        )
        self.status = (
            "claimed" if str(self.status).strip().lower() == "claimed" else "unused"
        )
        self.is_test_mode = bool(self.is_test_mode)
        self.created_at = _ensure_utc_datetime(self.created_at)
        self.claimed_at = (
            _ensure_utc_datetime(self.claimed_at)
            if self.claimed_at is not None
            else None
        )
        self.expires_at = _ensure_utc_datetime(
            self.expires_at, fallback=self.created_at + timedelta(days=7)
        )


@dataclass(slots=True)
class GachaPayoutClaim:
    claim_id: str
    guild_id: int
    user_id: int
    username: str
    display_name: str
    code: str
    key_type: GachaKeyType
    source_tier: int
    tier_label: str
    prize_label: str
    prize_amount: int
    is_test_mode: bool = False
    payout_status: GachaPayoutStatus = "pending"
    notified_discord: bool = False
    paid_by: int | None = None
    paid_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        self.claim_id = str(self.claim_id).strip()
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        self.username = str(self.username or "").strip()
        self.display_name = str(self.display_name or self.username).strip()
        self.code = str(self.code).strip().upper()
        self.key_type = "vnd" if str(self.key_type).strip().lower() == "vnd" else "owo"
        self.source_tier = max(1, min(5, int(self.source_tier or 1)))
        self.tier_label = str(self.tier_label or "").strip()
        self.prize_label = str(self.prize_label or "").strip()
        self.prize_amount = max(0, int(self.prize_amount or 0))
        self.is_test_mode = bool(self.is_test_mode)
        self.payout_status = (
            "paid" if str(self.payout_status).strip().lower() == "paid" else "pending"
        )
        self.notified_discord = bool(self.notified_discord)
        self.paid_by = (
            int(self.paid_by) if self.paid_by is not None and int(self.paid_by) > 0 else None
        )
        self.paid_at = (
            _ensure_utc_datetime(self.paid_at) if self.paid_at is not None else None
        )
        self.created_at = _ensure_utc_datetime(self.created_at)


AUTOQUEST_PRICE_PER_MONTH: int = 10_000_000
AUTOQUEST_DAYS_PER_MONTH: int = 30
AUTOQUEST_SELF_SERVICE_COOLDOWN_SECONDS: int = 12 * 3600
AUTOQUEST_KEY_ALPHABET: str = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
AUTOQUEST_KEY_RE = re.compile(r"^MNQ-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
AutoQuestStatus = Literal["active", "revoked"]
AutoQuestSource = Literal["purchase", "owner_grant"]


def normalize_autoquest_key(raw: str) -> str:
    return str(raw or "").strip().upper()


def hash_autoquest_key(raw_key: str) -> str:
    normalized = normalize_autoquest_key(raw_key)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_autoquest_key_prefix(raw_key: str) -> str:
    normalized = normalize_autoquest_key(raw_key)
    parts = [part for part in normalized.split("-") if part]
    if len(parts) >= 2:
        return f"{parts[0]}-{parts[1]}"
    return normalized


def generate_autoquest_license_key() -> tuple[str, str, str]:
    seg1 = "".join(secrets.choice(AUTOQUEST_KEY_ALPHABET) for _ in range(4))
    seg2 = "".join(secrets.choice(AUTOQUEST_KEY_ALPHABET) for _ in range(4))
    seg3 = "".join(secrets.choice(AUTOQUEST_KEY_ALPHABET) for _ in range(4))
    key = f"MNQ-{seg1}-{seg2}-{seg3}"
    return key, hash_autoquest_key(key), f"MNQ-{seg1}"


def format_autoquest_iso_utc(dt: datetime | None = None) -> str:
    target = (dt or datetime.now(UTC)).astimezone(UTC)
    return target.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_autoquest_iso_utc(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=UTC)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(slots=True)
class AutoQuestAccess:
    guild_id: int
    user_id: int
    status: AutoQuestStatus = "active"
    license_key_hash: str = ""
    license_key_prefix: str = ""
    expires_at: str | None = None
    device_id: str | None = None
    source: AutoQuestSource = "purchase"
    granted_by: int | None = None
    total_months_bought: int = 0
    device_reset_at: str | None = None
    key_rotated_at: str | None = None
    updated_at: str = field(default_factory=format_autoquest_iso_utc)

    def __post_init__(self) -> None:
        self.guild_id = int(self.guild_id)
        self.user_id = int(self.user_id)
        raw_status = str(self.status or "active").strip().lower()
        self.status = "revoked" if raw_status == "revoked" else "active"
        self.license_key_hash = str(self.license_key_hash or "").strip().lower()
        self.license_key_prefix = str(self.license_key_prefix or "").strip().upper()
        for ts_field in ("expires_at", "device_reset_at", "key_rotated_at"):
            parsed_ts = parse_autoquest_iso_utc(getattr(self, ts_field))
            setattr(
                self,
                ts_field,
                format_autoquest_iso_utc(parsed_ts) if parsed_ts is not None else None,
            )
        raw_device = str(self.device_id).strip() if self.device_id is not None else ""
        self.device_id = raw_device or None
        raw_source = str(self.source or "purchase").strip().lower()
        self.source = "owner_grant" if raw_source == "owner_grant" else "purchase"
        if self.granted_by is not None and not isinstance(self.granted_by, bool):
            try:
                parsed_gb = int(str(self.granted_by).strip())
                self.granted_by = parsed_gb if parsed_gb > 0 else None
            except ValueError:
                self.granted_by = None
        else:
            self.granted_by = None
        try:
            self.total_months_bought = max(0, int(self.total_months_bought or 0))
        except (TypeError, ValueError):
            self.total_months_bought = 0
        parsed_updated = parse_autoquest_iso_utc(self.updated_at)
        self.updated_at = format_autoquest_iso_utc(parsed_updated)

    def to_dict(self) -> dict[str, Any]:
        return {
            "guild_id": self.guild_id,
            "user_id": self.user_id,
            "status": self.status,
            "license_key_hash": self.license_key_hash,
            "license_key_prefix": self.license_key_prefix,
            "expires_at": self.expires_at,
            "device_id": self.device_id,
            "source": self.source,
            "granted_by": self.granted_by,
            "total_months_bought": self.total_months_bought,
            "device_reset_at": self.device_reset_at,
            "key_rotated_at": self.key_rotated_at,
            "updated_at": self.updated_at,
        }


_AUTOQUEST_ACCESS_FIELDS = frozenset(f.name for f in fields(AutoQuestAccess))
