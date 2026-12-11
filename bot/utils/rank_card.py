from __future__ import annotations

import hashlib
import math
import random
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from bot.utils.i18n import t

RANK_FONT = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "NotoSans.ttf"
SeasonalTheme = Literal["none", "winter", "tet"]


def _draw_snowflake_crystal(
    draw: Any, cx: int, cy: int, radius: int, color: tuple[int, int, int, int]
) -> None:
    for step in range(3):
        angle = step * (math.pi / 3.0)
        dx = round(math.cos(angle) * radius)
        dy = round(math.sin(angle) * radius)
        draw.line((cx - dx, cy - dy, cx + dx, cy + dy), fill=color, width=1)
    draw.ellipse((cx - 1, cy - 1, cx + 1, cy + 1), fill=color)


def _apply_winter_underlay(base: Any, seed_key: str) -> Any:
    from PIL import Image, ImageDraw

    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Soft icy-blue top frost rim
    for y in range(22):
        fade = 1.0 - (y / 22.0)
        alpha = round(88 * (fade * fade))
        odraw.line((10, y + 1, 923, y + 1), fill=(116, 192, 252, alpha))
    odraw.rounded_rectangle(
        (2, 1, 931, 280), radius=23, outline=(165, 216, 255, 95), width=2
    )

    # Subtle cold glow around the avatar ring (center 114, 142)
    for ring_offset in range(18, 0, -2):
        r = 90 + ring_offset
        alpha = round(14 + (18 - ring_offset) * 3.2)
        odraw.ellipse(
            (114 - r, 142 - r, 114 + r, 142 + r),
            fill=(116, 192, 252, min(72, alpha)),
        )

    # Deterministic translucent falling snowflakes & micro-crystals
    digest = hashlib.sha256(seed_key.encode("utf-8", errors="ignore")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    for idx in range(38):
        sx = rng.randint(18, 916)
        sy = rng.randint(12, 268)
        # Keep text block area subtle so typography stays ultra-crisp
        in_text_zone = 225 <= sx <= 895 and 34 <= sy <= 245
        max_alpha = 58 if in_text_zone else 155
        min_alpha = 26 if in_text_zone else 70
        alpha = rng.randint(min_alpha, max_alpha)
        tone = (165, 216, 255, alpha) if idx % 2 == 0 else (232, 246, 255, alpha)
        if idx % 5 == 0 and not in_text_zone:
            _draw_snowflake_crystal(odraw, sx, sy, rng.randint(4, 6), tone)
        else:
            rad = 1 if in_text_zone else rng.randint(1, 3)
            odraw.ellipse((sx - rad, sy - rad, sx + rad, sy + rad), fill=tone)

    card_mask = Image.new("L", base.size, 0)
    ImageDraw.Draw(card_mask).rounded_rectangle((0, 0, 933, 281), radius=24, fill=255)
    clipped = Image.new("RGBA", base.size, (0, 0, 0, 0))
    clipped.paste(overlay, (0, 0), card_mask)
    return Image.alpha_composite(base.convert("RGBA"), clipped).convert("RGB")


def _draw_blossom_flower(
    draw: Any,
    cx: int,
    cy: int,
    radius: int,
    petal_color: tuple[int, int, int, int],
    pistil_color: tuple[int, int, int, int],
    rotation: float,
) -> None:
    for idx in range(5):
        angle = rotation + idx * (2.0 * math.pi / 5.0)
        px = round(cx + math.cos(angle) * radius * 0.68)
        py = round(cy + math.sin(angle) * radius * 0.68)
        pr = max(2, round(radius * 0.48))
        draw.ellipse((px - pr, py - pr, px + pr, py + pr), fill=petal_color)
    cr = max(1, round(radius * 0.26))
    draw.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=pistil_color)


