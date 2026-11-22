from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.security_verify import (
    SecurityVerify,
    find_existing_verify_channel,
)
from bot.cogs.utility import (
    BOT_NICK_PACE_SECONDS,
    DEFAULT_BOT_NICKNAME,
    enforce_bot_nicknames,
)
from bot.database.models import (
    _AUTORESPONDER_RULE_FIELDS,
    _GUILD_CONFIG_FIELDS,
    AutoResponderRule,
    GuildConfig,
    ServerBackupSnapshot,
    ServerFrameBackup,
)
from bot.services.backup import (
    BackupChannel,
    RestoreSummary,
    _serialize_overwrites,
)
from bot.ui.security_verify import VerifyView
from bot.utils.discord_io import (
    LONG_RATELIMIT_THRESHOLD,
    Problem,
    api,
    attempt,
    extract_retry_after,
    is_long_ratelimit,
    safe_guild_channels,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.guild_guard import ADMIN_CONTACT_ID, allow_guild_id

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

VERIFY_PANEL_CUSTOM_ID = "moonys_sec:verify_btn"
VERIFY_EMBED_TITLE = "🛡️ Xác minh với Moonys Security"
VERIFY_EMBED_DESCRIPTION = (
    "Xác minh giúp bảo vệ máy chủ trước các đợt raid và giúp khôi phục "
    "thành viên đã cấp phép nếu cộng đồng cần chuyển máy chủ.\n\n"
    "Bấm **Xác minh ngay** để xem các quyền Discord sẽ yêu cầu và nhận vai trò Member."
)
AIO_VERIFY_REASON = "Moonys /aio: sao chép và tự kích hoạt hệ thống xác minh"
AIO_WIPE_CHANNEL_REASON = (
    "AIO Wipe: Xóa toàn bộ chat & kênh cũ trước khi khôi phục khung"
)
AIO_WIPE_ROLE_REASON = "AIO Wipe: Xóa role cũ trước khi khôi phục khung"
AIO_RESTORE_REASON = "Moonys /aio: khôi phục khung server từ bản sao lưu"
TEMP_ANCHOR_CHANNEL_NAME = "⏳・đang-khôi-phục-khung"
WIPE_PACE_SECONDS = 0.2
REBUILD_PACE_SECONDS = 0.25
COPY_ROLES_PACE_SECONDS = 0.35


class VerifyPanelFallbackView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label="Xác minh ngay",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=VERIFY_PANEL_CUSTOM_ID,
            )
        )


@dataclass(frozen=True, slots=True)
class WipeSummary:
    channels_deleted: int = 0
    roles_deleted: int = 0
    default_role_reset: bool = False
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VerifyActivationResult:
    attempted: bool
    activated: bool
    verify_channel_id: int | None = None
    member_role_id: int | None = None
    log_channel_id: int | None = None
    exempt_count: int = 0
    pinned: bool = False
    posted_by_security_bot: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class AioMigrationResult:
    source_guild_id: int
    source_guild_name: str
    target_guild_id: int
    used_saved_backup: bool
    wipe: WipeSummary
    structure: RestoreSummary | None
    role_id_map: dict[int, int]
    channel_id_map: dict[int, int]
    configs_cloned: bool
    autores_cloned: int
    remapped_config: GuildConfig
    verify: VerifyActivationResult
    slash_synced: bool = False
    anchor_cleaned: bool = True
    bots_renamed: int = 0
    bots_nick_skipped: int = 0
    report_channel_id: int | None = None
    dm_sent: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class CopyRolesResult:
    source_guild_id: int
    source_guild_name: str
    target_guild_id: int
    target_guild_name: str
    created: int = 0
    skipped_existing: int = 0
    skipped_bot_roles: int = 0
    reordered: bool = False
    errors: tuple[str, ...] = ()


def is_bot_or_system_role(role: Any) -> bool:
    if getattr(role, "is_default", lambda: False)():
        return True
    if getattr(role, "managed", False):
        return True
    return getattr(role, "tags", None) is not None


def _is_429_long_limit(exc: BaseException) -> tuple[bool, float | None]:
    if is_long_ratelimit(exc):
        return True, extract_retry_after(exc)
    retry = extract_retry_after(exc)
    if retry is not None and retry > LONG_RATELIMIT_THRESHOLD:
        return True, retry
    return False, retry


def build_verify_panel_embed(guild: discord.Guild) -> discord.Embed:
    embed = EmbedFactory.build(
        VERIFY_EMBED_TITLE,
        VERIFY_EMBED_DESCRIPTION,
        lang="vi",
    )
    if guild.icon is not None:
        embed.set_thumbnail(url=guild.icon.url)
    return embed


def build_verify_channel_overwrites(
    channel: discord.TextChannel,
    *bot_members: discord.Member | None,
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    overwrites: dict[
        discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
    ] = {
        target: discord.PermissionOverwrite.from_pair(*ow.pair())
        for target, ow in channel.overwrites.items()
    }
    overwrites[channel.guild.default_role] = discord.PermissionOverwrite(
        view_channel=True,
        read_message_history=True,
        send_messages=False,
        add_reactions=False,
        create_public_threads=False,
        create_private_threads=False,
    )
    for bot_member in bot_members:
        if bot_member is None:
            continue
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
            manage_messages=True,
        )
    return overwrites


