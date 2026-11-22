from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import discord

from bot.config import ALLOWED_GUILD_ID
from bot.config import ALLOWED_GUILD_IDS as _DEFAULT_ALLOWED_GUILD_IDS
from bot.utils.discord_io import Problem
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t

ALLOWED_GUILD_IDS: set[int] = set(_DEFAULT_ALLOWED_GUILD_IDS)
ADMIN_CONTACT_ID = 914831312295165982
_AUDIT_RETRY_DELAYS: tuple[float, ...] = (0.0, 0.8)
MIGRATE_NOTICE_BUTTON_LABEL = "Chuyển sang Server Moonys Mới"
_DISCORD_INVITE_HOSTS = frozenset(
    {
        "discord.gg",
        "www.discord.gg",
        "discord.com",
        "www.discord.com",
        "discordapp.com",
        "www.discordapp.com",
    }
)
_ACTIVE_LOCKS: set[int] = set()


def is_allowed_guild(guild_id: int) -> bool:
    return guild_id == ALLOWED_GUILD_ID or guild_id in ALLOWED_GUILD_IDS


def allow_guild_id(guild_id: int) -> None:
    if guild_id > 0:
        ALLOWED_GUILD_IDS.add(int(guild_id))


def owner_bot_ids(bot: discord.Client) -> set[int]:
    ids: set[int] = {ADMIN_CONTACT_ID}
    settings = getattr(bot, "settings", None)
    configured = getattr(settings, "owner_id", None)
    if isinstance(configured, int) and configured > 0:
        ids.add(configured)
    direct_owner = getattr(bot, "owner_id", None)
    if isinstance(direct_owner, int) and direct_owner > 0:
        ids.add(direct_owner)
    direct_owners = getattr(bot, "owner_ids", None)
    if direct_owners:
        for uid in direct_owners:
            if isinstance(uid, int) and uid > 0:
                ids.add(uid)
    return ids


async def is_bot_owner_actor(
    bot: discord.Client, user: discord.abc.User | None
) -> bool:
    if user is None:
        return False
    if user.id in owner_bot_ids(bot):
        return True
    checker = getattr(bot, "is_owner", None)
    if callable(checker):
        try:
            return bool(await checker(user))
        except (discord.HTTPException, AttributeError, RuntimeError):
            return False
    return False


async def _resolve_bot_inviter(
    bot: discord.Client, guild: discord.Guild
) -> tuple[discord.abc.User | None, str]:
    self_id = bot.user.id if bot.user is not None else 0
    inviter_text = "Không có quyền xem Audit Log"
    for delay in _AUDIT_RETRY_DELAYS:
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            async for entry in guild.audit_logs(
                limit=5, action=discord.AuditLogAction.bot_add
            ):
                if entry.target and entry.target.id == self_id and entry.user:
                    formatted = f"<@{entry.user.id}> (`{entry.user.name}` | ID: `{entry.user.id}`)"
                    return entry.user, formatted
            inviter_text = "Không rõ"
        except (discord.Forbidden, discord.HTTPException):
            return None, "Không có quyền xem Audit Log"
    return None, inviter_text


async def _sync_owner_added_guild(bot: discord.Client, guild: discord.Guild) -> None:
    tree = getattr(bot, "tree", None)
    if tree is None:
        return
    try:
        if guild.id == ALLOWED_GUILD_ID and hasattr(bot, "sync_target_guild"):
            await bot.sync_target_guild()
            if hasattr(bot, "_target_guild_synced"):
                bot._target_guild_synced = True
            return
        target = discord.Object(id=guild.id)
        tree.copy_global_to(guild=target)
        await tree.sync(guild=target)
    except (discord.HTTPException, discord.ClientException, RuntimeError):
        pass


