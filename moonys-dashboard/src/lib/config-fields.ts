export type FieldKind = "bool" | "integer" | "decimal" | "color" | "id" | "ids" | "text" | "url" | "enum" | "words";
export type Field = { path: string; label: string; kind: FieldKind; default: string | number | boolean; nullable?: boolean; min?: number; max?: number; options?: string[] };
export type Group = { label: string; bucket: string; fields: Field[] };

const id = (path: string, label: string, nullable = true): Field => ({ path, label, kind: "id", default: "", nullable });
const ids = (path: string, label: string): Field => ({ path, label, kind: "ids", default: "" });
const text = (path: string, label: string, defaultValue = "", max = 1500): Field => ({ path, label, kind: "text", default: defaultValue, max });
const url = (path: string, label: string): Field => ({ path, label, kind: "url", default: "", max: 2048, nullable: true });
const bool = (path: string, label: string, defaultValue = false): Field => ({ path, label, kind: "bool", default: defaultValue });
const integer = (path: string, label: string, defaultValue: number, min: number, max: number): Field => ({ path, label, kind: "integer", default: defaultValue, min, max });
const decimal = (path: string, label: string, defaultValue: number, min: number, max: number): Field => ({ path, label, kind: "decimal", default: defaultValue, min, max });
const color = (path: string, label: string, defaultValue: string): Field => ({ path, label, kind: "color", default: defaultValue, max: 7 });
const choice = (path: string, label: string, defaultValue: string, options: string[]): Field => ({ path, label, kind: "enum", default: defaultValue, options });

