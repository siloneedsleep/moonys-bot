from __future__ import annotations

from io import BytesIO
from pathlib import Path

from bot.utils.i18n import t

RANK_FONT = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "NotoSans.ttf"


def render_rank_card(name: str, avatar: bytes, rank: int, level: int, current: int,
                     needed: int, messages: int, minutes: int, accent: str,
                     status: str = "offline", lang: str = "vi") -> bytes:
    """Render the rank image synchronously; callers must use asyncio.to_thread."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    image = Image.new("RGB", (934, 282), "#20232e")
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
    try:
        rgb = tuple(bytes.fromhex(accent.lstrip("#")))
        if len(rgb) != 3:
            raise ValueError("invalid accent")
    except ValueError:
        rgb = (200, 182, 255)
    ring = {"online": "#43b581", "idle": "#faa61a", "dnd": "#f04747"}.get(status, "#747f8d")
    draw.ellipse((24, 52, 204, 232), fill=ring)
    try:
        if len(avatar) > 4_000_000:
            raise ValueError("avatar too large")
        with Image.open(BytesIO(avatar)) as source:
            portrait = ImageOps.fit(source.convert("RGB"), (164, 164))
        mask = Image.new("L", (164, 164))
        ImageDraw.Draw(mask).ellipse((0, 0, 163, 163), fill=255)
        image.paste(portrait, (32, 60), mask)
    except (OSError, ValueError):
        draw.ellipse((32, 60, 196, 224), fill="#393d50")
    display_name = name[:100]
    while display_name and draw.textlength(display_name, font=title) > 640:
        display_name = display_name[:-1]
    if len(display_name) < len(name):
        display_name = display_name.rstrip() + "…"
    draw.text((235, 42), display_name, font=title, fill="white")
    draw.text((235, 100), f"#{rank}     {t(lang, 'rank.card_level', level=level)}", font=font, fill=rgb)
    draw.text((235, 143), f"{current:,} / {needed:,} XP", font=small, fill="#ddddea")
    draw.rounded_rectangle((235, 175, 890, 196), radius=10, fill="#414452")
    width = int(655 * min(1.0, max(0.0, current / max(1, needed))))
    if width:
        draw.rounded_rectangle((235, 175, 235 + width, 196), radius=10, fill=rgb)
    draw.text((235, 220), t(lang, "rank.card_activity", messages=f"{messages:,}", hours=f"{minutes / 60:.1f}"), font=small, fill="#b8bac7")
    result = BytesIO()
    image.save(result, format="PNG")
    return result.getvalue()
