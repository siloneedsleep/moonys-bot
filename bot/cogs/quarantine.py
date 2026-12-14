from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID, BUILTIN_STAFF_ROLE_IDS
from bot.database.models import Case, GuildConfig, LockdownSnapshot, QuarantineSnapshot
from bot.ui.v2_factory import V2Palette, user_avatar_url
from bot.ui.views import IncidentButton, incident_v2_view
from bot.utils.checks import (
    MoonCog,
    check_guild_owner,
    guild_of,
    hybrid,
    is_owner_equivalent,
    member_of,
    staff,
)
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    log_event,
    respond,
    safe_guild_channels,
)
from bot.utils.embed_factory import Tone
from bot.utils.i18n import t
from bot.utils.security_helpers import (
    assignable,
    check_target,
    is_trusted_system_actor,
    members,
    replace_roles,
    system_bot_ids,
)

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
        raise Problem.from_key("quarantine.err.role_invalid")
    return role


async def configure_room(
    bot: Moonys, guild: discord.Guild, config: GuildConfig
) -> None:
    channel = guild.get_channel(config.room)
    role = validate_role(guild.get_role(config.quarantine_role))
    if role.id in (*config.staff_roles, *config.trusted_roles, *BUILTIN_STAFF_ROLE_IDS):
        raise Problem.from_key("quarantine.err.role_conflict")
    if not isinstance(channel, discord.TextChannel) or channel.is_news():
        raise Problem.from_key("quarantine.err.room_type")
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
    for key in dict.fromkeys((*config.staff_roles, *BUILTIN_STAFF_ROLE_IDS)):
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
                    "Cấu hình phòng thẩm vấn",
                    channel.edit(
                        overwrites=overwrites, reason="Cấu hình phòng cách ly Moonys"
                    ),
                )


