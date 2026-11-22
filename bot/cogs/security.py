from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.cogs.quarantine import Quarantine
from bot.database.models import (
    Case,
    GuildConfig,
    LockdownSnapshot,
    ServerBackupSnapshot,
)
from bot.services.backup import capture_server_backup, restore_server_backup
from bot.services.lockdown import Channel, Lockdown
from bot.ui.security_panel_v2 import (
    SecurityPanelView,
    SecurityStats,
    UnbanState,
    build_bot_invite_url,
    format_add_bot_notice,
    parse_bot_id,
)
from bot.ui.views import IncidentButton, incident_view
from bot.utils.checks import (
    MoonCog,
    check_bot_owner,
    guild_of,
    hybrid,
    is_guild_owner,
    require_admin,
    require_guild_owner,
    staff,
)
from bot.utils.discord_io import Problem, acknowledge, api, attempt, log_event, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.guild_guard import (
    build_migrate_notice_payload,
    handle_primary_guild_join,
)
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.security_helpers import (
    DANGEROUS_PERMISSIONS,
    DEFAULT_BOT_OWNER_ID,
    JoinTracker,
    Velocity,
    assess_member_threat,
    check_target,
    is_trusted_system_actor,
    members,
    replace_roles,
    resolve_member,
    system_bot_ids,
    trusted_owner_ids,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
MISSING_SECURITY_BOT_TITLE = "🛡️ Thiếu Bot Bảo An (Moonys Security)"
INVITE_SECURITY_BUTTON_LABEL = "🔗 Thêm Moonys Security ngay"
USER_MENTION_RE = re.compile(r"<@!?(\d+)>")
AUTOBAN_SCORE = 90
QUARANTINE_SCORE = 65
FLAG_SCORE = 25
MASS_MOD_LIMIT = 5
MASS_MOD_WINDOW = 30
VERIFIED_BOT_MOD_WARN_LIMIT = 10
MASS_MOD_ALERT_COOLDOWN = 60.0
VERIFIED_BOT_WARN_COOLDOWN = 300.0
WAVE_PURGE_WINDOW = 60.0
FLOOD_WINDOW = 10.0
FLOOD_MESSAGE_THRESHOLD = 3
FLOOD_UNIQUE_MENTIONS = 5
AUDIT_RECENT_SECONDS = 30.0
AUDIT_RETRY_DELAYS: tuple[float, ...] = (0.0, 0.4, 1.0)


def build_security_bot_invite_url(security_client_id: int | str, guild_id: int) -> str:
    return (
        f"https://discord.com/oauth2/authorize?client_id={security_client_id}"
        f"&permissions=8&scope=bot%20applications.commands"
        f"&guild_id={guild_id}&disable_guild_select=true"
    )


def build_security_invite_view(invite_url: str) -> discord.ui.View:
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label=INVITE_SECURITY_BUTTON_LABEL,
            url=invite_url,
        )
    )
    return view


