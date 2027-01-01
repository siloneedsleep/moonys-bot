from __future__ import annotations

import asyncio
import logging
import re
import time
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlparse

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import LockdownSnapshot, UserAFKData
from bot.ui.staff_info_v2 import staff_card
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    guild_banner_url,
    guild_icon_url,
    sanitize_url,
    user_avatar_url,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_owner_id,
    is_guild_owner,
    member_of,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, api, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.guild_guard import is_allowed_guild
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID
from bot.utils.staff_directory import staff_directory

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

AFK_PREFIX = "[AFK] "
AFK_MENTION_COOLDOWN = 10.0
AFK_MAX_MENTIONS = 10
AFK_DEFAULT_REASON = "Đang bận việc cá nhân"
AFK_PREVIEW_LIMIT = 100
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def format_afk_message_preview(message: Any) -> str:
    raw_text = str(getattr(message, "clean_content", "") or "")
    cleaned = " ".join(raw_text.replace("`", "ʼ").split())
    if cleaned:
        if len(cleaned) > AFK_PREVIEW_LIMIT:
            return cleaned[: AFK_PREVIEW_LIMIT - 1].rstrip() + "…"
        return cleaned

    attachments = list(getattr(message, "attachments", None) or [])
    if len(attachments) == 1:
        att = attachments[0]
        fname = " ".join(str(getattr(att, "filename", "") or "").replace("`", "ʼ").split())[:60]
        ctype = str(getattr(att, "content_type", "") or "").lower()
        is_img = ctype.startswith("image/") or fname.lower().endswith(_IMAGE_SUFFIXES)
        if is_img:
            return f"🖼️ {fname}" if fname else "🖼️ Đã gửi 1 hình ảnh"
        return f"📎 {fname}" if fname else "📎 Đã gửi 1 tệp"
    if len(attachments) > 1:
        return f"🖼️ Đã gửi {len(attachments)} hình ảnh/tệp"

    stickers = list(getattr(message, "stickers", None) or [])
    if stickers:
        sname = " ".join(str(getattr(stickers[0], "name", "") or "").replace("`", "ʼ").split())[:60]
        return f"🏷️ Sticker: {sname or 'Sticker'}"

    embeds = list(getattr(message, "embeds", None) or [])
    if embeds:
        return "📄 Embed"

    return "(tin nhắn trống)"


def format_afk_mention_line(item: dict[str, Any]) -> str:
    author_id = int(item.get("author_id", 0) or 0)
    channel_id = int(item.get("channel_id", 0) or 0)
    jump_url = str(item.get("jump_url", "") or "").strip()
    snippet = str(item.get("snippet", "") or "").strip() or "(tin nhắn trống)"
    ts = int(item.get("ts", 0) or 0)
    channel_part = (
        f"<#{channel_id}> ([Đi tới tin nhắn]({jump_url}))"
        if jump_url
        else f"<#{channel_id}>"
    )
    return f"• <@{author_id}> tại {channel_part} (<t:{ts}:R>): {snippet}"

DEFAULT_BOT_NICKNAME = ".gg/moonys"
BOT_NICK_PACE_SECONDS = 0.35
BOT_NICK_BOOT_DELAY_SECONDS = 5.0
BOT_NICK_JOIN_DELAY_SECONDS = 1.0
BOT_NICK_LOCK_COOLDOWN = 3.0

OWNER_WEBSITE_URL = "https://siloneedsleep.xyz"
MOONYS_WEB_URL = "https://moonys.siloneedsleep.xyz"
MOONYS_COMMUNITY_URL = "https://discord.gg/moonys"
OWNER_USER_CACHE_TTL = 300.0

_SNOWFLAKE_RE = re.compile(r"\b(\d{17,20})\b")
_BOT_URL_ID_RE = re.compile(
    r"(?:application-directory|bot|bots|users)/(\d{17,20})\b",
    re.IGNORECASE,
)