async def capture_server_frame_backup(
    bot: Moonys,
    source_guild: discord.Guild,
    *,
    now: int | None = None,
) -> ServerFrameBackup:
    roles_data: list[dict[str, Any]] = []
    for role in sorted(source_guild.roles, key=lambda r: r.position):
        if role.is_default() or role.managed:
            continue
        roles_data.append(
            {
                "old_id": role.id,
                "name": role.name,
                "permissions": role.permissions.value,
                "color": role.color.value,
                "hoist": role.hoist,
                "mentionable": role.mentionable,
                "position": role.position,
            }
        )

    categories_data: list[dict[str, Any]] = [
        {
            "old_id": cat.id,
            "name": cat.name,
            "position": cat.position,
            "overwrites": _serialize_overwrites(cat),
        }
        for cat in sorted(source_guild.categories, key=lambda c: c.position)
    ]

    channels_data: list[dict[str, Any]] = []
    for ch in sorted(
        await safe_guild_channels(source_guild, bot), key=lambda c: c.position
    ):
        if not isinstance(ch, BackupChannel):
            continue
        ch_type = (
            "news"
            if isinstance(ch, discord.TextChannel) and ch.is_news()
            else ch.type.name
        )
        channels_data.append(
            {
                "old_id": ch.id,
                "type": ch_type,
                "name": ch.name,
                "category_old_id": ch.category.id if ch.category else None,
                "category_name": ch.category.name if ch.category else None,
                "position": ch.position,
                "topic": getattr(ch, "topic", None),
                "slowmode_delay": int(getattr(ch, "slowmode_delay", 0) or 0),
                "nsfw": bool(getattr(ch, "nsfw", False)),
                "bitrate": getattr(ch, "bitrate", None),
                "user_limit": getattr(ch, "user_limit", None),
                "overwrites": _serialize_overwrites(ch),
            }
        )

    guild_cfg = await bot.db.config(source_guild.id)
    autores_rules = await bot.db.autoresponder_rules(source_guild.id)
    profile: dict[str, Any] = {
        "name": source_guild.name,
        "verification_level": source_guild.verification_level.name,
        "explicit_content_filter": source_guild.explicit_content_filter.name,
        "icon_url": source_guild.icon.url if source_guild.icon else None,
        "banner_url": source_guild.banner.url if source_guild.banner else None,
    }
    configs_snapshot: dict[str, Any] = {
        "guild_config": asdict(guild_cfg),
        "autoresponder_rules": [asdict(r) for r in autores_rules],
    }

    frame = ServerFrameBackup(
        guild_id=0,
        id=source_guild.id,
        backup_id=str(source_guild.id),
        source_guild_id=source_guild.id,
        source_guild_name=source_guild.name,
        created_at=int(time.time()) if now is None else now,
        server_profile=profile,
        default_role_permissions=source_guild.default_role.permissions.value,
        roles=roles_data,
        categories=categories_data,
        channels=channels_data,
        bot_configs_snapshot=configs_snapshot,
    )
    await bot.db.save_server_frame_backup(frame)
    return frame


def _frame_from_legacy_snapshot(
    snapshot: ServerBackupSnapshot,
    guild_cfg: GuildConfig,
    autores_rules: list[AutoResponderRule],
) -> ServerFrameBackup:
    cat_name_to_id = {
        str(c.get("name", "")): int(c.get("id") or 0) for c in snapshot.categories
    }
    return ServerFrameBackup(
        guild_id=0,
        id=snapshot.guild_id,
        backup_id=str(snapshot.guild_id),
        source_guild_id=snapshot.guild_id,
        source_guild_name=snapshot.guild_name,
        created_at=snapshot.created_at,
        server_profile={"name": snapshot.guild_name},
        default_role_permissions=0,
        roles=[
            {
                "old_id": int(r.get("id") or 0),
                "name": r.get("name", ""),
                "permissions": int(r.get("permissions", 0)),
                "color": int(r.get("color", 0)),
                "hoist": bool(r.get("hoist", False)),
                "mentionable": bool(r.get("mentionable", False)),
                "position": int(r.get("position", 0)),
            }
            for r in snapshot.roles
        ],
        categories=[
            {
                "old_id": int(c.get("id") or 0),
                "name": c.get("name", ""),
                "position": int(c.get("position", 0)),
                "overwrites": list(c.get("overwrites", [])),
            }
            for c in snapshot.categories
        ],
        channels=[
            {
                "old_id": int(ch.get("id") or 0),
                "type": ch.get("type", "text"),
                "name": ch.get("name", ""),
                "category_old_id": cat_name_to_id.get(
                    str(ch.get("category_name") or "")
                )
                or None,
                "category_name": ch.get("category_name"),
                "position": int(ch.get("position", 0)),
                "topic": ch.get("topic"),
                "slowmode_delay": int(ch.get("slowmode_delay") or 0),
                "nsfw": bool(ch.get("nsfw", False)),
                "bitrate": ch.get("bitrate"),
                "user_limit": ch.get("user_limit"),
                "overwrites": list(ch.get("overwrites", [])),
            }
            for ch in snapshot.channels
        ],
        bot_configs_snapshot={
            "guild_config": asdict(guild_cfg),
            "autoresponder_rules": [asdict(r) for r in autores_rules],
        },
    )