export const groups: Record<string, Group> = {
  security: { label: "Bảo mật", bucket: "config", fields: [
    bool("anti_raid_enabled", "Chống raid", true), bool("anti_nuke_enabled", "Chống phá hoại", true), bool("anti_scam_enabled", "Chống lừa đảo", true),
    integer("join_limit", "Ngưỡng lượt tham gia", 8, 2, 1000), integer("join_window", "Cửa sổ tham gia (giây)", 15, 1, 3600), integer("nuke_limit", "Ngưỡng chống phá hoại", 3, 1, 100), integer("age_days", "Tuổi tài khoản tối thiểu (ngày)", 7, 0, 3650),
    id("trap", "ID kênh honeypot", false), id("logs", "ID kênh nhật ký bảo mật", false), id("alerts", "ID kênh cảnh báo staff", false), id("room", "ID kênh cách ly", false),
    choice("verify_mode", "Chế độ xác minh", "button", ["button", "captcha"]), id("verify_member_role_id", "ID vai trò xác minh"), ids("verify_exempt_channel_ids", "ID kênh miễn xác minh"), ids("whitelisted_user_ids", "ID thành viên miễn trừ"),
  ]},
  greeter: { label: "Chào mừng", bucket: "config", fields: [
    bool("greeter.welcome_1_enabled", "Bật chào mừng 1"), id("greeter.welcome_1_channel_id", "ID kênh chào mừng 1"), bool("greeter.welcome_1_use_embed", "Dùng khung chào mừng 1", true), text("greeter.welcome_1_outside_text", "Tin nhắn chào mừng 1"), text("greeter.welcome_1_title", "Tiêu đề chào mừng 1", "", 256), text("greeter.welcome_1_description", "Nội dung chào mừng 1", "", 3500), url("greeter.welcome_1_banner_url", "Ảnh chào mừng 1"), choice("greeter.welcome_1_thumbnail_mode", "Ảnh đại diện chào mừng 1", "user", ["user", "server", "none"]),
    bool("greeter.welcome_2_enabled", "Bật chào mừng 2"), id("greeter.welcome_2_channel_id", "ID kênh chào mừng 2"), bool("greeter.welcome_2_use_embed", "Dùng khung chào mừng 2"), text("greeter.welcome_2_outside_text", "Tin nhắn chào mừng 2"), text("greeter.welcome_2_title", "Tiêu đề chào mừng 2", "", 256), text("greeter.welcome_2_description", "Nội dung chào mừng 2", "", 3500), url("greeter.welcome_2_banner_url", "Ảnh chào mừng 2"), choice("greeter.welcome_2_thumbnail_mode", "Ảnh đại diện chào mừng 2", "user", ["user", "server", "none"]),
    bool("greeter.goodbye_enabled", "Bật tạm biệt"), id("greeter.goodbye_channel_id", "ID kênh tạm biệt"), bool("greeter.goodbye_use_embed", "Dùng khung tạm biệt", true), text("greeter.goodbye_outside_text", "Tin nhắn tạm biệt"), text("greeter.goodbye_title", "Tiêu đề tạm biệt", "", 256), text("greeter.goodbye_description", "Nội dung tạm biệt", "", 3500), url("greeter.goodbye_banner_url", "Ảnh tạm biệt"), choice("greeter.goodbye_thumbnail_mode", "Ảnh đại diện tạm biệt", "user", ["user", "server", "none"]), ids("greeter.auto_role_ids", "ID vai trò tự động"),
  ]},
  booster: { label: "Cảm ơn Booster", bucket: "booster_config", fields: [
    bool("enabled", "Bật lời cảm ơn"), id("channel_id", "ID kênh cảm ơn"),
    text("title", "Tiêu đề", "💖 CẢM ƠN BOOSTER ĐÃ TIẾP SỨC CHO {server}!", 220),
    text("description", "Lời cảm ơn", "Cảm ơn {user} đã đồng hành và tiếp sức cho **{server}**! 💖", 1800),
    color("accent_color", "Màu chủ đề (#RRGGBB)", "#F47FFF"), url("banner_url", "URL ảnh banner"),
    choice("thumbnail_mode", "Ảnh góc", "member", ["member", "server", "none"]),
    integer("reward_mooncoin", "MoonCoin thưởng", 0, 0, 1000000000), integer("reward_xp", "XP thành viên thưởng", 0, 0, 1000000000),
    bool("ping_booster", "Nhắc tên booster", true), bool("dm_thank_you", "Gửi lời cảm ơn qua DM"),
  ]},
  leveling: { label: "Cấp độ thành viên", bucket: "leveling_config", fields: [
    bool("enabled", "Bật hệ thống cấp độ", true), bool("chat_enabled", "Nhận XP qua chat", true), bool("voice_enabled", "Nhận XP qua voice", true),
    integer("xp_per_message_min", "XP chat tối thiểu", 15, 0, 10000), integer("xp_per_message_max", "XP chat tối đa", 25, 0, 10000),
    integer("message_cooldown_seconds", "Thời gian chờ chat (giây)", 60, 0, 86400), integer("voice_xp_per_minute", "XP mỗi phút voice", 10, 0, 10000),
    decimal("booster_xp_multiplier", "Hệ số XP cho booster", 1.5, 1, 10), bool("announce_level_up", "Thông báo lên cấp", true),
    id("level_up_channel_id", "ID kênh thông báo lên cấp"), text("level_up_template", "Lời chúc lên cấp", "🎉 Chúc mừng {user} đã thăng lên **Level {level}**!", 500),
    ids("ignored_channel_ids", "ID kênh bỏ qua XP"), ids("ignored_role_ids", "ID vai trò bỏ qua XP"), bool("stack_role_rewards", "Giữ các vai trò thưởng cũ", true),
  ]},
  birthday: { label: "Sinh nhật", bucket: "config", fields: [bool("birthday.enabled", "Bật sinh nhật", true), id("birthday.channel_id", "ID kênh sinh nhật"), id("birthday.birthday_role_id", "ID vai trò sinh nhật"), integer("birthday.reward_mooncoin", "Điểm thưởng", 5000, 0, 100000000000)] },
  server: { label: "Server & tiện ích", bucket: "config", fields: [choice("language", "Ngôn ngữ", "vi", ["vi", "en"]), choice("mode", "Chế độ lọc kênh", "BLACKLIST", ["BLACKLIST", "WHITELIST"]), ids("channels", "ID kênh giải trí"), bool("economy", "Bật MoonCoin", true), bool("marriage", "Bật kết hôn", true)] },
  audit: { label: "Nhật ký server", bucket: "audit_log_config", fields: [bool("enabled", "Bật nhật ký"), id("master_log_channel_id", "ID kênh mặc định"), id("message_log_channel_id", "ID kênh tin nhắn"), id("member_log_channel_id", "ID kênh thành viên"), id("voice_log_channel_id", "ID kênh thoại"), id("server_log_channel_id", "ID kênh server"), ids("ignored_channel_ids", "ID kênh bỏ qua"), bool("ignore_bots", "Bỏ qua bot", true)] },
  voice: { label: "Phòng thoại tạm", bucket: "temp_voice_config", fields: [bool("enabled", "Bật phòng tạm", true), id("hub_channel_id", "ID kênh tạo phòng"), id("category_id", "ID danh mục"), text("default_name_template", "Tên phòng mặc định", "🔊 Phòng của {user}", 100), integer("max_rooms_per_guild", "Số phòng tối đa", 25, 1, 100), ids("blacklisted_user_ids", "ID thành viên bị chặn")] },
  ticket: { label: "Ticket", bucket: "ticket_config", fields: [bool("enabled", "Bật ticket", true), integer("max_open_per_user", "Ticket đang mở tối đa / người", 2, 1, 10), ids("staff_role_ids", "ID vai trò hỗ trợ"), id("log_channel_id", "ID kênh nhật ký")] },
  confession: { label: "Confession", bucket: "confession_config", fields: [bool("enabled", "Bật confession", true), bool("require_approval", "Duyệt trước khi đăng", true), integer("cooldown_seconds", "Thời gian chờ (giây)", 120, 10, 3600), { path: "blocked_words", label: "Từ bị chặn (mỗi dòng một từ)", kind: "words", default: "", max: 100 }, ids("banned_user_ids", "ID thành viên bị chặn")] },
};

export function getPath(value: unknown, path: string): unknown {
  let current: unknown = value;
  for (const part of path.split(".")) {
    if (!current || typeof current !== "object") return undefined;
    current = (current as Record<string, unknown>)[part];
  }
  return current;
}
