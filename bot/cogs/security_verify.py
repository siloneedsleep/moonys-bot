from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from time import monotonic
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import (
    GuildConfig,
    LockdownSnapshot,
    SecurityBlacklist,
    VerifiedMemberToken,
)
from bot.ui.security_verify import (
    EXEMPT_CHANNEL_TYPES,
    EXEMPT_SELECT_PLACEHOLDER,
    ROLE_SELECT_PLACEHOLDER,
    PullView,
    SecurityConfirmButton,
    SecurityExemptChannelSelect,
    SecurityRoleSelect,
    SecurityStartView,
    SecurityWhitelistClearButton,
    SecurityWhitelistSyncButton,
    SecurityWhitelistView,
    VerifyView,
    format_exempt_targets,
    is_category_target,
)
from bot.utils.checks import guild_of, is_guild_owner
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    attempt,
    log_event,
    respond,
    safe_guild_channels,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.security_helpers import (
    assignable,
    can_assign_security_member_role,
    is_trusted_system_actor,
    members,
    system_bot_ids,
    trusted_owner_ids,
)
from bot.web.oauth_server import OAuthError

if TYPE_CHECKING:
    from bot.security_bot import MoonysSecurityBot

__all__ = [
    "EXEMPT_CHANNEL_TYPES",
    "EXEMPT_SELECT_PLACEHOLDER",
    "ROLE_SELECT_PLACEHOLDER",
    "PullView",
    "SecurityConfirmButton",
    "SecurityExemptChannelSelect",
    "SecurityRoleSelect",
    "SecurityStartView",
    "SecurityVerify",
    "SecurityWhitelistClearButton",
    "SecurityWhitelistSyncButton",
    "SecurityWhitelistView",
    "VerifyView",
    "exempt_overwrites",
    "format_exempt_targets",
    "locked_overwrites",
    "resolve_exempt_channel_ids",
]

log = logging.getLogger(__name__)
VERIFY_NAME = "✅・xác-minh"
VERIFY_TOPIC = "Kênh xác minh thành viên do Moonys Security quản lý."
LOG_TOPIC = "Nhật ký xác minh thành viên do Moonys Security quản lý."
START_REASON = "Moonys Security: kích hoạt xác minh"
WHITELIST_SYNC_REASON = "Moonys Security: đồng bộ danh sách miễn trừ khóa"
ROLE_REASON = "Moonys Security: thành viên chưa xác minh"
PIN_MESSAGES = 1 << 51  # Discord's flag predates its discord.py 2.7 binding.
READ_ONLY = discord.PermissionOverwrite(
    view_channel=True,
    read_message_history=True,
    send_messages=False,
    send_messages_in_threads=False,
    add_reactions=False,
    create_public_threads=False,
    create_private_threads=False,
)


