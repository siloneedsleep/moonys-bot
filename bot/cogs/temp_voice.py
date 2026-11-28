from __future__ import annotations

import logging
import time
from collections.abc import Callable
from copy import copy
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import TempVoiceRoom, TempVoiceUserPreset
from bot.services.temp_voice import (
    TempVoiceEngine,
    clamp_bitrate,
    protected_target,
    room_name,
)
from bot.ui.temp_voice_v2 import (
    PickerView,
    RoomValueModal,
    TempVoiceSetup,
    notice,
    room_panel,
)
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, check_guild_owner, guild_of, require_guild_owner
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def voice_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(name="tempvoice", aliases=["tv", "voice", "room"], invoke_without_command=True)(callback)


def voice_command(group: commands.HybridGroup, name: str) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name)


class TempVoice(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.engine = TempVoiceEngine(bot)
        self.reconciled = False

    async def refresh(self, guild: discord.Guild, room: TempVoiceRoom) -> None:
        channel = guild.get_channel(room.channel_id)
        if not isinstance(channel, discord.VoiceChannel) or not room.control_message_id:
            return
        try:
            message = await channel.fetch_message(room.control_message_id)
            await message.edit(view=room_panel(room, guild.get_member(room.owner_id), await guild_lang(self.bot, guild.id)), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Không thể cập nhật bảng phòng voice %s", room.channel_id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        async with self.bot.locks.for_key(("tempvoice-startup", 0)):
            if self.reconciled:
                return
            for guild in self.bot.guilds:
                await self.engine.reconcile(guild)
                for room in await self.bot.db.list_temp_voice_rooms(guild.id):
                    async with self.bot.locks.for_key(("tempvoice-room", room.channel_id)):
                        current = await self.bot.db.get_temp_voice_room(room.channel_id)
                        channel = guild.get_channel(room.channel_id)
                        if not current or not isinstance(channel, discord.VoiceChannel):
                            continue
                        owner_present = any(member.id == current.owner_id for member in channel.members)
                        if owner_present and current.owner_left_at is not None:
                            current.owner_left_at = None
                        elif not owner_present and current.owner_left_at is None:
                            current.owner_left_at = time.time()
                        else:
                            continue
                        await self.bot.db.update_temp_voice_room(current)
                        await self.refresh(guild, current)
            self.reconciled = True

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.bot.db.delete_temp_voice_room(channel.id)
        cfg = await self.bot.db.get_temp_voice_config(channel.guild.id)
        if cfg.hub_channel_id == channel.id:
            cfg.hub_channel_id = None
            await self.bot.db.upsert_temp_voice_config(cfg)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if member.bot or before.channel == after.channel:
            return
        guild = member.guild
        if before.channel:
            room = await self.bot.db.get_temp_voice_room(before.channel.id)
            if room and room.guild_id == guild.id:
                async with self.bot.locks.for_key(("tempvoice-room", room.channel_id)):
                    current = await self.bot.db.get_temp_voice_room(room.channel_id)
                    if current and current.owner_id == member.id:
                        current.owner_left_at = time.time()
                        await self.bot.db.update_temp_voice_room(current)
                        await self.refresh(guild, current)
                await self.engine.cleanup(guild, room.channel_id)
        if after.channel:
            room = await self.bot.db.get_temp_voice_room(after.channel.id)
            if room and room.owner_id == member.id and room.owner_left_at:
                async with self.bot.locks.for_key(("tempvoice-room", room.channel_id)):
                    room = await self.bot.db.get_temp_voice_room(room.channel_id)
                    if room and room.owner_id == member.id:
                        room.owner_left_at = None
                        await self.bot.db.update_temp_voice_room(room)
                        await self.refresh(guild, room)
            config = await self.bot.db.get_temp_voice_config(guild.id)
            if after.channel.id == config.hub_channel_id:
                try:
                    result = await self.engine.spawn(member)
                    if result:
                        room, channel = result
                        async with self.bot.locks.for_key(("tempvoice-room", room.channel_id)):
                            current = await self.bot.db.get_temp_voice_room(room.channel_id)
                            if current and current.control_message_id is None:
                                message = await channel.send(view=room_panel(current, member, await guild_lang(self.bot, guild.id)), allowed_mentions=discord.AllowedMentions.none())
                                current.control_message_id = message.id
                                await self.bot.db.update_temp_voice_room(current)
                except (discord.HTTPException, ValueError):
                    log.exception("Không thể tạo phòng voice cho %s", member.id)

    async def get_room(self, guild: discord.Guild, channel_id: int) -> tuple[TempVoiceRoom, discord.VoiceChannel]:
        room = await self.bot.db.get_temp_voice_room(channel_id)
        channel = guild.get_channel(channel_id)
        if not room or room.guild_id != guild.id or not isinstance(channel, discord.VoiceChannel):
            raise ValueError("Không tìm thấy phòng voice đang quản lý.")
        return room, channel

    async def change(self, guild: discord.Guild, actor: discord.Member, channel_id: int, action: str, value: Any = None) -> str:
        async with self.bot.locks.for_key(("tempvoice-guild", guild.id)), self.bot.locks.for_key(("tempvoice-room", channel_id)):
            room, channel = await self.get_room(guild, channel_id)
            owner = actor.id == room.owner_id or await check_guild_owner(self.bot, guild, actor)
            target: discord.Member | None = None
            if action == "claim":
                if actor.bot or actor not in channel.members or any(m.id == room.owner_id for m in channel.members):
                    raise ValueError("Chỉ thành viên trong phòng được nhận khi chủ cũ đã rời đi.")
                target = actor
            elif not owner:
                raise ValueError("Chỉ chủ phòng hoặc chủ server được thao tác.")
            else:
                target = guild.get_member(value) if isinstance(value, int) else None
            if action in ("rename", "limit", "bitrate"):
                if action == "rename":
                    name = room_name(str(value), "", 0)
                    await channel.edit(name=name, reason="Moonys • đổi tên phòng")
                    room.name = name
                elif action == "limit":
                    limit = int(value)
                    if not 0 <= limit <= 99:
                        raise ValueError("Giới hạn phải từ 0 đến 99.")
                    await channel.edit(user_limit=limit, reason="Moonys • giới hạn phòng")
                    room.user_limit = limit
                else:
                    bitrate = clamp_bitrate(int(value), int(guild.bitrate_limit))
                    await channel.edit(bitrate=bitrate, reason="Moonys • bitrate")
                    room.bitrate = bitrate
            elif action in ("lock", "unlock", "hide", "unhide"):
                overwrite = channel.overwrites_for(guild.default_role)
                if action in ("lock", "unlock"):
                    room.locked = action == "lock"
                    overwrite.update(connect=False if room.locked else None)
                else:
                    room.hidden = action == "hide"
                    overwrite.update(view_channel=False if room.hidden else None)
                await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="Moonys • quyền phòng")
            elif action in ("permit", "block", "unblock"):
                if target is None or target.id == actor.id or protected_target(target, room.owner_id):
                    raise ValueError("Không thể thay đổi quyền của thành viên này.")
                overwrite = channel.overwrites_for(target)
                if action == "permit":
                    overwrite.update(connect=True, view_channel=True)
                    room.permitted_user_ids = list(set(room.permitted_user_ids + [target.id]))
                    room.blocked_user_ids = [uid for uid in room.blocked_user_ids if uid != target.id]
                elif action == "block":
                    overwrite.update(connect=False, view_channel=False)
                    room.blocked_user_ids = list(set(room.blocked_user_ids + [target.id]))
                    room.permitted_user_ids = [uid for uid in room.permitted_user_ids if uid != target.id]
                else:
                    overwrite.update(connect=None, view_channel=None)
                    room.blocked_user_ids = [uid for uid in room.blocked_user_ids if uid != target.id]
                await channel.set_permissions(target, overwrite=overwrite, reason="Moonys • quyền phòng")
                if action == "block" and target in channel.members:
                    try:
                        await target.move_to(None, reason="Moonys • bị chặn khỏi phòng")
                    except discord.HTTPException:
                        log.warning("Không thể ngắt kết nối thành viên bị chặn %s", target.id)
            elif action in ("claim", "transfer"):
                if target is None or target.bot or target not in channel.members or target.id == room.owner_id:
                    raise ValueError("Chọn một thành viên khác đang trong phòng.")
                if await self.bot.db.get_temp_voice_room_by_owner(guild.id, target.id):
                    raise ValueError("Thành viên này đã có phòng khác.")
                old_owner = guild.get_member(room.owner_id)
                old_overwrite = None
                if old_owner:
                    old_overwrite = channel.overwrites_for(old_owner)
                    old = copy(old_overwrite)
                    for field in ("view_channel", "connect", "speak", "stream", "move_members", "mute_members", "deafen_members", "send_messages", "read_message_history"):
                        setattr(old, field, None)
                    if old_owner.id in room.permitted_user_ids:
                        old.update(view_channel=True, connect=True)
                    await channel.set_permissions(old_owner, overwrite=old, reason="Moonys • chuyển chủ phòng")
                overwrite = channel.overwrites_for(target)
                for field in ("view_channel", "connect", "speak", "stream", "move_members", "mute_members", "deafen_members", "send_messages", "read_message_history"):
                    setattr(overwrite, field, True)
                try:
                    await channel.set_permissions(target, overwrite=overwrite, reason="Moonys • chuyển chủ phòng")
                except discord.HTTPException:
                    if old_owner and old_overwrite is not None:
                        await channel.set_permissions(old_owner, overwrite=old_overwrite, reason="Moonys • hoàn tác chuyển chủ")
                    raise
                room.owner_id, room.owner_left_at = target.id, None
                room.blocked_user_ids = [uid for uid in room.blocked_user_ids if uid != target.id]
            elif action == "save":
                await self.bot.db.upsert_temp_voice_preset(TempVoiceUserPreset(guild.id, room.owner_id, room_name=room.name,
                    user_limit=room.user_limit, bitrate=room.bitrate, locked=room.locked, hidden=room.hidden,
                    trusted_user_ids=list(room.permitted_user_ids), blocked_user_ids=list(room.blocked_user_ids)))
            else:
                raise ValueError("Thao tác không hợp lệ.")
            await self.bot.db.update_temp_voice_room(room)
            await self.refresh(guild, room)
            return "Đã cập nhật phòng voice."

    async def button(self, interaction: discord.Interaction, channel_id: int, action: str) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await notice(interaction, "Chỉ dùng được trong máy chủ.")
            return
        try:
            room, _channel = await self.get_room(interaction.guild, channel_id)
            if not interaction.message or interaction.message.id != room.control_message_id or interaction.channel_id != channel_id:
                raise ValueError("Bảng điều khiển này không còn hiệu lực.")
            owner = interaction.user.id == room.owner_id or await check_guild_owner(self.bot, interaction.guild, interaction.user)
            if not owner:
                if action == "owner":
                    await self.perform(interaction, channel_id, "claim", None)
                    return
                raise ValueError("Chỉ chủ phòng được thao tác.")
            if action in ("rename", "limit"):
                await interaction.response.send_modal(RoomValueModal(self, channel_id, action))
            elif action in ("permit", "block", "unblock", "bitrate", "owner"):
                view = PickerView(self, channel_id, "transfer" if action == "owner" else action, interaction.user.id, int(interaction.guild.bitrate_limit))
                await interaction.response.send_message(view=view, ephemeral=True)
            else:
                if action == "lock":
                    action = "unlock" if room.locked else "lock"
                elif action == "hide":
                    action = "unhide" if room.hidden else "hide"
                await self.perform(interaction, channel_id, action, None)
        except (ValueError, discord.HTTPException) as exc:
            await notice(interaction, str(exc) if isinstance(exc, ValueError) else "Discord từ chối thao tác. Hãy kiểm tra quyền của bot.")

    async def perform(self, interaction: discord.Interaction, channel_id: int, action: str, value: Any) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await notice(interaction, "Chỉ dùng được trong máy chủ.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.change(interaction.guild, interaction.user, channel_id, action, value)
        except (ValueError, discord.HTTPException) as exc:
            result = str(exc) if isinstance(exc, ValueError) else "Discord từ chối thao tác. Hãy kiểm tra quyền của bot."
        await interaction.edit_original_response(view=ComponentV2Factory.build_card(title="🔊 Phòng voice", sections=[result]), allowed_mentions=discord.AllowedMentions.none())

    async def reply(self, ctx: commands.Context, text: str) -> None:
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🔊 Phòng voice", sections=[text]), private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @voice_group
    @app_commands.guild_only()
    async def tempvoice(self, ctx: commands.Context) -> None:
        """Quản lý phòng voice tự động."""
        await self.reply(ctx, "Dùng `/tempvoice setup` để thiết lập hoặc `/tempvoice panel` để quản lý phòng.")

    @voice_command(tempvoice, "setup")
    async def setup_command(self, ctx: commands.Context) -> None:
        """Thiết lập kênh tạo phòng."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        view = TempVoiceSetup(self, guild, ctx.author.id)
        await view.build()
        await ComponentV2Factory.send_v2(ctx, view, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @voice_command(tempvoice, "list")
    async def list_rooms(self, ctx: commands.Context) -> None:
        """Xem các phòng tạm đang hoạt động."""
        rows = await self.bot.db.list_temp_voice_rooms(guild_of(ctx).id)
        await self.reply(ctx, "\n".join(f"<#{r.channel_id}> · <@{r.owner_id}>" for r in rows[:50]) or "Chưa có phòng tạm.")

    @voice_command(tempvoice, "panel")
    async def panel(self, ctx: commands.Context) -> None:
        """Đăng lại bảng điều khiển trong phòng hiện tại."""
        guild = guild_of(ctx)
        if not isinstance(ctx.author, discord.Member) or not ctx.author.voice or not isinstance(ctx.author.voice.channel, discord.VoiceChannel):
            raise Problem("Bạn cần ở trong phòng voice tạm.")
        room, channel = await self.get_room(guild, ctx.author.voice.channel.id)
        if room.owner_id != ctx.author.id and not await check_guild_owner(self.bot, guild, ctx.author):
            raise Problem("Chỉ chủ phòng được đăng bảng.")
        message = await channel.send(view=room_panel(room, guild.get_member(room.owner_id), await guild_lang(self.bot, guild.id)), allowed_mentions=discord.AllowedMentions.none())
        room.control_message_id = message.id
        await self.bot.db.update_temp_voice_room(room)
        await self.reply(ctx, "Đã đăng bảng điều khiển.")

    async def command_change(self, ctx: commands.Context, action: str, value: Any = None) -> None:
        guild = guild_of(ctx)
        if not isinstance(ctx.author, discord.Member) or not ctx.author.voice or not ctx.author.voice.channel:
            raise Problem("Bạn cần ở trong phòng voice tạm.")
        try:
            result = await self.change(guild, ctx.author, ctx.author.voice.channel.id, action, value)
        except ValueError as exc:
            raise Problem(str(exc)) from exc
        await self.reply(ctx, result)

    @voice_command(tempvoice, "rename")
    async def rename(self, ctx: commands.Context, *, name: str) -> None:
        """Đổi tên phòng."""
        await self.command_change(ctx, "rename", name)

    @voice_command(tempvoice, "limit")
    async def limit(self, ctx: commands.Context, value: commands.Range[int, 0, 99]) -> None:
        """Đặt số người tối đa."""
        await self.command_change(ctx, "limit", value)

    @voice_command(tempvoice, "lock")
    async def lock(self, ctx: commands.Context) -> None:
        """Khóa phòng."""
        await self.command_change(ctx, "lock")

    @voice_command(tempvoice, "unlock")
    async def unlock(self, ctx: commands.Context) -> None:
        """Mở khóa phòng."""
        await self.command_change(ctx, "unlock")

    @voice_command(tempvoice, "hide")
    async def hide(self, ctx: commands.Context) -> None:
        """Ẩn phòng."""
        await self.command_change(ctx, "hide")

    @voice_command(tempvoice, "unhide")
    async def unhide(self, ctx: commands.Context) -> None:
        """Hiện phòng."""
        await self.command_change(ctx, "unhide")

    @voice_command(tempvoice, "permit")
    async def permit(self, ctx: commands.Context, member: discord.Member) -> None:
        """Cho phép một thành viên vào phòng."""
        await self.command_change(ctx, "permit", member.id)

    @voice_command(tempvoice, "block")
    async def block(self, ctx: commands.Context, member: discord.Member) -> None:
        """Chặn một thành viên khỏi phòng."""
        await self.command_change(ctx, "block", member.id)

    @voice_command(tempvoice, "transfer")
    async def transfer(self, ctx: commands.Context, member: discord.Member) -> None:
        """Chuyển quyền chủ phòng."""
        await self.command_change(ctx, "transfer", member.id)

    @voice_command(tempvoice, "claim")
    async def claim(self, ctx: commands.Context) -> None:
        """Nhận phòng khi chủ cũ đã rời."""
        await self.command_change(ctx, "claim")

    @voice_command(tempvoice, "blacklist")
    async def blacklist(self, ctx: commands.Context, member: discord.Member) -> None:
        """Chặn thành viên tạo phòng."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        cfg = await self.bot.db.get_temp_voice_config(guild.id)
        cfg.blacklisted_user_ids = list(set(cfg.blacklisted_user_ids + [member.id]))
        await self.bot.db.upsert_temp_voice_config(cfg)
        await self.reply(ctx, "Đã cập nhật danh sách chặn.")

    @voice_command(tempvoice, "unblacklist")
    async def unblacklist(self, ctx: commands.Context, member: discord.Member) -> None:
        """Bỏ chặn thành viên tạo phòng."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        cfg = await self.bot.db.get_temp_voice_config(guild.id)
        cfg.blacklisted_user_ids = [uid for uid in cfg.blacklisted_user_ids if uid != member.id]
        await self.bot.db.upsert_temp_voice_config(cfg)
        await self.reply(ctx, "Đã cập nhật danh sách chặn.")


async def setup(bot: Moonys) -> None:
    await bot.add_cog(TempVoice(bot))