def _translate_frame_overwrites(
    target_guild: discord.Guild,
    raw_overwrites: list[dict[str, Any]],
    role_id_map: Mapping[int, int],
    role_by_id: Mapping[int, discord.Role],
    role_by_name: Mapping[str, discord.Role],
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    overwrites: dict[
        discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
    ] = {}
    for entry in raw_overwrites:
        target: discord.Role | discord.Member | None = None
        if entry.get("is_default"):
            target = target_guild.default_role
        elif entry.get("target_type") == "role":
            old_tid = int(entry.get("target_id", 0))
            mapped_id = role_id_map.get(old_tid)
            if mapped_id is not None:
                target = role_by_id.get(mapped_id) or target_guild.get_role(mapped_id)
            if target is None:
                tname = str(entry.get("target_name", ""))
                target = role_by_name.get(tname)
        elif entry.get("target_type") == "member":
            target = target_guild.get_member(int(entry.get("target_id", 0)))
        if target is None:
            continue
        overwrites[target] = discord.PermissionOverwrite.from_pair(
            discord.Permissions(int(entry.get("allow", 0))),
            discord.Permissions(int(entry.get("deny", 0))),
        )
    return overwrites


async def _create_anchor_channel(
    target_guild: discord.Guild,
    source_name: str,
) -> tuple[discord.TextChannel | None, discord.Message | None]:
    overwrites: dict[
        discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
    ] = {
        target_guild.default_role: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
        )
    }
    if target_guild.me is not None:
        overwrites[target_guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            manage_channels=True,
        )
    try:
        anchor = await target_guild.create_text_channel(
            name=TEMP_ANCHOR_CHANNEL_NAME,
            overwrites=overwrites,
            reason=AIO_RESTORE_REASON,
        )
    except (discord.Forbidden, discord.HTTPException, discord.RateLimited) as exc:
        log.warning(
            "AIO could not create temporary anchor channel in guild=%s: %s",
            target_guild.id,
            exc,
        )
        return None, None

    embed = EmbedFactory.build(
        "⏳ Đang xóa cũ & khôi phục khung server",
        (
            f"Đang dọn dẹp toàn bộ kênh/chat/role cũ tại **{target_guild.name}** và "
            f"khôi phục khung từ **{source_name}**.\n\n"
            "• Bước 1/4: ⏳ Xóa toàn bộ kênh, tin nhắn & role cũ…\n"
            "• Bước 2/4: ⚪ Tái tạo Role, Danh mục & Kênh kèm quyền\n"
            "• Bước 3/4: ⚪ Khôi phục cấu hình BOT & Moonys Security Verify\n"
            "• Bước 4/4: ⚪ Đồng bộ lệnh Slash & biệt danh Bot (.gg/moonys)"
        ),
        Tone.WARN,
        lang="vi",
    )
    msg: discord.Message | None = None
    try:
        msg = await anchor.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        msg = None
    return anchor, msg


async def _dm_owner(
    bot: Moonys,
    owner_user: discord.abc.User | None,
    embed: discord.Embed,
) -> bool:
    recipient_ids: list[int] = []
    if owner_user is not None:
        recipient_ids.append(owner_user.id)
    configured = getattr(bot.settings, "owner_id", None)
    if (
        isinstance(configured, int)
        and configured > 0
        and configured not in recipient_ids
    ):
        recipient_ids.append(configured)
    if ADMIN_CONTACT_ID not in recipient_ids:
        recipient_ids.append(ADMIN_CONTACT_ID)

    sent_any = False
    for uid in recipient_ids:
        try:
            target = (
                owner_user
                if owner_user is not None and owner_user.id == uid
                else (bot.get_user(uid) or await bot.fetch_user(uid))
            )
            if isinstance(target, discord.abc.Messageable):
                await target.send(embed=embed)
                sent_any = True
        except (discord.Forbidden, discord.HTTPException):
            continue
    return sent_any


async def wipe_target_guild(
    bot: Moonys,
    target_guild: discord.Guild,
    frame: ServerFrameBackup,
    *,
    exclude_channel_id: int | None = None,
    pace_seconds: float = WIPE_PACE_SECONDS,
) -> WipeSummary:
    channels_deleted = 0
    roles_deleted = 0
    default_role_reset = False
    errors: list[str] = []

    all_channels = await safe_guild_channels(target_guild, bot)
    # Delete non-category channels before categories so Discord cleans up cleanly.
    ordered_channels = sorted(
        all_channels, key=lambda c: isinstance(c, discord.CategoryChannel)
    )
    for ch in ordered_channels:
        if exclude_channel_id is not None and ch.id == exclude_channel_id:
            continue
        try:
            await ch.delete(reason=AIO_WIPE_CHANNEL_REASON)
            channels_deleted += 1
            if pace_seconds > 0:
                await asyncio.sleep(pace_seconds)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound) as exc:
            errors.append(f"Xóa kênh `{getattr(ch, 'name', ch.id)}`: {exc}")

    me = target_guild.me
    for role in list(target_guild.roles):
        if role.is_default() or role.managed:
            continue
        if me is not None and role >= me.top_role:
            continue
        try:
            await role.delete(reason=AIO_WIPE_ROLE_REASON)
            roles_deleted += 1
            if pace_seconds > 0:
                await asyncio.sleep(pace_seconds)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound) as exc:
            errors.append(f"Xóa role `{role.name}`: {exc}")

    if frame.default_role_permissions >= 0:
        me_perms = (
            me.guild_permissions if me is not None else discord.Permissions.none()
        )
        safe_perm = (
            frame.default_role_permissions
            if me_perms.administrator
            else (frame.default_role_permissions & me_perms.value)
        )
        try:
            await target_guild.default_role.edit(
                permissions=discord.Permissions(safe_perm),
                reason=AIO_RESTORE_REASON,
            )
            default_role_reset = True
        except (discord.Forbidden, discord.HTTPException) as exc:
            errors.append(f"Reset quyền @everyone: {exc}")

    return WipeSummary(
        channels_deleted=channels_deleted,
        roles_deleted=roles_deleted,
        default_role_reset=default_role_reset,
        errors=tuple(errors),
    )


