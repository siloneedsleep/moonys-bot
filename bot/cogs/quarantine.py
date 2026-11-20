from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from bot.database.models import Case, GuildConfig, LockdownSnapshot
from bot.ui.views import IncidentButton, incident_view
from bot.utils.checks import (
    MoonCog,
    check_bot_owner,
    guild_of,
    hybrid,
    member_of,
    staff,
)
from bot.utils.discord_io import Problem, acknowledge, api, log_event, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.security_helpers import assignable, check_target, members, replace_roles

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def validate_role(role: discord.Role | None) -> discord.Role:
    dangerous = discord.Permissions(
        administrator=True,
        manage_roles=True,
        manage_channels=True,
        manage_threads=True,
        ban_members=True,
        kick_members=True,
        moderate_members=True,
        manage_guild=True,
        manage_messages=True,
        manage_webhooks=True,
    )
    if not role or not role.is_assignable() or role.permissions.value & dangerous.value:
        raise Problem(
            "Choose an assignable quarantine role without moderation privileges."
        )
    return role


async def configure_room(
    bot: Moonys, guild: discord.Guild, config: GuildConfig
) -> None:
    channel = guild.get_channel(config.room)
    role = validate_role(guild.get_role(config.quarantine_role))
    if role.id in (*config.staff_roles, *config.trusted_roles):
        raise Problem("The quarantine role cannot also be a staff or trusted role.")
    if not isinstance(channel, discord.TextChannel) or channel.is_news():
        raise Problem("Select a regular text channel for private interrogations.")
    overwrites = channel.overwrites
    overwrites.setdefault(role, discord.PermissionOverwrite()).update(
        view_channel=True,
        read_message_history=True,
        send_messages=False,
        send_messages_in_threads=True,
        manage_threads=False,
        create_private_threads=False,
        create_public_threads=False,
    )
    for key in config.staff_roles:
        staff_role = guild.get_role(key)
        if staff_role:
            overwrites.setdefault(staff_role, discord.PermissionOverwrite()).update(
                view_channel=True,
                read_message_history=True,
                send_messages_in_threads=True,
            )
    overwrites.setdefault(guild.me, discord.PermissionOverwrite()).update(
        view_channel=True,
        read_message_history=True,
        create_private_threads=True,
        send_messages=True,
        send_messages_in_threads=True,
        manage_threads=True,
    )
    if overwrites != channel.overwrites:
        async with bot.locks.for_key(("panic", guild.id)):
            if not await bot.db.find(LockdownSnapshot, guild.id):
                await api(
                    "Configure interrogation room",
                    channel.edit(
                        overwrites=overwrites, reason="Moonys quarantine setup"
                    ),
                )


