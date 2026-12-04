from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Any

import discord
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID
from bot.database.models import AuditLogConfig
from bot.ui.audit_logs_v2 import AuditConfigView
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, clamp_text
from bot.utils.checks import MoonCog, guild_of, hybrid, is_guild_owner
from bot.utils.discord_io import Problem


def log_text(text: object, limit: int = 1000) -> str:
    return clamp_text(discord.utils.escape_mentions(str(text)), limit) or "∅"


def destination(config: AuditLogConfig, category: str) -> int | None:
    if category not in {"message", "member", "voice", "server"}:
        return None
    return getattr(config, f"{category}_log_channel_id") or config.master_log_channel_id


class AuditLogs(MoonCog):
    def __init__(self, bot: Any) -> None:
        super().__init__(bot)
        self.recent: dict[int, deque[float]] = defaultdict(deque)

    async def emit(self, guild: discord.Guild, category: str, title: str, body: str,
                   *, actor: discord.abc.User | None = None, source: Any = None,
                   tone: V2Palette = V2Palette.BRAND) -> None:
        if guild.id != ALLOWED_GUILD_ID:
            return
        cfg = await self.bot.db.get(AuditLogConfig, guild.id)
        if not cfg.enabled or (actor and cfg.ignore_bots and actor.bot):
            return
        channel_id = destination(cfg, category)
        if not channel_id or (source and (source.id in cfg.ignored_channel_ids or getattr(source, "parent_id", None) in cfg.ignored_channel_ids)):
            return
        if source and source.id == channel_id:
            return
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.permissions_for(guild.default_role).view_channel:
            return
        now = time.monotonic()
        recent = self.recent[guild.id]
        while recent and recent[0] < now - 60:
            recent.popleft()
        if len(recent) >= 30:
            return
        recent.append(now)
        view = ComponentV2Factory.build_card(title=title, sections=[log_text(body, 3000)], accent_color=tone)
        try:
            await ComponentV2Factory.send_v2(channel, view, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, Problem):
            pass

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.guild and before.content != after.content:
            await self.emit(before.guild, "message", "✏️ Tin nhắn đã sửa", f"{before.author} · #{before.channel}\nTrước: {log_text(before.content)}\nSau: {log_text(after.content)}", actor=before.author, source=before.channel)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild:
            await self.emit(message.guild, "message", "🗑️ Tin nhắn đã xóa", f"{message.author} · #{message.channel}\n{log_text(message.content)}", actor=message.author, source=message.channel, tone=V2Palette.WARNING)

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if messages and messages[0].guild:
            await self.emit(messages[0].guild, "message", "🗑️ Xóa nhiều tin nhắn", f"{len(messages)} tin nhắn · #{messages[0].channel}", source=messages[0].channel, tone=V2Palette.WARNING)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self.emit(member.guild, "member", "📥 Thành viên tham gia", f"{member} · ID {member.id}", actor=member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self.emit(member.guild, "member", "📤 Thành viên rời đi", f"{member} · ID {member.id}", actor=member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        changes = []
        if before.nick != after.nick:
            changes.append(f"Biệt danh: {log_text(before.nick)} → {log_text(after.nick)}")
        added, removed = set(after.roles) - set(before.roles), set(before.roles) - set(after.roles)
        if added:
            changes.append("Thêm vai trò: " + ", ".join(log_text(role.name, 100) for role in added))
        if removed:
            changes.append("Bỏ vai trò: " + ", ".join(log_text(role.name, 100) for role in removed))
        if before.timed_out_until != after.timed_out_until:
            changes.append(f"Timeout: {after.timed_out_until or 'đã gỡ'}")
        if changes:
            await self.emit(after.guild, "member", "👤 Thành viên cập nhật", f"{after} · ID {after.id}\n" + "\n".join(changes), actor=after)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        changes = []
        if before.channel != after.channel:
            changes.append(f"Kênh: {before.channel or 'ngoài voice'} → {after.channel or 'ngoài voice'}")
        if before.mute != after.mute:
            changes.append(f"Server mute: {'bật' if after.mute else 'tắt'}")
        if before.deaf != after.deaf:
            changes.append(f"Server deaf: {'bật' if after.deaf else 'tắt'}")
        if changes:
            await self.emit(member.guild, "voice", "🎙️ Trạng thái voice", f"{member} · ID {member.id}\n" + "\n".join(changes), actor=member, source=after.channel or before.channel)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self.emit(channel.guild, "server", "➕ Kênh được tạo", f"{channel.name} · ID {channel.id}", source=channel)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.emit(channel.guild, "server", "➖ Kênh bị xóa", f"{channel.name} · ID {channel.id}", source=channel, tone=V2Palette.WARNING)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        await self.emit(role.guild, "server", "➕ Vai trò được tạo", f"{role.name} · ID {role.id}")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self.emit(role.guild, "server", "➖ Vai trò bị xóa", f"{role.name} · ID {role.id}", tone=V2Palette.WARNING)

    @hybrid("UTILITY", with_app_command=False)
    @is_guild_owner()
    async def logconfig(self, ctx: commands.Context) -> None:
        """Thiết lập kênh nhật ký server."""
        guild = guild_of(ctx)
        view = AuditConfigView(self.bot, guild, ctx.author.id, await self.bot.db.get(AuditLogConfig, guild.id))
        await ComponentV2Factory.send_v2(ctx, view, private=True)


async def setup(bot: Any) -> None:
    await bot.add_cog(AuditLogs(bot))