async def rebuild_server_frame(
    target_guild: discord.Guild,
    frame: ServerFrameBackup,
    *,
    pacing: float = REBUILD_PACE_SECONDS,
) -> RestoreSummary:
    roles_created = 0
    categories_created = 0
    channels_created = 0
    skipped = 0
    errors: list[str] = []
    role_id_map: dict[int, int] = {}
    channel_id_map: dict[int, int] = {}
    if frame.source_guild_id > 0:
        role_id_map[frame.source_guild_id] = target_guild.id

    me_perms = (
        target_guild.me.guild_permissions
        if target_guild.me is not None
        else discord.Permissions.none()
    )
    role_by_id: dict[int, discord.Role] = {
        r.id: r for r in target_guild.roles if not r.is_default()
    }
    role_by_name: dict[str, discord.Role] = {
        r.name: r for r in target_guild.roles if not r.is_default()
    }

    for saved_role in sorted(frame.roles, key=lambda r: int(r.get("position", 0))):
        name = str(saved_role.get("name", "")).strip()
        old_id = int(saved_role.get("old_id") or saved_role.get("id") or 0)
        if not name:
            skipped += 1
            continue
        raw_perm = int(saved_role.get("permissions", 0))
        safe_perm = raw_perm if me_perms.administrator else (raw_perm & me_perms.value)
        try:
            created_role = await api(
                f"Tái tạo role {name}",
                target_guild.create_role(
                    name=name[:100],
                    colour=discord.Colour(int(saved_role.get("color", 0))),
                    permissions=discord.Permissions(safe_perm),
                    hoist=bool(saved_role.get("hoist", False)),
                    mentionable=bool(saved_role.get("mentionable", False)),
                    reason=AIO_RESTORE_REASON,
                ),
            )
            role_by_id[created_role.id] = created_role
            role_by_name[created_role.name] = created_role
            if old_id > 0:
                role_id_map[old_id] = created_role.id
            roles_created += 1
            if pacing > 0:
                await asyncio.sleep(pacing)
        except (Problem, discord.HTTPException, discord.RateLimited) as exc:
            is_long, retry = _is_429_long_limit(exc)
            if is_long:
                errors.append(
                    f"Chạm giới hạn tần suất tạo Role của Discord (đợi {int(retry or 0)}s) — dừng tạo thêm role."
                )
                break
            errors.append(f"Role `{name}`: {exc}")

    cat_by_old_id: dict[int, discord.CategoryChannel] = {}
    cat_by_name: dict[str, discord.CategoryChannel] = {}
    channel_rate_limited = False

    for saved_cat in sorted(frame.categories, key=lambda c: int(c.get("position", 0))):
        name = str(saved_cat.get("name", "")).strip()
        old_id = int(saved_cat.get("old_id") or saved_cat.get("id") or 0)
        if not name:
            skipped += 1
            continue
        overwrites = _translate_frame_overwrites(
            target_guild,
            saved_cat.get("overwrites", []),
            role_id_map,
            role_by_id,
            role_by_name,
        )
        try:
            created_cat = await api(
                f"Tái tạo danh mục {name}",
                target_guild.create_category(
                    name=name[:100],
                    overwrites=overwrites,
                    position=int(saved_cat.get("position", 0)),
                    reason=AIO_RESTORE_REASON,
                ),
            )
            if old_id > 0:
                cat_by_old_id[old_id] = created_cat
                channel_id_map[old_id] = created_cat.id
            cat_by_name[created_cat.name] = created_cat
            categories_created += 1
            if pacing > 0:
                await asyncio.sleep(pacing)
        except (Problem, discord.HTTPException, discord.RateLimited) as exc:
            is_long, retry = _is_429_long_limit(exc)
            if is_long:
                channel_rate_limited = True
                errors.append(
                    f"Chạm giới hạn 50 kênh/24h của Discord (retry_after={int(retry or 0)}s) — dừng tạo kênh an toàn."
                )
                break
            errors.append(f"Danh mục `{name}`: {exc}")

    bitrate_limit = int(getattr(target_guild, "bitrate_limit", 96000) or 96000)
    if not channel_rate_limited:
        for saved_ch in sorted(frame.channels, key=lambda c: int(c.get("position", 0))):
            name = str(saved_ch.get("name", "")).strip()
            old_id = int(saved_ch.get("old_id") or saved_ch.get("id") or 0)
            if not name:
                skipped += 1
                continue
            ch_type = str(saved_ch.get("type", "text"))
            norm_type = "text" if ch_type in ("text", "news") else ch_type
            cat_old_id = saved_ch.get("category_old_id")
            cat_name = saved_ch.get("category_name")
            category = (cat_by_old_id.get(int(cat_old_id)) if cat_old_id else None) or (
                cat_by_name.get(str(cat_name)) if cat_name else None
            )
            overwrites = _translate_frame_overwrites(
                target_guild,
                saved_ch.get("overwrites", []),
                role_id_map,
                role_by_id,
                role_by_name,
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
                        f"Tái tạo kênh thoại {name}",
                        target_guild.create_voice_channel(
                            name=name[:100],
                            category=category,
                            overwrites=overwrites,
                            position=int(saved_ch.get("position", 0)),
                            bitrate=bitrate,
                            user_limit=int(saved_ch.get("user_limit") or 0),
                            reason=AIO_RESTORE_REASON,
                        ),
                    )
                elif norm_type == "stage_voice":
                    created_ch = await api(
                        f"Tái tạo kênh sân khấu {name}",
                        target_guild.create_stage_channel(
                            name=name[:100],
                            category=category,
                            overwrites=overwrites,
                            position=int(saved_ch.get("position", 0)),
                            reason=AIO_RESTORE_REASON,
                        ),
                    )
                elif norm_type == "forum":
                    raw_topic = saved_ch.get("topic")
                    topic_arg: Any = (
                        str(raw_topic)[:1024] if raw_topic else discord.utils.MISSING
                    )
                    created_ch = await api(
                        f"Tái tạo kênh diễn đàn {name}",
                        target_guild.create_forum(
                            name=name[:100],
                            category=category,
                            overwrites=overwrites,
                            position=int(saved_ch.get("position", 0)),
                            topic=topic_arg,
                            nsfw=bool(saved_ch.get("nsfw", False)),
                            slowmode_delay=int(saved_ch.get("slowmode_delay") or 0),
                            reason=AIO_RESTORE_REASON,
                        ),
                    )
                else:
                    raw_topic = saved_ch.get("topic")
                    topic_arg = (
                        str(raw_topic)[:1024] if raw_topic else discord.utils.MISSING
                    )
                    created_ch = await api(
                        f"Tái tạo kênh văn bản {name}",
                        target_guild.create_text_channel(
                            name=name[:100],
                            category=category,
                            overwrites=overwrites,
                            position=int(saved_ch.get("position", 0)),
                            topic=topic_arg,
                            nsfw=bool(saved_ch.get("nsfw", False)),
                            slowmode_delay=int(saved_ch.get("slowmode_delay") or 0),
                            reason=AIO_RESTORE_REASON,
                        ),
                    )
                if old_id > 0:
                    channel_id_map[old_id] = created_ch.id
                channels_created += 1
                if pacing > 0:
                    await asyncio.sleep(pacing)
            except (Problem, discord.HTTPException, discord.RateLimited) as exc:
                is_long, retry = _is_429_long_limit(exc)
                if is_long:
                    errors.append(
                        f"Chạm giới hạn 50 kênh/24h của Discord (retry_after={int(retry or 0)}s) — dừng tạo kênh an toàn."
                    )
                    break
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


