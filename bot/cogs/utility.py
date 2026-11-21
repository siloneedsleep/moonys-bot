from __future__ import annotations

import time
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import LockdownSnapshot, UserAFKData
from bot.utils.checks import MoonCog, guild_of, hybrid, member_of
from bot.utils.discord_io import api, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

AFK_PREFIX = "[AFK] "
AFK_MENTION_COOLDOWN = 10.0
AFK_MAX_MENTIONS = 10
AFK_DEFAULT_REASON = "Đang bận việc cá nhân"


def _can_edit_nickname(member: discord.Member) -> bool:
    guild = member.guild
    me = guild.me
    if me is None or not me.guild_permissions.manage_nicknames:
        return False
    if member.id == guild.owner_id or member.id == me.id:
        return False
    return member.top_role < me.top_role


async def _try_set_afk_nick(member: discord.Member, *, enable: bool) -> None:
    if not _can_edit_nickname(member):
        return
    current = member.display_name
    if enable:
        if current.startswith(AFK_PREFIX):
            return
        updated = f"{AFK_PREFIX}{current}"
        if len(updated) > 32:
            return
        target_nick: str | None = updated
    else:
        if not current.startswith(AFK_PREFIX):
            return
        stripped = current[len(AFK_PREFIX) :].strip()
        target_nick = stripped if stripped and stripped != member.name else None
    try:
        await member.edit(nick=target_nick, reason="Moonys BOT • Trạng thái AFK")
    except (discord.Forbidden, discord.HTTPException):
        pass


class Utility(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._afk_reply_cooldown: dict[tuple[int, int], float] = {}

    async def _is_afk_invocation(self, message: discord.Message) -> bool:
        prefixes = await self.bot.get_prefix(message)
        prefix_list = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
        for prefix in prefix_list:
            if not prefix or not message.content.startswith(prefix):
                continue
            remainder = message.content[len(prefix) :].lstrip().lower()
            if remainder == "afk" or remainder.startswith("afk "):
                return True
        return False

    @hybrid(name="afk")
    @app_commands.describe(
        reason="Lý do AFK (bỏ trống sẽ mặc định 'Đang bận việc cá nhân')"
    )
    async def afk(
        self,
        ctx: commands.Context[Any],
        *,
        reason: str = AFK_DEFAULT_REASON,
    ) -> None:
        """Đặt trạng thái AFK, tự gắn [AFK] ở biệt danh và ghi lại các lượt tag khi vắng mặt."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        clean_reason = reason.strip()[:200] or t(lang, "afk.default_reason")
        now_ts = int(time.time())
        record = UserAFKData(
            guild_id=guild.id,
            id=member.id,
            user_id=member.id,
            reason=clean_reason,
            since_ts=now_ts,
            mentions=[],
        )
        await self.bot.db.save(record)
        await _try_set_afk_nick(member, enable=True)
        await respond(
            ctx,
            t(lang, "afk.set_title"),
            t(
                lang,
                "afk.set_body",
                user=member.mention,
                reason=clean_reason,
                since=now_ts,
            ),
            Tone.BRAND,
            lang=lang,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        guild = message.guild
        lang = await guild_lang(self.bot, guild.id)

        if not await self._is_afk_invocation(message):
            own_afk = await self.bot.db.find(UserAFKData, guild.id, message.author.id)
            if own_afk is not None:
                await self.bot.db.delete(own_afk)
                if isinstance(message.author, discord.Member):
                    await _try_set_afk_nick(message.author, enable=False)
                mention_lines: list[str] = []
                for item in own_afk.mentions[-5:]:
                    author_id = item.get("author_id", 0)
                    channel_id = item.get("channel_id", 0)
                    jump_url = str(item.get("jump_url", ""))
                    snippet = str(item.get("snippet", "")).strip() or "…"
                    ts = int(item.get("ts", 0))
                    link = (
                        f"[<#{channel_id}>]({jump_url})"
                        if jump_url
                        else f"<#{channel_id}>"
                    )
                    mention_lines.append(
                        f"• <@{author_id}> tại {link} (<t:{ts}:R>): {snippet}"
                    )
                mentions_block = (
                    t(
                        lang,
                        "afk.back_mentions",
                        count=len(own_afk.mentions),
                        items="\n".join(mention_lines),
                    )
                    if mention_lines
                    else t(lang, "afk.back_no_mentions")
                )
                embed = EmbedFactory.build(
                    t(lang, "afk.back_title"),
                    t(
                        lang,
                        "afk.back_body",
                        user=message.author.mention,
                        since=own_afk.since_ts,
                        mentions=mentions_block,
                    ),
                    Tone.SUCCESS,
                    lang=lang,
                )
                try:
                    await message.channel.send(
                        embed=embed,
                        delete_after=10,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        seen: set[int] = set()
        now_mono = monotonic()
        now_ts = int(time.time())
        for target in message.mentions:
            if target.bot or target.id == message.author.id or target.id in seen:
                continue
            seen.add(target.id)
            target_afk = await self.bot.db.find(UserAFKData, guild.id, target.id)
            if target_afk is None:
                continue

            snippet = (message.clean_content or "").replace("\n", " ").strip()[:80]
            target_afk.mentions.append(
                {
                    "author_id": message.author.id,
                    "channel_id": message.channel.id,
                    "jump_url": message.jump_url,
                    "snippet": snippet or "(đính kèm / trống)",
                    "ts": now_ts,
                }
            )
            if len(target_afk.mentions) > AFK_MAX_MENTIONS:
                target_afk.mentions = target_afk.mentions[-AFK_MAX_MENTIONS:]
            await self.bot.db.save(target_afk)

            cooldown_key = (guild.id, target.id)
            last_sent = self._afk_reply_cooldown.get(cooldown_key, 0.0)
            if now_mono - last_sent < AFK_MENTION_COOLDOWN:
                continue
            self._afk_reply_cooldown[cooldown_key] = now_mono

            notice = EmbedFactory.build(
                t(lang, "afk.mention_title", name=target.display_name),
                t(
                    lang,
                    "afk.mention_body",
                    name=target.display_name,
                    reason=target_afk.reason,
                    since=target_afk.since_ts,
                ),
                Tone.WARN,
                lang=lang,
            )
            try:
                await message.reply(
                    embed=notice,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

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
