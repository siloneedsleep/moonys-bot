from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

import discord

from bot.database.models import TempVoiceConfig, TempVoiceRoom, TempVoiceUserPreset
from bot.utils.security_helpers import trusted_owner_ids

if TYPE_CHECKING:
    from bot.main import Moonys


def room_name(template: str, user: str, count: int) -> str:
    value = template.replace("{user}", user).replace("{count}", str(count))
    value = re.sub(r"[\x00-\x1f\x7f]", "", value).strip()
    return value[:100] or "🔊 Phòng voice"


def clamp_bitrate(value: int, maximum: int) -> int:
    return max(8000, min(max(8000, maximum), value))


def protected_target(member: discord.Member, owner_id: int) -> bool:
    return (
        member.id in ({owner_id} | trusted_owner_ids(None, member.guild))
        or member.bot
        or member.guild_permissions.administrator
    )


def room_overwrites(guild: discord.Guild, owner: discord.Member, preset: TempVoiceUserPreset | None,
                    config: TempVoiceConfig) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    locked = preset.locked if preset else config.default_locked
    hidden = preset.hidden if preset else config.default_hidden
    overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(connect=False if locked else None, view_channel=False if hidden else None),
        owner: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, stream=True, move_members=True,
                                            mute_members=True, deafen_members=True, send_messages=True, read_message_history=True),
    }
    if guild.me is None:
        raise ValueError("bot member unavailable")
    overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True,
        manage_permissions=True, move_members=True, send_messages=True, read_message_history=True)
    if preset:
        for uid in preset.trusted_user_ids:
            member = guild.get_member(uid)
            if member and member.id not in (owner.id, guild.me.id):
                overwrites[member] = discord.PermissionOverwrite(view_channel=True, connect=True)
        for uid in preset.blocked_user_ids:
            member = guild.get_member(uid)
            if member and not protected_target(member, owner.id):
                overwrites[member] = discord.PermissionOverwrite(view_channel=False, connect=False)
    return overwrites


class TempVoiceEngine:
    def __init__(self, bot: Moonys) -> None:
        self.bot = bot
        self.cooldowns: dict[tuple[int, int], float] = {}

    async def spawn(self, member: discord.Member) -> tuple[TempVoiceRoom, discord.VoiceChannel] | None:
        guild = member.guild
        if member.bot:
            return None
        async with self.bot.locks.for_key(("tempvoice-guild", guild.id)), self.bot.locks.for_key(("tempvoice-user", guild.id, member.id)):
                config = await self.bot.db.get_temp_voice_config(guild.id)
                if not config.enabled or member.id in config.blacklisted_user_ids or not member.voice or not member.voice.channel or member.voice.channel.id != config.hub_channel_id:
                    return None
                previous = await self.bot.db.get_temp_voice_room_by_owner(guild.id, member.id)
                if previous:
                    channel = guild.get_channel(previous.channel_id)
                    if channel is None:
                        try:
                            fetched = await guild.fetch_channel(previous.channel_id)
                            if not isinstance(fetched, discord.VoiceChannel):
                                return None
                            channel = fetched
                        except discord.NotFound:
                            await self.bot.db.delete_temp_voice_room(previous.channel_id)
                            channel = None
                        except discord.HTTPException:
                            return None
                    if isinstance(channel, discord.VoiceChannel):
                        await member.move_to(channel, reason="Moonys • phòng đã có")
                        return previous, channel
                    if channel is not None:
                        return None
                now = time.monotonic()
                key = guild.id, member.id
                if now - self.cooldowns.get(key, -100) < 5:
                    return None
                self.cooldowns[key] = now
                rooms = await self.bot.db.list_temp_voice_rooms(guild.id)
                if len(rooms) >= max(1, min(config.max_rooms_per_guild, 50)):
                    return None
                category = guild.get_channel(config.category_id or 0)
                me = guild.me
                if not isinstance(category, discord.CategoryChannel) or len(category.channels) >= 50 or not me:
                    return None
                permissions = category.permissions_for(me)
                if not (permissions.manage_channels and permissions.move_members and permissions.manage_permissions):
                    return None
                preset = await self.bot.db.get_temp_voice_preset(guild.id, member.id)
                name = room_name(preset.room_name if preset and preset.room_name else config.default_name_template, member.display_name, len(rooms) + 1)
                limit = max(0, min(99, preset.user_limit if preset else config.default_user_limit))
                bitrate = clamp_bitrate(preset.bitrate if preset else config.default_bitrate, int(guild.bitrate_limit))
                channel = await guild.create_voice_channel(name, category=category, user_limit=limit, bitrate=bitrate,
                    overwrites=room_overwrites(guild, member, preset, config), reason="Moonys • tạo phòng tự động")
                room = TempVoiceRoom(guild.id, channel.id, owner_id=member.id, name=name, user_limit=limit, bitrate=bitrate,
                    locked=preset.locked if preset else config.default_locked, hidden=preset.hidden if preset else config.default_hidden,
                    permitted_user_ids=list(preset.trusted_user_ids) if preset else [], blocked_user_ids=list(preset.blocked_user_ids) if preset else [], created_at=time.time())
                try:
                    await self.bot.db.create_temp_voice_room(room)
                    if not member.voice or not member.voice.channel or member.voice.channel.id != config.hub_channel_id:
                        raise ValueError("member left hub")
                    await member.move_to(channel, reason="Moonys • phòng mới")
                except BaseException:
                    try:
                        await channel.delete(reason="Moonys • hủy tạo phòng")
                    except discord.HTTPException:
                        pass
                    else:
                        await self.bot.db.delete_temp_voice_room(channel.id)
                    raise
                return room, channel

    async def cleanup(self, guild: discord.Guild, channel_id: int, *, grace: float = 2) -> bool:
        if grace:
            await asyncio.sleep(grace)
        async with self.bot.locks.for_key(("tempvoice-room", channel_id)):
            room = await self.bot.db.get_temp_voice_room(channel_id)
            if not room or room.guild_id != guild.id:
                return False
            channel = guild.get_channel(channel_id)
            if channel is None:
                try:
                    fetched = await guild.fetch_channel(channel_id)
                    if not isinstance(fetched, discord.VoiceChannel):
                        return False
                    channel = fetched
                except discord.NotFound:
                    await self.bot.db.delete_temp_voice_room(channel_id)
                    return True
                except discord.HTTPException:
                    return False
            if not isinstance(channel, discord.VoiceChannel) or any(not member.bot for member in channel.members):
                return False
            try:
                await channel.delete(reason="Moonys • phòng tạm không còn người")
            except discord.NotFound:
                pass
            except discord.HTTPException:
                return False
            await self.bot.db.delete_temp_voice_room(channel_id)
            return True

    async def reconcile(self, guild: discord.Guild) -> None:
        for room in await self.bot.db.list_temp_voice_rooms(guild.id):
            await self.cleanup(guild, room.channel_id, grace=0)