def remap_guild_config(
    old_cfg: GuildConfig,
    target_guild_id: int,
    role_id_map: Mapping[int, int],
    channel_id_map: Mapping[int, int],
) -> GuildConfig:
    def _map_opt_ch(old_id: int | None) -> int | None:
        return channel_id_map.get(old_id) if old_id else None

    def _map_opt_role(old_id: int | None) -> int | None:
        return role_id_map.get(old_id) if old_id else None

    def _map_req_ch(old_id: int) -> int:
        return channel_id_map.get(old_id, 0) if old_id else 0

    def _map_req_role(old_id: int) -> int:
        return role_id_map.get(old_id, 0) if old_id else 0

    remapped_greeter = replace(
        old_cfg.greeter,
        welcome_1_channel_id=_map_opt_ch(old_cfg.greeter.welcome_1_channel_id),
        welcome_2_channel_id=_map_opt_ch(old_cfg.greeter.welcome_2_channel_id),
        goodbye_channel_id=_map_opt_ch(old_cfg.greeter.goodbye_channel_id),
        auto_role_ids=[
            role_id_map[rid]
            for rid in old_cfg.greeter.auto_role_ids
            if rid in role_id_map
        ],
    )
    remapped_birthday = replace(
        old_cfg.birthday,
        channel_id=_map_opt_ch(old_cfg.birthday.channel_id),
        birthday_role_id=_map_opt_role(old_cfg.birthday.birthday_role_id),
    )

    return replace(
        old_cfg,
        guild_id=target_guild_id,
        trap=_map_req_ch(old_cfg.trap),
        trap_warning=0,
        logs=_map_req_ch(old_cfg.logs),
        alerts=_map_req_ch(old_cfg.alerts),
        room=_map_req_ch(old_cfg.room),
        quarantine_role=_map_req_role(old_cfg.quarantine_role),
        staff_roles=[
            role_id_map[rid] for rid in old_cfg.staff_roles if rid in role_id_map
        ],
        trusted_roles=[
            role_id_map[rid] for rid in old_cfg.trusted_roles if rid in role_id_map
        ],
        event_manager_role_ids=[
            role_id_map[rid]
            for rid in old_cfg.event_manager_role_ids
            if rid in role_id_map
        ],
        channels=[
            channel_id_map[cid] for cid in old_cfg.channels if cid in channel_id_map
        ],
        greeter=remapped_greeter,
        birthday=remapped_birthday,
        voice_stay_channel_id=_map_opt_ch(old_cfg.voice_stay_channel_id),
        security_initialized=old_cfg.security_initialized,
        security_member_role_id=_map_opt_role(old_cfg.security_member_role_id),
        security_verify_channel_id=_map_opt_ch(old_cfg.security_verify_channel_id),
        security_log_channel_id=_map_opt_ch(old_cfg.security_log_channel_id),
        security_exempt_channel_ids=[
            channel_id_map[cid]
            for cid in old_cfg.security_exempt_channel_ids
            if cid in channel_id_map
        ],
    )


def _deserialize_guild_config(
    snapshot_dict: Mapping[str, Any], fallback_guild_id: int
) -> GuildConfig:
    cleaned = {k: v for k, v in snapshot_dict.items() if k in _GUILD_CONFIG_FIELDS}
    cleaned["guild_id"] = int(cleaned.get("guild_id") or fallback_guild_id)
    return GuildConfig(**cleaned)


async def _find_existing_panel_message(
    channel: discord.TextChannel, author_id: int
) -> discord.Message | None:
    try:
        async for message in channel.history(limit=25):
            if message.author.id == author_id and any(
                getattr(item, "custom_id", None) == VERIFY_PANEL_CUSTOM_ID
                for row in message.components
                for item in getattr(row, "children", ())
            ):
                return message
    except (discord.Forbidden, discord.HTTPException):
        return None
    return None