class Quarantine(MoonCog):
    @hybrid()
    @app_commands.describe(
        member="Thành viên cần đưa vào phòng cách ly",
        reason="Lý do mở vụ việc cách ly (tùy chọn)",
    )
    async def quarantine(
        self,
        ctx: commands.Context,
        member: discord.Member,
        *,
        reason: str = "",
    ) -> None:
        """Cách ly thành viên và lưu vai trò để có thể trả lại."""
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        actor = member_of(ctx)
        owner = await check_guild_owner(self.bot, guild, actor)
        if not (staff(actor, config) or owner):
            raise Problem.from_key("quarantine.err.staff_only")
        check_target(member, None if owner else actor)
        await acknowledge(ctx, True)
        reason = reason.strip()[:512] or t(lang, "guard.quarantine.default_reason")
        await self.isolate(member, reason)
        title = t(lang, "quarantine.opened_title")
        body = t(lang, "guard.quarantine.opened", id=member.id, reason=reason)
        await log_event(guild, config.logs, title, body, Tone.WARN, lang=lang)
        await respond(ctx, title, body, Tone.WARN, private=True, lang=lang)

    @hybrid(name="unquarantine")
    async def unquarantine(
        self,
        ctx: commands.Context,
        member: discord.Member,
    ) -> None:
        """Gỡ cách ly và trả các vai trò đã lưu của thành viên."""
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        actor = member_of(ctx)
        owner = await check_guild_owner(self.bot, guild, actor)
        if not (staff(actor, config) or owner):
            raise Problem.from_key("quarantine.err.staff_only")
        check_target(member, None if owner else actor)
        await acknowledge(ctx, True)
        async with self.bot.locks.for_key(("case", guild.id, member.id)):
            snapshot = await self.bot.db.find(QuarantineSnapshot, guild.id, member.id)
            if snapshot is None:
                raise Problem.from_key("guard.quarantine.none")
            if snapshot.phase not in ("opening", "open", "restore", "archive-restore"):
                raise Problem.from_key("quarantine.err.different_pending")
            if snapshot.phase != "archive-restore":
                snapshot.phase = "restore"
                snapshot.decided_by = actor.id
                await self.bot.db.save(snapshot)
            if snapshot.full_isolation:
                await self.release(member, snapshot)
            else:
                await self.finish(guild, snapshot, config)
        await log_event(
            guild,
            config.logs,
            t(config.language, "quarantine.closed_title"),
            t(config.language, "quarantine.closed_body", user_id=member.id),
            Tone.SUCCESS,
            lang=config.language,
        )
        await respond(
            ctx,
            t(config.language, "quarantine.closed_title"),
            t(config.language, "quarantine.closed_body", user_id=member.id),
            Tone.SUCCESS,
            private=True,
            lang=config.language,
        )

    async def isolation_role(self, guild: discord.Guild) -> discord.Role:
        async with self.bot.locks.for_key(("setup", guild.id)):
            config = await self.bot.db.config(guild.id)
            role = guild.get_role(config.quarantine_role)
            if config.quarantine_role and role is None:
                roles = await api("Đọc các vai trò", guild.fetch_roles())
                role = discord.utils.get(roles, id=config.quarantine_role)
            if role is None:
                role = await api(
                    "Tạo vai trò Quarantine",
                    guild.create_role(
                        name="Quarantine",
                        permissions=discord.Permissions.none(),
                        reason="Moonys Quarantine",
                    ),
                )
                await self.bot.db.configure(guild.id, quarantine_role=role.id)
            if role.id in (*config.staff_roles, *config.trusted_roles):
                raise Problem.from_key("quarantine.err.role_conflict")
            return validate_role(role)

    async def isolate(self, member: discord.Member, reason: str) -> None:
        guild = member.guild
        async with self.bot.locks.for_key(("case", guild.id, member.id)):
            config = await self.bot.db.config(guild.id)
            member = await api("Đọc vai trò hiện tại", guild.fetch_member(member.id))
            if member.bot or is_trusted_system_actor(self.bot, guild, member, config):
                raise Problem.from_key("guard.quarantine.protected")
            check_target(member)
            if any(
                role.permissions.administrator
                for role in member.roles
                if not role.is_assignable()
            ):
                raise Problem.from_key("guard.quarantine.unmanageable")
            snapshot = await self.bot.db.find(QuarantineSnapshot, guild.id, member.id)
            if snapshot is not None and not snapshot.full_isolation:
                raise Problem.from_key("guard.quarantine.legacy_case")
            if snapshot is not None and snapshot.phase not in ("opening", "open"):
                raise Problem.from_key("quarantine.err.pending")
            role = (
                validate_role(guild.get_role(snapshot.quarantine_role))
                if snapshot and guild.get_role(snapshot.quarantine_role)
                else await self.isolation_role(guild)
            )
            if snapshot is None:
                snapshot = QuarantineSnapshot(
                    guild.id,
                    member.id,
                    roles=[item.id for item in assignable(member) if item != role],
                    quarantine_role=role.id,
                    reason=reason[:512],
                    full_isolation=True,
                )
            else:
                snapshot.quarantine_role = role.id
            await self.bot.db.save(snapshot)
            async with self.bot.locks.for_key(("panic", guild.id)):
                channels = [
                    channel
                    for channel in await safe_guild_channels(guild, self.bot)
                    if isinstance(channel, discord.abc.GuildChannel)
                    and not channel.permissions_synced
                ]
                await self.block_channels(member, snapshot, channels)
                if assignable(member) != [role]:
                    await replace_roles(member, [role], snapshot.reason)
            snapshot.phase = "open"
            await self.bot.db.save(snapshot)

    async def block_channels(
        self,
        member: discord.Member,
        snapshot: QuarantineSnapshot,
        channels: list[discord.abc.GuildChannel],
    ) -> None:
        changes: list[tuple[discord.abc.GuildChannel, discord.PermissionOverwrite]] = []
        for channel in channels:
            overwrite = channel.overwrites_for(member)
            if overwrite.view_channel is False:
                continue
            snapshot.member_views.setdefault(str(channel.id), overwrite.view_channel)
            overwrite.update(view_channel=False)
            changes.append((channel, overwrite))
        if changes:
            await self.bot.db.save(snapshot)
        for channel, overwrite in changes:
            await api(
                "Ẩn kênh đối với thành viên đang cách ly",
                channel.set_permissions(
                    member,
                    overwrite=overwrite,
                    reason="Moonys Quarantine",
                ),
            )

    async def release(
        self, member: discord.Member, snapshot: QuarantineSnapshot
    ) -> None:
        guild = member.guild
        async with self.bot.locks.for_key(("panic", guild.id)):
            current = await api("Đọc vai trò hiện tại", guild.fetch_member(member.id))
            check_target(current)
            saved = [role for uid in snapshot.roles if (role := guild.get_role(uid))]
            if any(not role.is_assignable() for role in saved):
                raise Problem.from_key("quarantine.err.role_hierarchy")
            roles = {
                role
                for role in (*assignable(current), *saved)
                if role.id != snapshot.quarantine_role
            }
            # A failed channel restore retains the persisted snapshot and can be tried again.
            await replace_roles(current, list(roles), "Moonys Unquarantine")
            for channel_id, original in snapshot.member_views.items():
                channel = guild.get_channel(int(channel_id))
                if channel is None:
                    continue
                overwrite = channel.overwrites_for(current)
                if overwrite.view_channel == original:
                    continue
                overwrite.update(view_channel=original)
                await api(
                    "Khôi phục quyền xem kênh",
                    channel.set_permissions(
                        current,
                        overwrite=None if overwrite.is_empty() else overwrite,
                        reason="Moonys Unquarantine",
                    ),
                )
            await self.bot.db.delete(snapshot)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        if guild.id != ALLOWED_GUILD_ID or channel.permissions_synced:
            return
        for row in await self.bot.db.ranked(QuarantineSnapshot, guild.id, None):
            if not row.get("full_isolation"):
                continue
            member = guild.get_member(row["id"])
            if member is None:
                continue
            async with self.bot.locks.for_key(("case", guild.id, member.id)):
                snapshot = await self.bot.db.find(
                    QuarantineSnapshot, guild.id, member.id
                )
                if snapshot is None or snapshot.phase not in ("opening", "open"):
                    continue
                async with self.bot.locks.for_key(("panic", guild.id)):
                    try:
                        await self.block_channels(member, snapshot, [channel])
                    except Problem as exc:
                        log.warning("Quarantine channel %s: %s", channel.id, exc)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != ALLOWED_GUILD_ID or member.bot:
            return
        snapshot = await self.bot.db.find(
            QuarantineSnapshot, member.guild.id, member.id
        )
        if (
            snapshot
            and snapshot.full_isolation
            and snapshot.phase in ("opening", "open")
        ):
            try:
                await self.isolate(member, snapshot.reason)
            except Problem as exc:
                log.warning("Quarantine rejoin %s: %s", member.id, exc)

    async def open_case(self, member: discord.Member, reason: str) -> int:
        guild = member.guild
        async with self.bot.locks.for_key(("case", guild.id, member.id)):
            config = await self.bot.db.config(guild.id)
            lang = config.language
            case = await self.bot.db.find(Case, guild.id, member.id)
            if case and case.full_isolation:
                raise Problem.from_key("guard.quarantine.legacy_case")
            if case and case.phase not in ("opening", "open"):
                raise Problem.from_key("quarantine.err.pending")
            if (
                member.bot
                or member.id in system_bot_ids(self.bot, guild)
                or staff(member, config)
                or is_trusted_system_actor(self.bot, guild, member, config)
            ):
                raise Problem.from_key("quarantine.err.human_only")
            check_target(member)
            room_id = case.room if case else config.room
            role_id = case.quarantine_role if case else config.quarantine_role
            config.room, config.quarantine_role = room_id, role_id
            await configure_room(self.bot, guild, config)
            room = guild.get_channel(room_id)
            role = validate_role(guild.get_role(role_id))
            if not isinstance(room, discord.TextChannel):
                raise Problem.from_key("quarantine.err.room_missing")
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
                await replace_roles(member, [role], f"Cách ly: {case.reason}")
            thread = None
            if case.thread:
                try:
                    thread = await api(
                        "Tải phòng thẩm vấn", guild.fetch_channel(case.thread)
                    )
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
            if thread is None:
                thread = await api(
                    "Tạo phòng thẩm vấn riêng tư",
                    room.create_thread(
                        name=f"tham-van-{member.name}"[:100],
                        type=discord.ChannelType.private_thread,
                        invitable=False,
                        reason="Cách ly Moonys",
                    ),
                )
                case.thread = thread.id
                case.panel = 0
                await self.bot.db.save(case)
            if not isinstance(thread, discord.Thread):
                raise Problem.from_key("quarantine.err.not_thread")
            if thread.archived:
                await api(
                    "Mở lại phòng thẩm vấn",
                    thread.edit(archived=False, reason="Tiếp tục vụ việc"),
                )
            await api("Mời thành viên bị cách ly", thread.add_user(member))
            for moderator in await members(guild):
                if not moderator.bot and any(
                    r.id in config.staff_roles or r.id in BUILTIN_STAFF_ROLE_IDS
                    for r in moderator.roles
                ):
                    await api(
                        "Mời Staff vào phòng thẩm vấn", thread.add_user(moderator)
                    )
            if case.panel:
                try:
                    await api(
                        "Tìm bảng điều khiển vụ việc", thread.fetch_message(case.panel)
                    )
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
                    case.panel = 0
            if not case.panel:
                dossier_view = incident_v2_view(
                    t(lang, "quarantine.panel_title"),
                    t(
                        lang,
                        "quarantine.panel_body",
                        member=member.mention,
                        reason=case.reason,
                    ),
                    guild.id,
                    member.id,
                    thread.id,
                    "restore",
                    "ban",
                    emoji="🔒",
                    thumbnail_url=user_avatar_url(member),
                    accent_color=V2Palette.DANGER,
                    brand=guild.name,
                    lang=lang,
                )
                panel = await api("Gửi hồ sơ vụ việc", thread.send(view=dossier_view))
                case.panel = panel.id
            case.phase = "open"
            await self.bot.db.save(case)
            await log_event(
                guild,
                config.logs,
                t(lang, "quarantine.opened_title"),
                f"{member.mention} • {thread.mention}\n{case.reason}",
                Tone.WARN,
                lang=lang,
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
        lang = config.language
        if not isinstance(interaction.user, discord.Member) or not (
            staff(interaction.user, config)
            or await is_owner_equivalent(self.bot, guild, interaction.user)
        ):
            raise Problem.from_key("quarantine.err.staff_decide")
        async with self.bot.locks.for_key(("case", guild.id, button.subject)):
            case = await self.bot.db.find(Case, guild.id, button.subject)
            if (
                not case
                or case.thread != interaction.channel_id
                or case.thread != button.incident
            ):
                raise Problem.from_key("quarantine.err.stale")
            if case.phase not in ("open", button.action, f"archive-{button.action}"):
                raise Problem.from_key("quarantine.err.different_pending")
            if not case.phase.startswith("archive-"):
                member = guild.get_member(case.id)
                if not member:
                    try:
                        member = await api(
                            "Tải thông tin thành viên vụ việc",
                            guild.fetch_member(case.id),
                        )
                    except Problem as exc:
                        if (
                            not isinstance(exc.__cause__, discord.NotFound)
                            or button.action != "ban"
                        ):
                            raise
                if member:
                    check_target(
                        member,
                        None
                        if await is_owner_equivalent(self.bot, guild, interaction.user)
                        else interaction.user,
                    )
                case.phase = button.action
                case.decided_by = interaction.user.id
                await self.bot.db.save(case)
            await self.finish(guild, case, config)
        await respond(
            interaction,
            t(lang, "quarantine.closed_title"),
            t(lang, "quarantine.closed_body", user_id=case.id),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def finish(
        self, guild: discord.Guild, case: Case, config: GuildConfig
    ) -> None:
        lang = config.language
        action = case.phase.removeprefix("archive-")
        if case.phase == "ban":
            await api(
                "Ban đối tượng xác nhận scam",
                guild.ban(
                    discord.Object(case.id),
                    reason=f"Vụ việc {case.thread}: {case.reason}"[:512],
                ),
            )
        elif case.phase == "restore":
            member = await api("Tải thành viên bị cách ly", guild.fetch_member(case.id))
            check_target(member)
            roles = [r for key in case.roles if (r := guild.get_role(key))]
            if any(not r.is_assignable() for r in roles):
                raise Problem.from_key("quarantine.err.role_hierarchy")
            await replace_roles(member, roles, f"Minh oan trong vụ việc {case.thread}")
        if not case.phase.startswith("archive-"):
            case.phase = f"archive-{action}"
            await self.bot.db.save(case)
        await log_event(
            guild,
            config.logs,
            t(lang, "quarantine.decision_title"),
            t(
                lang,
                "quarantine.decision_body",
                action=t(lang, f"quarantine.action.{action}"),
                user_id=case.id,
                staff_id=case.decided_by,
                thread_id=case.thread,
                reason=case.reason,
            ),
            Tone.SUCCESS if action == "restore" else Tone.DANGER,
            lang=lang,
        )
        try:
            thread = await api("Tải thread vụ việc", guild.fetch_channel(case.thread))
            if isinstance(thread, discord.Thread):
                if action == "restore":
                    try:
                        if thread.archived:
                            await api(
                                "Mở lại vụ việc để đóng", thread.edit(archived=False)
                            )
                        await api(
                            "Gỡ thành viên khỏi phòng thẩm vấn",
                            thread.remove_user(discord.Object(case.id)),
                        )
                    except Problem as exc:
                        if not isinstance(exc.__cause__, discord.NotFound):
                            raise
                await api(
                    "Khóa & lưu trữ thread vụ việc",
                    thread.edit(
                        locked=True, archived=True, reason=f"Đóng vụ việc: {action}"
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
                if case.full_isolation:
                    continue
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