def build_missing_security_bot_payload(
    guild: discord.Guild,
    security_bot_id: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> tuple[str, discord.Embed, discord.ui.View]:
    invite_url = build_security_bot_invite_url(security_bot_id, guild.id)
    embed = EmbedFactory.build(
        MISSING_SECURITY_BOT_TITLE,
        (
            f"**Moonys Security** (<@{security_bot_id}> • `{security_bot_id}`) hiện "
            f"**chưa có mặt** trong máy chủ **{guild.name}** (`{guild.id}`).\n\n"
            "• Bot bảo an đã được **tự động miễn trừ** trong hệ thống Anti-Nuke & BotGuard.\n"
            "• Nhấn nút **🔗 Thêm Moonys Security ngay** bên dưới để cấp quyền "
            "**Administrator** và đưa bot vào máy chủ chỉ với 1-click."
        ),
        Tone.WARN,
        lang=lang,
    )
    return invite_url, embed, build_security_invite_view(invite_url)


def _audit_actor_id(entry: discord.AuditLogEntry | None) -> int | None:
    if entry is None:
        return None
    user_id = getattr(entry, "user_id", None)
    if isinstance(user_id, int):
        return user_id
    user = getattr(entry, "user", None)
    uid = getattr(user, "id", None)
    return uid if isinstance(uid, int) else None


def _webhook_matches_channel(entry: discord.AuditLogEntry, channel_id: int) -> bool:
    target = getattr(entry, "target", None)
    if getattr(target, "channel_id", None) == channel_id:
        return True
    for container in (
        getattr(entry, "extra", None),
        getattr(entry, "after", None),
        getattr(entry, "before", None),
    ):
        channel = getattr(container, "channel", None)
        if getattr(channel, "id", None) == channel_id:
            return True
    return getattr(target, "channel_id", None) is None


def _is_recent_audit(entry: discord.AuditLogEntry) -> bool:
    created_at = getattr(entry, "created_at", None)
    if created_at is None:
        return True
    try:
        age = (discord.utils.utcnow() - created_at).total_seconds()
    except TypeError:
        return True
    return age <= AUDIT_RECENT_SECONDS


def _is_verified_bot(member: discord.Member) -> bool:
    return bool(
        member.bot
        and getattr(getattr(member, "public_flags", None), "verified_bot", False)
    )


def _is_mass_mention_message(message: discord.Message) -> bool:
    content = message.content or ""
    if (
        getattr(message, "mention_everyone", False)
        or "@everyone" in content
        or "@here" in content
    ):
        return True
    unique_ids: set[int] = {u.id for u in getattr(message, "mentions", ())}
    for match in USER_MENTION_RE.findall(content):
        unique_ids.add(int(match))
    return len(unique_ids) >= FLOOD_UNIQUE_MENTIONS


class RestoreConfirmView(discord.ui.View):
    def __init__(
        self,
        cog: Security,
        guild: discord.Guild,
        owner_id: int,
        snapshot: ServerBackupSnapshot,
        *,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.guild = guild
        self.owner_id = owner_id
        self.snapshot = snapshot
        self.lang = lang
        self.message: discord.Message | None = None
        self.done = False
        self.lock = asyncio.Lock()

        self.confirm_button: discord.ui.Button = discord.ui.Button(
            label=t(lang, "backup.btn.confirm"),
            style=discord.ButtonStyle.danger,
        )
        self.cancel_button: discord.ui.Button = discord.ui.Button(
            label=t(lang, "backup.btn.cancel"),
            style=discord.ButtonStyle.secondary,
        )
        self.confirm_button.callback = self._confirm  # type: ignore[method-assign]
        self.cancel_button.callback = self._cancel  # type: ignore[method-assign]
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def _authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.cog.bot, self.guild, interaction.user)
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("backup.owner_only")

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await self._authorize(interaction)
        async with self.lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            self.done = True
            self._disable_all()
            self.stop()
            await api(
                "Cập nhật tiến trình khôi phục",
                interaction.response.edit_message(
                    embed=EmbedFactory.build(
                        t(self.lang, "backup.restore_running_title"),
                        t(self.lang, "backup.restore_running_body"),
                        Tone.WARN,
                        lang=self.lang,
                    ),
                    view=self,
                ),
            )
            summary = await restore_server_backup(self.guild, self.snapshot)
            error_block = (
                t(
                    self.lang,
                    "backup.restore_errors",
                    count=len(summary.errors),
                    details="\n".join(f"• {err}" for err in summary.errors[:8]),
                )
                if summary.errors
                else ""
            )
            embed = EmbedFactory.build(
                t(self.lang, "backup.restore_done_title"),
                t(
                    self.lang,
                    "backup.restore_done_body",
                    ts=self.snapshot.created_at,
                    roles=summary.roles_created,
                    categories=summary.categories_created,
                    channels=summary.channels_created,
                    skipped=summary.skipped,
                    error_block=error_block,
                ),
                Tone.WARN if summary.errors else Tone.SUCCESS,
                lang=self.lang,
            )
            await api(
                "Gửi kết quả khôi phục server",
                interaction.edit_original_response(embed=embed, view=None),
            )

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await self._authorize(interaction)
        async with self.lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            self.done = True
            self._disable_all()
            self.stop()
            await api(
                "Hủy khôi phục server",
                interaction.response.edit_message(
                    embed=EmbedFactory.build(
                        t(self.lang, "backup.restore_cancelled_title"),
                        t(self.lang, "backup.restore_cancelled_body"),
                        Tone.BRAND,
                        lang=self.lang,
                    ),
                    view=None,
                ),
            )

    async def on_timeout(self) -> None:
        self._disable_all()
        if self.message is not None and not self.done:
            await attempt(
                "Khóa nút xác nhận khôi phục hết hạn", self.message.edit(view=self)
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        from bot.utils.discord_io import failure

        await failure(interaction, error)


class Security(MoonCog):
    whitelist = app_commands.Group(
        name="whitelist",
        description="Quản lý danh sách miễn trừ Anti-Nuke & Bot tin cậy.",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.lockdown = Lockdown(bot)
        self.joins = JoinTracker()
        self.mass_mod = Velocity()
        self.seen: dict[int, float] = {}
        self._auto_panic_at: dict[int, float] = {}
        self._mass_mod_alert_at: dict[tuple[int, int], float] = {}
        self._purged_recently: dict[tuple[int, int], float] = {}
        self._reverting_roles: set[tuple[int, int]] = set()
        self._flood_history: dict[
            tuple[int, str, int], deque[tuple[float, discord.Message]]
        ] = {}
        self._flood_cleanup_at = 0.0
        self._security_presence_checked = False
        self._removing_security_bot_guilds: set[int] = set()

    async def cog_load(self) -> None:
        if not self.auto_backup_loop.is_running():
            self.auto_backup_loop.start()

    async def cog_unload(self) -> None:
        if self.auto_backup_loop.is_running():
            self.auto_backup_loop.cancel()

    @tasks.loop(hours=6)
    async def auto_backup_loop(self) -> None:
        for guild in list(self.bot.guilds):
            try:
                await self.save_guild_backup(guild, automatic=True)
            except Exception:
                log.exception("Auto-backup failed for guild %s", guild.id)

    @auto_backup_loop.before_loop
    async def _before_auto_backup_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def save_guild_backup(
        self, guild: discord.Guild, *, automatic: bool = False
    ) -> ServerBackupSnapshot | None:
        if automatic and await self.bot.db.find(LockdownSnapshot, guild.id):
            return None
        snapshot = capture_server_backup(guild)
        await self.bot.db.save(snapshot)
        return snapshot

    def _security_bot_id(self) -> int | None:
        raw = getattr(self.bot.settings, "security_client_id", None)
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped.isascii() and stripped.isdecimal():
                return int(stripped)
        return None

    def _protected_bot_ids(self, guild: discord.Guild) -> set[int]:
        return system_bot_ids(self.bot, guild)

    def _owner_ids(self, guild: discord.Guild) -> set[int]:
        return trusted_owner_ids(self.bot, guild)

    async def is_nuke_exempt(
        self,
        guild: discord.Guild,
        actor: discord.abc.User | int,
        config: GuildConfig,
    ) -> bool:
        uid = actor if isinstance(actor, int) else actor.id
        if is_trusted_system_actor(self.bot, guild, uid, config):
            return True
        user_obj = (
            actor
            if not isinstance(actor, int)
            else (guild.get_member(uid) or discord.Object(id=uid))
        )
        return await check_bot_owner(self.bot, user_obj)  # type: ignore[arg-type]

    async def _is_bot_inviter_immune(
        self, guild: discord.Guild, inviter: discord.abc.User | int
    ) -> bool:
        uid = inviter if isinstance(inviter, int) else inviter.id
        if is_trusted_system_actor(self.bot, guild, uid):
            return True
        user_obj = (
            inviter
            if not isinstance(inviter, int)
            else (guild.get_member(uid) or discord.Object(id=uid))
        )
        return await check_bot_owner(self.bot, user_obj)  # type: ignore[arg-type]

    def _mark_seen(self, entry_id: int) -> bool:
        now = monotonic()
        self.seen = {k: v for k, v in self.seen.items() if v > now - 120}
        if entry_id in self.seen:
            return False
        self.seen[entry_id] = now
        return True

    async def _punish_actor(
        self,
        guild: discord.Guild,
        actor: discord.Member,
        config: GuildConfig,
        reason: str,
        *,
        force_ban: bool = False,
    ) -> str:
        lang = config.language
        if actor.id in self._protected_bot_ids(guild) or actor.id in self._owner_ids(
            guild
        ):
            return t(lang, "security.outside_hierarchy")
        if force_ban or config.anti_nuke_punishment == "ban":
            try:
                check_target(actor)
                await api(
                    "Ban đối tượng Anti-Nuke",
                    guild.ban(actor, delete_message_seconds=0, reason=reason[:512]),
                )
                return t(lang, "botguard.antinuke_banned")
            except Problem as exc:
                return exc.render(lang)

        try:
            check_target(actor)
            await replace_roles(actor, [], reason)
            return t(lang, "botguard.antinuke_stripped")
        except Problem as exc:
            try:
                await api(
                    "Ban dự phòng Anti-Nuke",
                    guild.ban(actor, delete_message_seconds=0, reason=reason[:512]),
                )
                return t(lang, "botguard.antinuke_fallback_banned")
            except Problem:
                return exc.render(lang)

    async def _notify_owner_and_log(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        title: str,
        body: str,
        *,
        tone: Tone = Tone.DANGER,
    ) -> None:
        lang = config.language
        await log_event(guild, config.logs, title, body, tone, lang=lang)
        owner: discord.Member | None = None
        try:
            owner = await resolve_member(guild, guild.owner_id)
        except Problem:
            owner = None
        embed = EmbedFactory.build(title, body, tone, lang=lang)
        if owner is not None:
            if await attempt("Cảnh báo chủ server", owner.send(embed=embed)):
                return
            channel = guild.get_channel(config.alerts)
            if isinstance(channel, discord.TextChannel):
                await attempt(
                    "Cảnh báo chủ server trong kênh",
                    channel.send(
                        owner.mention,
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(users=[owner]),
                    ),
                )
                return
        if config.alerts and config.alerts != config.logs:
            await log_event(guild, config.alerts, title, body, tone, lang=lang)

    async def _find_audit_entry(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
    ) -> discord.AuditLogEntry | None:
        after = discord.utils.utcnow() - timedelta(seconds=AUDIT_RECENT_SECONDS)

        async def match() -> discord.AuditLogEntry | None:
            async for entry in guild.audit_logs(
                limit=5, action=action, after=after, oldest_first=False
            ):
                if (
                    entry.id not in self.seen
                    and _is_recent_audit(entry)
                    and getattr(entry.target, "id", None) == target_id
                ):
                    return entry
            return None

        for delay in AUDIT_RETRY_DELAYS:
            if delay > 0:
                await asyncio.sleep(delay)
            entry = await api("Đọc nhật ký kiểm duyệt", match())
            if entry is not None:
                return entry
        return None

    async def _delete_webhook_object(
        self,
        channel: discord.abc.GuildChannel | discord.Thread,
        webhook_id: int,
        entry_target: Any = None,
    ) -> bool:
        if (
            entry_target is not None
            and callable(getattr(entry_target, "delete", None))
            and await attempt(
                "Xóa Webhook trái phép",
                entry_target.delete(reason="Moonys Anti-Nuke: Webhook trái phép"),
            )
        ):
            return True
        host = channel.parent if isinstance(channel, discord.Thread) else channel
        if isinstance(
            host, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)
        ):
            try:
                hooks = await api("Đọc danh sách Webhook", host.webhooks())
            except Problem:
                return False
            for hook in hooks:
                if hook.id == webhook_id:
                    return await attempt(
                        "Xóa Webhook trái phép",
                        hook.delete(reason="Moonys Anti-Nuke: Webhook trái phép"),
                    )
        return False

    @whitelist.command(
        name="add",
        description="Thêm người dùng hoặc bot tin cậy vào danh sách miễn trừ Anti-Nuke.",
    )
    @app_commands.describe(target="Thành viên hoặc Bot cần thêm vào danh sách tin cậy")
    @is_guild_owner()
    async def whitelist_add(
        self, interaction: discord.Interaction, target: discord.User
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        if target.bot:
            if target.id in config.trusted_bot_ids:
                await respond(
                    interaction,
                    t(lang, "whitelist.added_title"),
                    t(lang, "whitelist.already_bot", target=target.mention),
                    Tone.WARN,
                    private=True,
                    lang=lang,
                )
                return
            await self.bot.db.configure(
                guild.id, trusted_bot_ids=[*config.trusted_bot_ids, target.id]
            )
            body = t(
                lang,
                "whitelist.added_bot",
                target=target.mention,
                target_id=target.id,
            )
        else:
            if target.id in config.whitelisted_user_ids:
                await respond(
                    interaction,
                    t(lang, "whitelist.added_title"),
                    t(lang, "whitelist.already_user", target=target.mention),
                    Tone.WARN,
                    private=True,
                    lang=lang,
                )
                return
            await self.bot.db.configure(
                guild.id,
                whitelisted_user_ids=[*config.whitelisted_user_ids, target.id],
            )
            body = t(
                lang,
                "whitelist.added_user",
                target=target.mention,
                target_id=target.id,
            )
        await respond(
            interaction,
            t(lang, "whitelist.added_title"),
            body,
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @whitelist.command(
        name="remove",
        description="Gỡ người dùng hoặc bot khỏi danh sách miễn trừ Anti-Nuke.",
    )
    @app_commands.describe(target="Thành viên hoặc Bot cần gỡ khỏi danh sách tin cậy")
    @is_guild_owner()
    async def whitelist_remove(
        self, interaction: discord.Interaction, target: discord.User
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        in_users = target.id in config.whitelisted_user_ids
        in_bots = target.id in config.trusted_bot_ids
        if not in_users and not in_bots:
            await respond(
                interaction,
                t(lang, "whitelist.removed_title"),
                t(lang, "whitelist.not_found", target=target.mention),
                Tone.WARN,
                private=True,
                lang=lang,
            )
            return
        updates: dict[str, Any] = {}
        if in_users:
            updates["whitelisted_user_ids"] = [
                uid for uid in config.whitelisted_user_ids if uid != target.id
            ]
        if in_bots:
            updates["trusted_bot_ids"] = [
                bid for bid in config.trusted_bot_ids if bid != target.id
            ]
        await self.bot.db.configure(guild.id, **updates)
        await respond(
            interaction,
            t(lang, "whitelist.removed_title"),
            t(
                lang,
                "whitelist.removed_body",
                target=target.mention,
                target_id=target.id,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @whitelist.command(
        name="list",
        description="Xem danh sách miễn trừ Anti-Nuke và bot tin cậy của server.",
    )
    @is_guild_owner()
    async def whitelist_list(self, interaction: discord.Interaction) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        users_text = "\n".join(
            f"• <@{uid}> (`{uid}`)" for uid in config.whitelisted_user_ids
        ) or t(lang, "whitelist.empty")
        bots_text = "\n".join(
            f"• <@{bid}> (`{bid}`)" for bid in config.trusted_bot_ids
        ) or t(lang, "whitelist.empty")
        bot_owner_line = (
            t(
                lang,
                "whitelist.bot_owner_line",
                owner_bot_id=self.bot.settings.owner_id,
            )
            if self.bot.settings.owner_id
            else ""
        )
        bot_id = (
            self.bot.user.id
            if self.bot.user is not None
            else (guild.me.id if guild.me else 0)
        )
        await respond(
            interaction,
            t(lang, "whitelist.list_title"),
            t(
                lang,
                "whitelist.list_body",
                owner_id=guild.owner_id or 0,
                bot_id=bot_id,
                bot_owner_line=bot_owner_line,
                punishment=t(lang, f"setup.punishment.{config.anti_nuke_punishment}"),
                user_count=len(config.whitelisted_user_ids),
                users=users_text,
                bot_count=len(config.trusted_bot_ids),
                bots=bots_text,
            ),
            Tone.BRAND,
            private=True,
            lang=lang,
        )

    def companion_security_bot_id(self) -> int | None:
        return self._security_bot_id()

    async def security_stats_snapshot(self, guild_id: int) -> SecurityStats:
        own_count, eligible_count, blocked = await asyncio.gather(
            self.bot.db.count_verified_members(source_guild_id=guild_id),
            self.bot.db.count_verified_members(destination_guild_id=guild_id),
            self.bot.db.count_security_blacklist(),
        )
        return SecurityStats(
            own_verified=own_count,
            eligible_restore=eligible_count,
            blacklisted=blocked,
        )

    async def prepare_trusted_bot(
        self, guild: discord.Guild, bot_id: int
    ) -> tuple[GuildConfig, bool, UnbanState]:
        self_ids = {guild.me.id} if guild.me else set()
        if self.bot.user is not None:
            self_ids.add(self.bot.user.id)
        if bot_id in self_ids:
            raise Problem.from_key("secpanel.err.self_bot")

        existing_member = guild.get_member(bot_id)
        if existing_member is not None and not existing_member.bot:
            raise Problem.from_key("secpanel.err.not_a_bot")
        cached_user = self.bot.get_user(bot_id)
        if cached_user is not None and not cached_user.bot:
            raise Problem.from_key("secpanel.err.not_a_bot")

        async with self.bot.locks.for_key(("security_panel", guild.id)):
            config = await self.bot.db.config(guild.id)
            added = bot_id not in config.trusted_bot_ids
            if added:
                config = await self.bot.db.configure(
                    guild.id, trusted_bot_ids=[*config.trusted_bot_ids, bot_id]
                )

        unban_state: UnbanState
        if existing_member is not None:
            unban_state = "in_guild"
        else:
            try:
                await guild.unban(
                    discord.Object(id=bot_id),
                    reason="Moonys /security: gỡ Ban để mời Bot tin cậy vào server",
                )
                unban_state = "unbanned"
            except discord.NotFound:
                unban_state = "not_banned"
            except (
                discord.Forbidden,
                discord.HTTPException,
                AttributeError,
                RuntimeError,
            ):
                unban_state = "unban_failed"
        return config, added, unban_state

    async def remove_trusted_bot(
        self, guild: discord.Guild, bot_id: int
    ) -> tuple[GuildConfig, bool]:
        async with self.bot.locks.for_key(("security_panel", guild.id)):
            config = await self.bot.db.config(guild.id)
            if bot_id not in config.trusted_bot_ids:
                return config, False
            updated = await self.bot.db.configure(
                guild.id,
                trusted_bot_ids=[
                    bid for bid in config.trusted_bot_ids if bid != bot_id
                ],
            )
            return updated, True

    @hybrid(name="security", aliases=["sec", "secbot"])
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        bot_id="ID Bot, @mention hoặc Link mời OAuth2 để whitelist, gỡ ban & lấy link mời (tùy chọn)"
    )
    @is_guild_owner()
    async def security_panel(
        self, ctx: commands.Context[Any], bot_id: str | None = None
    ) -> None:
        """Mở bảng cấu hình Moonys Security Bot & thêm Bot tin cậy (Components V2)."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        parsed_bot_id = parse_bot_id(bot_id) if bot_id and bot_id.strip() else None

        if ctx.interaction is not None:
            await api(
                "Mở bảng Moonys Security",
                ctx.interaction.response.defer(ephemeral=True, thinking=True),
            )

        last_added_bot: tuple[int, str] | None = None
        notice = ""
        if parsed_bot_id is not None:
            config, added, unban_state = await self.prepare_trusted_bot(
                guild, parsed_bot_id
            )
            invite_url = build_bot_invite_url(parsed_bot_id, guild, perm_mode="admin")
            last_added_bot = (parsed_bot_id, invite_url)
            notice = format_add_bot_notice(
                config.language, parsed_bot_id, added, unban_state
            )
        else:
            config = await self.bot.db.config(guild.id)

        stats = await self.security_stats_snapshot(guild.id)
        view = SecurityPanelView(
            self.bot,
            self,
            guild,
            ctx.author.id,
            config,
            stats,
            notice=notice,
            last_added_bot=last_added_bot,
        )
        if ctx.interaction is not None:
            sent_slash = await api(
                "Hiển thị bảng Moonys Security",
                ctx.interaction.edit_original_response(view=view),
            )
            view.message = sent_slash
            return

        sent_prefix = await api(
            "Hiển thị bảng Moonys Security",
            ctx.send(view=view),
        )
        view.message = sent_prefix

    async def _resolve_dm_recipient(
        self, guild: discord.Guild, user_id: int
    ) -> discord.abc.Messageable | None:
        if user_id <= 0:
            return None
        if guild.owner is not None and getattr(guild.owner, "id", None) == user_id:
            return guild.owner
        member = guild.get_member(user_id)
        if member is not None:
            return member
        get_user = getattr(self.bot, "get_user", None)
        if callable(get_user):
            cached = get_user(user_id)
            if cached is not None and callable(getattr(cached, "send", None)):
                return cached
        fetch_user = getattr(self.bot, "fetch_user", None)
        if callable(fetch_user):
            try:
                fetched = await fetch_user(user_id)
                if fetched is not None and callable(getattr(fetched, "send", None)):
                    return fetched
            except (discord.HTTPException, AttributeError, RuntimeError, TypeError):
                return None
        return None

    async def _ensure_security_bot_present(self, guild: discord.Guild) -> bool:
        security_bot_id = self._security_bot_id()
        if security_bot_id is None:
            return False
        if (
            guild.id not in self._removing_security_bot_guilds
            and guild.get_member(security_bot_id) is not None
        ):
            log.info(
                "Moonys Security đã có mặt trong server %s (%s)",
                guild.name,
                guild.id,
            )
            return True

        config = await self.bot.db.config(guild.id)
        invite_url, embed, _ = build_missing_security_bot_payload(
            guild, security_bot_id, lang=config.language
        )

        # 1. DM guild.owner and OWNER_ID (914831312295165982 / configured owner_id)
        recipient_ids: list[int] = []
        if guild.owner is not None and isinstance(
            getattr(guild.owner, "id", None), int
        ):
            recipient_ids.append(guild.owner.id)
        elif isinstance(guild.owner_id, int) and guild.owner_id > 0:
            recipient_ids.append(guild.owner_id)
        for owner_uid in (
            DEFAULT_BOT_OWNER_ID,
            getattr(self.bot.settings, "owner_id", None),
        ):
            if (
                isinstance(owner_uid, int)
                and owner_uid > 0
                and owner_uid not in recipient_ids
            ):
                recipient_ids.append(owner_uid)

        sent_recipients: set[int] = set()
        for uid in recipient_ids:
            if uid in sent_recipients:
                continue
            target = await self._resolve_dm_recipient(guild, uid)
            if target is None:
                continue
            sent_recipients.add(uid)
            try:
                await target.send(
                    embed=embed,
                    view=build_security_invite_view(invite_url),
                )
            except (discord.Forbidden, discord.HTTPException, Problem):
                log.debug(
                    "Could not DM missing security bot invite to %s in guild %s",
                    uid,
                    guild.id,
                )

        # 2. Send to configured staff_alerts_channel_id (or alerts / security_log_channel_id)
        candidate_channel_ids: list[int] = []
        for raw_cid in (
            getattr(config, "staff_alerts_channel_id", None),
            config.alerts,
            config.security_log_channel_id,
        ):
            if (
                isinstance(raw_cid, int)
                and raw_cid > 0
                and raw_cid not in candidate_channel_ids
            ):
                candidate_channel_ids.append(raw_cid)

        for cid in candidate_channel_ids:
            channel = guild.get_channel(cid)
            if channel is not None and callable(getattr(channel, "send", None)):
                try:
                    await channel.send(  # type: ignore[union-attr]
                        embed=embed,
                        view=build_security_invite_view(invite_url),
                    )
                except (discord.Forbidden, discord.HTTPException, Problem):
                    log.debug(
                        "Could not send missing security bot invite to channel %s in guild %s",
                        cid,
                        guild.id,
                    )
                break
        return False

    @hybrid(name="invite-security", aliases=["invitesecurity", "invitesec"])
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    async def invite_security(
        self, ctx: commands.Context[Any] | discord.Interaction
    ) -> None:
        """Kiểm tra sự hiện diện của Moonys Security và nhận link mời 1-click vào server."""
        guild = guild_of(ctx)
        actor = (
            ctx.user
            if isinstance(ctx, discord.Interaction)
            else getattr(ctx, "author", None) or getattr(ctx, "user", None)
        )
        assert actor is not None
        await require_guild_owner(self.bot, guild, actor)
        security_bot_id = self._security_bot_id()
        if security_bot_id is None:
            raise Problem.from_key("secpanel.err.companion_unconfigured")
        config = await self.bot.db.config(guild.id)
        lang = config.language
        present = await self._ensure_security_bot_present(guild)
        if present:
            await respond(
                ctx,
                "🛡️ Moonys Security Đang Hoạt Động",
                (
                    f"**Moonys Security** (<@{security_bot_id}> • `{security_bot_id}`) "
                    f"đã có mặt và đang hoạt động trong máy chủ **{guild.name}**."
                ),
                Tone.SUCCESS,
                private=True,
                lang=lang,
            )
            return
        invite_url, embed, view = build_missing_security_bot_payload(
            guild, security_bot_id, lang=lang
        )
        await respond(
            ctx,
            embed.title or MISSING_SECURITY_BOT_TITLE,
            embed.description or invite_url,
            Tone.WARN,
            private=True,
            lang=lang,
            view=view,
        )

    @hybrid()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    async def backup(self, ctx: commands.Context) -> None:
        """Lưu bản sao lưu cấu trúc role, danh mục và kênh hiện tại của server."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        await acknowledge(ctx, True)
        snapshot = await self.save_guild_backup(guild, automatic=False)
        assert snapshot is not None
        in_panic = await self.bot.db.find(LockdownSnapshot, guild.id) is not None
        panic_note = t(lang, "backup.panic_note") if in_panic else ""
        await respond(
            ctx,
            t(lang, "backup.saved_title"),
            t(
                lang,
                "backup.saved_body",
                guild=guild.name,
                ts=snapshot.created_at,
                roles=len(snapshot.roles),
                categories=len(snapshot.categories),
                channels=len(snapshot.channels),
                panic_note=panic_note,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    async def restore(self, ctx: commands.Context) -> None:
        """Khôi phục role, danh mục và kênh bị thiếu từ bản sao lưu gần nhất."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        snapshot = await self.bot.db.find(ServerBackupSnapshot, guild.id, 0)
        if snapshot is None:
            raise Problem.from_key("backup.err.none")
        view = RestoreConfirmView(self, guild, ctx.author.id, snapshot, lang=lang)
        embed = EmbedFactory.build(
            t(lang, "backup.restore_confirm_title"),
            t(
                lang,
                "backup.restore_confirm_body",
                guild=snapshot.guild_name or guild.name,
                ts=snapshot.created_at,
                roles=len(snapshot.roles),
                categories=len(snapshot.categories),
                channels=len(snapshot.channels),
            ),
            Tone.WARN,
            lang=lang,
        )
        sent = await api(
            "Gửi xác nhận khôi phục server",
            ctx.send(embed=embed, view=view, ephemeral=True),
        )
        view.message = sent

    async def panic_change(
        self,
        guild: discord.Guild,
        enable: bool,
        reason: str,
        incident: int,
        *,
        expected: int = 0,
        automatic: bool = False,
    ) -> str:
        snapshot, status = await self.lockdown.apply(
            guild,
            enable,
            reason,
            incident,
            expected=expected,
            automatic=automatic,
        )
        if not snapshot:
            return status
        config = await self.bot.db.config(guild.id)
        lang = config.language
        await log_event(
            guild, config.logs, t(lang, "panic.title"), f"{status}\n{reason}", lang=lang
        )
        if enable and not snapshot.announced:
            async with self.bot.locks.for_key(("announce", guild.id)):
                current = await self.bot.db.find(LockdownSnapshot, guild.id)
                if (
                    current
                    and current.incident == snapshot.incident
                    and not current.announced
                ):
                    await self.alert_admins(guild, config, current, status)
                    async with self.bot.locks.for_key(("panic", guild.id)):
                        current = await self.bot.db.find(LockdownSnapshot, guild.id)
                        if current and current.incident == snapshot.incident:
                            current.announced = True
                            await self.bot.db.save(current)
        return status

    async def alert_admins(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        snapshot: LockdownSnapshot,
        status: str,
    ) -> None:
        lang = config.language
        embed = EmbedFactory.build(
            t(lang, "panic.emergency_title", guild=guild.name),
            f"{status}\n{snapshot.reason}",
            Tone.DANGER,
            lang=lang,
        )
        view = incident_view(
            guild.id, 0, snapshot.incident, "unlock", "logs", lang=lang
        )
        channel = guild.get_channel(config.alerts)
        for member in await members(guild):
            if member.bot or not member.guild_permissions.administrator:
                continue
            if not await attempt(
                "Gửi cảnh báo khẩn cấp qua DM", member.send(embed=embed, view=view)
            ):
                if isinstance(channel, discord.TextChannel):
                    await attempt(
                        "Nhắc quản trị viên",
                        channel.send(
                            member.mention,
                            embed=embed,
                            view=view,
                            allowed_mentions=discord.AllowedMentions(users=[member]),
                        ),
                    )
                else:
                    log.warning(
                        "DM unavailable for %s in %s and no staff alerts channel",
                        member.id,
                        guild.id,
                    )

    @hybrid()
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="🔒 Bật khóa khẩn cấp (on)", value="on"),
            app_commands.Choice(name="🔓 Tắt & khôi phục quyền gốc (off)", value="off"),
        ]
    )
    @app_commands.describe(
        mode="Chọn bật khóa khẩn cấp (on) hoặc tắt để khôi phục quyền gốc (off)"
    )
    @is_guild_owner()
    async def panic(self, ctx: commands.Context, mode: str) -> None:
        """Khóa khẩn cấp toàn server hoặc khôi phục lại quyền ban đầu."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        norm_mode = mode.strip().lower()
        if norm_mode not in ("on", "off"):
            raise Problem.from_key("panic.err.mode")
        lang = await guild_lang(self.bot, guild.id)
        await acknowledge(ctx, True)
        status = await self.panic_change(
            guild,
            norm_mode == "on",
            t(lang, "panic.requested_by", user=ctx.author, user_id=ctx.author.id),
            ctx.message.id,
        )
        await respond(
            ctx, t(lang, "panic.title"), status, Tone.WARN, private=True, lang=lang
        )

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await acknowledge(interaction, True)
        member = await api(
            "Xác minh quản trị viên", guild.fetch_member(interaction.user.id)
        )
        if not await check_bot_owner(self.bot, member):
            require_admin(member)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        if button.action == "logs":
            channel = guild.get_channel(config.logs)
            if not channel or not channel.permissions_for(member).view_channel:
                raise Problem.from_key("panic.no_log_channel")
            await respond(
                interaction,
                t(lang, "panic.logs_title"),
                t(
                    lang,
                    "panic.logs_link",
                    channel=channel.name,
                    url=f"https://discord.com/channels/{guild.id}/{channel.id}",
                ),
                private=True,
                lang=lang,
            )
        else:
            result = await self.panic_change(
                guild,
                False,
                t(lang, "panic.unlocked_by", user_id=member.id),
                interaction.id,
                expected=button.incident,
            )
            await respond(
                interaction,
                t(lang, "panic.title"),
                result,
                Tone.SUCCESS,
                private=True,
                lang=lang,
            )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, Channel):
            return
        async with self.bot.locks.for_key(("panic", channel.guild.id)):
            snap = await self.bot.db.find(LockdownSnapshot, channel.guild.id)
            if (
                snap
                and snap.phase != "restoring"
                and str(channel.id) not in snap.channels
            ):
                await self.lockdown.channel(channel, snap, True)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await handle_primary_guild_join(self.bot, guild)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            snap = await self.bot.db.find(LockdownSnapshot, guild.id)
            if snap:
                try:
                    await self.panic_change(
                        guild,
                        snap.phase != "restoring",
                        snap.reason,
                        snap.incident,
                        expected=snap.incident,
                    )
                except Problem as exc:
                    log.warning("Panic recovery in %s: %s", guild.id, exc)
        if not self._security_presence_checked and self._security_bot_id() is not None:
            self._security_presence_checked = True
            await asyncio.sleep(5)
            target_id = getattr(self.bot.settings, "target_guild_id", None)
            get_guild = getattr(self.bot, "get_guild", None)
            official_guild = (
                get_guild(target_id)
                if callable(get_guild) and isinstance(target_id, int)
                else None
            )
            if isinstance(official_guild, discord.Guild):
                await self._ensure_security_bot_present(official_guild)
            else:
                for guild in list(self.bot.guilds):
                    await self._ensure_security_bot_present(guild)

    async def _guard_bot_addition(
        self, member: discord.Member, config: GuildConfig
    ) -> None:
        guild = member.guild
        if (
            member.id in self._protected_bot_ids(guild)
            or member.id in config.trusted_bot_ids
        ):
            return
        lang = config.language
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.bot_add, member.id
        )
        inviter_id = _audit_actor_id(entry)
        if entry is not None:
            self._mark_seen(entry.id)
            if inviter_id is not None and await self._is_bot_inviter_immune(
                guild, inviter_id
            ):
                return

        bot_banned = False
        try:
            check_target(member)
            bot_banned = await attempt(
                "Ban bot chưa tin cậy",
                guild.ban(
                    member,
                    delete_message_seconds=0,
                    reason="Moonys Anti-Nuke: Bot không có trong danh sách tin cậy",
                ),
            )
        except Problem:
            bot_banned = False
        bot_status = t(
            lang, "botguard.bot_banned" if bot_banned else "botguard.bot_ban_failed"
        )

        inviter_text = t(lang, "botguard.inviter_unknown")
        inviter_status = t(lang, "botguard.inviter_unknown")
        if inviter_id is not None:
            try:
                inviter = await resolve_member(guild, inviter_id)
                inviter_text = f"{inviter.mention} (`{inviter.id}`)"
                inviter_status = await self._punish_actor(
                    guild,
                    inviter,
                    config,
                    f"Moonys Anti-Nuke: thêm bot trái phép {member.id}",
                )
            except Problem as exc:
                inviter_text = f"<@{inviter_id}> (`{inviter_id}`)"
                inviter_status = exc.render(lang)

        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.bot_guard_title"),
            t(
                lang,
                "botguard.bot_guard_body",
                bot_mention=member.mention,
                bot_id=member.id,
                inviter=inviter_text,
                bot_status=bot_status,
                inviter_status=inviter_status,
            ),
        )

    async def _retroactive_wave_purge(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        spike_summary: str,
        *,
        now: float | None = None,
    ) -> tuple[int, int, int]:
        ts = monotonic() if now is None else now
        self._purged_recently = {
            k: v for k, v in self._purged_recently.items() if ts - v < 120.0
        }
        recent = self.joins.recent_joins(guild.id, WAVE_PURGE_WINDOW, now=ts)
        banned = 0
        quarantined = 0
        skipped = 0
        lang = config.language

        for rec in recent:
            cache_key = (guild.id, rec.member_id)
            if cache_key in self._purged_recently:
                continue
            member = guild.get_member(rec.member_id)
            if member is not None:
                if (
                    member.bot
                    or staff(member, config)
                    or await self.is_nuke_exempt(guild, member, config)
                ):
                    skipped += 1
                    continue
            elif await self.is_nuke_exempt(guild, rec.member_id, config):
                skipped += 1
                continue

            self._purged_recently[cache_key] = ts
            if (
                rec.account_age_days > 30
                and rec.has_avatar
                and member is not None
                and config.room
                and config.quarantine_role
            ):
                try:
                    await self.bot.cog(Quarantine).open_case(
                        member,
                        f"Anti-Raid truy hồi: {spike_summary}"[:900],
                    )
                    quarantined += 1
                    continue
                except Problem:
                    pass

            if member is not None:
                try:
                    check_target(member)
                except Problem:
                    skipped += 1
                    continue
            target: discord.abc.Snowflake = (
                member if member is not None else discord.Object(id=rec.member_id)
            )
            ok = await attempt(
                "Ban truy hồi đợt Raid",
                guild.ban(
                    target,
                    delete_message_seconds=86400,
                    reason=f"Moonys Anti-Raid quét truy hồi: {spike_summary}"[:512],
                ),
            )
            if ok:
                banned += 1
            else:
                skipped += 1

        if banned or quarantined:
            title = t(lang, "botguard.wave_purge_title")
            body = t(
                lang,
                "botguard.wave_purge_body",
                banned=banned,
                quarantined=quarantined,
                skipped=skipped,
            )
            await log_event(guild, config.logs, title, body, Tone.DANGER, lang=lang)
            if config.alerts and config.alerts != config.logs:
                await log_event(
                    guild, config.alerts, title, body, Tone.DANGER, lang=lang
                )
        return banned, quarantined, skipped

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if member.id in self._protected_bot_ids(guild):
            return
        config = await self.bot.db.config(guild.id)
        lang = config.language

        if member.bot:
            await self._guard_bot_addition(member, config)
            return

        if self.bot.locks.was_member_restored(guild.id, member.id):
            return

        burst_window = config.join_window
        slow_window = max(config.join_window * 10, 120)
        now = monotonic()
        burst_count, slow_count, batch = self.joins.record(
            guild.id,
            member,
            burst_window=burst_window,
            slow_window=slow_window,
            now=now,
            lang=lang,
        )

        burst_trigger = config.join_limit + 1
        slow_trigger = 3 * burst_trigger
        spike_reasons: list[str] = []
        if burst_count >= burst_trigger:
            spike_reasons.append(
                t(lang, "panic.auto_burst", count=burst_count, window=burst_window)
            )
        if slow_count >= slow_trigger:
            spike_reasons.append(
                t(lang, "panic.auto_slow", count=slow_count, window=slow_window)
            )
        if batch.coordinated:
            spike_reasons.extend(batch.signals)

        if spike_reasons:
            spike_summary = "; ".join(spike_reasons)
            if now - self._auto_panic_at.get(guild.id, -1e9) >= burst_window:
                self._auto_panic_at[guild.id] = now
                await self.panic_change(
                    guild,
                    True,
                    t(lang, "panic.auto_reason", reasons=spike_summary),
                    discord.utils.time_snowflake(discord.utils.utcnow()),
                    automatic=True,
                )
            await self._retroactive_wave_purge(guild, config, spike_summary, now=now)
            if (guild.id, member.id) in self._purged_recently:
                return

        assessment = assess_member_threat(
            member,
            config,
            burst_count=burst_count,
            slow_count=slow_count,
            batch=batch,
        )
        factor_summary = (
            ", ".join(assessment.factors)
            if assessment.factors
            else t(lang, "setup.none")
        )
        reason = t(
            lang,
            "botguard.threat_line",
            member=member.mention,
            score=assessment.score,
            factors=factor_summary,
        )
        case = await self.bot.db.find(Case, guild.id, member.id)
        returning = bool(case and case.phase in ("open", "opening"))

        if assessment.score >= AUTOBAN_SCORE and not staff(member, config):
            banned = False
            try:
                check_target(member)
                banned = await attempt(
                    "Tự động Ban bởi BotGuard",
                    guild.ban(
                        member,
                        delete_message_seconds=86400,
                        reason=f"Điểm BotGuard {assessment.score}/100: {factor_summary}"[
                            :512
                        ],
                    ),
                )
            except Problem as exc:
                reason = f"{reason}\n{exc.render(lang)}"
            await log_event(
                guild,
                config.logs,
                t(
                    lang,
                    "botguard.autoban_title" if banned else "botguard.autoban_failed",
                ),
                reason,
                Tone.DANGER,
                lang=lang,
            )
            if banned:
                return

        if returning or assessment.score >= QUARANTINE_SCORE:
            if config.room and config.quarantine_role:
                try:
                    await self.bot.cog(Quarantine).open_case(
                        member, case.reason if case else reason
                    )
                except Problem as exc:
                    await log_event(
                        guild,
                        config.logs,
                        t(lang, "botguard.quarantine_attention"),
                        f"{reason}\n{exc.render(lang)}",
                        lang=lang,
                    )
            else:
                await log_event(
                    guild,
                    config.logs,
                    t(lang, "botguard.high_risk_title"),
                    f"{reason}\n{t(lang, 'botguard.quarantine_unconfigured')}",
                    Tone.WARN,
                    lang=lang,
                )
        elif assessment.score >= FLAG_SCORE:
            await log_event(
                guild,
                config.logs,
                t(lang, "botguard.flagged_title"),
                reason,
                Tone.WARN,
                lang=lang,
            )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.channel_delete, channel.id
        )
        actor_id = _audit_actor_id(entry)
        if entry is None or not self._mark_seen(entry.id) or actor_id is None:
            return
        config = await self.bot.db.config(guild.id)
        if await self.is_nuke_exempt(guild, actor_id, config):
            return
        actor = await resolve_member(guild, actor_id)
        lang = config.language
        outcome = await self._punish_actor(
            guild,
            actor,
            config,
            f"Moonys Anti-Nuke: xóa kênh #{channel.name} ({channel.id})",
        )
        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.antinuke_title"),
            t(
                lang,
                "botguard.antinuke_instant_channel",
                actor=actor.mention,
                actor_id=actor.id,
                target_name=channel.name,
                target_id=channel.id,
                audit_id=entry.id,
                outcome=outcome,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        guild = role.guild
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.role_delete, role.id
        )
        actor_id = _audit_actor_id(entry)
        if entry is None or not self._mark_seen(entry.id) or actor_id is None:
            return
        config = await self.bot.db.config(guild.id)
        if await self.is_nuke_exempt(guild, actor_id, config):
            return
        actor = await resolve_member(guild, actor_id)
        lang = config.language
        outcome = await self._punish_actor(
            guild,
            actor,
            config,
            f"Moonys Anti-Nuke: xóa role @{role.name} ({role.id})",
        )
        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.antinuke_title"),
            t(
                lang,
                "botguard.antinuke_instant_role",
                actor=actor.mention,
                actor_id=actor.id,
                target_name=role.name,
                target_id=role.id,
                audit_id=entry.id,
                outcome=outcome,
            ),
        )

    @commands.Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        guild = after.guild
        key = (guild.id, after.id)
        if key in self._reverting_roles:
            return
        granted = [
            perm
            for perm in DANGEROUS_PERMISSIONS
            if getattr(after.permissions, perm, False)
            and not getattr(before.permissions, perm, False)
        ]
        if not granted:
            return
        entry = await self._find_audit_entry(
            guild, discord.AuditLogAction.role_update, after.id
        )
        actor_id = _audit_actor_id(entry)
        if entry is None or not self._mark_seen(entry.id) or actor_id is None:
            return
        config = await self.bot.db.config(guild.id)
        if await self.is_nuke_exempt(guild, actor_id, config):
            return
        actor = await resolve_member(guild, actor_id)
        lang = config.language
        self._reverting_roles.add(key)
        try:
            reverted = await attempt(
                "Hoàn tác quyền role bị leo thang",
                after.edit(
                    permissions=before.permissions,
                    reason="Moonys Anti-Nuke: chặn cấp quyền nguy hiểm",
                ),
            )
        finally:
            self._reverting_roles.discard(key)
        outcome = await self._punish_actor(
            guild,
            actor,
            config,
            f"Moonys Anti-Nuke: cấp quyền nguy hiểm ({', '.join(granted)}) cho {after.name}",
        )
        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.role_escalation_title"),
            t(
                lang,
                "botguard.role_escalation_body",
                actor=actor.mention,
                actor_id=actor.id,
                perms=", ".join(granted),
                role=after.mention,
                role_id=after.id,
                audit_id=entry.id,
                revert_status=t(
                    lang,
                    "botguard.role_reverted"
                    if reverted
                    else "botguard.role_revert_failed",
                ),
                outcome=outcome,
            ),
        )

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        async with self.bot.locks.for_key(("audit_webhook", guild.id)):
            after = discord.utils.utcnow() - timedelta(seconds=AUDIT_RECENT_SECONDS)

            async def matches() -> list[discord.AuditLogEntry]:
                found: list[discord.AuditLogEntry] = []
                async for entry in guild.audit_logs(
                    limit=5,
                    action=discord.AuditLogAction.webhook_create,
                    after=after,
                    oldest_first=False,
                ):
                    if (
                        entry.id not in self.seen
                        and _is_recent_audit(entry)
                        and _webhook_matches_channel(entry, channel.id)
                    ):
                        found.append(entry)
                return found

            entries: list[discord.AuditLogEntry] = []
            for delay in AUDIT_RETRY_DELAYS:
                if delay > 0:
                    await asyncio.sleep(delay)
                entries = await api("Đọc nhật ký tạo Webhook", matches())
                if entries:
                    break
            if not entries:
                return

            config = await self.bot.db.config(guild.id)
            lang = config.language
            for entry in reversed(entries):
                actor_id = _audit_actor_id(entry)
                if not self._mark_seen(entry.id) or actor_id is None:
                    continue
                if await self.is_nuke_exempt(guild, actor_id, config):
                    continue
                actor = await resolve_member(guild, actor_id)
                webhook_id = int(getattr(entry.target, "id", 0) or 0)
                deleted = await self._delete_webhook_object(
                    channel, webhook_id, entry.target
                )
                outcome = await self._punish_actor(
                    guild,
                    actor,
                    config,
                    f"Moonys Anti-Nuke: tạo Webhook trái phép tại #{channel.name}",
                )
                await self._notify_owner_and_log(
                    guild,
                    config,
                    t(lang, "botguard.antinuke_webhook_title"),
                    t(
                        lang,
                        "botguard.antinuke_webhook_body",
                        actor=actor.mention,
                        actor_id=actor.id,
                        channel_id=channel.id,
                        webhook_id=webhook_id,
                        audit_id=entry.id,
                        webhook_status=t(
                            lang,
                            "botguard.webhook_deleted"
                            if deleted
                            else "botguard.webhook_delete_failed",
                        ),
                        outcome=outcome,
                    ),
                )

    async def _handle_mass_mod_action(
        self,
        guild: discord.Guild,
        actor_id: int,
        config: GuildConfig,
        action_name: str,
        audit_id: int,
        *,
        instant: bool = False,
    ) -> None:
        lang = config.language
        try:
            actor = await resolve_member(guild, actor_id)
        except Problem:
            return
        if _is_verified_bot(actor) and not instant:
            count = self.mass_mod.add((guild.id, actor_id), MASS_MOD_WINDOW)
            if count < VERIFIED_BOT_MOD_WARN_LIMIT:
                return
            key = (guild.id, actor_id)
            now = monotonic()
            if (
                now - self._mass_mod_alert_at.get(key, -1e9)
                < VERIFIED_BOT_WARN_COOLDOWN
            ):
                return
            self._mass_mod_alert_at[key] = now
            await self._notify_owner_and_log(
                guild,
                config,
                t(lang, "botguard.verified_bot_mod_title"),
                t(
                    lang,
                    "botguard.verified_bot_mod_body",
                    actor=actor.mention,
                    actor_id=actor.id,
                    action=action_name,
                    detail=t(lang, "botguard.mass_mod_detail", count=count),
                    audit_id=audit_id,
                ),
                tone=Tone.WARN,
            )
            return

        if instant:
            detail = t(lang, "botguard.prune_detail")
        else:
            count = self.mass_mod.add((guild.id, actor_id), MASS_MOD_WINDOW)
            if count < MASS_MOD_LIMIT:
                return
            detail = t(lang, "botguard.mass_mod_detail", count=count)

        key = (guild.id, actor_id)
        now = monotonic()
        if now - self._mass_mod_alert_at.get(key, -1e9) < MASS_MOD_ALERT_COOLDOWN:
            return
        self._mass_mod_alert_at[key] = now
        await self._trigger_mass_mod_defense(
            guild,
            actor,
            config,
            action_name,
            detail,
            audit_id,
        )

    async def _trigger_mass_mod_defense(
        self,
        guild: discord.Guild,
        actor: discord.Member,
        config: GuildConfig,
        action_name: str,
        detail: str,
        audit_id: int,
    ) -> None:
        lang = config.language
        outcome = await self._punish_actor(
            guild,
            actor,
            config,
            f"Moonys Anti-Nuke: {action_name} ({detail})",
        )
        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.mass_mod_title"),
            t(
                lang,
                "botguard.mass_mod_body",
                actor=actor.mention,
                actor_id=actor.id,
                action=action_name,
                detail=detail,
                audit_id=audit_id,
                outcome=outcome,
            ),
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        entry = await self._find_audit_entry(guild, discord.AuditLogAction.ban, user.id)
        actor_id = _audit_actor_id(entry)
        if entry is None or not self._mark_seen(entry.id) or actor_id is None:
            return
        config = await self.bot.db.config(guild.id)
        if await self.is_nuke_exempt(guild, actor_id, config):
            return
        await self._handle_mass_mod_action(
            guild,
            actor_id,
            config,
            "ban",
            entry.id,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        sec_bot_id = self._security_bot_id()
        if sec_bot_id is not None and member.id == sec_bot_id:
            self._removing_security_bot_guilds.add(guild.id)
            try:
                await self._ensure_security_bot_present(guild)
            finally:
                self._removing_security_bot_guilds.discard(guild.id)
        after = discord.utils.utcnow() - timedelta(seconds=AUDIT_RECENT_SECONDS)

        async def scan() -> discord.AuditLogEntry | None:
            async for entry in guild.audit_logs(
                limit=5, after=after, oldest_first=False
            ):
                if entry.id in self.seen or not _is_recent_audit(entry):
                    continue
                if entry.action == discord.AuditLogAction.member_prune:
                    return entry
                if (
                    entry.action == discord.AuditLogAction.kick
                    and getattr(entry.target, "id", None) == member.id
                ):
                    return entry
            return None

        entry: discord.AuditLogEntry | None = None
        for delay in AUDIT_RETRY_DELAYS[:2]:
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                entry = await api("Đọc nhật ký kick/prune", scan())
            except (Problem, TypeError, AttributeError):
                return
            if entry is not None:
                break
        actor_id = _audit_actor_id(entry)
        if entry is None or not self._mark_seen(entry.id) or actor_id is None:
            return
        config = await self.bot.db.config(guild.id)
        if await self.is_nuke_exempt(guild, actor_id, config):
            return
        if entry.action == discord.AuditLogAction.member_prune:
            await self._handle_mass_mod_action(
                guild,
                actor_id,
                config,
                "member_prune",
                entry.id,
                instant=True,
            )
            return

        await self._handle_mass_mod_action(
            guild,
            actor_id,
            config,
            "kick",
            entry.id,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or message.author.id in self._protected_bot_ids(guild):
            return
        if not _is_mass_mention_message(message):
            return
        config = await self.bot.db.config(guild.id)
        lang = config.language
        is_webhook = bool(message.webhook_id)
        if not is_webhook:
            if not isinstance(message.author, discord.Member):
                return
            if staff(message.author, config) or await self.is_nuke_exempt(
                guild, message.author, config
            ):
                return
            sender_key = (guild.id, "user", message.author.id)
        else:
            assert message.webhook_id is not None
            sender_key = (guild.id, "webhook", message.webhook_id)

        now = monotonic()
        if now >= self._flood_cleanup_at:
            self._flood_history = {
                k: dq
                for k, dq in self._flood_history.items()
                if dq and dq[-1][0] >= now - FLOOD_WINDOW
            }
            self._flood_cleanup_at = now + 60.0

        dq = self._flood_history.setdefault(sender_key, deque(maxlen=20))
        while dq and dq[0][0] < now - FLOOD_WINDOW:
            dq.popleft()
        dq.append((now, message))
        if len(dq) < FLOOD_MESSAGE_THRESHOLD:
            return

        offending = [msg for _, msg in dq]
        self._flood_history.pop(sender_key, None)
        for msg in offending:
            await attempt("Xóa tin nhắn flood mention", msg.delete())

        if is_webhook and message.webhook_id is not None:
            deleted = await self._delete_webhook_object(
                message.channel,  # type: ignore[arg-type]
                message.webhook_id,
            )
            await self._notify_owner_and_log(
                guild,
                config,
                t(lang, "botguard.flood_title"),
                t(
                    lang,
                    "botguard.flood_webhook_body",
                    webhook_id=message.webhook_id,
                    channel_id=message.channel.id,
                    count=len(offending),
                    webhook_status=t(
                        lang,
                        "botguard.webhook_deleted"
                        if deleted
                        else "botguard.webhook_delete_failed",
                    ),
                ),
            )
            return

        assert isinstance(message.author, discord.Member)
        member = message.author
        action_status = t(lang, "botguard.flood_failed")
        quarantined = False
        if (
            config.anti_nuke_punishment != "ban"
            and config.room
            and config.quarantine_role
        ):
            try:
                await self.bot.cog(Quarantine).open_case(
                    member,
                    f"Flood mass-mention ({len(offending)} tin trong 10s)",
                )
                quarantined = True
                action_status = t(lang, "botguard.flood_quarantined")
            except Problem:
                quarantined = False

        if not quarantined:
            try:
                check_target(member)
                if await attempt(
                    "Ban tài khoản flood mention",
                    guild.ban(
                        member,
                        delete_message_seconds=86400,
                        reason=f"Moonys chống flood mention ({len(offending)} tin trong 10s)",
                    ),
                ):
                    action_status = t(lang, "botguard.flood_banned")
            except Problem as exc:
                action_status = exc.render(lang)

        await self._notify_owner_and_log(
            guild,
            config,
            t(lang, "botguard.flood_title"),
            t(
                lang,
                "botguard.flood_user_body",
                member=member.mention,
                member_id=member.id,
                channel_id=message.channel.id,
                count=len(offending),
                action_status=action_status,
            ),
        )

    @hybrid(name="migrate-notice", aliases=["migratenotice", "chuyennha"])
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        new_invite_url="Link mời Discord của Server Moonys mới (VD: https://discord.gg/...)",
        channel="Kênh đăng thông báo (bỏ trống sẽ đăng tại kênh hiện tại)",
    )
    async def migrate_notice(
        self,
        ctx: commands.Context[Any],
        new_invite_url: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Đăng thông báo chuyển sang Server Moonys mới kèm nút tham gia 1-click."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        target = channel or ctx.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("migrate.err.channel_type")
        _, embed, view = build_migrate_notice_payload(guild, new_invite_url, lang=lang)
        sent = await api(
            "Đăng thông báo chuyển nhà",
            target.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )
        await respond(
            ctx,
            t(lang, "migrate.sent_title"),
            t(
                lang,
                "migrate.sent_body",
                channel=target.mention,
                url=sent.jump_url,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Security(bot))