async def activate_cloned_verify_system(
    bot: Moonys,
    target_guild: discord.Guild,
    remapped_cfg: GuildConfig,
) -> VerifyActivationResult:
    if not remapped_cfg.security_initialized:
        return VerifyActivationResult(
            attempted=False,
            activated=False,
            member_role_id=remapped_cfg.security_member_role_id,
            log_channel_id=remapped_cfg.security_log_channel_id,
            exempt_count=len(remapped_cfg.security_exempt_channel_ids),
            note="Bản sao lưu chưa kích hoạt `/start`.",
        )

    verify_channel: discord.TextChannel | None = None
    if remapped_cfg.security_verify_channel_id:
        candidate = target_guild.get_channel(remapped_cfg.security_verify_channel_id)
        if isinstance(candidate, discord.TextChannel):
            verify_channel = candidate
    if verify_channel is None:
        verify_channel = find_existing_verify_channel(
            target_guild,
            list(target_guild.channels),
            remapped_cfg,
            log_channel_id=remapped_cfg.security_log_channel_id,
        )
    if verify_channel is None:
        return VerifyActivationResult(
            attempted=True,
            activated=False,
            member_role_id=remapped_cfg.security_member_role_id,
            log_channel_id=remapped_cfg.security_log_channel_id,
            exempt_count=len(remapped_cfg.security_exempt_channel_ids),
            note="Không tìm thấy kênh xác minh trên server mới.",
        )

    security_bot = getattr(bot, "security_bot", None)
    sec_guild = (
        security_bot.get_guild(target_guild.id) if security_bot is not None else None
    )
    sec_me = sec_guild.me if sec_guild is not None else None

    overwrites = build_verify_channel_overwrites(
        verify_channel, target_guild.me, sec_me
    )
    await attempt(
        "Cập nhật quyền kênh xác minh mới",
        verify_channel.edit(overwrites=overwrites, reason=AIO_VERIFY_REASON),
    )

    embed = build_verify_panel_embed(target_guild)
    panel: discord.Message | None = None
    posted_by_security = False

    if sec_guild is not None and security_bot is not None:
        sec_channel = sec_guild.get_channel(verify_channel.id)
        if isinstance(sec_channel, discord.TextChannel):
            sec_cog = security_bot.get_cog("SecurityVerify")
            view: discord.ui.View = (
                VerifyView(sec_cog)
                if isinstance(sec_cog, SecurityVerify)
                else VerifyPanelFallbackView()
            )
            if sec_me is not None:
                panel = await _find_existing_panel_message(sec_channel, sec_me.id)
            if panel is None:
                try:
                    panel = await api(
                        "Đăng bảng xác minh Moonys Security",
                        sec_channel.send(embed=embed, view=view),
                    )
                    posted_by_security = True
                except Problem as exc:
                    log.warning(
                        "MoonysSecurityBot could not post verify panel in %s: %s",
                        target_guild.id,
                        exc,
                    )
            else:
                posted_by_security = True

    if panel is None:
        if target_guild.me is not None:
            panel = await _find_existing_panel_message(
                verify_channel, target_guild.me.id
            )
        if panel is None:
            panel = await api(
                "Đăng bảng xác minh (fallback Moonys BOT)",
                verify_channel.send(embed=embed, view=VerifyPanelFallbackView()),
            )

    pinned = bool(panel.pinned)
    if not pinned:
        pinned = await attempt(
            "Ghim bảng xác minh",
            panel.pin(reason=AIO_VERIFY_REASON),
        )

    await bot.db.configure(
        target_guild.id,
        security_initialized=True,
        security_verify_channel_id=verify_channel.id,
        security_member_role_id=remapped_cfg.security_member_role_id,
        security_log_channel_id=remapped_cfg.security_log_channel_id,
        security_exempt_channel_ids=list(remapped_cfg.security_exempt_channel_ids),
    )

    return VerifyActivationResult(
        attempted=True,
        activated=True,
        verify_channel_id=verify_channel.id,
        member_role_id=remapped_cfg.security_member_role_id,
        log_channel_id=remapped_cfg.security_log_channel_id,
        exempt_count=len(remapped_cfg.security_exempt_channel_ids),
        pinned=pinned,
        posted_by_security_bot=posted_by_security,
    )


async def _sync_slash_to_target(bot: Moonys, target_guild_id: int) -> bool:
    synced_ok = False
    target_obj = discord.Object(id=target_guild_id)
    try:
        bot.tree.copy_global_to(guild=target_obj)
        await bot.tree.sync(guild=target_obj)
        synced_ok = True
    except (
        discord.Forbidden,
        discord.HTTPException,
        discord.ClientException,
        RuntimeError,
    ):
        pass

    sec_bot = getattr(bot, "security_bot", None)
    if sec_bot is not None:
        try:
            sec_bot.tree.copy_global_to(guild=target_obj)
            await sec_bot.tree.sync(guild=target_obj)
        except (
            discord.Forbidden,
            discord.HTTPException,
            discord.ClientException,
            RuntimeError,
        ):
            pass
    return synced_ok


async def _resolve_frame_backup(
    bot: Moonys, source_guild_id: int | None
) -> tuple[ServerFrameBackup, bool]:
    if source_guild_id is not None:
        live_source = bot.get_guild(source_guild_id)
        if live_source is not None:
            fresh = await capture_server_frame_backup(bot, live_source)
            return fresh, False
        saved = await bot.db.server_frame_backup(source_guild_id)
        if saved is not None:
            return saved, True
        legacy = await bot.db.find(ServerBackupSnapshot, source_guild_id, 0)
        if legacy is not None:
            old_cfg = await bot.db.config(source_guild_id)
            old_rules = await bot.db.autoresponder_rules(source_guild_id)
            return _frame_from_legacy_snapshot(legacy, old_cfg, old_rules), True
        raise Problem.from_key("aio.err.no_source", guild_id=source_guild_id)

    latest = await bot.db.server_frame_backup("latest")
    if latest is not None:
        return latest, True
    raise Problem.from_key("aio.err.no_saved_frame")


