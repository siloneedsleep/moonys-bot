from __future__ import annotations

import re
from typing import Any

import discord

from bot.database.models import BoosterConfig, LevelingConfig
from bot.ui.v2_factory import (
    ComponentV2Factory,
    guild_icon_url,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.i18n import t

_VARIABLE = re.compile(r"\{(user|username|server|boost_count|boost_tier|booster_role|reward_coin|xp_multiplier)\}")


def boost_status(guild: discord.Guild, lang: str = "vi") -> str:
    count = max(0, int(guild.premium_subscription_count or 0))
    tier = max(0, int(guild.premium_tier or 0))
    target = next((limit for limit in (2, 7, 14) if count < limit), None)
    progress = (f"{render_progress_bar(count, target, width=12)} {count}/{target} · {t(lang, 'booster.next')}"
                if target else f"{render_progress_bar(1, 1, width=12)} {t(lang, 'booster.max')}")
    return t(lang, "booster.status", count=count, tier=tier) + "\n" + progress


def render_template(template: str, guild: discord.Guild, member: discord.Member,
                    config: BoosterConfig, leveling: LevelingConfig, *, ping: bool = True) -> str:
    role = guild.premium_subscriber_role
    values = {
        "user": member.mention if ping and config.ping_booster else discord.utils.escape_mentions(member.display_name),
        "username": discord.utils.escape_mentions(member.display_name),
        "server": discord.utils.escape_mentions(guild.name),
        "boost_count": str(guild.premium_subscription_count or 0),
        "boost_tier": str(guild.premium_tier or 0),
        "booster_role": role.mention if role else "Booster",
        "reward_coin": f"{max(0, config.reward_mooncoin):,}",
        "xp_multiplier": f"{leveling.booster_xp_multiplier:g}",
    }
    safe = discord.utils.escape_mentions(template)
    return _VARIABLE.sub(lambda match: values[match.group(1)], safe)


def thank_you_card(guild: discord.Guild, member: discord.Member, config: BoosterConfig,
                   leveling: LevelingConfig, *, ping: bool = True, lang: str = "vi") -> discord.ui.LayoutView:
    thumbnail = (user_avatar_url(member) if config.thumbnail_mode == "member" else
                 guild_icon_url(guild) if config.thumbnail_mode == "server" else None)
    rewards = []
    if config.reward_mooncoin > 0:
        rewards.append(f"{config.reward_mooncoin:,} MoonCoin")
    if config.reward_xp > 0:
        rewards.append(t(lang, "booster.xp", amount=f"{config.reward_xp:,}"))
    sections = [render_template(config.description, guild, member, config, leveling, ping=ping), boost_status(guild, lang)]
    if rewards:
        sections.append(t(lang, "booster.reward", rewards=" · ".join(rewards)))
    return ComponentV2Factory.build_card(
        title=render_template(config.title, guild, member, config, leveling, ping=ping),
        sections=sections, thumbnail_url=thumbnail, banner_url=config.banner_url,
        accent_color=max(0, min(0xFFFFFF, config.accent_color)),
        footer_text=t(lang, "booster.footer"),
    )


def booster_mentions(member: discord.Member, config: BoosterConfig, *, ping: bool = True) -> discord.AllowedMentions:
    users: Any = [member] if ping and config.ping_booster else False
    return discord.AllowedMentions(users=users, roles=False, everyone=False)