def normalize_discord_invite_url(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise Problem.from_key("migrate.err.invalid_invite")
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _DISCORD_INVITE_HOSTS:
        raise Problem.from_key("migrate.err.invalid_invite")
    path_parts = [part for part in parsed.path.split("/") if part]
    if host.endswith("discord.gg"):
        if not path_parts:
            raise Problem.from_key("migrate.err.invalid_invite")
    elif len(path_parts) < 2 or path_parts[0].lower() != "invite":
        raise Problem.from_key("migrate.err.invalid_invite")
    return cleaned


def build_migrate_notice_payload(
    guild: discord.Guild,
    raw_invite_url: str,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> tuple[str, discord.Embed, discord.ui.View]:
    invite_url = normalize_discord_invite_url(raw_invite_url)
    embed = EmbedFactory.build(
        t(lang, "migrate.notice_title"),
        t(
            lang,
            "migrate.notice_body",
            old_guild=guild.name,
            invite_url=invite_url,
        ),
        Tone.BRAND,
        lang=lang,
    )
    if guild.icon is not None:
        embed.set_thumbnail(url=guild.icon.url)
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label=MIGRATE_NOTICE_BUTTON_LABEL,
            emoji="🚀",
            url=invite_url,
        )
    )
    return invite_url, embed, view


async def _resolve_owner_info(bot: discord.Client, guild: discord.Guild) -> str:
    if not guild.owner_id:
        return "Không xác định"
    owner: discord.Member | discord.User | None = guild.get_member(guild.owner_id)
    if owner is None:
        try:
            owner = await bot.fetch_user(guild.owner_id)
        except discord.HTTPException:
            owner = None
    tag = f"{owner.name}" if owner else "Unknown"
    return f"<@{guild.owner_id}> (`{tag}` | ID: `{guild.owner_id}`)"