def _clone_overwrites(
    channel: discord.abc.GuildChannel,
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    return {
        target: discord.PermissionOverwrite.from_pair(*overwrite.pair())
        for target, overwrite in channel.overwrites.items()
    }


def resolve_exempt_channel_ids(
    channels: Sequence[discord.abc.GuildChannel],
    configured_exempt_ids: Sequence[int],
    *,
    verify_channel_id: int | None = None,
) -> set[int]:
    exempt_ids: set[int] = {int(cid) for cid in configured_exempt_ids if int(cid) > 0}
    if verify_channel_id is not None and verify_channel_id > 0:
        exempt_ids.add(int(verify_channel_id))
    exempt_category_ids: set[int] = set()
    for channel in channels:
        if channel.id in exempt_ids and is_category_target(channel):
            exempt_category_ids.add(channel.id)
            for child in getattr(channel, "channels", ()):
                child_id = getattr(child, "id", None)
                if isinstance(child_id, int) and child_id > 0:
                    exempt_ids.add(child_id)
    if exempt_category_ids:
        for channel in channels:
            cat_id = getattr(channel, "category_id", None)
            if not isinstance(cat_id, int):
                cat = getattr(channel, "category", None)
                cat_id = getattr(cat, "id", None)
            if isinstance(cat_id, int) and cat_id in exempt_category_ids:
                exempt_ids.add(channel.id)
    return exempt_ids


def exempt_overwrites(
    channel: discord.abc.GuildChannel,
    *,
    reopen_locked: bool = False,
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    guild = channel.guild
    overwrites = _clone_overwrites(channel)
    default_overwrite = overwrites.get(guild.default_role)
    current_view = (
        default_overwrite.view_channel if default_overwrite is not None else None
    )
    if current_view is None or (reopen_locked and current_view is False):
        overwrites.setdefault(guild.default_role, discord.PermissionOverwrite()).update(
            view_channel=True
        )
    return overwrites


def locked_overwrites(
    channel: discord.abc.GuildChannel, role: discord.Role, bots: list[discord.Member]
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    guild = channel.guild
    overwrites = _clone_overwrites(channel)
    public = channel.permissions_for(guild.default_role).view_channel
    if not public and not channel.permissions_for(role).view_channel:
        return overwrites

    # Keep existing bot access while removing alternate human entry to Member channels.
    for target, overwrite in list(overwrites.items()):
        if target == role or not overwrite.view_channel:
            continue
        if isinstance(target, discord.Role) and target.is_bot_managed():
            continue
        if isinstance(target, discord.Member) and target.bot:
            continue
        overwrite.update(view_channel=None)
        if overwrite.is_empty():
            del overwrites[target]

    for member in bots:
        if (
            not member.guild_permissions.administrator
            and channel.permissions_for(member).view_channel
        ):
            target = next(
                (
                    item
                    for item in member.roles
                    if item.tags and item.tags.bot_id == member.id
                ),
                member,
            )
            overwrites.setdefault(target, discord.PermissionOverwrite()).update(
                view_channel=True
            )

    overwrites.setdefault(guild.default_role, discord.PermissionOverwrite()).update(
        view_channel=False
    )
    member_overwrite = overwrites.setdefault(role, discord.PermissionOverwrite())
    if member_overwrite.view_channel is None:
        member_overwrite.update(view_channel=True)
    return overwrites


class SecurityVerify(commands.Cog):
    blacklist = app_commands.Group(
        name="security-blacklist",
        description="Quản lý danh sách chặn của Moonys Security",
        guild_only=True,
    )

    def __init__(self, bot: MoonysSecurityBot) -> None:
        self.bot = bot
        self.verify_view = VerifyView(self)

    async def cog_load(self) -> None:
        self.bot.add_view(self.verify_view)
        self.resume_setup.start()

    async def cog_unload(self) -> None:
        self.resume_setup.cancel()
        self.verify_view.stop()

    async def member_role(
        self, guild: discord.Guild, role_id: int | None
    ) -> discord.Role:
        role = guild.get_role(role_id) if role_id else None
        if (
            guild.me is None
            or role is None
            or role.is_default()
            or role.managed
            or role.is_bot_managed()
            or not role.is_assignable()
        ):
            raise Problem(
                "Hãy chọn vai trò Member thông thường nằm dưới vai trò Moonys Security."
            )
        top_role = getattr(guild.me, "top_role", None)
        role_pos = getattr(role, "position", None)
        top_pos = getattr(top_role, "position", None)
        if top_role is not None and (
            role == top_role
            or (
                isinstance(role_pos, int)
                and isinstance(top_pos, int)
                and role_pos >= top_pos
            )
        ):
            raise Problem(
                "Hãy chọn vai trò Member thông thường nằm dưới vai trò Moonys Security."
            )
        config = await self.bot.db.config(guild.id)
        if not can_assign_security_member_role(role, config):
            raise Problem(
                "Vai trò Member dùng để xác minh phải là vai trò không có quyền quản trị."
            )
        return role

    @is_guild_owner()
    @app_commands.command(
        name="start", description="Thiết lập xác minh thành viên cho máy chủ"
    )
    @app_commands.guild_only()
    async def start(self, interaction: discord.Interaction) -> None:
        config = await self.bot.db.config(guild_of(interaction).id)
        if config.security_initialized:
            await self.already_initialized(interaction)
            return
        await api(
            "Mở thiết lập xác minh",
            interaction.response.send_message(
                view=SecurityStartView(self, interaction.user.id),
                ephemeral=True,
            ),
        )

    @staticmethod
    async def already_initialized(interaction: discord.Interaction) -> None:
        await respond(
            interaction,
            "Đã kích hoạt Moonys Security",
            "Lệnh `/start` chỉ được thực hiện một lần cho mỗi máy chủ.",
            Tone.WARN,
            private=True,
            lang="vi",
        )

    async def activate(
        self,
        interaction: discord.Interaction,
        view: SecurityStartView,
        role_id: int,
        exempt_channel_ids: Sequence[int] = (),
    ) -> None:
        guild = guild_of(interaction)
        clean_exempt_ids = list(
            dict.fromkeys(int(cid) for cid in exempt_channel_ids if int(cid) > 0)
        )
        await api("Xác nhận kích hoạt", interaction.response.defer())
        lock = self.bot.locks.for_key(("security_setup", guild.id))
        if lock.locked():
            await self.already_initialized(interaction)
            return
        async with lock, self.bot.locks.for_key(("panic", guild.id)):
            if (await self.bot.db.config(guild.id)).security_initialized:
                await self.already_initialized(interaction)
                return
            role = await self.member_role(guild, role_id)
            await self.preflight(guild, role, clean_exempt_ids)
            if not await self.bot.oauth.public_ready():
                raise Problem(
                    "Callback OAuth2 chưa truy cập được qua HTTPS. Hãy kiểm tra trang `/health` rồi thử lại."
                )
            if not await self.bot.db.claim_security_setup(
                guild.id, role.id, clean_exempt_ids
            ):
                await self.already_initialized(interaction)
                return
            view.stop()
            await attempt("Đóng bảng thiết lập", interaction.delete_original_response())
            await respond(
                interaction,
                "Đang kích hoạt Moonys Security",
                "Bot đang cập nhật quyền kênh và vai trò. Dùng `/security-stats` để xem trạng thái.",
                private=True,
                lang="vi",
            )
            try:
                verification = await self.finish_setup(guild, role)
            except Problem as exc:
                log.warning("Moonys Security setup pending guild=%s: %s", guild.id, exc)
                if not interaction.is_expired():
                    await respond(
                        interaction,
                        "Đang hoàn tất kích hoạt",
                        f"{exc.render('vi')}\nBot sẽ tự thử lại các bước còn dở. "
                        "Hãy kiểm tra quyền kênh và vị trí vai trò Moonys Security.",
                        Tone.WARN,
                        private=True,
                        lang="vi",
                    )
                return
            if not interaction.is_expired():
                exempt_summary = format_exempt_targets(
                    guild,
                    clean_exempt_ids,
                    getattr(view, "channel_cache", None),
                )
                await respond(
                    interaction,
                    "Đã kích hoạt Moonys Security",
                    f"Thành viên xác minh tại {verification.mention} (`#{VERIFY_NAME}`) để nhận {role.mention}.\n"
                    f"**Kênh xác minh:** {verification.mention}\n"
                    f"**Danh mục / Kênh miễn trừ khóa ({len(clean_exempt_ids)}):** {exempt_summary}",
                    Tone.SUCCESS,
                    private=True,
                    lang="vi",
                )

    async def preflight(
        self,
        guild: discord.Guild,
        role: discord.Role,
        exempt_channel_ids: Sequence[int] = (),
    ) -> None:
        if await self.bot.db.find(LockdownSnapshot, guild.id):
            raise Problem(
                "Hãy chạy `/panic off` trên Moonys BOT trước khi bật xác minh."
            )
        me = guild.me
        permissions = me.guild_permissions if me else discord.Permissions.none()
        required = discord.Permissions(
            manage_channels=True,
            manage_roles=True,
            create_instant_invite=True,
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            embed_links=True,
            send_messages_in_threads=True,
            add_reactions=True,
            create_public_threads=True,
            create_private_threads=True,
        )
        if not permissions.administrator:
            missing = [
                name
                for name, enabled in required
                if enabled and not getattr(permissions, name)
            ]
            if not permissions.value & PIN_MESSAGES:
                missing.append("pin_messages")
            if missing:
                raise Problem(
                    f"Moonys Security còn thiếu các quyền sau trong máy chủ: `{', '.join(missing)}`."
                )
        bots = [member for member in await members(guild) if member.bot]
        channels = await safe_guild_channels(guild, self.bot)
        exempt_ids = resolve_exempt_channel_ids(channels, exempt_channel_ids)
        for channel in channels:
            after = (
                exempt_overwrites(channel)
                if channel.id in exempt_ids
                else locked_overwrites(channel, role, bots)
            )
            if after == channel.overwrites:
                continue
            access = channel.permissions_for(me) if me else discord.Permissions.none()
            if not (access.manage_roles and access.manage_channels):
                raise Problem(f"Bot thiếu quyền chỉnh sửa quyền tại <#{channel.id}>.")
            if len(after) > 100:
                raise Problem(
                    f"Kênh <#{channel.id}> đã gần chạm giới hạn ghi đè quyền của Discord."
                )

    @tasks.loop(seconds=90)
    async def resume_setup(self) -> None:
        for guild in self.bot.guilds:
            lock = self.bot.locks.for_key(("security_setup", guild.id))
            if lock.locked():
                continue
            async with lock, self.bot.locks.for_key(("panic", guild.id)):
                config = await self.bot.db.config(guild.id)
                if (
                    not config.security_initialized
                    or config.security_verify_channel_id is not None
                ):
                    continue
                try:
                    if not await self.bot.oauth.public_ready():
                        continue
                    role = await self.member_role(guild, config.security_member_role_id)
                    await self.preflight(
                        guild, role, config.security_exempt_channel_ids
                    )
                    await self.finish_setup(guild, role)
                except Problem as exc:
                    log.warning(
                        "Moonys Security setup pending guild=%s: %s", guild.id, exc
                    )
                except Exception:
                    log.exception("Moonys Security setup pending guild=%s", guild.id)

    @resume_setup.before_loop
    async def wait_for_setup_connection(self) -> None:
        await self.bot.wait_until_ready()

    async def finish_setup(
        self, guild: discord.Guild, role: discord.Role
    ) -> discord.TextChannel:
        me = guild.me
        if me is None:
            raise Problem(
                "Moonys Security chưa tải xong máy chủ. Hãy đợi bot kết nối lại."
            )
        channels = await safe_guild_channels(guild, self.bot)
        config = await self.bot.db.config(guild.id)
        verification = next(
            (
                c
                for c in channels
                if isinstance(c, discord.TextChannel)
                and c.topic == VERIFY_TOPIC
                and c.name == VERIFY_NAME
            ),
            None,
        )
        if verification is None:
            verification = await api(
                "Tạo kênh xác minh",
                guild.create_text_channel(
                    VERIFY_NAME,
                    topic=VERIFY_TOPIC,
                    position=0,
                    reason=START_REASON,
                    overwrites={
                        guild.default_role: READ_ONLY,
                        me: discord.PermissionOverwrite(
                            view_channel=True, send_messages=True
                        ),
                    },
                ),
            )
        logs = next(
            (
                c
                for c in channels
                if isinstance(c, discord.TextChannel)
                and (c.id == config.security_log_channel_id or c.topic == LOG_TOPIC)
            ),
            None,
        )
        if logs is None:
            logs = await api(
                "Tạo kênh nhật ký bảo mật",
                guild.create_text_channel(
                    "nhat-ky-xac-minh",
                    topic=LOG_TOPIC,
                    reason=START_REASON,
                    overwrites={
                        guild.default_role: discord.PermissionOverwrite(
                            view_channel=False
                        ),
                        me: discord.PermissionOverwrite(
                            view_channel=True, send_messages=True
                        ),
                    },
                ),
            )
        await self.bot.db.configure(guild.id, security_log_channel_id=logs.id)

        guild_members = await members(guild)
        bots = [member for member in guild_members if member.bot]
        exempt_ids = resolve_exempt_channel_ids(
            channels,
            config.security_exempt_channel_ids,
            verify_channel_id=verification.id,
        )
        for channel in sorted(
            channels, key=lambda item: not isinstance(item, discord.CategoryChannel)
        ):
            if channel.id in (verification.id, logs.id):
                continue
            after = (
                exempt_overwrites(channel)
                if channel.id in exempt_ids
                else locked_overwrites(channel, role, bots)
            )
            if after != channel.overwrites:
                await api(
                    f"Cập nhật quyền kênh <#{channel.id}>",
                    channel.edit(
                        overwrites=after,
                        reason=START_REASON,
                    ),
                )
                await asyncio.sleep(0.25)
        for member in guild_members:
            if not member.bot and member.id != guild.owner_id and role in member.roles:
                await api(
                    f"Gỡ vai trò Member khỏi {member.id}",
                    member.remove_roles(
                        role,
                        reason=START_REASON,
                    ),
                )
                await asyncio.sleep(0.35)

        panel = None
        async for message in verification.history(limit=25):
            if message.author.id == me.id and any(
                getattr(item, "custom_id", None) == "moonys_sec:verify_btn"
                for row in message.components
                for item in getattr(row, "children", ())
            ):
                panel = message
                break
        if panel is None:
            embed = EmbedFactory.build(
                "🛡️ Xác minh với Moonys Security",
                "Xác minh giúp bảo vệ máy chủ trước các đợt raid và giúp khôi phục "
                "thành viên đã cấp phép nếu cộng đồng cần chuyển máy chủ.\n\n"
                "Bấm **Xác minh ngay** để xem các quyền Discord sẽ yêu cầu và nhận vai trò Member.",
            )
            if guild.icon:
                embed.set_thumbnail(url=guild.icon.url)
            panel = await api(
                "Đăng bảng xác minh",
                verification.send(embed=embed, view=VerifyView(self)),
            )
        if not panel.pinned:
            await api("Ghim bảng xác minh", panel.pin(reason=START_REASON))
        await self.bot.db.configure(
            guild.id, security_verify_channel_id=verification.id
        )
        return verification

    async def verify(self, interaction: discord.Interaction) -> None:
        guild = guild_of(interaction)
        config = await self.bot.db.config(guild.id)
        if (
            not config.security_initialized
            or config.security_verify_channel_id != interaction.channel_id
        ):
            raise Problem(
                "Bảng xác minh chưa sẵn sàng. Hãy mở bảng trong kênh xác minh của máy chủ."
            )
        if await self.bot.db.security_blacklist_entry(interaction.user.id) is not None:
            raise Problem("Tài khoản của bạn đang nằm trong danh sách chặn xác minh.")
        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label="Xác minh với Moonys Security",
                emoji="🔗",
                url=self.bot.oauth.authorization_url(guild.id, interaction.user.id),
            )
        )
        await respond(
            interaction,
            "Xác minh tài khoản Discord",
            self.bot.oauth.restore_consent_text(guild),
            private=True,
            lang="vi",
            view=view,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if (
            member.bot
            or member.id == guild.owner_id
            or is_trusted_system_actor(self.bot, guild, member.id)
        ):
            return
        config = await self.bot.db.config(guild.id)
        if not config.security_initialized:
            return
        if await self.enforce_member(member):
            return
        await asyncio.sleep(1.5)
        try:
            latest = await guild.fetch_member(member.id)
        except discord.NotFound:
            return
        except discord.HTTPException:
            log.warning(
                "Moonys Security could not reload member %s in guild %s",
                member.id,
                guild.id,
            )
            return
        await self.enforce_member(latest)

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.pending and not after.pending:
            await self.on_member_join(after)

    async def enforce_member(self, member: discord.Member) -> bool:
        guild = member.guild
        if (
            member.pending
            or member.bot
            or member.id == guild.owner_id
            or member.id in system_bot_ids(self.bot, guild)
        ):
            return True
        async with self.bot.locks.for_key(("security_member", guild.id, member.id)):
            config = await self.bot.db.config(guild.id)
            verified = bool(
                config.security_verify_channel_id
            ) and await self.bot.oauth.has_valid_verification(guild.id, member.id)
            if verified:
                role = guild.get_role(config.security_member_role_id or 0)
                if guild.me and role and can_assign_security_member_role(role, config):
                    try:
                        current = await guild.fetch_member(member.id)
                    except discord.HTTPException:
                        return False
                    if current.pending or role in current.roles:
                        return True
                    return await attempt(
                        "Gán lại vai trò đã xác minh",
                        current.add_roles(
                            role,
                            reason="Moonys Security: thành viên đã xác minh quay lại",
                        ),
                    )
                return False
            roles = assignable(member) if guild.me else []
            if roles:
                await attempt(
                    "Gỡ vai trò chưa xác minh",
                    member.remove_roles(*roles, reason=ROLE_REASON),
                )
            return False

    @is_guild_owner()
    @app_commands.command(
        name="pull", description="Khôi phục thành viên đã cấp phép vào máy chủ"
    )
    @app_commands.guild_only()
    @app_commands.describe(limit="Số tài khoản tối đa cần khôi phục")
    async def pull(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1] | None = None,
    ) -> None:
        guild = guild_of(interaction)
        lock = self.bot.locks.for_key(("security_pull", guild.id))
        if lock.locked():
            raise Problem("Đang có một lượt khôi phục thành viên cho máy chủ này.")
        async with lock:
            await acknowledge(interaction, private=True)
            config = await self.bot.db.config(guild.id)
            if not config.security_initialized or not config.security_verify_channel_id:
                raise Problem("Hãy hoàn tất kích hoạt `/start` trước khi chạy `/pull`.")
            role = await self.member_role(guild, config.security_member_role_id)
            if guild.me is None or not guild.me.guild_permissions.create_instant_invite:
                raise Problem(
                    "Moonys Security cần quyền Tạo lời mời để khôi phục thành viên."
                )
            active_members = {
                member.id
                for member in await members(guild)
                if role in member.roles or member.pending
            }
            candidates = await self.bot.db.list_verified_members(
                destination_guild_id=guild.id,
                limit=limit + len(active_members) if limit is not None else None,
            )
            records = [
                record for record in candidates if record.user_id not in active_members
            ][:limit]
            if not records:
                await respond(
                    interaction,
                    "Khôi phục thành viên",
                    "Các tài khoản đã cấp phép đều đã có vai trò Member, hoặc chưa có tài khoản nào đủ điều kiện.",
                    private=True,
                    lang="vi",
                )
                return
            await self.restore_with_progress(
                interaction, guild, role, records, config.security_log_channel_id
            )

    async def restore_with_progress(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        role: discord.Role,
        records: list[VerifiedMemberToken],
        log_channel_id: int | None,
    ) -> None:
        view = PullView(self, interaction.user.id)
        total = len(records)
        completed = skipped = failed = 0
        status = EmbedFactory.build(
            "Đang khôi phục thành viên", f"Đã xử lý **0/{total}** tài khoản."
        )
        channel = guild.get_channel(log_channel_id or 0)
        actor = guild.get_member(interaction.user.id)
        destination = interaction.channel
        if (
            channel is not None
            and actor is not None
            and channel.permissions_for(actor).view_channel
        ):
            destination = channel
        progress: discord.Message | None = None
        if isinstance(destination, discord.abc.Messageable):
            try:
                progress = await api(
                    "Đăng tiến độ khôi phục", destination.send(embed=status, view=view)
                )
            except Problem as exc:
                log.info("Moonys Security progress channel guild=%s: %s", guild.id, exc)
        if progress is not None:
            await attempt(
                "Gửi liên kết tiến độ",
                interaction.edit_original_response(
                    embed=EmbedFactory.build(
                        "Đang khôi phục thành viên",
                        f"[Xem tiến độ và dừng lượt khôi phục]({progress.jump_url}).",
                    ),
                ),
            )
        else:
            progress = await api(
                "Đăng tiến độ khôi phục",
                interaction.edit_original_response(embed=status, view=view),
            )
        updated_at = monotonic()
        try:
            for record in records:
                if view.stopped.is_set():
                    break
                try:
                    restored = await self.bot.oauth.restore_member(
                        guild, record, role, stop=view.stopped
                    )
                except OAuthError as exc:
                    failed += 1
                    log.warning(
                        "Moonys Security restore failed guild=%s user=%s: %s",
                        guild.id,
                        record.user_id,
                        exc,
                    )
                else:
                    if restored:
                        completed += 1
                    elif not view.stopped.is_set():
                        skipped += 1
                if monotonic() - updated_at >= 2:
                    updated_at = monotonic()
                    await attempt(
                        "Cập nhật tiến độ khôi phục",
                        progress.edit(
                            embed=self.pull_status(total, completed, skipped, failed),
                        ),
                    )
        finally:
            view.stop()
            heading = (
                "Đã dừng khôi phục thành viên"
                if view.stopped.is_set()
                else "Đã xử lý lượt khôi phục"
            )
            if completed + skipped + failed < total and not view.stopped.is_set():
                heading = "Lượt khôi phục bị gián đoạn"
            await attempt(
                "Chốt tiến độ khôi phục",
                progress.edit(
                    embed=self.pull_status(total, completed, skipped, failed, heading),
                    view=None,
                ),
            )

    @staticmethod
    def pull_status(
        total: int,
        completed: int,
        skipped: int,
        failed: int,
        heading: str = "Đang khôi phục thành viên",
    ) -> discord.Embed:
        return EmbedFactory.build(
            heading,
            f"Đã xử lý **{completed + skipped + failed}/{total}** tài khoản.\n"
            f"Khôi phục **{completed}** · Bỏ qua **{skipped}** · Lỗi **{failed}**",
            Tone.WARN if failed else Tone.BRAND,
        )

    @is_guild_owner()
    @app_commands.command(
        name="security-whitelist",
        description="Quản lý danh mục và kênh miễn trừ khóa xác minh",
    )
    @app_commands.guild_only()
    async def security_whitelist(self, interaction: discord.Interaction) -> None:
        guild = guild_of(interaction)
        config = await self.bot.db.config(guild.id)
        await api(
            "Mở bảng miễn trừ khóa kênh",
            interaction.response.send_message(
                view=SecurityWhitelistView(
                    self,
                    interaction.user.id,
                    guild,
                    config.security_exempt_channel_ids,
                ),
                ephemeral=True,
            ),
        )

    async def update_whitelist(
        self,
        interaction: discord.Interaction,
        view: SecurityWhitelistView,
        exempt_channel_ids: Sequence[int],
    ) -> None:
        guild = guild_of(interaction)
        clean_ids = list(
            dict.fromkeys(int(cid) for cid in exempt_channel_ids if int(cid) > 0)
        )
        async with (
            self.bot.locks.for_key(("security_setup", guild.id)),
            self.bot.locks.for_key(("panic", guild.id)),
        ):
            config = await self.bot.db.config(guild.id)
            previous_ids = list(config.security_exempt_channel_ids)
            config = await self.bot.db.configure(
                guild.id, security_exempt_channel_ids=clean_ids
            )
            view.set_exempt_channels(
                guild,
                clean_ids,
                status=(
                    "⏳ Đang đồng bộ quyền kênh..."
                    if config.security_initialized and config.security_member_role_id
                    else "✅ Đã lưu danh sách miễn trừ cho lượt kích hoạt `/start`."
                ),
            )
            await api(
                "Cập nhật danh sách miễn trừ khóa",
                interaction.response.edit_message(view=view),
            )
            if config.security_initialized and config.security_member_role_id:
                role = await self.member_role(guild, config.security_member_role_id)
                synced = await self.sync_whitelist_channels(
                    guild,
                    config,
                    role,
                    previous_ids,
                    clean_ids,
                )
                view.set_exempt_channels(
                    guild,
                    clean_ids,
                    status=f"✅ Đã lưu và đồng bộ quyền cho **{synced}** danh mục/kênh.",
                )
                await attempt(
                    "Cập nhật trạng thái đồng bộ miễn trừ",
                    interaction.edit_original_response(view=view),
                )

    async def sync_whitelist_channels(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        role: discord.Role,
        previous_exempt_ids: Sequence[int],
        new_exempt_ids: Sequence[int],
    ) -> int:
        channels = await safe_guild_channels(guild, self.bot)
        old_resolved = resolve_exempt_channel_ids(
            channels,
            previous_exempt_ids,
            verify_channel_id=config.security_verify_channel_id,
        )
        new_resolved = resolve_exempt_channel_ids(
            channels,
            new_exempt_ids,
            verify_channel_id=config.security_verify_channel_id,
        )
        guild_members = await members(guild)
        bots = [member for member in guild_members if member.bot]
        skip_ids = {
            cid
            for cid in (
                config.security_verify_channel_id,
                config.security_log_channel_id,
            )
            if cid is not None
        }
        updated = 0
        for channel in sorted(
            channels, key=lambda item: not isinstance(item, discord.CategoryChannel)
        ):
            if channel.id in skip_ids or (
                isinstance(channel, discord.TextChannel)
                and (
                    (channel.name == VERIFY_NAME and channel.topic == VERIFY_TOPIC)
                    or channel.topic == LOG_TOPIC
                )
            ):
                continue
            if channel.id in new_resolved:
                role_overwrite = channel.overwrites.get(role)
                was_locked_for_member = bool(
                    role_overwrite is not None and role_overwrite.view_channel
                )
                after = exempt_overwrites(
                    channel,
                    reopen_locked=(channel.id not in old_resolved)
                    or was_locked_for_member,
                )
            else:
                after = locked_overwrites(channel, role, bots)
            if after != channel.overwrites:
                await api(
                    f"Cập nhật quyền kênh <#{channel.id}>",
                    channel.edit(
                        overwrites=after,
                        reason=WHITELIST_SYNC_REASON,
                    ),
                )
                updated += 1
                await asyncio.sleep(0.25)
        return updated

    @is_guild_owner()
    @app_commands.command(
        name="security-stats", description="Xem thống kê xác minh thành viên"
    )
    @app_commands.guild_only()
    async def stats(self, interaction: discord.Interaction) -> None:
        guild = guild_of(interaction)
        config = await self.bot.db.config(guild.id)
        own_count, eligible_count, blocked = await asyncio.gather(
            self.bot.db.count_verified_members(source_guild_id=guild.id),
            self.bot.db.count_verified_members(destination_guild_id=guild.id),
            self.bot.db.count_security_blacklist(),
        )
        status = "Chưa kích hoạt"
        if config.security_initialized:
            status = (
                "Đang hoạt động"
                if config.security_verify_channel_id
                else "Đang hoàn tất thiết lập"
            )
        body = (
            f"Trạng thái · **{status}**\n"
            f"Đã xác minh tại máy chủ · **{own_count}**\n"
            f"Đã cấp phép khôi phục vào máy chủ · **{eligible_count}**\n"
            f"Tài khoản bị chặn · **{blocked}**"
        )
        if config.security_verify_channel_id:
            body += f"\nKênh xác minh · <#{config.security_verify_channel_id}>"
        if config.security_exempt_channel_ids:
            body += (
                f"\nDanh mục / Kênh miễn trừ ({len(config.security_exempt_channel_ids)}) · "
                f"{format_exempt_targets(guild, config.security_exempt_channel_ids)}"
            )
        await respond(
            interaction, "Thống kê Moonys Security", body, private=True, lang="vi"
        )

    @is_guild_owner()
    @blacklist.command(
        name="add", description="Chặn một tài khoản xác minh và khôi phục"
    )
    @app_commands.describe(user="Tài khoản Discord", reason="Lý do chặn")
    async def blacklist_add(
        self, interaction: discord.Interaction, user: discord.User, reason: str
    ) -> None:
        guild = guild_of(interaction)
        reason = reason.strip()
        if not reason or len(reason) > 250:
            raise Problem("Hãy nhập lý do chặn dài từ 1 đến 250 ký tự.")
        if (
            user.bot
            or user.id in system_bot_ids(self.bot, guild)
            or user.id in trusted_owner_ids(self.bot, guild)
        ):
            raise Problem("Không thể chặn bot hoặc chủ máy chủ.")
        await acknowledge(interaction, private=True)
        async with (
            self.bot.locks.for_key(("security_member", guild.id, user.id)),
            self.bot.locks.for_key(("security_oauth", user.id)),
        ):
            await self.bot.db.add_security_blacklist(
                SecurityBlacklist(
                    user_id=user.id,
                    reason=reason,
                    added_by=interaction.user.id,
                    added_at=int(discord.utils.utcnow().timestamp()),
                )
            )
            config = await self.bot.db.config(guild.id)
            member = guild.get_member(user.id)
            role = guild.get_role(config.security_member_role_id or 0)
            removed = True
            if member and role and role in member.roles:
                removed = await attempt(
                    "Gỡ vai trò đã xác minh",
                    member.remove_roles(role, reason=ROLE_REASON),
                )
        body = f"Đã thêm tài khoản `{user.id}` vào danh sách chặn."
        if not removed:
            body += " Bot chưa gỡ được vai trò Member hiện tại. Hãy kiểm tra thứ bậc vai trò."
        await respond(
            interaction,
            "Danh sách chặn Moonys Security",
            body,
            Tone.SUCCESS if removed else Tone.WARN,
            private=True,
            lang="vi",
        )
        if config.security_log_channel_id:
            await log_event(
                guild,
                config.security_log_channel_id,
                "Đã chặn xác minh",
                f"Tài khoản `{user.id}` · Người xử lý `{interaction.user.id}`",
            )

    @is_guild_owner()
    @blacklist.command(
        name="remove", description="Gỡ tài khoản khỏi danh sách chặn xác minh"
    )
    @app_commands.describe(user="Tài khoản Discord")
    async def blacklist_remove(
        self, interaction: discord.Interaction, user: discord.User
    ) -> None:
        removed = await self.bot.db.remove_security_blacklist(user.id)
        body = (
            f"Đã gỡ chặn tài khoản `{user.id}`."
            if removed
            else f"Tài khoản `{user.id}` chưa có trong danh sách chặn."
        )
        await respond(
            interaction,
            "Danh sách chặn Moonys Security",
            body,
            Tone.SUCCESS if removed else Tone.WARN,
            private=True,
            lang="vi",
        )

    @is_guild_owner()
    @blacklist.command(name="list", description="Xem danh sách tài khoản bị chặn")
    @app_commands.describe(page="Trang cần xem")
    async def blacklist_list(
        self, interaction: discord.Interaction, page: app_commands.Range[int, 1] = 1
    ) -> None:
        per_page = 10
        total = await self.bot.db.count_security_blacklist()
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        entries = await self.bot.db.list_security_blacklist(page * per_page)
        lines = [
            f"`{entry.user_id}` · {discord.utils.escape_markdown(discord.utils.escape_mentions(entry.reason))} · <t:{entry.added_at}:R>"
            for entry in entries[(page - 1) * per_page :]
        ]
        body = f"Trang **{page}/{pages}** · **{total}** tài khoản\n" + (
            "\n".join(lines) or "Danh sách đang trống."
        )
        await respond(
            interaction, "Danh sách chặn Moonys Security", body, private=True, lang="vi"
        )


async def setup(bot: MoonysSecurityBot) -> None:
    await bot.add_cog(SecurityVerify(bot))
