from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Literal

import discord
from discord.ext import commands

from bot.cogs.quarantine import Quarantine
from bot.database.models import Case, GuildConfig, LockdownSnapshot
from bot.services.lockdown import Channel, Lockdown
from bot.ui.views import IncidentButton, incident_view
from bot.utils.checks import MoonCog, guild_of, hybrid, require_admin
from bot.utils.discord_io import Problem, acknowledge, api, attempt, log_event, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.security_helpers import (
    Velocity,
    check_target,
    members,
    replace_roles,
    resolve_member,
    risk_factors,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


class Security(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.lockdown = Lockdown(bot)
        self.joins = Velocity()
        self.actions = Velocity()
        self.seen: dict[int, float] = {}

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
        await log_event(guild, config.logs, "Panic mode", f"{status}\n{reason}")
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
        embed = EmbedFactory.build(
            f"Emergency • {guild.name}", f"{status}\n{snapshot.reason}", Tone.DANGER
        )
        view = incident_view(guild.id, 0, snapshot.incident, "unlock", "logs")
        channel = guild.get_channel(config.alerts)
        for member in await members(guild):
            if member.bot or not member.guild_permissions.administrator:
                continue
            if not await attempt(
                "DM emergency alert", member.send(embed=embed, view=view)
            ):
                if isinstance(channel, discord.TextChannel):
                    await attempt(
                        "Ping administrator",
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
    @discord.app_commands.default_permissions(administrator=True)
    async def panic(self, ctx: commands.Context, mode: Literal["on", "off"]) -> None:
        """Lock the server or restore its saved permissions."""
        require_admin(ctx.author)
        await acknowledge(ctx, True)
        status = await self.panic_change(
            guild_of(ctx),
            mode == "on",
            f"Requested by {ctx.author} ({ctx.author.id})",
            ctx.message.id,
        )
        await respond(ctx, "Panic mode", status, Tone.WARN, private=True)

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await acknowledge(interaction, True)
        member = await api(
            "Verify administrator", guild.fetch_member(interaction.user.id)
        )
        require_admin(member)
        if button.action == "logs":
            config = await self.bot.db.config(guild.id)
            channel = guild.get_channel(config.logs)
            if not channel or not channel.permissions_for(member).view_channel:
                raise Problem("No accessible security log channel is configured.")
            await respond(
                interaction,
                "Security logs",
                f"[Open #{channel.name}](https://discord.com/channels/{guild.id}/{channel.id})",
                private=True,
            )
        else:
            result = await self.panic_change(
                guild,
                False,
                f"Emergency unlock by {member.id}",
                interaction.id,
                expected=button.incident,
            )
            await respond(interaction, "Panic mode", result, Tone.SUCCESS, private=True)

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
        count = self.joins.add(guild.id, config.join_window)
        if count == config.join_limit + 1:
            await self.panic_change(
                guild,
                True,
                f"{count} joins in {config.join_window}s",
                discord.utils.time_snowflake(discord.utils.utcnow()),
                automatic=True,
            )
        if member.bot:
            if not member.public_flags.verified_bot:
                await self.audit(guild, discord.AuditLogAction.bot_add, member.id)
            return
        factors = risk_factors(member, config)
        reason = f"{member.mention} • " + ", ".join(factors)
        if factors:
            await log_event(guild, config.logs, "New member flagged", reason, Tone.WARN)
        case = await self.bot.db.find(Case, guild.id, member.id)
        returning = case and case.phase in ("open", "opening")
        if returning or (len(factors) >= 2 and config.room and config.quarantine_role):
            try:
                await self.bot.cog(Quarantine).open_case(
                    member, case.reason if case else reason
                )
            except Problem as exc:
                await log_event(
                    guild, config.logs, "Quarantine needs attention", f"{reason}\n{exc}"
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
            entry = await api("Read matching audit entry", match())
            if entry:
                break
        else:
            log.warning(
                "Could not attribute %s on %s in guild %s", action, target, guild.id
            )
            return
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
        config = await self.bot.db.config(guild.id)
        if any(r.id in config.trusted_roles for r in actor.roles):
            return
        if self.actions.add((guild.id, actor.id), 60) <= config.nuke_limit:
            return
        reason = f"{actor.mention} exceeded {config.nuke_limit} audited actions in 60s. Latest: {action.name}, target {target}, audit {entry.id}."
        try:
            check_target(actor)
            await replace_roles(actor, [], "Moonys anti-nuke")
            reason += " Assignable roles removed."
        except Problem as exc:
            reason += f" {exc}"
        await log_event(guild, config.logs, "Anti-nuke intervention", reason)
        owner = await resolve_member(guild, guild.owner_id)
        if not await attempt(
            "Alert owner",
            owner.send(
                embed=EmbedFactory.build("Anti-nuke intervention", reason, Tone.DANGER)
            ),
        ):
            channel = guild.get_channel(config.alerts)
            if isinstance(channel, discord.TextChannel):
                await attempt(
                    "Alert owner in server",
                    channel.send(
                        owner.mention,
                        embed=EmbedFactory.build(
                            "Anti-nuke intervention", reason, Tone.DANGER
                        ),
                        allowed_mentions=discord.AllowedMentions(users=[owner]),
                    ),
                )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Security(bot))
