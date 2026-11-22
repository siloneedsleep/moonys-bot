from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import discord

from bot.database.models import ServerBackupSnapshot
from bot.utils.discord_io import Problem, api

BackupChannel = (
    discord.TextChannel
    | discord.VoiceChannel
    | discord.StageChannel
    | discord.ForumChannel
)


@dataclass(frozen=True, slots=True)
class RestoreSummary:
    roles_created: int
    categories_created: int
    channels_created: int
    skipped: int
    errors: tuple[str, ...]
    role_id_map: dict[int, int] = field(default_factory=dict)
    channel_id_map: dict[int, int] = field(default_factory=dict)


def _serialize_overwrites(
    channel: discord.abc.GuildChannel,
) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for target, overwrite in channel.overwrites.items():
        allow, deny = overwrite.pair()
        if isinstance(target, discord.Role):
            serialized.append(
                {
                    "target_type": "role",
                    "target_id": target.id,
                    "target_name": target.name,
                    "is_default": target.is_default(),
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
        else:
            serialized.append(
                {
                    "target_type": "member",
                    "target_id": target.id,
                    "target_name": "",
                    "is_default": False,
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
    return serialized


def _deserialize_overwrites(
    guild: discord.Guild,
    raw_overwrites: list[dict[str, Any]],
    role_by_name: dict[str, discord.Role],
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    overwrites: dict[
        discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
    ] = {}
    for entry in raw_overwrites:
        target: discord.Role | discord.Member | None = None
        if entry.get("is_default"):
            target = guild.default_role
        elif entry.get("target_type") == "role":
            tid = int(entry.get("target_id", 0))
            tname = str(entry.get("target_name", ""))
            target = guild.get_role(tid) or role_by_name.get(tname)
        elif entry.get("target_type") == "member":
            target = guild.get_member(int(entry.get("target_id", 0)))
        if target is None:
            continue
        overwrites[target] = discord.PermissionOverwrite.from_pair(
            discord.Permissions(int(entry.get("allow", 0))),
            discord.Permissions(int(entry.get("deny", 0))),
        )
    return overwrites


def capture_server_backup(
    guild: discord.Guild, *, now: int | None = None
) -> ServerBackupSnapshot:
    roles_data: list[dict[str, Any]] = []
    for role in sorted(guild.roles, key=lambda r: r.position):
        if role.is_default() or role.managed:
            continue
        roles_data.append(
            {
                "id": role.id,
                "name": role.name,
                "color": role.color.value,
                "permissions": role.permissions.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                "position": role.position,
            }
        )

    categories_data: list[dict[str, Any]] = [
        {
            "id": cat.id,
            "name": cat.name,
            "position": cat.position,
            "overwrites": _serialize_overwrites(cat),
        }
        for cat in sorted(guild.categories, key=lambda c: c.position)
    ]

    channels_data: list[dict[str, Any]] = []
    for channel in sorted(guild.channels, key=lambda c: c.position):
        if not isinstance(channel, BackupChannel):
            continue
        ch_type = (
            "news"
            if isinstance(channel, discord.TextChannel) and channel.is_news()
            else channel.type.name
        )
        channels_data.append(
            {
                "id": channel.id,
                "name": channel.name,
                "type": ch_type,
                "topic": getattr(channel, "topic", None),
                "position": channel.position,
                "category_name": channel.category.name if channel.category else None,
                "nsfw": bool(getattr(channel, "nsfw", False)),
                "slowmode_delay": int(getattr(channel, "slowmode_delay", 0) or 0),
                "bitrate": getattr(channel, "bitrate", None),
                "user_limit": getattr(channel, "user_limit", None),
                "overwrites": _serialize_overwrites(channel),
            }
        )

    return ServerBackupSnapshot(
        guild_id=guild.id,
        id=0,
        created_at=int(time.time()) if now is None else now,
        guild_name=guild.name,
        roles=roles_data,
        categories=categories_data,
        channels=channels_data,
    )


async def restore_server_backup(
    guild: discord.Guild,
    snapshot: ServerBackupSnapshot,
    *,
    pacing: float = 0.35,
) -> RestoreSummary:
    roles_created = 0
    categories_created = 0
    channels_created = 0
    skipped = 0
    errors: list[str] = []
    role_id_map: dict[int, int] = {}
    channel_id_map: dict[int, int] = {}
    if snapshot.guild_id:
        role_id_map[snapshot.guild_id] = guild.id

    me_perms = guild.me.guild_permissions if guild.me else discord.Permissions.none()
    role_by_name: dict[str, discord.Role] = {
        r.name: r for r in guild.roles if not r.is_default()
    }

    for saved_role in sorted(snapshot.roles, key=lambda r: int(r.get("position", 0))):
        name = str(saved_role.get("name", "")).strip()
        old_role_id = int(saved_role.get("id") or 0)
        if not name:
            skipped += 1
            continue
        existing_role = role_by_name.get(name)
        if existing_role is not None:
            if old_role_id > 0:
                role_id_map[old_role_id] = existing_role.id
            skipped += 1
            continue
        raw_perm = int(saved_role.get("permissions", 0))
        safe_perm = raw_perm if me_perms.administrator else (raw_perm & me_perms.value)
        try:
            created_role = await api(
                f"Khôi phục role {name}",
                guild.create_role(
                    name=name[:100],
                    colour=discord.Colour(int(saved_role.get("color", 0))),
                    permissions=discord.Permissions(safe_perm),
                    hoist=bool(saved_role.get("hoist", False)),
                    mentionable=bool(saved_role.get("mentionable", False)),
                    reason="Moonys khôi phục bản sao lưu server",
                ),
            )
            role_by_name[created_role.name] = created_role
            if old_role_id > 0:
                role_id_map[old_role_id] = created_role.id
            roles_created += 1
            if pacing > 0:
                await asyncio.sleep(pacing)
        except Problem as exc:
            errors.append(f"Role `{name}`: {exc}")

    cat_by_name: dict[str, discord.CategoryChannel] = {
        c.name: c for c in guild.categories
    }
    for saved_cat in sorted(
        snapshot.categories, key=lambda c: int(c.get("position", 0))
    ):
        name = str(saved_cat.get("name", "")).strip()
        old_cat_id = int(saved_cat.get("id") or 0)
        if not name:
            skipped += 1
            continue
        existing_cat = cat_by_name.get(name)
        if existing_cat is not None:
            if old_cat_id > 0:
                channel_id_map[old_cat_id] = existing_cat.id
            skipped += 1
            continue
        overwrites = _deserialize_overwrites(
            guild, saved_cat.get("overwrites", []), role_by_name
        )
        try:
            created_cat = await api(
                f"Khôi phục danh mục {name}",
                guild.create_category(
                    name=name[:100],
                    overwrites=overwrites,
                    position=int(saved_cat.get("position", 0)),
                    reason="Moonys khôi phục bản sao lưu server",
                ),
            )
            cat_by_name[created_cat.name] = created_cat
            if old_cat_id > 0:
                channel_id_map[old_cat_id] = created_cat.id
            categories_created += 1
            if pacing > 0:
                await asyncio.sleep(pacing)
        except Problem as exc:
            errors.append(f"Danh mục `{name}`: {exc}")

    existing_channels: dict[tuple[str, str, str | None], discord.abc.GuildChannel] = {}
    for ch in guild.channels:
        if isinstance(ch, BackupChannel):
            kind = "text" if isinstance(ch, discord.TextChannel) else ch.type.name
            existing_channels[
                (kind, ch.name, ch.category.name if ch.category else None)
            ] = ch

    bitrate_limit = int(getattr(guild, "bitrate_limit", 96000) or 96000)
    for saved_ch in sorted(snapshot.channels, key=lambda c: int(c.get("position", 0))):
        name = str(saved_ch.get("name", "")).strip()
        old_ch_id = int(saved_ch.get("id") or 0)
        ch_type = str(saved_ch.get("type", "text"))
        cat_name = saved_ch.get("category_name")
        norm_type = "text" if ch_type in ("text", "news") else ch_type
        key = (norm_type, name, cat_name)
        if not name:
            skipped += 1
            continue
        existing_ch = existing_channels.get(key)
        if existing_ch is not None:
            if old_ch_id > 0:
                channel_id_map[old_ch_id] = existing_ch.id
            skipped += 1
            continue
        category = cat_by_name.get(cat_name) if cat_name else None
        overwrites = _deserialize_overwrites(
            guild, saved_ch.get("overwrites", []), role_by_name
        )
        try:
            created_ch: discord.abc.GuildChannel
            if norm_type == "voice":
                raw_bitrate = saved_ch.get("bitrate")
                bitrate = (
                    max(8000, min(int(raw_bitrate), bitrate_limit))
                    if raw_bitrate
                    else min(64000, bitrate_limit)
                )
                created_ch = await api(
                    f"Khôi phục kênh thoại {name}",
                    guild.create_voice_channel(
                        name=name[:100],
                        category=category,
                        overwrites=overwrites,
                        position=int(saved_ch.get("position", 0)),
                        bitrate=bitrate,
                        user_limit=int(saved_ch.get("user_limit") or 0),
                        reason="Moonys khôi phục bản sao lưu server",
                    ),
                )
            elif norm_type == "stage_voice":
                created_ch = await api(
                    f"Khôi phục kênh sân khấu {name}",
                    guild.create_stage_channel(
                        name=name[:100],
                        category=category,
                        overwrites=overwrites,
                        position=int(saved_ch.get("position", 0)),
                        reason="Moonys khôi phục bản sao lưu server",
                    ),
                )
            elif norm_type == "forum":
                raw_topic = saved_ch.get("topic")
                topic_arg: Any = (
                    str(raw_topic)[:1024] if raw_topic else discord.utils.MISSING
                )
                created_ch = await api(
                    f"Khôi phục kênh diễn đàn {name}",
                    guild.create_forum(
                        name=name[:100],
                        category=category,
                        overwrites=overwrites,
                        position=int(saved_ch.get("position", 0)),
                        topic=topic_arg,
                        nsfw=bool(saved_ch.get("nsfw", False)),
                        slowmode_delay=int(saved_ch.get("slowmode_delay") or 0),
                        reason="Moonys khôi phục bản sao lưu server",
                    ),
                )
            else:
                raw_topic = saved_ch.get("topic")
                topic_arg = (
                    str(raw_topic)[:1024] if raw_topic else discord.utils.MISSING
                )
                created_ch = await api(
                    f"Khôi phục kênh văn bản {name}",
                    guild.create_text_channel(
                        name=name[:100],
                        category=category,
                        overwrites=overwrites,
                        position=int(saved_ch.get("position", 0)),
                        topic=topic_arg,
                        nsfw=bool(saved_ch.get("nsfw", False)),
                        slowmode_delay=int(saved_ch.get("slowmode_delay") or 0),
                        reason="Moonys khôi phục bản sao lưu server",
                    ),
                )
            existing_channels[key] = created_ch
            if old_ch_id > 0:
                channel_id_map[old_ch_id] = created_ch.id
            channels_created += 1
            if pacing > 0:
                await asyncio.sleep(pacing)
        except Problem as exc:
            errors.append(f"Kênh `{name}`: {exc}")

    return RestoreSummary(
        roles_created=roles_created,
        categories_created=categories_created,
        channels_created=channels_created,
        skipped=skipped,
        errors=tuple(errors),
        role_id_map=role_id_map,
        channel_id_map=channel_id_map,
    )