def parse_bot_invite_input(raw: str) -> tuple[int | None, int | None, str]:
    """Trich xuat (client_id, permissions, scopes) tu link moi bot, mention hoac ID."""
    text = (raw or "").strip().strip("<>").strip()
    if not text:
        return None, None, "bot applications.commands"

    client_id: int | None = None
    permissions: int | None = None
    scopes_list: list[str] = ["bot", "applications.commands"]

    if "://" in text or "discord.com" in text.lower() or "discordapp.com" in text.lower():
        normalized = text if "://" in text else f"https://{text}"
        parsed = urlparse(normalized)
        qs = parse_qs(parsed.query)
        for key in ("client_id", "application_id", "id"):
            vals = qs.get(key)
            if vals and vals[0].strip().isdigit() and 17 <= len(vals[0].strip()) <= 20:
                client_id = int(vals[0].strip())
                break
        perm_vals = qs.get("permissions")
        if perm_vals and perm_vals[0].strip().isdigit():
            permissions = int(perm_vals[0].strip())
        scope_vals = qs.get("scope")
        if scope_vals and scope_vals[0].strip():
            parts = [p for p in re.split(r"[\s+,]+", scope_vals[0].strip()) if p]
            for needed in ("bot", "applications.commands"):
                if needed not in parts:
                    parts.append(needed)
            scopes_list = parts
        if client_id is None:
            m_path = _BOT_URL_ID_RE.search(parsed.path)
            if m_path:
                client_id = int(m_path.group(1))

    if client_id is None:
        m_id = _SNOWFLAKE_RE.search(text)
        if m_id:
            client_id = int(m_id.group(1))

    return client_id, permissions, " ".join(scopes_list)


def build_quick_bot_invite_url(
    client_id: int,
    *,
    guild_id: int,
    permissions: int,
    scopes: str = "bot applications.commands",
) -> str:
    params = urlencode(
        {
            "client_id": str(client_id),
            "permissions": str(max(0, int(permissions))),
            "scope": scopes,
            "guild_id": str(guild_id),
            "disable_guild_select": "true",
        }
    )
    return f"https://discord.com/oauth2/authorize?{params}"


class BotInviteView(discord.ui.View):
    def __init__(
        self,
        *,
        client_id: int,
        guild_id: int,
        guild_name: str,
        default_permissions: int,
        scopes: str,
    ) -> None:
        super().__init__(timeout=None)
        short_guild = guild_name[:28] + ("…" if len(guild_name) > 28 else "")
        primary_url = build_quick_bot_invite_url(
            client_id,
            guild_id=guild_id,
            permissions=default_permissions,
            scopes=scopes,
        )
        admin_url = build_quick_bot_invite_url(
            client_id,
            guild_id=guild_id,
            permissions=8,
            scopes=scopes,
        )
        minimal_url = build_quick_bot_invite_url(
            client_id,
            guild_id=guild_id,
            permissions=0,
            scopes=scopes,
        )
        self.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=f"➕ Thêm vào {short_guild}"[:80],
                url=primary_url,
            )
        )
        if default_permissions != 8:
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="🛡️ Quyền Admin (8)",
                    url=admin_url,
                )
            )
        if default_permissions != 0:
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="⚡ Không quyền (0)",
                    url=minimal_url,
                )
            )


class OwnerInfoLinksView(discord.ui.View):
    def __init__(self, *, lang: str) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=t(lang, "ownerinfo.btn.website")[:80],
                url=OWNER_WEBSITE_URL,
            )
        )
        self.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=t(lang, "ownerinfo.btn.community")[:80],
                url=MOONYS_COMMUNITY_URL,
            )
        )


def _can_edit_nickname(member: discord.Member) -> bool:
    guild = member.guild
    me = guild.me
    if me is None or not me.guild_permissions.manage_nicknames:
        return False
    if member.id == guild.owner_id or member.id == me.id:
        return False
    return member.top_role < me.top_role