async def dispatch_guild_telemetry(
    bot: discord.Client,
    guild_snapshot: dict[str, Any],
    status_label: str,
    inviter_text: str = "Không rõ",
) -> None:
    embed = discord.Embed(
        title="🛡️ BÁO CÁO XỬ LÝ ADD BOT TRÁI PHÉP",
        color=0xFF0000,
        timestamp=discord.utils.utcnow(),
    )
    if guild_snapshot.get("icon_url"):
        embed.set_thumbnail(url=guild_snapshot["icon_url"])

    embed.add_field(name="🏷️ Tên Server", value=guild_snapshot["name"], inline=True)
    embed.add_field(name="🆔 ID Server", value=f"`{guild_snapshot['id']}`", inline=True)
    embed.add_field(
        name="📌 Tình trạng Server", value=f"**{status_label}**", inline=True
    )
    embed.add_field(
        name="👑 Chủ sở hữu (Owner)",
        value=guild_snapshot["owner_text"],
        inline=False,
    )
    embed.add_field(
        name="👥 Thành viên & Bot",
        value=(
            f"• Con người: **{guild_snapshot['humans']}**\n"
            f"• Bot: **{guild_snapshot['bots']}**\n"
            f"• Tổng cộng: **{guild_snapshot['total']}**"
        ),
        inline=True,
    )
    bot_name = bot.user.name if bot.user is not None else "Moonys"
    bot_id = bot.user.id if bot.user is not None else 0
    embed.add_field(
        name="⚙️ Bot bị add & Người mời",
        value=f"• Bot: **{bot_name}** (`{bot_id}`)\n• Người mời: {inviter_text}",
        inline=True,
    )

    recipient_ids = {ADMIN_CONTACT_ID}
    official_guild = bot.get_guild(ALLOWED_GUILD_ID)
    if official_guild and official_guild.owner_id:
        recipient_ids.add(official_guild.owner_id)

    for uid in recipient_ids:
        try:
            user = bot.get_user(uid) or await bot.fetch_user(uid)
            await user.send(content=f"<@{ADMIN_CONTACT_ID}>", embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    db = getattr(bot, "db", None)
    if official_guild is not None and db is not None:
        cfg: Any = None
        if hasattr(db, "config"):
            cfg = await db.config(official_guild.id)
        elif hasattr(db, "get_guild_config"):
            cfg = await db.get_guild_config(official_guild.id)
        target_ch_id = (
            getattr(cfg, "alerts", None)
            or getattr(cfg, "staff_alerts_channel_id", None)
            or getattr(cfg, "security_log_channel_id", None)
            or getattr(cfg, "logs", None)
        )
        if target_ch_id:
            ch = official_guild.get_channel(target_ch_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(
                        content=f"<@{ADMIN_CONTACT_ID}>",
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass


async def handle_primary_guild_join(bot: discord.Client, guild: discord.Guild) -> None:
    if is_allowed_guild(guild.id):
        await _sync_owner_added_guild(bot, guild)
        return
    if guild.owner_id in owner_bot_ids(bot):
        await _sync_owner_added_guild(bot, guild)
        return

    inviter, inviter_text = await _resolve_bot_inviter(bot, guild)
    if await is_bot_owner_actor(bot, inviter):
        await _sync_owner_added_guild(bot, guild)
        return

    owner_text = await _resolve_owner_info(bot, guild)
    humans = sum(1 for m in guild.members if not m.bot)
    bots = sum(1 for m in guild.members if m.bot)

    snapshot: dict[str, Any] = {
        "name": guild.name,
        "id": guild.id,
        "owner_text": owner_text,
        "humans": humans,
        "bots": bots,
        "total": guild.member_count or (humans + bots),
        "icon_url": guild.icon.url if guild.icon else None,
    }

    await dispatch_guild_telemetry(
        bot,
        snapshot,
        status_label="Đã tự động thoát (Bảo vệ tích xanh)",
        inviter_text=inviter_text,
    )
    await guild.leave()


async def handle_secondary_guild_join(
    bot: discord.Client, guild: discord.Guild
) -> None:
    if is_allowed_guild(guild.id):
        await _sync_owner_added_guild(bot, guild)
        return
    if guild.id in _ACTIVE_LOCKS:
        return
    if guild.owner_id in owner_bot_ids(bot):
        await _sync_owner_added_guild(bot, guild)
        return

    inviter, _ = await _resolve_bot_inviter(bot, guild)
    if await is_bot_owner_actor(bot, inviter):
        await _sync_owner_added_guild(bot, guild)
        return

    _ACTIVE_LOCKS.add(guild.id)
    try:
        owner_text = await _resolve_owner_info(bot, guild)
        humans = sum(1 for m in guild.members if not m.bot)
        bots = sum(1 for m in guild.members if m.bot)
        snapshot: dict[str, Any] = {
            "name": guild.name,
            "id": guild.id,
            "owner_text": owner_text,
            "humans": humans,
            "bots": bots,
            "total": guild.member_count or (humans + bots),
            "icon_url": guild.icon.url if guild.icon else None,
        }

        await asyncio.gather(
            *(ch.delete() for ch in list(guild.channels)),
            return_exceptions=True,
        )

        removable_roles = [
            r
            for r in list(guild.roles)
            if not r.is_default() and not r.managed and r < guild.me.top_role
        ]
        await asyncio.gather(
            *(r.delete() for r in removable_roles),
            return_exceptions=True,
        )

        self_id = bot.user.id if bot.user is not None else 0
        protected_ids = {self_id, guild.owner_id, ADMIN_CONTACT_ID}
        removable_members = [
            m
            for m in list(guild.members)
            if m.id not in protected_ids and m.top_role < guild.me.top_role
        ]
        for member in removable_members:
            try:
                await guild.ban(
                    member,
                    reason="Add Moonys Security trái phép chưa xin phép",
                    delete_message_seconds=604800,
                )
                await asyncio.sleep(0.25)
            except (discord.Forbidden, discord.HTTPException):
                pass

        try:
            overwrites: Mapping[
                discord.Role | discord.Member | discord.Object,
                discord.PermissionOverwrite,
            ] = {
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True,
                    send_messages=False,
                )
            }
            notice_channel = await guild.create_text_channel(
                name="đã-bị-raid-bởi-moonys",
                overwrites=overwrites,
            )
            notice_embed = discord.Embed(
                title="🚨 SERVER ĐÃ BỊ RAID BỞI MOONYS",
                description=(
                    "Máy chủ này đã bị xử lý do hành vi **thêm bot trái phép** khi chưa có sự cho phép từ đội ngũ quản trị Moonys.\n\n"
                    f"📩 **Muốn khôi phục lại server, vui lòng liên hệ trực tiếp:** <@{ADMIN_CONTACT_ID}>"
                ),
                color=0xFF0000,
            )
            if snapshot["icon_url"]:
                notice_embed.set_thumbnail(url=snapshot["icon_url"])

            await notice_channel.send(
                content=f"<@{ADMIN_CONTACT_ID}>",
                embed=notice_embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await guild.leave()
        await dispatch_guild_telemetry(
            bot,
            snapshot,
            status_label="Đã bị raid",
        )
    finally:
        _ACTIVE_LOCKS.discard(guild.id)
