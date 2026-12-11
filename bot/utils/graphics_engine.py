from __future__ import annotations

import asyncio
import inspect
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps

from bot.economy.config import VN_TZ
from bot.utils.rank_card import RANK_FONT
from bot.utils.rank_card import render_rank_card as _render_rank_card_impl

_FALLBACK_FONTS: tuple[Path, ...] = (
    RANK_FONT,
    Path("C:/Windows/Fonts/segoeui.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
)
_MAX_AVATAR_BYTES = 4_000_000

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


def _load_font(size: int) -> FontType:
    for candidate in _FALLBACK_FONTS:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _parse_hex_rgb(hex_color: str | None, default: tuple[int, int, int]) -> tuple[int, int, int]:
    if not hex_color:
        return default
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return default
    try:
        raw = bytes.fromhex(cleaned)
        return (raw[0], raw[1], raw[2])
    except ValueError:
        return default


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font: FontType, max_width: float) -> str:
    clean = (text or "").replace("\n", " ").strip() or "Unknown"
    if draw.textlength(clean, font=font) <= max_width:
        return clean
    trimmed = clean[:80]
    while trimmed and draw.textlength(f"{trimmed}…", font=font) > max_width:
        trimmed = trimmed[:-1]
    return f"{trimmed.rstrip()}…" if trimmed else "…"


