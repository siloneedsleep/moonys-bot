from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord

from bot.cogs.giveaway import parse_hex_color
from bot.database.models import BirthdayConfig
from bot.utils.discord_io import Problem
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, t

MIN_BIRTH_YEAR = 1950
MIN_BIRTH_AGE_YEARS = 5
VIETNAM_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")
_FALLBACK_TZ: dict[str, tzinfo] = {
    "asia/ho_chi_minh": VIETNAM_TZ,
    "asia/saigon": VIETNAM_TZ,
    "asia/bangkok": timezone(timedelta(hours=7), name="Asia/Bangkok"),
    "utc": UTC,
    "etc/utc": UTC,
}
_PLACEHOLDER_RE = re.compile(r"\{(user|username|age|age_text|reward|server)\}")
_TRUE_TOKENS = frozenset({"yes", "y", "true", "1", "on", "có", "co", "bật", "bat"})
_FALSE_TOKENS = frozenset(
    {"no", "n", "false", "0", "off", "không", "khong", "tắt", "tat"}
)

_ZODIAC_RANGES: tuple[tuple[int, int, str, str, str], ...] = (
    (1, 19, "♑", "Ma Kết", "Capricorn"),
    (2, 18, "♒", "Bảo Bình", "Aquarius"),
    (3, 20, "♓", "Song Ngư", "Pisces"),
    (4, 19, "♈", "Bạch Dương", "Aries"),
    (5, 20, "♉", "Kim Ngưu", "Taurus"),
    (6, 20, "♊", "Song Tử", "Gemini"),
    (7, 22, "♋", "Cự Giải", "Cancer"),
    (8, 22, "♌", "Sư Tử", "Leo"),
    (9, 22, "♍", "Xử Nữ", "Virgo"),
    (10, 22, "♎", "Thiên Bình", "Libra"),
    (11, 21, "♏", "Bọ Cạp", "Scorpio"),
    (12, 21, "♐", "Nhân Mã", "Sagittarius"),
    (12, 31, "♑", "Ma Kết", "Capricorn"),
)


