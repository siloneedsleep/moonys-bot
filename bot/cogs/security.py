from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.quarantine import Quarantine
from bot.database.models import Case, GuildConfig, LockdownSnapshot
from bot.services.lockdown import Channel, Lockdown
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
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import (
    JoinTracker,
    Velocity,
    assess_member_threat,
    check_target,
    members,
    replace_roles,
    resolve_member,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
WEBHOOK_ACTIONS = (
    discord.AuditLogAction.webhook_create,
    discord.AuditLogAction.webhook_update,
    discord.AuditLogAction.webhook_delete,
)
AUTOBAN_SCORE = 90
QUARANTINE_SCORE = 65
FLAG_SCORE = 25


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


class Security(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.lockdown = Lockdown(bot)
        self.joins = JoinTracker()
        self.actions = Velocity()
        self.seen: dict[int, float] = {}
        self._auto_panic_at: dict[int, float] = {}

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

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        config = await self.bot.db.config(guild.id)
        lang = config.language
        burst_window = config.join_window
        slow_window = config.join_window * 10
        burst_count, slow_count, batch = self.joins.record(
            guild.id,
            member,
            burst_window=burst_window,
            slow_window=slow_window,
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
            now = monotonic()
            if now - self._auto_panic_at.get(guild.id, -1e9) >= burst_window:
                self._auto_panic_at[guild.id] = now
                await self.panic_change(
                    guild,
                    True,
                    t(lang, "panic.auto_reason", reasons="; ".join(spike_reasons)),
                    discord.utils.time_snowflake(discord.utils.utcnow()),
                    automatic=True,
                )

        if member.bot:
            if not member.public_flags.verified_bot:
                await log_event(
                    guild,
                    config.logs,
                    t(lang, "botguard.unverified_bot_title"),
                    t(
                        lang,
                        "botguard.unverified_bot_body",
                        member=member.mention,
                        member_id=member.id,
                    ),
                    Tone.WARN,
                    lang=lang,
                )
                await self.audit(guild, discord.AuditLogAction.bot_add, member.id)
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
        await self.audit(
            channel.guild, discord.AuditLogAction.channel_delete, channel.id
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self.audit(role.guild, discord.AuditLogAction.role_delete, role.id)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        await self.audit(guild, discord.AuditLogAction.ban, user.id)

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        await self.audit_webhook(channel.guild, channel.id)

    async def audit_webhook(self, guild: discord.Guild, channel_id: int) -> None:
        async with self.bot.locks.for_key(("audit_webhook", guild.id)):
            after = discord.utils.utcnow() - timedelta(seconds=20)

            async def matches() -> list[discord.AuditLogEntry]:
                found: list[discord.AuditLogEntry] = []
                async for entry in guild.audit_logs(
                    limit=25, after=after, oldest_first=False
                ):
                    if (
                        entry.action in WEBHOOK_ACTIONS
                        and entry.id not in self.seen
                        and _webhook_matches_channel(entry, channel_id)
                    ):
                        found.append(entry)
                return found

            for delay in (0, 0.8, 2):
                await asyncio.sleep(delay)
                entries = await api("Đọc nhật ký webhook", matches())
                if entries:
                    for entry in reversed(entries):
                        await self._enforce_audit_entry(
                            guild, entry, entry.action, channel_id
                        )
                    return
            log.warning(
                "Could not attribute webhook update on channel %s in guild %s",
                channel_id,
                guild.id,
            )

    async def audit(
        self, guild: discord.Guild, action: discord.AuditLogAction, target: int
    ) -> None:
        after = discord.utils.utcnow() - timedelta(seconds=20)

        async def match() -> discord.AuditLogEntry | None:
            async for entry in guild.audit_logs(
                limit=50, action=action, after=after, oldest_first=False
            ):
                if getattr(entry.target, "id", None) == target:
                    return entry
            return None

        for delay in (0, 0.8, 2):
            await asyncio.sleep(delay)
            entry = await api("Đọc nhật ký kiểm duyệt", match())
            if entry:
                await self._enforce_audit_entry(guild, entry, action, target)
                return
        log.warning(
            "Could not attribute %s on %s in guild %s", action, target, guild.id
        )

    async def _enforce_audit_entry(
        self,
        guild: discord.Guild,
        entry: discord.AuditLogEntry,
        action: discord.AuditLogAction,
        target: int,
    ) -> None:
        now = monotonic()
        self.seen = {k: v for k, v in self.seen.items() if v > now - 70}
        if entry.id in self.seen or entry.user_id in (
            guild.owner_id,
            guild.me.id,
            None,
        ):
            return
        self.seen[entry.id] = now
        actor = await resolve_member(guild, entry.user_id)
        if await check_bot_owner(self.bot, actor):
            return
        config = await self.bot.db.config(guild.id)
        lang = config.language
        if any(r.id in config.trusted_roles for r in actor.roles):
            return
        if self.actions.add((guild.id, actor.id), 60) <= config.nuke_limit:
            return
        reason = t(
            lang,
            "botguard.antinuke_reason",
            actor=actor.mention,
            limit=config.nuke_limit,
            action=action.name,
            target=target,
            audit_id=entry.id,
        )
        try:
            check_target(actor)
            await replace_roles(actor, [], "Moonys chống nuke")
            reason += " " + t(lang, "botguard.antinuke_stripped")
        except Problem as exc:
            reason += f" {exc.render(lang)}"
        title = t(lang, "botguard.antinuke_title")
        await log_event(guild, config.logs, title, reason, lang=lang)
        owner = await resolve_member(guild, guild.owner_id)
        embed = EmbedFactory.build(title, reason, Tone.DANGER, lang=lang)
        if not await attempt("Cảnh báo chủ server", owner.send(embed=embed)):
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


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Security(bot))
