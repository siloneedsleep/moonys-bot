from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.database.models import LockdownSnapshot
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import api
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class Utility(MoonCog):
    @hybrid(name="serverinfo", aliases=["si", "sv", "server", "svinfo"])
    async def serverinfo(self, ctx: commands.Context[Any]) -> None:
        """Xem thông tin chi tiết về máy chủ hiện tại."""
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = await guild_lang(self.bot, guild.id)

        embed = EmbedFactory.build(
            t(lang, "serverinfo.title"),
            "",
            Tone.BRAND,
            lang=lang,
        )
        embed.set_author(
            name=guild.name,
            icon_url=guild.icon.url if guild.icon else None,
        )
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        if guild.banner:
            embed.set_image(url=guild.banner.url)

        owner_member = guild.owner or (
            guild.get_member(guild.owner_id) if guild.owner_id else None
        )
        if guild.owner_id:
            owner_value = (
                f"<@{guild.owner_id}> (`{owner_member.name}`)"
                if owner_member is not None
                else f"<@{guild.owner_id}>"
            )
        else:
            owner_value = t(lang, "serverinfo.unknown")

        created_ts = int(guild.created_at.timestamp())

        cached_members = list(guild.members)
        total_members = guild.member_count or len(cached_members)
        bots_count = sum(1 for m in cached_members if m.bot)
        humans_count = (
            max(total_members - bots_count, 0)
            if total_members >= len(cached_members)
            else sum(1 for m in cached_members if not m.bot)
        )
        online_count = sum(
            1 for m in cached_members if m.status is not discord.Status.offline
        )
        member_lines = [
            t(lang, "serverinfo.members_humans", count=humans_count),
            t(lang, "serverinfo.members_bots", count=bots_count),
        ]
        if cached_members:
            member_lines.append(
                t(lang, "serverinfo.members_online", count=online_count)
            )

        text_count = len(guild.text_channels)
        voice_count = len(guild.voice_channels) + len(guild.stage_channels)
        category_count = len(guild.categories)
        forum_count = len(guild.forums)
        total_channels = text_count + voice_count + forum_count

        role_count = max(len(guild.roles) - 1, 0)
        emoji_count = len(guild.emojis)
        sticker_count = len(guild.stickers)

        boost_tier = guild.premium_tier
        boost_count = guild.premium_subscription_count or 0

        panic_active = (await self.bot.db.find(LockdownSnapshot, guild.id)) is not None
        ver_key = f"serverinfo.verify.{guild.verification_level.name}"
        ver_label = t(lang, ver_key)
        if ver_label == ver_key:
            ver_label = guild.verification_level.name
        panic_label = t(
            lang, "serverinfo.state_on" if panic_active else "serverinfo.state_off"
        )
        punish_label = t(lang, f"setup.punishment.{config.anti_nuke_punishment}")

        embed.add_field(
            name=t(lang, "serverinfo.field.owner"),
            value=owner_value,
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.id"),
            value=f"`{guild.id}`",
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.created"),
            value=f"<t:{created_ts}:D>\n(<t:{created_ts}:R>)",
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.members", total=total_members),
            value="\n".join(member_lines),
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.channels", total=total_channels),
            value=t(
                lang,
                "serverinfo.channels_value",
                text=text_count,
                voice=voice_count,
                categories=category_count,
                forums=forum_count,
            ),
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.assets"),
            value=t(
                lang,
                "serverinfo.assets_value",
                roles=role_count,
                emojis=emoji_count,
                stickers=sticker_count,
            ),
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.boost"),
            value=t(lang, "serverinfo.boost_value", tier=boost_tier, count=boost_count),
            inline=True,
        )
        embed.add_field(
            name=t(lang, "serverinfo.field.security"),
            value=t(
                lang,
                "serverinfo.security_value",
                verification=ver_label,
                panic=panic_label,
                punishment=punish_label,
            ),
            inline=False,
        )
        embed.set_footer(
            text=t(lang, "serverinfo.footer", user=ctx.author.display_name),
            icon_url=ctx.author.display_avatar.url,
        )
        await api("Gửi thông tin máy chủ", ctx.send(embed=embed))


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Utility(bot))