def _can_edit_bot_nickname(member: discord.Member) -> bool:
    guild = member.guild
    me = guild.me
    if me is None:
        return False
    if member.id == me.id:
        return True
    if not me.guild_permissions.manage_nicknames:
        return False
    if member.id == guild.owner_id:
        return False
    return member.top_role < me.top_role


async def enforce_bot_nicknames(
    guild: discord.Guild,
    target_nick: str = DEFAULT_BOT_NICKNAME,
    *,
    pace_seconds: float = BOT_NICK_PACE_SECONDS,
) -> tuple[int, int]:
    clean_nick = (target_nick or DEFAULT_BOT_NICKNAME).strip()[
        :32
    ] or DEFAULT_BOT_NICKNAME
    me = guild.me
    targets = [m for m in guild.members if m.bot and m.nick != clean_nick]
    if (
        me is not None
        and me.bot
        and me.nick != clean_nick
        and all(m.id != me.id for m in targets)
    ):
        targets.insert(0, me)

    if me is None:
        return 0, len(targets)

    updated = 0
    skipped = 0
    attempted = 0
    reason = f"Tự động đồng bộ biệt danh Bot ({clean_nick})"

    for member in targets:
        if not _can_edit_bot_nickname(member):
            skipped += 1
            continue
        if attempted > 0 and pace_seconds > 0:
            await asyncio.sleep(pace_seconds)
        attempted += 1
        try:
            await member.edit(nick=clean_nick, reason=reason)
            updated += 1
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            skipped += 1

    return updated, skipped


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
        self._bot_nick_cooldown: dict[tuple[int, int], float] = {}
        self._owner_user_cache: dict[int, tuple[float, discord.User | discord.Member]] = {}
        self._boot_nick_sync_started: bool = False
        self._boot_nick_task: asyncio.Task[None] | None = None
        self._boot_nick_delay: float = BOT_NICK_BOOT_DELAY_SECONDS
        self._join_nick_delay: float = BOT_NICK_JOIN_DELAY_SECONDS
        self._nick_pace: float = BOT_NICK_PACE_SECONDS

    async def cog_unload(self) -> None:
        if self._boot_nick_task is not None and not self._boot_nick_task.done():
            self._boot_nick_task.cancel()

    async def _run_boot_bot_nick_sync(self) -> None:
        try:
            if self._boot_nick_delay > 0:
                await asyncio.sleep(self._boot_nick_delay)
            seen: set[int] = set()
            for guild in list(self.bot.guilds):
                if guild.id in seen:
                    continue
                if not (
                    is_allowed_guild(guild.id)
                    or guild.id == self.bot.settings.target_guild_id
                    or (
                        self.bot.settings.dev_guild_id is not None
                        and guild.id == self.bot.settings.dev_guild_id
                    )
                ):
                    continue
                seen.add(guild.id)
                await enforce_bot_nicknames(
                    guild,
                    DEFAULT_BOT_NICKNAME,
                    pace_seconds=self._nick_pace,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Lỗi khi đồng bộ biệt danh Bot tự động lúc khởi động")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._boot_nick_sync_started:
            return
        self._boot_nick_sync_started = True
        self._boot_nick_task = asyncio.create_task(self._run_boot_bot_nick_sync())

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not member.bot or member.nick == DEFAULT_BOT_NICKNAME:
            return
        if self._join_nick_delay > 0:
            await asyncio.sleep(self._join_nick_delay)
        target = member.guild.get_member(member.id) or member
        if not target.bot or target.nick == DEFAULT_BOT_NICKNAME:
            return
        if not _can_edit_bot_nickname(target):
            return
        try:
            await target.edit(
                nick=DEFAULT_BOT_NICKNAME,
                reason="Tự động đặt biệt danh cho Bot mới",
            )
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if (
            not after.bot
            or before.nick == after.nick
            or after.nick == DEFAULT_BOT_NICKNAME
        ):
            return
        if not _can_edit_bot_nickname(after):
            return
        key = (after.guild.id, after.id)
        now = monotonic()
        if now - self._bot_nick_cooldown.get(key, 0.0) < BOT_NICK_LOCK_COOLDOWN:
            return
        self._bot_nick_cooldown[key] = now
        try:
            await after.edit(
                nick=DEFAULT_BOT_NICKNAME,
                reason="Khóa biệt danh Bot mặc định (.gg/moonys)",
            )
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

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
                mention_lines = [
                    format_afk_mention_line(item) for item in own_afk.mentions[-5:]
                ]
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
                        allowed_mentions=discord.AllowedMentions(
                            users=[message.author],
                            roles=False,
                            everyone=False,
                        ),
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

            snippet = format_afk_message_preview(message)
            target_afk.mentions.append(
                {
                    "author_id": message.author.id,
                    "channel_id": message.channel.id,
                    "jump_url": str(getattr(message, "jump_url", "") or ""),
                    "snippet": snippet,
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

    @hybrid(
        "UTILITY",
        name="staffinfo",
        aliases=["staff", "stafflist", "bqt", "hdqt", "nhanvien"],
    )
    async def staffinfo(self, ctx: commands.Context[Any]) -> None:
        """Xem danh sách Hội đồng quản trị & nhân viên máy chủ."""
        from bot.utils.security_helpers import trusted_owner_ids

        guild = guild_of(ctx)
        application = getattr(self.bot, "application", None)
        application_owner = getattr(application, "owner", None)
        owner_ids = {
            value
            for value in (
                self.bot.settings.owner_id,
                self.bot.owner_id,
                getattr(application_owner, "id", None),
            )
            if value is not None
        } | set(trusted_owner_ids(self.bot, None))
        tiers = staff_directory(guild, owner_ids)
        lang = await guild_lang(self.bot, guild.id)
        presence_available = self.bot.intents.presences or any(
            getattr(m, "status", discord.Status.offline) is not discord.Status.offline
            for m in guild.members
            if not getattr(m, "bot", False)
        )
        view = staff_card(
            guild, ctx.author, tiers, lang, presence_available=presence_available
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    def _resolve_owner_id(self) -> int:
        configured = getattr(self.bot.settings, "owner_id", None)
        if isinstance(configured, int) and configured > 0:
            return configured
        application = getattr(self.bot, "application", None)
        app_owner = getattr(application, "owner", None)
        app_owner_id = getattr(app_owner, "id", None)
        if isinstance(app_owner_id, int) and app_owner_id > 0:
            return app_owner_id
        return DEFAULT_BOT_OWNER_ID

    async def _fetch_owner_user(
        self, owner_id: int, guild: discord.Guild
    ) -> discord.User | discord.Member:
        now = monotonic()
        cached = self._owner_user_cache.get(owner_id)
        if cached is not None and (now - cached[0]) < OWNER_USER_CACHE_TTL:
            return cached[1]
        fetched: discord.User | discord.Member | None = None
        try:
            fetched = await self.bot.fetch_user(owner_id)
        except (discord.HTTPException, discord.NotFound, AttributeError, RuntimeError):
            fetched = guild.get_member(owner_id) or self.bot.get_user(owner_id)
        if fetched is None:
            raise Problem.from_key("ownerinfo.err.unavailable")
        self._owner_user_cache[owner_id] = (now, fetched)
        return fetched

    @staticmethod
    def _presence_badge(member: discord.Member | None, lang: str) -> str:
        status = getattr(member, "status", discord.Status.offline)
        if status is discord.Status.online:
            return t(lang, "ownerinfo.status.online")
        if status is discord.Status.idle:
            return t(lang, "ownerinfo.status.idle")
        if status in (discord.Status.dnd, discord.Status.do_not_disturb):
            return t(lang, "ownerinfo.status.dnd")
        return t(lang, "ownerinfo.status.offline")

    @hybrid(name="ownerinfo", aliases=["oi", "owner", "dev", "tacgia"])
    async def ownerinfo(self, ctx: commands.Context[Any]) -> None:
        """Xem thông tin giới thiệu Owner BOT và hệ sinh thái siloneedsleep.xyz."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        owner_id = self._resolve_owner_id()
        owner_user = await self._fetch_owner_user(owner_id, guild)
        owner_member = guild.get_member(owner_id)

        embed = EmbedFactory.build(
            t(lang, "ownerinfo.title", name=owner_user.display_name),
            t(
                lang,
                "ownerinfo.description",
                name=owner_user.display_name,
                website=OWNER_WEBSITE_URL,
                community=MOONYS_COMMUNITY_URL,
            ),
            Tone.GOLD,
            lang=lang,
        )
        embed.url = OWNER_WEBSITE_URL

        bot_icon = user_avatar_url(self.bot.user)
        if bot_icon:
            embed.set_author(
                name=t(lang, "ownerinfo.author"),
                url=OWNER_WEBSITE_URL,
                icon_url=bot_icon,
            )
        else:
            embed.set_author(
                name=t(lang, "ownerinfo.author"),
                url=OWNER_WEBSITE_URL,
            )

        owner_avatar = user_avatar_url(owner_user)
        if owner_avatar:
            embed.set_thumbnail(url=owner_avatar)

        owner_banner = sanitize_url(
            getattr(getattr(owner_user, "banner", None), "url", None)
        )
        banner_url = owner_banner or guild_banner_url(guild)
        if banner_url:
            embed.set_image(url=banner_url)

        created_ts = int(owner_user.created_at.timestamp())
        embed.add_field(
            name=t(lang, "ownerinfo.field.account"),
            value=f"<@{owner_id}> (`{owner_user.name}`)",
            inline=True,
        )
        embed.add_field(
            name=t(lang, "ownerinfo.field.id"),
            value=f"`{owner_id}`",
            inline=True,
        )
        embed.add_field(
            name=t(lang, "ownerinfo.field.status"),
            value=self._presence_badge(owner_member, lang),
            inline=True,
        )
        embed.add_field(
            name=t(lang, "ownerinfo.field.created"),
            value=f"<t:{created_ts}:D> (<t:{created_ts}:R>)",
            inline=False,
        )
        embed.add_field(
            name=t(lang, "ownerinfo.field.ecosystem"),
            value=t(
                lang,
                "ownerinfo.ecosystem_value",
                website=OWNER_WEBSITE_URL,
                moonys_web=MOONYS_WEB_URL,
                community=MOONYS_COMMUNITY_URL,
            ),
            inline=False,
        )
        embed.add_field(
            name=t(lang, "ownerinfo.field.contact"),
            value=t(lang, "ownerinfo.contact_value"),
            inline=False,
        )

        footer_key = (
            "ownerinfo.footer_papa"
            if is_bot_owner_id(ctx.author.id, bot=self.bot)
            else "ownerinfo.footer"
        )
        requester_icon = user_avatar_url(ctx.author)
        if requester_icon:
            embed.set_footer(
                text=t(lang, footer_key, user=ctx.author.display_name),
                icon_url=requester_icon,
            )
        else:
            embed.set_footer(
                text=t(lang, footer_key, user=ctx.author.display_name)
            )

        view = OwnerInfoLinksView(lang=lang)
        await api(
            "Gửi thông tin Owner BOT",
            ctx.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )

    @hybrid(name="serverinfo", aliases=["si", "sv", "server", "svinfo"])
    async def serverinfo(self, ctx: commands.Context[Any]) -> None:
        """Xem thông tin chi tiết về máy chủ hiện tại."""
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = await guild_lang(self.bot, guild.id)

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

        general_section = "\n".join(
            [
                f"**{t(lang, 'serverinfo.field.owner')}:** {owner_value}",
                f"**{t(lang, 'serverinfo.field.created')}:** <t:{created_ts}:D> (<t:{created_ts}:R>)",
            ]
        )
        channels_value = t(
            lang,
            "serverinfo.channels_value",
            text=text_count,
            voice=voice_count,
            categories=category_count,
            forums=forum_count,
        )
        community_section = "\n".join(
            [
                f"**{t(lang, 'serverinfo.field.members', total=total_members)}**",
                " • ".join(member_lines),
                "",
                f"**{t(lang, 'serverinfo.field.channels', total=total_channels)}**",
                channels_value,
            ]
        )
        assets_value = t(
            lang,
            "serverinfo.assets_value",
            roles=role_count,
            emojis=emoji_count,
            stickers=sticker_count,
        )
        boost_value = t(
            lang, "serverinfo.boost_value", tier=boost_tier, count=boost_count
        )
        security_value = t(
            lang,
            "serverinfo.security_value",
            verification=ver_label,
            panic=panic_label,
            punishment=punish_label,
            nuke=t(
                lang,
                "serverinfo.state_on"
                if config.anti_nuke_enabled
                else "serverinfo.state_off",
            ),
        )
        meta_section = "\n".join(
            [
                f"**{t(lang, 'serverinfo.field.assets')}:** {assets_value}",
                f"**{t(lang, 'serverinfo.field.boost')}:** {boost_value}",
                "",
                f"**{t(lang, 'serverinfo.field.security')}**",
                security_value,
            ]
        )

        card = ComponentV2Factory.build_card(
            title=t(lang, "serverinfo.title"),
            subtitle=f"**{guild.name}** • {t(lang, 'serverinfo.field.id')}: `{guild.id}`",
            sections=[general_section, community_section, meta_section],
            thumbnail_url=guild_icon_url(guild) or user_avatar_url(self.bot.user),
            banner_url=guild_banner_url(guild),
            accent_color=V2Palette.BRAND,
            footer_text=t(lang, "serverinfo.footer", user=ctx.author.display_name),
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi thông tin máy chủ")

    @hybrid(name="botnick", aliases=["syncbotnick", "botname"], with_app_command=False)
    @is_guild_owner()
    @app_commands.describe(
        nickname="Biệt danh muốn đồng bộ cho toàn bộ Bot (mặc định: .gg/moonys)"
    )
    async def botnick(
        self,
        ctx: commands.Context[Any],
        *,
        nickname: str = DEFAULT_BOT_NICKNAME,
    ) -> None:
        """Đồng bộ biệt danh (mặc định .gg/moonys) cho toàn bộ tài khoản Bot trong máy chủ."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        clean_nick = nickname.strip()
        if not clean_nick or len(clean_nick) > 32:
            raise Problem.from_key("botnick.err.invalid_length")

        await acknowledge(ctx)
        if clean_nick != DEFAULT_BOT_NICKNAME:
            now = monotonic()
            for member in guild.members:
                if member.bot:
                    self._bot_nick_cooldown[(guild.id, member.id)] = now
        updated, skipped = await enforce_bot_nicknames(
            guild,
            clean_nick,
            pace_seconds=self._nick_pace,
        )
        total_bots = sum(1 for m in guild.members if m.bot)
        already_synced = max(total_bots - updated - skipped, 0)
        tone = Tone.WARN if skipped > 0 and updated == 0 else Tone.SUCCESS
        await respond(
            ctx,
            t(lang, "botnick.title"),
            t(
                lang,
                "botnick.body",
                nickname=clean_nick,
                updated=updated,
                skipped=skipped,
                already=already_synced,
            ),
            tone,
            lang=lang,
        )

    @hybrid(name="invitebot", aliases=["addbot", "botinvite"], with_app_command=True)
    @app_commands.describe(
        target="Link mời bot (OAuth2), Bot ID hoặc @mention của bot cần thêm vào máy chủ"
    )
    async def invitebot(
        self,
        ctx: commands.Context[Any],
        *,
        target: str = "",
    ) -> None:
        """Tạo nút mời nhanh 1-chạm (đã chọn sẵn máy chủ hiện tại) để thêm bot khác vào server."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)

        has_perm = (
            is_bot_owner_id(ctx.author.id)
            or guild.owner_id == ctx.author.id
            or member.guild_permissions.administrator
            or member.guild_permissions.manage_guild
        )
        if not has_perm:
            await respond(
                ctx,
                "Thiếu quyền Quản lý Máy chủ",
                "Bạn cần quyền **Quản lý Máy chủ (Manage Server)** hoặc **Quản trị viên** để mời thêm bot.",
                Tone.ERROR,
                lang=lang,
            )
            return

        if not target.strip():
            await respond(
                ctx,
                "Cách dùng lệnh `minvitebot`",
                (
                    "Nhập **link mời bot**, **Bot ID**, hoặc **@Bot** sau lệnh:\n"
                    "• `minvitebot https://discord.com/oauth2/authorize?client_id=...`\n"
                    "• `minvitebot 123456789012345678`"
                ),
                Tone.INFO,
                lang=lang,
            )
            return

        bot_id, parsed_perms, scopes = parse_bot_invite_input(target)
        if bot_id is None:
            await respond(
                ctx,
                "Không nhận diện được Bot ID",
                "Link hoặc ID bạn nhập không chứa `client_id` Discord hợp lệ (17–20 chữ số).",
                Tone.ERROR,
                lang=lang,
            )
            return

        await acknowledge(ctx)

        fetched_user: discord.User | None = None
        try:
            fetched_user = self.bot.get_user(bot_id) or await self.bot.fetch_user(bot_id)
        except Exception:
            fetched_user = None

        if fetched_user is not None and not fetched_user.bot:
            await respond(
                ctx,
                "Đây không phải tài khoản Bot",
                f"ID `{bot_id}` thuộc về tài khoản người dùng (**{fetched_user}**), không thể mời như Bot.",
                Tone.WARN,
                lang=lang,
            )
            return

        existing_member = guild.get_member(bot_id)
        default_perms = parsed_perms if parsed_perms is not None else 8

        bot_name = (
            f"{fetched_user.display_name} (`{fetched_user}`)"
            if fetched_user is not None
            else f"Bot `{bot_id}`"
        )
        verified_badge = (
            " · ✅ Bot đã xác minh"
            if fetched_user is not None and fetched_user.public_flags.verified_bot
            else ""
        )
        status_line = (
            "⚠️ **Trạng thái:** Bot này **đã có mặt** trong máy chủ (bấm nút bên dưới nếu muốn cập nhật lại quyền)."
            if existing_member is not None
            else "✨ **Trạng thái:** Chưa có trong máy chủ — bấm nút bên dưới để **Ủy quyền 1 chạm** (đã khóa sẵn server này)."
        )

        embed = EmbedFactory.build(
            title="🤖 Mời nhanh Bot vào Máy chủ",
            description=(
                f"**Bot mục tiêu:** {bot_name}{verified_badge}\n"
                f"**Client ID:** `{bot_id}`\n"
                f"**Máy chủ đích:** **{guild.name}** (`{guild.id}`)\n"
                f"**Quyền mặc định (link):** `{default_perms}` · **Scope:** `{scopes}`\n\n"
                f"{status_line}"
            ),
            tone=Tone.WARN if existing_member is not None else Tone.SUCCESS,
            lang=lang,
        )
        if fetched_user is not None:
            embed.set_thumbnail(url=fetched_user.display_avatar.url)
        embed.set_footer(
            text=f"Yêu cầu bởi {ctx.author.display_name} • Discord OAuth2 đã tự chọn sẵn máy chủ"
        )

        view = BotInviteView(
            client_id=bot_id,
            guild_id=guild.id,
            guild_name=guild.name,
            default_permissions=default_perms,
            scopes=scopes,
        )
        await api(
            ctx.reply(embed=embed, view=view, mention_author=False),
            action="Gửi thẻ mời bot nhanh",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Utility(bot))