class Quarantine(MoonCog):
    @hybrid()
    async def quarantine(
        self,
        ctx: commands.Context,
        member: discord.Member,
        *,
        reason: str = "Staff review",
    ) -> None:
        """Open or resume a private staff investigation."""
        config = await self.bot.db.config(guild_of(ctx).id)
        actor = member_of(ctx)
        if not (staff(actor, config) or await check_bot_owner(self.bot, actor)):
            raise Problem("A configured staff member must open a case.")
        check_target(member, None if await check_bot_owner(self.bot, actor) else actor)
        await acknowledge(ctx, True)
        thread = await self.open_case(member, reason[:900])
        await respond(
            ctx, "Quarantine case", f"Staff room • <#{thread}>", Tone.WARN, private=True
        )

    async def open_case(self, member: discord.Member, reason: str) -> int:
        guild = member.guild
        async with self.bot.locks.for_key(("case", guild.id, member.id)):
            config = await self.bot.db.config(guild.id)
            case = await self.bot.db.find(Case, guild.id, member.id)
            if case and case.phase not in ("opening", "open"):
                raise Problem("This case has a pending staff decision.")
            check_target(member)
            if member.bot or staff(member, config):
                raise Problem("Quarantine is restricted to non-staff human members.")
            room_id = case.room if case else config.room
            role_id = case.quarantine_role if case else config.quarantine_role
            config.room, config.quarantine_role = room_id, role_id
            await configure_room(self.bot, guild, config)
            room = guild.get_channel(room_id)
            role = validate_role(guild.get_role(role_id))
            if not isinstance(room, discord.TextChannel):
                raise Problem("The configured interrogation channel is missing.")
            if case is None:
                case = Case(
                    guild.id,
                    member.id,
                    roles=[r.id for r in assignable(member) if r != role],
                    quarantine_role=role.id,
                    room=room.id,
                    reason=reason,
                )
                await self.bot.db.save(case)
            if assignable(member) != [role]:
                await replace_roles(member, [role], f"Quarantine: {case.reason}")
            thread = None
            if case.thread:
                try:
                    thread = await api(
                        "Fetch interrogation", guild.fetch_channel(case.thread)
                    )
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
            if thread is None:
                thread = await api(
                    "Create private interrogation",
                    room.create_thread(
                        name=f"interrogation-{member.name}"[:100],
                        type=discord.ChannelType.private_thread,
                        invitable=False,
                        reason="Moonys quarantine",
                    ),
                )
                case.thread = thread.id
                case.panel = 0
                await self.bot.db.save(case)
            if not isinstance(thread, discord.Thread):
                raise Problem("The saved room is not an interrogation thread.")
            if thread.archived:
                await api(
                    "Reopen interrogation",
                    thread.edit(archived=False, reason="Resume case"),
                )
            await api("Invite quarantined member", thread.add_user(member))
            for moderator in await members(guild):
                if not moderator.bot and any(
                    r.id in config.staff_roles for r in moderator.roles
                ):
                    await api("Invite case staff", thread.add_user(moderator))
            if case.panel:
                try:
                    await api("Find case controls", thread.fetch_message(case.panel))
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
                    case.panel = 0
            if not case.panel:
                panel = await api(
                    "Post case evidence",
                    thread.send(
                        embed=EmbedFactory.build(
                            "Private interrogation",
                            f"Member {member.mention}\nReason • {case.reason}\nStaff can record a decision below.",
                            Tone.WARN,
                        ),
                        view=incident_view(
                            guild.id, member.id, thread.id, "restore", "ban"
                        ),
                    ),
                )
                case.panel = panel.id
            case.phase = "open"
            await self.bot.db.save(case)
            await log_event(
                guild,
                config.logs,
                "Quarantine opened",
                f"{member.mention} • {thread.mention}\n{case.reason}",
                Tone.WARN,
            )
            return thread.id

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await acknowledge(interaction, True)
        config = await self.bot.db.config(guild.id)
        if not isinstance(interaction.user, discord.Member) or not staff(
            interaction.user, config
        ):
            raise Problem("Only current server staff can decide this case.")
        async with self.bot.locks.for_key(("case", guild.id, button.subject)):
            case = await self.bot.db.find(Case, guild.id, button.subject)
            if (
                not case
                or case.thread != interaction.channel_id
                or case.thread != button.incident
            ):
                raise Problem("This case has already closed or the control is stale.")
            if case.phase not in ("open", button.action, f"archive-{button.action}"):
                raise Problem("A different action is pending on this case.")
            if not case.phase.startswith("archive-"):
                member = guild.get_member(case.id)
                if not member:
                    try:
                        member = await api(
                            "Fetch case member", guild.fetch_member(case.id)
                        )
                    except Problem as exc:
                        if (
                            not isinstance(exc.__cause__, discord.NotFound)
                            or button.action != "ban"
                        ):
                            raise
                if member:
                    check_target(member, interaction.user)
                case.phase = button.action
                case.decided_by = interaction.user.id
                await self.bot.db.save(case)
            await self.finish(guild, case, config)
        await respond(
            interaction,
            "Case closed",
            f"Decision recorded for <@{case.id}>.",
            Tone.SUCCESS,
            private=True,
        )

    async def finish(
        self, guild: discord.Guild, case: Case, config: GuildConfig
    ) -> None:
        action = case.phase.removeprefix("archive-")
        if case.phase == "ban":
            await api(
                "Ban confirmed scammer",
                guild.ban(
                    discord.Object(case.id),
                    reason=f"Case {case.thread}: {case.reason}"[:512],
                ),
            )
        elif case.phase == "restore":
            member = await api("Fetch quarantined member", guild.fetch_member(case.id))
            check_target(member)
            roles = [r for key in case.roles if (r := guild.get_role(key))]
            if any(not r.is_assignable() for r in roles):
                raise Problem(
                    "A saved role is above my current role. Fix the hierarchy and retry."
                )
            await replace_roles(member, roles, f"Exonerated in case {case.thread}")
        if not case.phase.startswith("archive-"):
            case.phase = f"archive-{action}"
            await self.bot.db.save(case)
        await log_event(
            guild,
            config.logs,
            "Quarantine decision",
            f"Decision **{action}** • member <@{case.id}> • staff <@{case.decided_by}>\nEvidence <#{case.thread}> • {case.reason}",
            Tone.SUCCESS if action == "restore" else Tone.DANGER,
        )
        try:
            thread = await api("Fetch case thread", guild.fetch_channel(case.thread))
            if isinstance(thread, discord.Thread):
                if action == "restore":
                    try:
                        if thread.archived:
                            await api(
                                "Reopen case for closure", thread.edit(archived=False)
                            )
                        await api(
                            "Remove former case participant",
                            thread.remove_user(discord.Object(case.id)),
                        )
                    except Problem as exc:
                        if not isinstance(exc.__cause__, discord.NotFound):
                            raise
                await api(
                    "Seal case thread",
                    thread.edit(
                        locked=True, archived=True, reason=f"Case closed: {action}"
                    ),
                )
        except Problem as exc:
            if not isinstance(exc.__cause__, discord.NotFound):
                raise
        await self.bot.db.delete(case)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            rows = await self.bot.db.ranked(Case, guild.id, 100000)
            for row in rows:
                case = Case(**row)
                try:
                    if case.phase == "opening" and (
                        member := guild.get_member(case.id)
                    ):
                        await self.open_case(member, case.reason)
                    elif case.phase not in ("opening", "open"):
                        async with self.bot.locks.for_key(("case", guild.id, case.id)):
                            current = await self.bot.db.find(Case, guild.id, case.id)
                            if current and current.phase not in ("opening", "open"):
                                config = await self.bot.db.config(guild.id)
                                await self.finish(guild, current, config)
                except Problem as exc:
                    log.warning(
                        "Case %s in %s requires staff attention: %s",
                        case.id,
                        guild.id,
                        exc,
                    )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Quarantine(bot))