def _apply_tet_underlay(base: Any, seed_key: str) -> Any:
    from PIL import Image, ImageDraw

    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    for y in range(24):
        fade = 1.0 - (y / 24.0)
        alpha = round(96 * (fade * fade))
        r_col = round(217 + (245 - 217) * (1.0 - fade))
        g_col = round(43 + (183 - 43) * (1.0 - fade) * 0.65)
        b_col = round(43 * fade)
        odraw.line((10, y + 1, 923, y + 1), fill=(r_col, g_col, b_col, alpha))
    odraw.rounded_rectangle(
        (2, 1, 931, 280), radius=23, outline=(245, 183, 0, 118), width=2
    )
    odraw.line((22, 2, 911, 2), fill=(255, 212, 59, 165), width=2)

    for ring_offset in range(18, 0, -2):
        r = 90 + ring_offset
        alpha = round(14 + (18 - ring_offset) * 3.1)
        odraw.ellipse(
            (114 - r, 142 - r, 114 + r, 142 + r),
            fill=(245, 183, 0, min(70, alpha)),
        )

    digest = hashlib.sha256((seed_key + ":tet2027").encode("utf-8", errors="ignore")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    for idx in range(36):
        bx = rng.randint(18, 916)
        by = rng.randint(12, 268)
        in_text_zone = 225 <= bx <= 895 and 34 <= by <= 245
        alpha = rng.randint(24, 54) if in_text_zone else rng.randint(80, 168)
        is_mai = idx % 2 == 0
        petal_rgb = (255, 212, 59) if is_mai else (255, 135, 171)
        pistil_rgb = (217, 43, 43) if is_mai else (255, 232, 163)
        petal_rgba = (*petal_rgb, alpha)
        pistil_rgba = (*pistil_rgb, min(220, alpha + 28))
        if idx % 4 == 0 and not in_text_zone:
            _draw_blossom_flower(
                odraw,
                bx,
                by,
                rng.randint(5, 7),
                petal_rgba,
                pistil_rgba,
                rng.random() * math.pi,
            )
        else:
            rx = 2 if in_text_zone else rng.randint(2, 4)
            ry = 1 if in_text_zone else rng.randint(1, 3)
            odraw.ellipse((bx - rx, by - ry, bx + rx, by + ry), fill=petal_rgba)

    card_mask = Image.new("L", base.size, 0)
    ImageDraw.Draw(card_mask).rounded_rectangle((0, 0, 933, 281), radius=24, fill=255)
    clipped = Image.new("RGBA", base.size, (0, 0, 0, 0))
    clipped.paste(overlay, (0, 0), card_mask)
    return Image.alpha_composite(base.convert("RGBA"), clipped).convert("RGB")


def render_rank_card(
    name: str,
    avatar: bytes,
    rank: int,
    level: int,
    current: int,
    needed: int,
    messages: int,
    minutes: int,
    accent: str,
    status: str = "offline",
    lang: str = "vi",
    *,
    booster: bool = False,
    winter_theme: bool = False,
    vip_frost_frame: bool = False,
    seasonal_theme: SeasonalTheme = "none",
    infinite_exp: bool = False,
) -> bytes:
    """Render the rank image synchronously; callers must use asyncio.to_thread."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    theme: SeasonalTheme = (
        seasonal_theme
        if seasonal_theme in ("winter", "tet")
        else ("winter" if winter_theme else "none")
    )
    if theme == "tet":
        bg_outer = "#190b0e"
        bg_card = "#231014"
    elif theme == "winter":
        bg_outer = "#0b1320"
        bg_card = "#111b2b"
    else:
        bg_outer = "#0d1018"
        bg_card = "#13151F"

    image = Image.new("RGB", (934, 282), bg_outer)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 933, 281), radius=24, fill=bg_card)
    if theme == "tet":
        image = _apply_tet_underlay(image, f"{name}:{rank}:{level}")
        draw = ImageDraw.Draw(image)
    elif theme == "winter":
        image = _apply_winter_underlay(image, f"{name}:{rank}:{level}")
        draw = ImageDraw.Draw(image)

    title: ImageFont.FreeTypeFont | ImageFont.ImageFont
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    small: ImageFont.FreeTypeFont | ImageFont.ImageFont
    try:
        title = ImageFont.truetype(str(RANK_FONT), 31)
        font = ImageFont.truetype(str(RANK_FONT), 22)
        small = ImageFont.truetype(str(RANK_FONT), 17)
    except OSError:
        title = font = small = ImageFont.load_default()

    if theme == "tet":
        default_rgb = (245, 183, 0)
    elif theme == "winter":
        default_rgb = (116, 192, 252)
    else:
        default_rgb = (200, 182, 255)

    if theme in ("winter", "tet") and accent.upper() == "#C8B6FF":
        rgb: tuple[int, ...] = default_rgb
    else:
        try:
            rgb = tuple(bytes.fromhex(accent.lstrip("#")))
            if len(rgb) != 3:
                raise ValueError("invalid accent")
        except ValueError:
            rgb = default_rgb

    ring = {"online": "#43b581", "idle": "#faa61a", "dnd": "#f04747"}.get(
        status, "#747f8d"
    )
    if theme == "tet":
        bar_fill: tuple[int, ...] = (217, 43, 43)
        ring_fill: tuple[int, ...] = (245, 183, 0)
        fallback_avatar_bg = "#3e1c22"
    elif theme == "winter":
        bar_fill = (165, 216, 255)
        ring_fill = (165, 216, 255)
        fallback_avatar_bg = "#2a3950"
    else:
        bar_fill = rgb
        ring_fill = rgb
        fallback_avatar_bg = "#393d50"

    draw.rounded_rectangle((0, 18, 6, 264), radius=3, fill=bar_fill)
    if vip_frost_frame:
        draw.rounded_rectangle(
            (3, 3, 930, 278), radius=22, outline=(255, 224, 102), width=2
        )
        draw.rounded_rectangle(
            (6, 6, 927, 275), radius=20, outline=(165, 216, 255), width=1
        )
        draw.ellipse((20, 48, 208, 236), outline=(255, 224, 102), width=3)
    draw.ellipse((24, 52, 204, 232), fill=ring_fill)
    try:
        if len(avatar) > 4_000_000:
            raise ValueError("avatar too large")
        with Image.open(BytesIO(avatar)) as source:
            portrait = ImageOps.fit(source.convert("RGB"), (164, 164))
        mask = Image.new("L", (164, 164))
        ImageDraw.Draw(mask).ellipse((0, 0, 163, 163), fill=255)
        image.paste(portrait, (32, 60), mask)
    except (OSError, ValueError):
        draw.ellipse((32, 60, 196, 224), fill=fallback_avatar_bg)
    draw.ellipse((171, 196, 199, 224), fill=bg_card)
    draw.ellipse((175, 200, 195, 220), fill=ring)
    if booster:
        draw.ellipse((20, 50, 62, 92), fill="#F47FFF")
        draw.polygon(
            [
                (41, 55),
                (45, 66),
                (57, 66),
                (48, 73),
                (51, 85),
                (41, 78),
                (31, 85),
                (34, 73),
                (25, 66),
                (37, 66),
            ],
            fill="white",
        )
    display_name = name[:100]
    while display_name and draw.textlength(display_name, font=title) > 640:
        display_name = display_name[:-1]
    if len(display_name) < len(name):
        display_name = display_name.rstrip() + "…"
    draw.text((235, 42), display_name, font=title, fill="white")
    level_fill = (
        (255, 212, 59)
        if theme == "tet"
        else ((165, 216, 255) if theme == "winter" else rgb)
    )
    level_label = "∞" if infinite_exp else level
    draw.text(
        (235, 100),
        f"#{rank}     {t(lang, 'rank.card_level', level=level_label)}",
        font=font,
        fill=level_fill,
    )
    if vip_frost_frame:
        badge_text = "❄ VIP FROST"
        bw = round(draw.textlength(badge_text, font=small)) + 20
        bx = 890 - bw
        draw.rounded_rectangle(
            (bx, 98, 890, 126),
            radius=10,
            fill="#19324d",
            outline="#ffe066",
            width=1,
        )
        draw.text((bx + 10, 102), badge_text, font=small, fill="#ffe066")
    xp_text_fill = (
        "#fff3db"
        if theme == "tet"
        else ("#eaf4ff" if theme == "winter" else "#ddddea")
    )
    track_fill = (
        "#3d2024"
        if theme == "tet"
        else ("#29384d" if theme == "winter" else "#414452")
    )
    xp_display = "∞ / ∞ EXP" if infinite_exp else f"{current:,} / {needed:,} XP"
    draw.text(
        (235, 143),
        xp_display,
        font=small,
        fill=xp_text_fill,
    )
    draw.rounded_rectangle(
        (235, 175, 890, 196),
        radius=10,
        fill=track_fill,
    )
    ratio = 1.0 if infinite_exp else min(1.0, max(0.0, current / max(1, needed)))
    width = int(655 * ratio)
    if width:
        gradient = Image.new("RGB", (width, 21))
        gradient_draw = ImageDraw.Draw(gradient)
        start_rgb = (
            (217, 43, 43)
            if theme == "tet"
            else ((116, 192, 252) if theme == "winter" else rgb)
        )
        for x in range(width):
            blend = x / max(1, width - 1)
            if theme == "tet":
                color: tuple[int, ...] = (
                    round(start_rgb[0] + (255 - start_rgb[0]) * blend),
                    round(start_rgb[1] + (212 - start_rgb[1]) * blend),
                    round(start_rgb[2] + (59 - start_rgb[2]) * blend),
                )
            elif theme == "winter":
                color = (
                    round(start_rgb[0] + (210 - start_rgb[0]) * blend),
                    round(start_rgb[1] + (238 - start_rgb[1]) * blend),
                    round(start_rgb[2] + (255 - start_rgb[2]) * blend),
                )
            else:
                color = tuple(
                    round(value + (255 - value) * 0.25 * blend) for value in start_rgb
                )
            gradient_draw.line((x, 0, x, 20), fill=color)
        mask = Image.new("L", (width, 21))
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, width - 1, 20), radius=min(10, width // 2), fill=255
        )
        image.paste(gradient, (235, 175), mask)
    meta_fill = (
        "#f3d5c0"
        if theme == "tet"
        else ("#c8dcf2" if theme == "winter" else "#b8bac7")
    )
    draw.text(
        (235, 220),
        t(
            lang,
            "rank.card_activity",
            messages=f"{messages:,}",
            hours=f"{minutes / 60:.1f}",
        ),
        font=small,
        fill=meta_fill,
    )
    result = BytesIO()
    image.save(result, format="PNG")
    return result.getvalue()
