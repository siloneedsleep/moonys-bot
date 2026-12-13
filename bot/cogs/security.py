from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID
from bot.database.models import GuildConfig, LockdownSnapshot
from bot.services.lockdown import Channel, Lockdown
from bot.ui.security_panel_v2 import SecurityPanelView
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, guild_icon_url
from bot.ui.views import IncidentButton, incident_v2_view
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_owner_id,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, attempt, log_event, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import t
from bot.utils.security_helpers import (
    DANGEROUS_PERMISSIONS,
    check_target,
    is_trusted_system_actor,
    trusted_owner_ids,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
NUKE_WINDOW = 10
RAID_DURATION = 300
ACTIONS = discord.AuditLogAction
WEBHOOK_ACTIONS = frozenset(
    {ACTIONS.webhook_create, ACTIONS.webhook_update, ACTIONS.webhook_delete}
)
NUKE_ACTIONS = WEBHOOK_ACTIONS | {
    ACTIONS.channel_create,
    ACTIONS.channel_delete,
    ACTIONS.role_delete,
    ACTIONS.role_update,
    ACTIONS.ban,
    ACTIONS.kick,
}
DANGEROUS_MASK = discord.Permissions(**dict.fromkeys(DANGEROUS_PERMISSIONS, True)).value


def audit_target(entry: discord.AuditLogEntry) -> int | None:
    return getattr(entry.target, "id", None)


class Security(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.lockdown = Lockdown(bot)
        self._joins: deque[tuple[float, int]] = deque(maxlen=1000)
        self._raid_retry_at = 0.0
        self._raid_contained: dict[int, tuple[int, datetime | None]] = {}
        self._raid_timer: asyncio.Task[None] | None = None
        self._seen: dict[int, float] = {}
        self._acted: dict[int, float] = {}
        self._actor_events: dict[int, dict[int, float]] = defaultdict(dict)
        self._audit_cleanup_at = 0.0
        self._audit_pending: set[discord.AuditLogAction] = set()

    async def cog_unload(self) -> None:
        if self._raid_timer is not None:
            self._raid_timer.cancel()
            await asyncio.gather(self._raid_timer, return_exceptions=True)

    async def send_alert(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        title: str,
        body: str,
        *,
        owner: bool = False,
        incident: int = 0,
    ) -> None:
        lang = config.language
        actions: tuple[str, ...] = ("unlock", "logs") if incident else ()
        alert_view = incident_v2_view(
            title,
            body,
            guild.id,
            0,
            incident,
            *actions,
            emoji="🚨",
            thumbnail_url=guild_icon_url(guild),
            accent_color=V2Palette.DANGER,
            brand=guild.name,
            lang=lang,
        )
        channel = guild.get_channel(config.alerts)
        if isinstance(channel, discord.TextChannel) and (
            channel.id != config.logs or bool(actions)
        ):
            await attempt("Gửi cảnh báo bảo mật", channel.send(view=alert_view))
        if (
            not isinstance(channel, discord.TextChannel)
            or channel.id != config.logs
            or not actions
        ):
            await log_event(guild, config.logs, title, body, Tone.DANGER, lang=lang)
        if owner:
            recipient: discord.Member | discord.User | None = guild.owner
            if recipient is None and guild.owner_id:
                try:
                    recipient = await self.bot.fetch_user(guild.owner_id)
                except (discord.HTTPException, discord.RateLimited):
                    pass
            if recipient is not None:
                dm_body = (
                    f"🚨 **Dạ papa ơi, con phát hiện sự cố bảo mật mới tại server `{guild.name}` cần papa xem ngay ạ!**\n\n{body}"
                    if is_bot_owner_id(recipient.id, bot=self.bot)
                    else body
                )
                dm_view = (
                    incident_v2_view(
                        title,
                        dm_body,
                        guild.id,
                        0,
                        incident,
                        *actions,
                        emoji="🚨",
                        thumbnail_url=guild_icon_url(guild),
                        accent_color=V2Palette.DANGER,
                        brand=guild.name,
                        lang=lang,
                    )
                    if actions
                    else ComponentV2Factory.build_card(
                        title=title,
                        emoji="🚨",
                        sections=[dm_body],
                        thumbnail_url=guild_icon_url(guild),
                        accent_color=V2Palette.DANGER,
                        brand=guild.name,
                        lang=lang,
                    )
                )
                await attempt("Báo chủ máy chủ", recipient.send(view=dm_view))

    @is_guild_owner()
    @hybrid(name="antiraid")
    async def antiraid(self, ctx: commands.Context) -> None:
        """Mở bảng cấu hình Anti-Raid, Anti-Nuke và Anti-Scam."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        await acknowledge(ctx, True)
        config = await self.bot.db.config(guild.id)
        await ctx.send(
            view=SecurityPanelView(self.bot, guild.id, ctx.author.id, config),
            ephemeral=ctx.interaction is not None,
        )

    @is_guild_owner()
    @hybrid(name="panic")
    @app_commands.describe(reason="Lý do khóa khẩn cấp")
    async def panic(self, ctx: commands.Context, *, reason: str = "") -> None:
        """Khóa gửi tin và kết nối thoại trong các kênh công khai."""
        await self.run_panic(ctx, True, reason)

    @is_guild_owner()
    @hybrid(name="unpanic")
    async def unpanic(self, ctx: commands.Context) -> None:
        """Khôi phục quyền ban đầu của các kênh bị khóa."""
        await self.run_panic(ctx, False)

    async def run_panic(
        self, ctx: commands.Context, enable: bool, reason: str = ""
    ) -> None:
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        await acknowledge(ctx, True)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        reason = reason.strip() or t(
            lang, "panic.requested_by", user=ctx.author, user_id=ctx.author.id
        )
        incident = ctx.interaction.id if ctx.interaction else ctx.message.id
        snapshot, status = await self.lockdown.apply(
            guild, enable, reason[:512], incident
        )
        if enable and snapshot is not None:
            await self.send_alert(
                guild,
                config,
                t(lang, "panic.title"),
                f"{status}\n{reason}",
                owner=True,
                incident=snapshot.incident,
            )
        elif not enable:
            await log_event(
                guild,
                config.logs,
                t(lang, "panic.title"),
                status,
                Tone.SUCCESS,
                lang=lang,
            )
        await respond(
            ctx,
            t(lang, "panic.title"),
            status,
            Tone.WARN if enable else Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await require_guild_owner(self.bot, guild, interaction.user)
        await acknowledge(interaction, True)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        if button.action == "logs":
            channel = guild.get_channel(config.logs)
            requester = guild.get_member(interaction.user.id)
            if (
                channel is None
                or requester is None
                or not channel.permissions_for(requester).view_channel
            ):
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
            return
        _, status = await self.lockdown.apply(
            guild,
            False,
            t(lang, "panic.unlocked_by", user_id=interaction.user.id),
            interaction.id,
            expected=button.incident,
        )
        await respond(
            interaction,
            t(lang, "panic.title"),
            status,
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    def schedule_expiry(self, guild: discord.Guild, snapshot: LockdownSnapshot) -> None:
        if self._raid_timer is not None:
            self._raid_timer.cancel()
        self._raid_timer = asyncio.create_task(
            self.expire_raid(guild, snapshot.incident, snapshot.ends_at)
        )

    async def expire_raid(
        self, guild: discord.Guild, incident: int, deadline: int
    ) -> None:
        await asyncio.sleep(max(0, deadline - discord.utils.utcnow().timestamp()))
        config = await self.bot.db.config(guild.id)
        lang = config.language
        try:
            _, status = await self.lockdown.apply(
                guild,
                False,
                t(lang, "guard.raid_expired"),
                incident,
                expected=incident,
                expected_ends_at=deadline,
            )
        except Problem as exc:
            if exc.key == "lockdown.stale_incident":
                return
            status = exc.render(lang)
        await log_event(
            guild,
            config.logs,
            t(lang, "guard.raid_title"),
            status,
            Tone.WARN,
            lang=lang,
        )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = self.bot.get_guild(ALLOWED_GUILD_ID)
        if guild is None or (
            self._raid_timer is not None and not self._raid_timer.done()
        ):
            return
        snapshot = await self.bot.db.find(LockdownSnapshot, guild.id)
        if snapshot and snapshot.ends_at:
            self.schedule_expiry(guild, snapshot)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if guild.id != ALLOWED_GUILD_ID:
            return
        config = await self.bot.db.config(guild.id)
        if is_trusted_system_actor(self.bot, guild, member, config):
            return
        if member.bot:
            if config.anti_nuke_enabled:
                await self.guard_bot_join(member, config)
            return
        if not config.anti_raid_enabled:
            return
        now = monotonic()
        while self._joins and self._joins[0][0] < now - config.join_window:
            self._joins.popleft()
        self._joins.append((now, member.id))
        async with self.bot.locks.for_key(("raid", guild.id)):
            config = await self.bot.db.config(guild.id)
            if not config.anti_raid_enabled:
                return
            snapshot = await self.bot.db.find(LockdownSnapshot, guild.id)
            if (
                snapshot is None
                and len(self._joins) >= config.join_limit
                and now >= self._raid_retry_at
            ):
                self._raid_retry_at = now + config.join_window
                # Snapshot the window before a Discord HTTP call yields to more join events.
                wave = {uid for _, uid in self._joins}
                reason = t(
                    config.language,
                    "guard.raid_body",
                    count=len(self._joins),
                    window=config.join_window,
                    seconds=RAID_DURATION,
                )
                await self.send_alert(
                    guild, config, t(config.language, "guard.raid_title"), reason
                )
                now_utc = discord.utils.utcnow()
                try:
                    snapshot, _ = await self.lockdown.apply(
                        guild,
                        True,
                        reason,
                        discord.utils.time_snowflake(now_utc, high=True),
                        automatic=True,
                        ends_at=int(now_utc.timestamp()) + RAID_DURATION,
                    )
                except Problem as exc:
                    await log_event(
                        guild,
                        config.logs,
                        t(config.language, "guard.raid_title"),
                        exc.render(config.language),
                        lang=config.language,
                    )
                    return
                if snapshot and snapshot.ends_at:
                    self._raid_contained.clear()
                    self.schedule_expiry(guild, snapshot)
                    for uid in wave - {member.id}:
                        if (recent := guild.get_member(uid)) is not None:
                            await self.contain_join(recent, config, snapshot)
            if snapshot and snapshot.ends_at > discord.utils.utcnow().timestamp():
                await self.contain_join(member, config, snapshot)

    async def contain_join(
        self,
        member: discord.Member,
        config: GuildConfig,
        snapshot: LockdownSnapshot,
    ) -> None:
        age = discord.utils.utcnow() - member.created_at
        join = (snapshot.incident, member.joined_at)
        if (
            member.bot
            or age >= timedelta(days=config.age_days)
            or is_trusted_system_actor(self.bot, member.guild, member, config)
            or self._raid_contained.get(member.id) == join
        ):
            return
        self._raid_contained[member.id] = join
        reason = t(config.language, "guard.raid_young", days=config.age_days)
        try:
            check_target(member)
            kicked = await attempt(
                "Loại tài khoản mới trong đợt raid", member.kick(reason=reason)
            )
        except Problem:
            kicked = False
        await log_event(
            member.guild,
            config.logs,
            t(config.language, "guard.raid_title"),
            t(
                config.language,
                "guard.raid_member",
                id=member.id,
                reason=reason,
                outcome=t(config.language, f"guard.{'kicked' if kicked else 'failed'}"),
            ),
            lang=config.language,
        )

    def mark_audit(self, entry: discord.AuditLogEntry) -> bool:
        now = monotonic()
        if now >= self._audit_cleanup_at:
            self._seen = {
                key: stamp for key, stamp in self._seen.items() if stamp > now - 30
            }
            self._acted = {
                key: stamp
                for key, stamp in self._acted.items()
                if stamp > now - NUKE_WINDOW
            }
            cutoff = discord.utils.utcnow().timestamp() - NUKE_WINDOW
            for actor, events in list(self._actor_events.items()):
                recent = {
                    key: stamp for key, stamp in events.items() if stamp >= cutoff
                }
                if recent:
                    self._actor_events[actor] = recent
                else:
                    del self._actor_events[actor]
            self._audit_cleanup_at = now + 10
        if entry.id in self._seen:
            return False
        self._seen[entry.id] = now
        return True

    async def scan_audit(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        matches: Callable[[discord.AuditLogEntry], bool],
    ) -> list[discord.AuditLogEntry]:
        if guild.me is None or not guild.me.guild_permissions.view_audit_log:
            return []
        after = discord.utils.utcnow() - timedelta(seconds=NUKE_WINDOW)
        try:
            return [
                entry
                async for entry in guild.audit_logs(
                    limit=10, action=action, after=after
                )
                if matches(entry)
            ]
        except (discord.HTTPException, discord.RateLimited):
            return []

    async def guard_bot_join(self, member: discord.Member, config: GuildConfig) -> None:
        matches = await self.scan_audit(
            member.guild, ACTIONS.bot_add, lambda e: audit_target(e) == member.id
        )
        if not matches:
            await asyncio.sleep(0.8)
            matches = await self.scan_audit(
                member.guild, ACTIONS.bot_add, lambda e: audit_target(e) == member.id
            )
        if matches:
            await self.guard_bot_entry(member, matches[0], config)
        else:
            await self.send_alert(
                member.guild,
                config,
                t(config.language, "guard.bot_title"),
                t(config.language, "guard.bot_unknown", id=member.id),
                owner=True,
            )

    async def guard_bot_entry(
        self,
        member: discord.Member,
        entry: discord.AuditLogEntry,
        config: GuildConfig,
    ) -> None:
        guild = member.guild
        inviter = entry.user_id
        if (
            not member.bot
            or entry.action != ACTIONS.bot_add
            or audit_target(entry) != member.id
            or not inviter
            or not self.mark_audit(entry)
            or inviter in trusted_owner_ids(self.bot, guild)
            or is_trusted_system_actor(self.bot, guild, member, config)
        ):
            return
        try:
            check_target(member)
            removed = await attempt(
                "Loại bot được mời trái phép", member.kick(reason="Moonys Anti-Nuke")
            )
        except Problem:
            removed = False
        outcome = await self.contain_actor(
            guild, config, inviter, "Moonys Anti-Nuke: unauthorized bot", all_roles=True
        )
        lang = config.language
        await self.send_alert(
            guild,
            config,
            t(lang, "guard.bot_title"),
            t(
                lang,
                "guard.bot_body",
                bot=member.id,
                actor=inviter,
                outcome=outcome,
                removal=t(lang, "guard.kicked" if removed else "guard.failed"),
            ),
            owner=True,
        )

    async def contain_actor(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        uid: int,
        reason: str,
        *,
        all_roles: bool = False,
    ) -> str:
        lang = config.language
        actor = guild.get_member(uid)
        if actor is None:
            try:
                actor = await guild.fetch_member(uid)
            except (discord.HTTPException, discord.RateLimited):
                return t(lang, "guard.failed")
        if is_trusted_system_actor(self.bot, guild, actor, config):
            return t(lang, "guard.trusted")
        try:
            check_target(actor)
        except Problem as exc:
            return exc.render(lang)
        if config.anti_nuke_punishment == "ban":
            ok = await attempt(
                "Ban tác nhân Anti-Nuke", guild.ban(actor, reason=reason)
            )
            return t(lang, "botguard.antinuke_banned" if ok else "guard.failed")
        dangerous = [
            role
            for role in actor.roles
            if role.is_assignable()
            and (all_roles or role.permissions.value & DANGEROUS_MASK)
        ]
        if not dangerous:
            return t(lang, "guard.no_roles")
        ok = await attempt(
            "Tước role có quyền nguy hiểm",
            actor.remove_roles(*dangerous, reason=reason, atomic=True),
        )
        return t(lang, "guard.roles_removed" if ok else "guard.failed")

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        if guild.id != ALLOWED_GUILD_ID or entry.action not in NUKE_ACTIONS | {
            ACTIONS.bot_add
        }:
            return
        config = await self.bot.db.config(guild.id)
        if not config.anti_nuke_enabled:
            return
        stamp = entry.created_at.timestamp()
        now = discord.utils.utcnow().timestamp()
        if not now - NUKE_WINDOW <= stamp <= now + 2 or not entry.user_id:
            return
        if entry.action == ACTIONS.bot_add:
            target = audit_target(entry)
            if target is not None and (member := guild.get_member(target)) is not None:
                await self.guard_bot_entry(member, entry, config)
            return
        if entry.action == ACTIONS.role_update:
            previous, current = (
                getattr(entry.before, "permissions", None),
                getattr(entry.after, "permissions", None),
            )
            if previous is None or current is None or previous == current:
                return
        uid = entry.user_id
        if is_trusted_system_actor(self.bot, guild, uid, config) or not self.mark_audit(
            entry
        ):
            return
        recent = self._actor_events[uid]
        for key in [
            key for key, seen_at in recent.items() if seen_at < now - NUKE_WINDOW
        ]:
            del recent[key]
        recent[entry.id] = stamp
        if (
            len(recent) < config.nuke_limit
            or monotonic() - self._acted.get(uid, -NUKE_WINDOW) < NUKE_WINDOW
        ):
            return
        self._acted[uid] = monotonic()
        lang = config.language
        body = t(
            lang,
            "guard.nuke_body",
            actor=uid,
            count=len(recent),
            window=NUKE_WINDOW,
            audit=entry.id,
        )
        outcome = await self.contain_actor(guild, config, uid, "Moonys Anti-Nuke")
        await self.send_alert(
            guild,
            config,
            t(lang, "botguard.antinuke_title"),
            f"{body}\n{outcome}",
            owner=True,
        )

    async def watch(self, guild: discord.Guild, action: discord.AuditLogAction) -> None:
        if (
            guild.id != ALLOWED_GUILD_ID
            or action in self._audit_pending
            or not (await self.bot.db.config(guild.id)).anti_nuke_enabled
        ):
            return
        if action in self._audit_pending:
            return
        self._audit_pending.add(action)
        try:
            # Coalesce bursts into one fallback query per action.
            await asyncio.sleep(0.4)
            for entry in reversed(await self.scan_audit(guild, action, lambda _: True)):
                await self.on_audit_log_entry_create(entry)
        finally:
            self._audit_pending.discard(action)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        if guild.id != ALLOWED_GUILD_ID:
            return
        if isinstance(channel, Channel):
            async with self.bot.locks.for_key(("panic", guild.id)):
                snapshot = await self.bot.db.find(LockdownSnapshot, guild.id)
                if (
                    snapshot
                    and snapshot.phase != "restoring"
                    and self.lockdown.is_public(channel)
                ):
                    try:
                        await self.lockdown.channel(channel, snapshot, True)
                    except Problem as exc:
                        log.warning("Panic channel %s: %s", channel.id, exc)
        await self.watch(guild, ACTIONS.channel_create)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.watch(channel.guild, ACTIONS.channel_delete)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self.watch(role.guild, ACTIONS.role_delete)

    @commands.Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        if before.permissions != after.permissions:
            await self.watch(after.guild, ACTIONS.role_update)

    @commands.Cog.listener()
    async def on_member_ban(
        self, guild: discord.Guild, user: discord.User | discord.Member
    ) -> None:
        await self.watch(guild, ACTIONS.ban)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self.watch(member.guild, ACTIONS.kick)

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        for action in WEBHOOK_ACTIONS:
            await self.watch(channel.guild, action)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Security(bot))
