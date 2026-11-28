from __future__ import annotations

import discord

from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
)
from bot.utils.i18n import t
from bot.utils.staff_directory import TIERS, StaffEntry


def staff_card(guild: discord.Guild, author: discord.abc.User, tiers: dict[str, list[StaffEntry]], lang: str, *, presence_available: bool) -> BaseV2LayoutView:
    total = sum(map(len, tiers.values()))
    counts = " • ".join(f"{t(lang, 'staffinfo.tier.' + tier)}: {len(tiers[tier])}" for tier in TIERS if tiers[tier])
    summary = t(lang, "staffinfo.total", total=total)
    if presence_available:
        online = sum(entry.member.status != discord.Status.offline for entries in tiers.values() for entry in entries)
        summary += " • " + t(lang, "staffinfo.online", online=online, total=total)
    if counts:
        summary += "\n" + counts
    view = BaseV2LayoutView(timeout=None)
    box = ComponentV2Factory.build_container(title=t(lang, "staffinfo.title", guild=guild.name), subtitle=summary,
        thumbnail_url=guild_icon_url(guild), accent_color=V2Palette.BRAND, footer_text=None, include_header_divider=False)
    for tier in TIERS:
        entries = tiers[tier]
        if not entries:
            continue
        lines = [f"**{t(lang, 'staffinfo.tier.' + tier)}**"]
        # Reserve room for every tier and show the exact number omitted.
        for entry in entries[:9]:
            status = entry.member.status if presence_available else discord.Status.offline
            dot = {discord.Status.online: "🟢", discord.Status.idle: "🌙", discord.Status.dnd: "⛔"}.get(status, "⚫")
            if tier == "owner":
                badge = " • ".join(label for enabled, label in ((entry.bot_owner, "Owner BOT"), (entry.server_owner, "Owner Server")) if enabled)
            else:
                badge = entry.role.mention if entry.role else ""
            lines.append(f"{dot} <@{entry.member.id}> · {badge}")
        if len(entries) > 9:
            lines.append(t(lang, "staffinfo.more", count=len(entries) - 9))
        box.add_item(ComponentV2Factory.separator())
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))
    if not total:
        box.add_item(ComponentV2Factory.separator())
        box.add_item(discord.ui.TextDisplay(t(lang, "staffinfo.empty")))
    box.add_item(ComponentV2Factory.footer(t(lang, "staffinfo.footer", user=author.display_name)))
    view.add_item(box)
    return view