def resolve_timezone(tz_name: str | None) -> tzinfo:
    cleaned = (tz_name or "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return _FALLBACK_TZ.get(cleaned.lower(), VIETNAM_TZ)


def format_utc_offset(tz: tzinfo, now_utc: datetime | None = None) -> str:
    ref = now_utc or datetime.now(UTC)
    offset = ref.astimezone(tz).utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    return f"UTC{sign}{hours}" if minutes == 0 else f"UTC{sign}{hours}:{minutes:02d}"


def validate_birthday_date(
    day: int,
    month: int,
    year: int | None,
    *,
    current_year: int,
) -> tuple[int, int, int | None]:
    max_year = current_year - MIN_BIRTH_AGE_YEARS
    if year is not None and not (MIN_BIRTH_YEAR <= year <= max_year):
        raise Problem.from_key(
            "birthday.err.year_range",
            min_year=MIN_BIRTH_YEAR,
            max_year=max_year,
        )
    check_year = year if year is not None else 2000
    try:
        date(check_year, month, day)
    except ValueError as exc:
        raise Problem.from_key("birthday.err.invalid_date") from exc
    return day, month, year


def effective_birthday_for_year(day: int, month: int, year: int) -> date:
    if month == 2 and day == 29 and not calendar.isleap(year):
        return date(year, 2, 28)
    return date(year, month, day)


def is_birthday_today(day: int, month: int, today: date) -> bool:
    return effective_birthday_for_year(day, month, today.year) == today


def next_birthday_info(
    day: int,
    month: int,
    *,
    now: datetime,
    announce_hour: int = 0,
) -> tuple[date, int, int, bool]:
    today = now.date()
    is_today = is_birthday_today(day, month, today)
    this_year_date = effective_birthday_for_year(day, month, today.year)
    this_year_dt = datetime(
        this_year_date.year,
        this_year_date.month,
        this_year_date.day,
        announce_hour,
        0,
        0,
        tzinfo=now.tzinfo,
    )
    if this_year_date > today or (this_year_date == today and this_year_dt > now):
        next_date = this_year_date
        next_dt = this_year_dt
    else:
        next_date = effective_birthday_for_year(day, month, today.year + 1)
        next_dt = datetime(
            next_date.year,
            next_date.month,
            next_date.day,
            announce_hour,
            0,
            0,
            tzinfo=now.tzinfo,
        )
    days_until = 0 if is_today else (next_date - today).days
    return next_date, int(next_dt.timestamp()), days_until, is_today


def current_age(day: int, month: int, year: int, today: date) -> int:
    eff = effective_birthday_for_year(day, month, today.year)
    return today.year - year - (1 if today < eff else 0)


def zodiac_sign(day: int, month: int, lang: str = DEFAULT_LANGUAGE) -> str:
    for end_month, end_day, emoji, vi_name, en_name in _ZODIAC_RANGES:
        if (month, day) <= (end_month, end_day):
            label = en_name if lang == "en" else vi_name
            return f"{emoji} {label}"
    return "♑ Capricorn" if lang == "en" else "♑ Ma Kết"


def format_birthday_date(day: int, month: int, year: int | None = None) -> str:
    if year is not None:
        return f"{day:02d}/{month:02d}/{year}"
    return f"{day:02d}/{month:02d}"


def parse_bool_flag(raw: str) -> bool:
    cleaned = (raw or "").strip().lower()
    if cleaned in _TRUE_TOKENS:
        return True
    if cleaned in _FALSE_TOKENS:
        return False
    raise Problem.from_key("birthday.err.ping_bool")


def render_birthday_text(
    template: str,
    *,
    member: discord.Member,
    guild: discord.Guild,
    age: int | None,
    reward_mooncoin: int,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> str:
    if not template:
        return ""
    age_str = str(age) if age is not None else ""
    age_text = t(lang, "birthday.age_text", age=age) if age is not None else ""
    mapping = {
        "user": member.mention,
        "username": member.display_name,
        "age": age_str,
        "age_text": age_text,
        "reward": f"{reward_mooncoin:,}",
        "server": guild.name,
    }
    rendered = _PLACEHOLDER_RE.sub(
        lambda match: mapping[match.group(1)],
        template.replace("\\n", "\n"),
    )
    return resolve_emoji_shortcodes(rendered.strip(), guild, bot=bot)


def build_birthday_celebration_payload(
    guild: discord.Guild,
    member: discord.Member,
    cfg: BirthdayConfig,
    *,
    age: int | None,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> tuple[str, discord.Embed, discord.AllowedMentions]:
    outside = render_birthday_text(
        cfg.outside_text,
        member=member,
        guild=guild,
        age=age,
        reward_mooncoin=cfg.reward_mooncoin,
        lang=lang,
        bot=bot,
    )
    if cfg.ping_everyone and "@everyone" not in outside:
        outside = f"@everyone {outside}".strip()
    title = (
        render_birthday_text(
            cfg.embed_title,
            member=member,
            guild=guild,
            age=age,
            reward_mooncoin=cfg.reward_mooncoin,
            lang=lang,
            bot=bot,
        )
        or f"🎉 HAPPY BIRTHDAY {member.display_name}!"
    )
    description = render_birthday_text(
        cfg.embed_description,
        member=member,
        guild=guild,
        age=age,
        reward_mooncoin=cfg.reward_mooncoin,
        lang=lang,
        bot=bot,
    )
    embed = EmbedFactory.build(title, description, Tone.LOVE, lang=lang)
    embed.color = parse_hex_color(cfg.embed_color, fallback=Tone.LOVE.value)
    avatar = getattr(member, "display_avatar", None)
    if avatar is not None and getattr(avatar, "url", None):
        embed.set_thumbnail(url=avatar.url)
    if cfg.embed_banner_url:
        embed.set_image(url=cfg.embed_banner_url)

    allowed_mentions = (
        discord.AllowedMentions(everyone=True, users=True, roles=False)
        if cfg.ping_everyone
        else discord.AllowedMentions(everyone=False, users=[member], roles=False)
    )
    return outside, embed, allowed_mentions
