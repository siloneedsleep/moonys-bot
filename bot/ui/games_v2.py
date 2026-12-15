"""Compact MoonCoin game cards and locally rendered blackjack hands."""

from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

import discord
from PIL import Image, ImageDraw, ImageFont

from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.i18n import t

TABLE_COLOR = 0x91B8ED
FONT_PATH = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "NotoSans.ttf"


@lru_cache(maxsize=8)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_PATH), size)


def _suit(draw: ImageDraw.ImageDraw, x: int, y: int, suit: int, size: int) -> None:
    color = "#d63d55" if suit in (1, 2) else "#202a3a"
    if suit == 2:
        draw.polygon(
            [
                (x, y - size),
                (x + size * 3 // 4, y),
                (x, y + size),
                (x - size * 3 // 4, y),
            ],
            fill=color,
        )
    elif suit == 1:
        draw.ellipse((x - size, y - size, x, y), fill=color)
        draw.ellipse((x, y - size, x + size, y), fill=color)
        draw.polygon(
            [(x - size, y - size // 2), (x + size, y - size // 2), (x, y + size)],
            fill=color,
        )
    else:
        if suit == 0:
            draw.polygon([(x, y - size), (x - size, y), (x + size, y)], fill=color)
            draw.ellipse((x - size, y - size // 3, x, y + size // 2), fill=color)
            draw.ellipse((x, y - size // 3, x + size, y + size // 2), fill=color)
        else:
            for dx, dy in (
                (0, -size // 2),
                (-size // 2, size // 4),
                (size // 2, size // 4),
            ):
                r = size * 3 // 5
                draw.ellipse(
                    (x + dx - r, y + dy - r, x + dx + r, y + dy + r), fill=color
                )
        draw.polygon(
            [(x, y), (x - size // 3, y + size), (x + size // 3, y + size)], fill=color
        )


def blackjack_image(
    dealer_label: str,
    player_label: str,
    dealer: list[tuple[int, int] | None],
    player: list[tuple[int, int]],
    dealer_score: str,
    player_score: str,
) -> bytes:
    """Only receive visible dealer cards so the PNG cannot leak the hole card."""
    rows = (max(len(dealer), len(player)) + 4) // 5
    image = Image.new("RGB", (900, 62 + rows * 132), "#303d50")
    draw = ImageDraw.Draw(image)
    hands: list[tuple[str, str, list[tuple[int, int] | None]]] = [
        (dealer_label, dealer_score, dealer),
        (player_label, player_score, list(player)),
    ]
    for column, (name, score, cards) in enumerate(hands):
        x = 18 + column * 450
        name = name[:24]
        while draw.textlength(name, font=_font(23)) > 280:
            name = name[:-2] + "…"
        draw.text((x, 10), name, font=_font(23), fill="#f1f3fa")
        badge_x = x + int(draw.textlength(name, font=_font(23))) + 10
        badge_width = int(draw.textlength(score, font=_font(21))) + 16
        draw.rounded_rectangle(
            (badge_x, 11, badge_x + badge_width, 43), radius=6, fill="#46536b"
        )
        draw.text((badge_x + 8, 11), score, font=_font(21), fill="#f1f3fa")
        for index, card in enumerate(cards):
            cx, cy = x + (index % 5) * 82, 57 + (index // 5) * 132
            draw.rounded_rectangle(
                (cx, cy, cx + 70, cy + 112),
                radius=5,
                fill="#faf8f4",
                outline="#c4c9d3",
                width=2,
            )
            if card is None:
                draw.rounded_rectangle(
                    (cx + 5, cy + 5, cx + 65, cy + 107), radius=3, fill="#56638e"
                )
                for row in range(6):
                    for col in range(3):
                        px, py = cx + 15 + col * 20, cy + 13 + row * 17
                        draw.polygon(
                            [(px, py - 5), (px + 5, py), (px, py + 5), (px - 5, py)],
                            outline="#b8c6ec",
                        )
                continue
            rank, suit = card
            label = {1: "A", 11: "J", 12: "Q", 13: "K"}.get(rank, str(rank))
            color = "#d63d55" if suit in (1, 2) else "#202a3a"
            draw.text((cx + 6, cy + 1), label, font=_font(24), fill=color)
            _suit(draw, cx + 35, cy + 57, suit, 18)
            draw.text(
                (cx + 63, cy + 80), label, font=_font(22), fill=color, anchor="ra"
            )
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def result_status(lang: str, wager: int, credit: int) -> tuple[str, int]:
    outcome = "win" if credit > wager else "tie" if credit == wager else "loss"
    color = {
        "win": V2Palette.SUCCESS,
        "tie": V2Palette.WARNING,
        "loss": V2Palette.DANGER,
    }[outcome]
    return t(
        lang, "game.result." + outcome, credit=credit, net=f"{credit - wager:+,}"
    ), int(color)


def game_container(
    player: str,
    wager: int,
    kind: str,
    lang: str,
    *,
    details: list[str] | None = None,
    status: str = "",
    color: int = TABLE_COLOR,
    image_url: str | None = None,
    footer_text: str | None = None,
) -> discord.ui.Container[Any]:
    box = ComponentV2Factory.build_container(
        sections=[
            t(
                lang,
                "game.intro",
                player=player,
                wager=wager,
                game=t(lang, "game.name." + kind),
            ),
            *(details or []),
        ],
        accent_color=color,
        footer_text=None,
        include_header_divider=False,
    )
    if image_url:
        box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(media=image_url)))
    box.add_item(discord.ui.TextDisplay(status or t(lang, "game.progress")))
    if footer_text:
        box.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.small))
        box.add_item(discord.ui.TextDisplay(f"-# {footer_text}"))
    return box


def game_card(
    player: str, wager: int, kind: str, lang: str, **kwargs: Any
) -> BaseV2LayoutView:
    view = BaseV2LayoutView(timeout=None, lang=lang)
    view.add_item(game_container(player, wager, kind, lang, **kwargs))
    return view