async def run_aio_restore(
    bot: Moonys,
    target_guild: discord.Guild,
    *,
    source_guild_id: int | None = None,
    owner_user: discord.abc.User | None = None,
    wipe_pacing: float = WIPE_PACE_SECONDS,
    rebuild_pacing: float = REBUILD_PACE_SECONDS,
    botnick_pacing: float = BOT_NICK_PACE_SECONDS,
) -> AioMigrationResult:
    if source_guild_id is not None and source_guild_id == target_guild.id:
        raise Problem.from_key("aio.err.same_guild")

    # 1. Immediately whitelist target guild on both bots before any guild operations
    allow_guild_id(target_guild.id)

    # 2. Resolve live frame (saving fresh snapshot) or previously saved ServerFrameBackup
    frame, used_saved = await _resolve_frame_backup(bot, source_guild_id)

    # 3. Create temporary progress anchor channel before wiping old channels
    anchor_ch, anchor_msg = await _create_anchor_channel(
        target_guild, frame.source_guild_name or str(frame.source_guild_id)
    )
    start_dm_embed = EmbedFactory.build(
        "🚀 Bắt đầu khôi phục khung server (`/aio restore`)",
        (
            f"• **Server đích:** **{target_guild.name}** (`{target_guild.id}`)\n"
            f"• **Bản sao lưu nguồn:** **{frame.source_guild_name}** (`{frame.source_guild_id}`)\n"
            f"• **Trạng thái:** Đang xóa toàn bộ kênh/chat/role cũ và tái tạo khung mới…"
        ),
        Tone.WARN,
        lang="vi",
    )
    await _dm_owner(bot, owner_user, start_dm_embed)

    anchor_cleaned = True
    try:
        # 4. Complete wipe of old chat, channels, categories & custom roles + reset @everyone
        wipe_summary = await wipe_target_guild(
            bot,
            target_guild,
            frame,
            exclude_channel_id=anchor_ch.id if anchor_ch is not None else None,
            pace_seconds=wipe_pacing,
        )
        if anchor_msg is not None:
            await attempt(
                "Cập nhật tiến độ AIO sau khi xóa cũ",
                anchor_msg.edit(
                    embed=EmbedFactory.build(
                        "⏳ Đang tái tạo khung server mới",
                        (
                            f"• Bước 1/4: ✅ Đã xóa **{wipe_summary.channels_deleted}** kênh/danh mục & **{wipe_summary.roles_deleted}** role cũ\n"
                            "• Bước 2/4: ⏳ Đang tái tạo Role, Danh mục & Kênh kèm quyền…\n"
                            "• Bước 3/4: ⚪ Khôi phục cấu hình BOT & Moonys Security Verify\n"
                            "• Bước 4/4: ⚪ Đồng bộ lệnh Slash & biệt danh Bot (.gg/moonys)"
                        ),
                        Tone.BRAND,
                        lang="vi",
                    )
                ),
            )

        # 5. Rebuild backed-up roles, categories & channels with translated overwrites
        structure_summary = await rebuild_server_frame(
            target_guild, frame, pacing=rebuild_pacing
        )
        role_id_map = dict(structure_summary.role_id_map)
        channel_id_map = dict(structure_summary.channel_id_map)

        # 6. Restore bot_configs_snapshot & remap all role/channel IDs + AutoResponder
        raw_cfg = frame.bot_configs_snapshot.get("guild_config")
        old_cfg = (
            _deserialize_guild_config(raw_cfg, frame.source_guild_id)
            if isinstance(raw_cfg, Mapping)
            else await bot.db.config(frame.source_guild_id)
        )
        remapped_cfg = remap_guild_config(
            old_cfg, target_guild.id, role_id_map, channel_id_map
        )
        await bot.db.save(remapped_cfg)

        autores_cloned = 0
        raw_rules = frame.bot_configs_snapshot.get("autoresponder_rules")
        if isinstance(raw_rules, list):
            for entry in raw_rules:
                if not isinstance(entry, Mapping):
                    continue
                cleaned_rule = {
                    k: v for k, v in entry.items() if k in _AUTORESPONDER_RULE_FIELDS
                }
                if not {"rule_id", "trigger"}.issubset(cleaned_rule):
                    continue
                cleaned_rule["guild_id"] = target_guild.id
                cleaned_rule["allowed_channel_ids"] = [
                    channel_id_map[int(cid)]
                    for cid in (cleaned_rule.get("allowed_channel_ids") or [])
                    if int(cid) in channel_id_map
                ]
                await bot.db.save_autoresponder_rule(AutoResponderRule(**cleaned_rule))
                autores_cloned += 1
        auto_cog: Any = bot.get_cog("AutoResponder")
        if auto_cog is not None and hasattr(auto_cog, "invalidate_cache"):
            auto_cog.invalidate_cache(target_guild.id)

        verify_result = await activate_cloned_verify_system(
            bot, target_guild, remapped_cfg
        )
        remapped_cfg = await bot.db.config(target_guild.id)

        slash_synced = await _sync_slash_to_target(bot, target_guild.id)

        bots_renamed, bots_nick_skipped = await enforce_bot_nicknames(
            target_guild,
            DEFAULT_BOT_NICKNAME,
            pace_seconds=botnick_pacing,
        )
    finally:
        if anchor_ch is not None:
            try:
                await anchor_ch.delete(reason=AIO_RESTORE_REASON)
                anchor_cleaned = True
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                anchor_cleaned = False

    return AioMigrationResult(
        source_guild_id=frame.source_guild_id,
        source_guild_name=frame.source_guild_name,
        target_guild_id=target_guild.id,
        used_saved_backup=used_saved,
        wipe=wipe_summary,
        structure=structure_summary,
        role_id_map=role_id_map,
        channel_id_map=channel_id_map,
        configs_cloned=True,
        autores_cloned=autores_cloned,
        remapped_config=remapped_cfg,
        verify=verify_result,
        slash_synced=slash_synced,
        anchor_cleaned=anchor_cleaned,
        bots_renamed=bots_renamed,
        bots_nick_skipped=bots_nick_skipped,
    )