def _paste_circular_avatar(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    avatar_bytes: bytes | None,
    box: tuple[int, int, int, int],
    *,
    ring_color: tuple[int, int, int] | str,
    ring_width: int = 5,
    fallback_initial: str = "M",
) -> None:
    x0, y0, x1, y1 = box
    draw.ellipse((x0 - ring_width, y0 - ring_width, x1 + ring_width, y1 + ring_width), fill=ring_color)
    width = x1 - x0
    height = y1 - y0
    pasted = False
    if avatar_bytes and 0 < len(avatar_bytes) <= _MAX_AVATAR_BYTES:
        try:
            with Image.open(BytesIO(avatar_bytes)) as src:
                portrait = ImageOps.fit(src.convert("RGB"), (width, height))
            mask = Image.new("L", (width, height), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, width - 1, height - 1), fill=255)
            canvas.paste(portrait, (x0, y0), mask)
            pasted = True
        except (OSError, ValueError):
            pasted = False

    if not pasted:
        draw.ellipse(box, fill="#2B2F42")
        initial = (fallback_initial.strip()[:1] or "M").upper()
        font = _load_font(max(18, width // 3))
        tw = draw.textlength(initial, font=font)
        draw.text(
            (x0 + (width - tw) / 2, y0 + height * 0.27),
            initial,
            font=font,
            fill="#F4F4FA",
        )


def _draw_progress_bar(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    ratio: float,
    rgb: tuple[int, int, int],
) -> None:
    x0, y0, x1, y1 = box
    height = y1 - y0
    radius = max(4, height // 2)
    draw.rounded_rectangle(box, radius=radius, fill="#2A2E3F")
    clamped = max(0.0, min(1.0, float(ratio)))
    fill_w = int((x1 - x0) * clamped)
    if fill_w <= 0:
        return
    grad = Image.new("RGB", (fill_w, height))
    gdraw = ImageDraw.Draw(grad)
    for px in range(fill_w):
        blend = px / max(1, fill_w - 1)
        col = (
            min(255, round(rgb[0] + (255 - rgb[0]) * 0.28 * blend)),
            min(255, round(rgb[1] + (255 - rgb[1]) * 0.28 * blend)),
            min(255, round(rgb[2] + (255 - rgb[2]) * 0.28 * blend)),
        )
        gdraw.line((px, 0, px, height - 1), fill=col)
    mask = Image.new("L", (fill_w, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, fill_w - 1, height - 1),
        radius=min(radius, max(1, fill_w // 2)),
        fill=255,
    )
    canvas.paste(grad, (x0, y0), mask)


async def read_user_avatar(user: object, *, timeout: float = 4.0) -> bytes | None:
    avatar = getattr(user, "display_avatar", None)
    reader = getattr(avatar, "read", None)
    if reader is None or not inspect.iscoroutinefunction(reader):
        return None
    try:
        data = await asyncio.wait_for(reader(), timeout=timeout)
    except (
        OSError,
        TimeoutError,
        discord.HTTPException,
        AttributeError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        return None
    return data if isinstance(data, bytes) and data else None


def attach_gallery_to_v2(view: discord.ui.LayoutView, filename: str) -> None:
    if not view.children:
        return
    container = view.children[0]
    if not isinstance(container, discord.ui.Container):
        return
    gallery: discord.ui.MediaGallery[Any] = discord.ui.MediaGallery(
        discord.MediaGalleryItem(media=f"attachment://{filename}")
    )
    children = list(container.children)
    if (
        children
        and isinstance(children[-1], discord.ui.TextDisplay)
        and children[-1].content.startswith("-# ")
    ):
        footer = children[-1]
        container.remove_item(footer)
        container.add_item(gallery)
        container.add_item(footer)
    else:
        container.add_item(gallery)


def render_rank_card(
    name: str,
    avatar: bytes | None,
    rank: int,
    level: int,
    current: int,
    needed: int,
    messages: int,
    minutes: int,
    accent: str = "#C8B6FF",
    status: str = "offline",
    lang: str = "vi",
    *,
    booster: bool = False,
    winter_theme: bool = False,
    seasonal_theme: Literal["none", "winter", "tet"] = "none",
) -> bytes:
    """Render a 934x282 rank card PNG synchronously; run via asyncio.to_thread."""
    return _render_rank_card_impl(
        name,
        avatar or b"",
        rank,
        level,
        current,
        needed,
        messages,
        minutes,
        accent,
        status,
        lang,
        booster=booster,
        winter_theme=winter_theme,
        seasonal_theme=seasonal_theme,
    )


def render_marriage_certificate(
    partner_a_name: str,
    partner_b_name: str,
    avatar_a: bytes | None = None,
    avatar_b: bytes | None = None,
    *,
    married_at: int = 0,
    cert_id: int = 0,
    love_points: int = 0,
    streak: int = 0,
    home_tier: int = 0,
    guild_name: str = "Moonys Community",
    ring_name: str | None = None,
    is_royal_gold: bool = False,
    lang: str = "vi",
) -> bytes:
    """Render a 1000x420 marriage certificate PNG synchronously; run via asyncio.to_thread."""
    if is_royal_gold:
        bg_outer = "#16120A"
        card_outer = "#1E180D"
        card_inner = "#261E10"
        accent_primary = "#F1C40F"
        accent_secondary = "#FFD700"
        title_color = "#FFE680"
        sub_color = "#F3D98B"
        emblem_fill = "#332812"
        stats_bg = "#302612"
        stats_color = "#FFF2B2"
    else:
        bg_outer = "#120E1A"
        card_outer = "#1B1526"
        card_inner = "#1F182C"
        accent_primary = "#FF6B8B"
        accent_secondary = "#F5B041"
        title_color = "#FFD1DC"
        sub_color = "#D6C2E8"
        emblem_fill = "#2D1E3E"
        stats_bg = "#261D36"
        stats_color = "#F8DDE6"

    image = Image.new("RGB", (1000, 420), bg_outer)
    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle(
        (10, 10, 989, 409), radius=26, fill=card_outer, outline=accent_primary, width=3
    )
    draw.rounded_rectangle(
        (22, 22, 977, 397), radius=20, fill=card_inner, outline=accent_secondary, width=1
    )

    f_header = _load_font(30)
    f_sub = _load_font(18)
    f_name = _load_font(24)
    f_meta = _load_font(17)

    header_title = (
        "GIẤY CHỨNG NHẬN KẾT HÔN" if lang == "vi" else "MARRIAGE CERTIFICATE"
    )
    hw = draw.textlength(header_title, font=f_header)
    draw.text(((1000 - hw) / 2, 38), header_title, font=f_header, fill=title_color)

    sub_parts = [guild_name]
    if cert_id:
        sub_parts.append(f"#{cert_id}")
    if is_royal_gold:
        sub_parts.append(
            "★ Đặc Quyền Owner BOT" if lang == "vi" else "★ Owner BOT Exclusive"
        )
    elif ring_name:
        clean_ring = ring_name.lstrip("💍🥈🥇💎👑 ").strip()
        if clean_ring:
            sub_parts.append(clean_ring)
    sub_text = "  •  ".join(sub_parts)
    sub_fit = _fit_text(draw, sub_text, f_sub, 840)
    sw = draw.textlength(sub_fit, font=f_sub)
    draw.text(((1000 - sw) / 2, 78), sub_fit, font=f_sub, fill=sub_color)

    _paste_circular_avatar(
        image,
        draw,
        avatar_a,
        (170, 122, 318, 270),
        ring_color=accent_primary,
        ring_width=5,
        fallback_initial=partner_a_name,
    )
    _paste_circular_avatar(
        image,
        draw,
        avatar_b,
        (682, 122, 830, 270),
        ring_color=accent_primary,
        ring_width=5,
        fallback_initial=partner_b_name,
    )

    draw.line((345, 196, 452, 196), fill=accent_secondary, width=2)
    draw.line((548, 196, 655, 196), fill=accent_secondary, width=2)
    draw.ellipse((460, 156, 540, 236), fill=emblem_fill, outline=accent_primary, width=3)
    draw.ellipse((480, 178, 502, 200), fill=accent_primary)
    draw.ellipse((498, 178, 520, 200), fill=accent_primary)
    draw.polygon([(480, 192), (520, 192), (500, 217)], fill=accent_primary)

    name_a = _fit_text(draw, partner_a_name, f_name, 340)
    name_b = _fit_text(draw, partner_b_name, f_name, 340)
    na_w = draw.textlength(name_a, font=f_name)
    nb_w = draw.textlength(name_b, font=f_name)
    draw.text((244 - na_w / 2, 286), name_a, font=f_name, fill="#FFFFFF")
    draw.text((756 - nb_w / 2, 286), name_b, font=f_name, fill="#FFFFFF")

    date_str = (
        datetime.fromtimestamp(married_at, tz=VN_TZ).strftime("%d/%m/%Y")
        if married_at > 0
        else datetime.now(VN_TZ).strftime("%d/%m/%Y")
    )
    if lang == "vi":
        stats_text = (
            f"Ngày cưới: {date_str}   •   Điểm yêu thương: {love_points:,}   "
            f"•   Chuỗi ngày: {streak:,}   •   Tổ ấm: Cấp {home_tier}"
        )
    else:
        stats_text = (
            f"Married: {date_str}   •   Love Points: {love_points:,}   "
            f"•   Streak: {streak:,}   •   Home: Tier {home_tier}"
        )
    stats_fit = _fit_text(draw, stats_text, f_meta, 900)
    stw = draw.textlength(stats_fit, font=f_meta)
    draw.rounded_rectangle((60, 336, 940, 378), radius=14, fill=stats_bg)
    draw.text(((1000 - stw) / 2, 346), stats_fit, font=f_meta, fill=stats_color)

    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def render_profile_card(
    name: str,
    avatar: bytes | None = None,
    *,
    role_badge: str = "Member",
    rank: int = 1,
    chat_level: int = 0,
    chat_xp_current: int = 0,
    chat_xp_needed: int = 100,
    messages: int = 0,
    voice_minutes: int = 0,
    wallet: int = 0,
    infinite_balance: bool = False,
    infinite_exp: bool = False,
    bank: int = 0,
    econ_level: int = 1,
    daily_streak: int = 0,
    zoo_points: int = 0,
    cookies: int = 0,
    partner_name: str | None = None,
    accent: str = "#C8B6FF",
    status: str = "offline",
    booster: bool = False,
    lang: str = "vi",
) -> bytes:
    """Render a 960x480 unified user profile card PNG synchronously; run via asyncio.to_thread."""
    rgb = _parse_hex_rgb(accent, (200, 182, 255))
    image = Image.new("RGB", (960, 480), "#0E111B")
    draw = ImageDraw.Draw(image)

    draw.rounded_rectangle((8, 8, 951, 471), radius=26, fill="#151928", outline=rgb, width=2)
    # Header banner strip
    header_bg = (
        max(18, rgb[0] // 4),
        max(20, rgb[1] // 4),
        max(32, rgb[2] // 4),
    )
    draw.rounded_rectangle((12, 12, 947, 152), radius=22, fill=header_bg)

    f_title = _load_font(32)
    f_badge = _load_font(18)
    f_section = _load_font(20)
    f_value = _load_font(22)
    f_small = _load_font(16)

    _paste_circular_avatar(
        image,
        draw,
        avatar,
        (38, 48, 182, 192),
        ring_color=rgb,
        ring_width=5,
        fallback_initial=name,
    )
    status_col = {
        "online": "#43B581",
        "idle": "#FAA61A",
        "dnd": "#F04747",
    }.get(status, "#747F8D")
    draw.ellipse((150, 160, 182, 192), fill="#151928")
    draw.ellipse((155, 165, 177, 187), fill=status_col)

    clean_name = _fit_text(draw, name, f_title, 540)
    draw.text((210, 46), clean_name, font=f_title, fill="#FFFFFF")

    badge_str = f"★ {role_badge}" + ("  •  💎 Server Booster" if booster else "")
    draw.text((210, 92), _fit_text(draw, badge_str, f_badge, 680), font=f_badge, fill=rgb)

    lvl_str = "∞" if infinite_exp else str(chat_level)
    rank_tag = f"#{rank}  •  Level {lvl_str}"
    rt_w = draw.textlength(rank_tag, font=f_section)
    draw.rounded_rectangle((922 - int(rt_w) - 28, 46, 926, 86), radius=12, fill="#1E2337")
    draw.text((924 - rt_w - 14, 54), rank_tag, font=f_section, fill="#F5B041")

    # XP Progress Bar
    if infinite_exp:
        xp_label = (
            "Tiến độ cấp độ máy chủ: ∞ / ∞ EXP"
            if lang == "vi"
            else "Server Level Progress: ∞ / ∞ EXP"
        )
        xp_ratio = 1.0
    else:
        xp_label = (
            f"Tiến độ cấp độ máy chủ: {chat_xp_current:,} / {max(1, chat_xp_needed):,} XP"
            if lang == "vi"
            else f"Server Level Progress: {chat_xp_current:,} / {max(1, chat_xp_needed):,} XP"
        )
        xp_ratio = chat_xp_current / max(1, chat_xp_needed)
    draw.text((210, 164), xp_label, font=f_small, fill="#C9CCE0")
    _draw_progress_bar(
        image,
        draw,
        (210, 192, 922, 214),
        xp_ratio,
        rgb,
    )

    # Stat Grid (2 rows x 3 columns)
    total_mc = wallet + bank
    wallet_tile_primary = "∞ MC" if infinite_balance else f"{wallet:,} MC"
    if lang == "vi":
        wallet_tile_sub = (
            "Vô Cực MoonCoin"
            if infinite_balance
            else ("Đang nợ" if wallet < 0 else f"Tổng: {total_mc:,} MC")
        )
    else:
        wallet_tile_sub = (
            "Infinite MoonCoin"
            if infinite_balance
            else ("In Debt" if wallet < 0 else f"Total: {total_mc:,} MC")
        )
    partner_text = (
        partner_name
        if partner_name
        else ("Độc thân" if lang == "vi" else "Single")
    )
    econ_lvl_display = "∞" if infinite_exp else str(econ_level)
    if lang == "vi":
        tiles: list[tuple[str, str, str]] = [
            ("VÍ MOONCOIN", wallet_tile_primary, wallet_tile_sub),
            ("NGÂN HÀNG", f"{bank:,} MC", f"Cấp KT: Lv.{econ_lvl_display}"),
            ("CHUỖI & BÁNH", f"{daily_streak:,} ngày", f"Cookies: {cookies:,}"),
            ("HOẠT ĐỘNG CHAT", f"{messages:,} tin", f"Hạng #{rank}"),
            ("PHÒNG THOẠI", f"{voice_minutes / 60:.1f} giờ", f"{voice_minutes:,} phút"),
            ("HÔN NHÂN & ZOO", _fit_text(draw, partner_text, f_value, 250), f"Zoo: {zoo_points:,} đ"),
        ]
    else:
        tiles = [
            ("WALLET", wallet_tile_primary, wallet_tile_sub),
            ("BANK", f"{bank:,} MC", f"Econ Lv.{econ_lvl_display}"),
            ("STREAK & COOKIES", f"{daily_streak:,} days", f"Cookies: {cookies:,}"),
            ("CHAT MESSAGES", f"{messages:,}", f"Rank #{rank}"),
            ("VOICE ACTIVITY", f"{voice_minutes / 60:.1f} hrs", f"{voice_minutes:,} mins"),
            ("MARRIAGE & ZOO", _fit_text(draw, partner_text, f_value, 250), f"Zoo: {zoo_points:,} pts"),
        ]

    col_w = 286
    row_h = 104
    start_x = 38
    start_y = 238
    gap_x = 14
    gap_y = 14

    for idx, (label, primary, secondary) in enumerate(tiles):
        col = idx % 3
        row = idx // 3
        tx0 = start_x + col * (col_w + gap_x)
        ty0 = start_y + row * (row_h + gap_y)
        tx1 = tx0 + col_w
        ty1 = ty0 + row_h
        draw.rounded_rectangle((tx0, ty0, tx1, ty1), radius=16, fill="#1D2235", outline="#2B324D", width=1)
        draw.text((tx0 + 16, ty0 + 12), label, font=f_small, fill="#9BA2C0")
        draw.text((tx0 + 16, ty0 + 38), _fit_text(draw, primary, f_value, col_w - 32), font=f_value, fill="#FFFFFF")
        draw.text((tx0 + 16, ty0 + 72), _fit_text(draw, secondary, f_small, col_w - 32), font=f_small, fill=rgb)

    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


__all__ = (
    "attach_gallery_to_v2",
    "read_user_avatar",
    "render_marriage_certificate",
    "render_profile_card",
    "render_rank_card",
)