async def deliver_aio_final_report(
    bot: Moonys,
    target_guild: discord.Guild,
    result: AioMigrationResult,
    embed: discord.Embed,
    *,
    owner_user: discord.abc.User | None = None,
) -> tuple[int | None, bool]:
    report_channel_id: int | None = None
    cfg = result.remapped_config
    candidate_ids = [
        cid for cid in (cfg.logs, cfg.alerts, cfg.security_log_channel_id) if cid
    ]
    report_channel: discord.TextChannel | None = None
    for cid in candidate_ids:
        ch = target_guild.get_channel(cid)
        if isinstance(ch, discord.TextChannel):
            report_channel = ch
            break
    if report_channel is None:
        for ch in target_guild.text_channels:
            if ch.id != cfg.security_verify_channel_id:
                report_channel = ch
                break
    if report_channel is not None:
        try:
            await report_channel.send(embed=embed)
            report_channel_id = report_channel.id
        except (discord.Forbidden, discord.HTTPException):
            report_channel_id = None

    dm_sent = await _dm_owner(bot, owner_user, embed)
    return report_channel_id, dm_sent


async def copy_roles_non_destructive(
    source_guild: discord.Guild,
    target_guild: discord.Guild,
    *,
    pace_seconds: float = COPY_ROLES_PACE_SECONDS,
) -> CopyRolesResult:
    if source_guild.id == target_guild.id:
        raise Problem.from_key("aio.err.same_guild")

    me = target_guild.me
    if me is not None and not me.guild_permissions.manage_roles:
        raise Problem.from_key("copy_roles.err.bot_permission")

    existing_target_names: set[str] = {
        (r.name or "").strip().casefold()
        for r in target_guild.roles
        if not getattr(r, "is_default", lambda: False)()
        and getattr(r, "id", 0) != target_guild.id
        and (r.name or "").strip()
    }

    source_candidates = sorted(
        (
            r
            for r in source_guild.roles
            if not getattr(r, "is_default", lambda: False)()
            and getattr(r, "id", 0) != source_guild.id
        ),
        key=lambda r: (
            int(getattr(r, "position", 0) or 0),
            int(getattr(r, "id", 0) or 0),
        ),
    )

    reason = f"Copy roles từ {source_guild.id}"
    created_roles: list[discord.Role] = []
    skipped_existing = 0
    skipped_bot_roles = 0
    errors: list[str] = []
    attempted = 0

    for role in source_candidates:
        if is_bot_or_system_role(role):
            skipped_bot_roles += 1
            continue
        clean_name = (role.name or "").strip()
        if not clean_name or clean_name.casefold() in existing_target_names:
            skipped_existing += 1
            continue

        if attempted > 0 and pace_seconds > 0:
            await asyncio.sleep(pace_seconds)
        attempted += 1

        create_kwargs: dict[str, Any] = {
            "name": role.name,
            "permissions": role.permissions,
            "color": role.color,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "reason": reason,
        }
        new_role: discord.Role | None = None
        for retry_idx in range(2):
            try:
                new_role = await target_guild.create_role(**create_kwargs)
                break
            except (discord.HTTPException, discord.RateLimited) as exc:
                long_limit, retry_after = _is_429_long_limit(exc)
                if long_limit:
                    errors.append(
                        f"Rate limit dài hạn khi tạo role @{role.name} ({int(retry_after or 0)}s)"
                    )
                    break
                if (
                    retry_idx == 0
                    and retry_after is not None
                    and retry_after <= LONG_RATELIMIT_THRESHOLD
                ):
                    if retry_after > 0:
                        await asyncio.sleep(retry_after)
                    continue
                errors.append(f"Role @{role.name}: {exc}")
                break
            except discord.Forbidden as exc:
                errors.append(f"Role @{role.name}: {exc}")
                break

        if new_role is not None:
            created_roles.append(new_role)
            existing_target_names.add(clean_name.casefold())
        elif errors and "Rate limit dài hạn" in errors[-1]:
            break

    reordered = False
    if created_roles and callable(getattr(target_guild, "edit_role_positions", None)):
        top_role = getattr(me, "top_role", None) if me is not None else None
        top_pos = getattr(top_role, "position", None) if top_role is not None else None
        max_pos = (
            top_pos - 1
            if isinstance(top_pos, int) and top_pos > 1
            else len(created_roles)
        )
        positions: dict[discord.abc.Snowflake, int] = {
            new_role: min(idx + 1, max_pos)
            for idx, new_role in enumerate(created_roles)
        }
        for retry_idx in range(2):
            try:
                await target_guild.edit_role_positions(
                    positions=positions, reason=reason
                )
                reordered = True
                break
            except (discord.HTTPException, discord.RateLimited) as exc:
                long_limit, retry_after = _is_429_long_limit(exc)
                if (
                    not long_limit
                    and retry_idx == 0
                    and retry_after is not None
                    and retry_after <= LONG_RATELIMIT_THRESHOLD
                ):
                    if retry_after > 0:
                        await asyncio.sleep(retry_after)
                    continue
                break
            except (discord.Forbidden, TypeError, AttributeError):
                break

    return CopyRolesResult(
        source_guild_id=source_guild.id,
        source_guild_name=source_guild.name,
        target_guild_id=target_guild.id,
        target_guild_name=target_guild.name,
        created=len(created_roles),
        skipped_existing=skipped_existing,
        skipped_bot_roles=skipped_bot_roles,
        reordered=reordered,
        errors=tuple(errors),
    )
