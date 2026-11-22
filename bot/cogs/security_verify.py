from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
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
    LONG_RATELIMIT_THRESHOLD,
    Problem,
    acknowledge,
    add_roles_with_retry,
    api,
    attempt,
    extract_retry_after,
    is_long_ratelimit,
    log_event,
    respond,
    safe_guild_channels,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.guild_guard import build_migrate_notice_payload
from bot.utils.security_helpers import (
    assignable,
    can_assign_security_member_role,
    is_trusted_system_actor,
    members,
    system_bot_ids,
    trusted_owner_ids,
)
from bot.web.discord_oauth import RestoreStopped, wait_with_stop
from bot.web.oauth_server import OAuthError

if TYPE_CHECKING:
    from bot.security_bot import MoonysSecurityBot

__all__ = [
    "COMMON_LOG_CHANNEL_NAMES",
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
    "find_existing_log_channel",
    "find_existing_verify_channel",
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
PULL_PACE_SECONDS = 1.1
PULL_PROGRESS_INTERVAL = 5
PIN_MESSAGES = 1 << 51  # Discord's flag predates its discord.py 2.7 binding.
COMMON_LOG_CHANNEL_NAMES: tuple[str, ...] = (
    "nhật-ký-bảo-mật",
    "security-log",
    "log-bot",
    "log-server",
    "logs",
    "nhat-ky-bao-mat",
    "nhat-ky-xac-minh",
    "nhật-ký-xác-minh",
)
VERIFY_CHANNEL_KEYWORDS: tuple[str, ...] = (
    "xác-minh",
    "xac-minh",
    "verify",
)
READ_ONLY = discord.PermissionOverwrite(
    view_channel=True,
    read_message_history=True,
    send_messages=False,
    send_messages_in_threads=False,
    add_reactions=False,
    create_public_threads=False,
    create_private_threads=False,
)


def _iter_text_channels(
    guild: discord.Guild, channels: Sequence[object]
) -> list[discord.TextChannel]:
    seen_ids: set[int] = set()
    result: list[discord.TextChannel] = []
    for source in (getattr(guild, "text_channels", ()) or (), channels):
        for ch in source:
            cid = getattr(ch, "id", None)
            if not isinstance(cid, int) or cid in seen_ids:
                continue
            if (
                isinstance(ch, discord.TextChannel)
                or getattr(ch, "type", None) == discord.ChannelType.text
            ):
                seen_ids.add(cid)
                result.append(ch)  # type: ignore[arg-type]
    return result


def _clean_channel_slug(name: str) -> str:
    lowered = (name or "").strip().lower()
    if "・" in lowered:
        lowered = lowered.split("・")[-1].strip()
    return lowered.strip("-_ ")


def find_existing_log_channel(
    guild: discord.Guild,
    channels: Sequence[object],
    config: GuildConfig,
) -> discord.TextChannel | None:
    text_channels = _iter_text_channels(guild, channels)
    if config.security_log_channel_id:
        for ch in text_channels:
            if ch.id == config.security_log_channel_id:
                return ch
        direct = guild.get_channel(config.security_log_channel_id)
        if isinstance(direct, discord.TextChannel):
            return direct

    for ch in text_channels:
        if getattr(ch, "topic", None) == LOG_TOPIC:
            return ch

    for target_name in COMMON_LOG_CHANNEL_NAMES:
        for ch in text_channels:
            raw_name = (getattr(ch, "name", "") or "").strip().lower()
            if (
                raw_name == target_name
                or _clean_channel_slug(raw_name) == target_name
                or (target_name != "logs" and target_name in raw_name)
            ):
                return ch
    return None


def find_existing_verify_channel(
    guild: discord.Guild,
    channels: Sequence[object],
    config: GuildConfig,
    *,
    log_channel_id: int | None = None,
) -> discord.TextChannel | None:
    text_channels = _iter_text_channels(guild, channels)
    excluded_ids = {
        cid
        for cid in (log_channel_id, config.security_log_channel_id)
        if isinstance(cid, int) and cid > 0
    }
    if (
        config.security_verify_channel_id
        and config.security_verify_channel_id not in excluded_ids
    ):
        for ch in text_channels:
            if ch.id == config.security_verify_channel_id:
                return ch
        direct = guild.get_channel(config.security_verify_channel_id)
        if isinstance(direct, discord.TextChannel):
            return direct

    for ch in text_channels:
        if (
            ch.id not in excluded_ids
            and getattr(ch, "topic", None) == VERIFY_TOPIC
            and getattr(ch, "name", None) == VERIFY_NAME
        ):
            return ch

    for ch in text_channels:
        if ch.id in excluded_ids or getattr(ch, "topic", None) == LOG_TOPIC:
            continue
        raw_name = (getattr(ch, "name", "") or "").strip().lower()
        if "nhat-ky" in raw_name or "nhật-ký" in raw_name:
            continue
        if any(keyword in raw_name for keyword in VERIFY_CHANNEL_KEYWORDS):
            return ch
    return None


def _is_channel_create_ratelimit(exc: BaseException) -> tuple[bool, float | None]:
    retry_after = extract_retry_after(exc)
    if retry_after is not None and retry_after > LONG_RATELIMIT_THRESHOLD:
        return True, retry_after
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, discord.RateLimited):
            return True, float(getattr(current, "retry_after", 0.0) or 0.0)
        if (
            isinstance(current, discord.HTTPException)
            and getattr(current, "status", None) == 429
        ):
            return True, retry_after
        current = current.__cause__ or current.__context__
    return False, retry_after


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
        guild = guild_of(interaction)
        config = await self.bot.db.config(guild.id)
        if config.security_initialized:
            if config.security_verify_channel_id is not None:
                await self.already_initialized(interaction)
                return
            lock = self.bot.locks.for_key(("security_setup", guild.id))
            if lock.locked():
                await self.already_initialized(interaction)
                return
            await self.bot.db.configure(
                guild.id,
                security_initialized=False,
                security_verify_channel_id=None,
            )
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
            current_cfg = await self.bot.db.config(guild.id)
            if current_cfg.security_initialized:
                if current_cfg.security_verify_channel_id is not None:
                    await self.already_initialized(interaction)
                    return
                await self.bot.db.configure(
                    guild.id,
                    security_initialized=False,
                    security_verify_channel_id=None,
                )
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
                hit_rl, _ = _is_channel_create_ratelimit(exc)
                if exc.abort_retry or is_long_ratelimit(exc) or hit_rl:
                    log.warning(
                        "Moonys Security setup aborted due to rate limit guild=%s: %s",
                        guild.id,
                        exc,
                    )
                    await self.bot.db.configure(
                        guild.id,
                        security_initialized=False,
                        security_verify_channel_id=None,
                    )
                    if not interaction.is_expired():
                        await respond(
                            interaction,
                            "⚠️ Chạm giới hạn tạo kênh 24 giờ của Discord",
                            exc.render("vi"),
                            Tone.WARN,
                            private=True,
                            lang="vi",
                        )
                    return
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
                    if exc.abort_retry or is_long_ratelimit(exc):
                        log.warning(
                            "Moonys Security setup background retry aborted guild=%s: %s",
                            guild.id,
                            exc,
                        )
                        await self.bot.db.configure(
                            guild.id,
                            security_initialized=False,
                            security_verify_channel_id=None,
                        )
                        continue
                    log.warning(
                        "Moonys Security setup pending guild=%s: %s", guild.id, exc
                    )
                except Exception as exc:
                    if is_long_ratelimit(exc):
                        log.warning(
                            "Moonys Security setup background retry aborted guild=%s: %s",
                            guild.id,
                            exc,
                        )
                        await self.bot.db.configure(
                            guild.id,
                            security_initialized=False,
                            security_verify_channel_id=None,
                        )
                        continue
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

        # 1. Check for an existing log channel first so verify-channel matching excludes it.
        logs = find_existing_log_channel(guild, channels, config)
        if logs is not None and config.security_log_channel_id != logs.id:
            await self.bot.db.configure(guild.id, security_log_channel_id=logs.id)

        # 2. Reuse existing verify channel ("xác-minh" / "verify") before attempting creation.
        verification = find_existing_verify_channel(
            guild,
            channels,
            config,
            log_channel_id=logs.id if logs is not None else None,
        )
        if verification is not None:
            verify_overwrites = _clone_overwrites(verification)
            verify_overwrites[guild.default_role] = READ_ONLY
            verify_overwrites[me] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True
            )
            if verify_overwrites != verification.overwrites:
                await api(
                    f"Cập nhật quyền kênh xác minh <#{verification.id}>",
                    verification.edit(
                        overwrites=verify_overwrites,
                        reason=START_REASON,
                    ),
                )
        else:
            try:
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
            except (Problem, discord.RateLimited, discord.HTTPException) as exc:
                hit_limit, retry_after = _is_channel_create_ratelimit(exc)
                if hit_limit:
                    wait_note = (
                        f" (Discord yêu cầu đợi `{int(retry_after)}s` / 24 giờ)"
                        if retry_after
                        else ""
                    )
                    raise Problem(
                        f"Máy chủ đã chạm giới hạn **50 lần tạo kênh trong 24 giờ** của Discord{wait_note}.\n\n"
                        "💡 **Cách kích hoạt ngay không cần đợi 24 giờ:**\n"
                        "1. Đổi tên một kênh văn bản bất kỳ chưa dùng trong server thành **`xác-minh`** (hoặc **`verify`**).\n"
                        "2. Chạy lại lệnh **`/start`** — bot sẽ tự động nhận diện và tái sử dụng kênh đó mà không cần tạo kênh mới.",
                        retry_after=retry_after or 86400.0,
                        abort_retry=True,
                    ) from exc
                if isinstance(exc, Problem):
                    raise
                raise Problem.from_key(
                    "errors.http", action="Tạo kênh xác minh"
                ) from exc

        # 3. Create optional log channel only if no existing log channel was found; never fail /start if creation fails.
        if logs is None:
            try:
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
            except (Problem, discord.RateLimited, discord.HTTPException) as exc:
                log.warning(
                    "Moonys Security skipping optional log channel creation in guild=%s: %s",
                    guild.id,
                    exc,
                )
                logs = None
        if logs is not None:
            await self.bot.db.configure(guild.id, security_log_channel_id=logs.id)

        guild_members = await members(guild)
        bots = [member for member in guild_members if member.bot]
        exempt_ids = resolve_exempt_channel_ids(
            channels,
            config.security_exempt_channel_ids,
            verify_channel_id=verification.id,
        )
        skip_ids = {verification.id}
        if logs is not None:
            skip_ids.add(logs.id)
        for channel in sorted(
            channels, key=lambda item: not isinstance(item, discord.CategoryChannel)
        ):
            if channel.id in skip_ids:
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
                    try:
                        await add_roles_with_retry(
                            current,
                            role,
                            action="Gán lại vai trò đã xác minh",
                            reason="Moonys Security: thành viên đã xác minh quay lại",
                            sleep_fn=asyncio.sleep,
                        )
                        return True
                    except Problem as exc:
                        log.warning("%s", exc)
                        return False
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
        name="pull",
        description="Kéo toàn bộ thành viên đã xác minh từ DB sang máy chủ mới kèm tự động cấp role.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        role="Role tự động cấp ngay khi vào server mới (mặc định dùng Member Role đã cấu hình)",
        limit="Giới hạn số lượng thành viên kéo trong lượt này (bỏ trống = kéo toàn bộ)",
    )
    async def pull(
        self,
        interaction: discord.Interaction,
        role: discord.Role | None = None,
        limit: app_commands.Range[int, 1] | None = None,
    ) -> None:
        guild = guild_of(interaction)
        lock = self.bot.locks.for_key(("security_pull", guild.id))
        if lock.locked():
            raise Problem("Đang có một lượt kéo thành viên cho máy chủ này.")
        async with lock:
            await acknowledge(interaction, private=True)
            config = await self.bot.db.config(guild.id)
            me = guild.me
            if me is None or not me.guild_permissions.create_instant_invite:
                raise Problem(
                    "Moonys Security cần quyền Tạo lời mời (Create Instant Invite) để kéo thành viên."
                )

            target_role: discord.Role | None = None
            if role is not None:
                if (
                    role.is_default()
                    or role.managed
                    or not role.is_assignable()
                    or role >= me.top_role
                ):
                    raise Problem(
                        "Role đã chọn không hợp lệ (không chọn `@everyone`, role bot, hoặc role cao hơn/bằng Moonys Security)."
                    )
                if not me.guild_permissions.manage_roles:
                    raise Problem(
                        "Moonys Security cần quyền Quản lý Vai trò (Manage Roles) để cấp role tự động khi kéo thành viên."
                    )
                target_role = role
            elif config.security_member_role_id:
                configured = guild.get_role(config.security_member_role_id)
                if (
                    configured is not None
                    and not configured.is_default()
                    and not configured.managed
                    and configured.is_assignable()
                    and configured < me.top_role
                    and me.guild_permissions.manage_roles
                ):
                    target_role = configured

            existing_ids = {member.id for member in await members(guild)}
            candidates = await self.bot.db.list_verified_members()
            already_in_initial = sum(
                1 for record in candidates if record.user_id in existing_ids
            )
            pending = [
                record for record in candidates if record.user_id not in existing_ids
            ]
            if limit is not None:
                pending = pending[:limit]
            if not pending:
                await respond(
                    interaction,
                    "Kéo thành viên sang nhà mới",
                    (
                        "Không còn thành viên đã xác minh nào cần kéo vào máy chủ này.\n"
                        f"• ⏭️ **Đã có sẵn trong server:** **{already_in_initial}** tài khoản"
                    ),
                    private=True,
                    lang="vi",
                )
                return
            await self.restore_with_progress(
                interaction,
                guild,
                target_role,
                pending,
                config.security_log_channel_id,
                already_in_initial=already_in_initial,
            )

    async def restore_with_progress(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        role: discord.Role | None,
        records: list[VerifiedMemberToken],
        log_channel_id: int | None,
        *,
        already_in_initial: int = 0,
    ) -> None:
        view = PullView(self, interaction.user.id)
        total = len(records)
        pulled_count = 0
        already_in_count = already_in_initial
        failed_count = 0
        processed = 0
        status = self.pull_status(
            total=total,
            pulled=pulled_count,
            already_in=already_in_count,
            failed=failed_count,
            remaining=total,
            role=role,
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
                    "Đăng tiến độ kéo thành viên",
                    destination.send(embed=status, view=view),
                )
            except Problem as exc:
                log.info("Moonys Security progress channel guild=%s: %s", guild.id, exc)
        if progress is not None:
            await attempt(
                "Gửi liên kết tiến độ",
                interaction.edit_original_response(
                    embed=EmbedFactory.build(
                        "Đang kéo thành viên sang nhà mới",
                        f"[Xem bảng tiến độ trực tiếp và dừng kéo mem]({progress.jump_url}).",
                    ),
                ),
            )
        else:
            progress = await api(
                "Đăng tiến độ kéo thành viên",
                interaction.edit_original_response(embed=status, view=view),
            )
        try:
            for index, record in enumerate(records):
                if view.stopped.is_set():
                    break
                if index > 0:
                    try:
                        await wait_with_stop(PULL_PACE_SECONDS, view.stopped)
                    except RestoreStopped:
                        break
                try:
                    restored = await self.bot.oauth.restore_member(
                        guild,
                        record,
                        role,
                        stop=view.stopped,
                        cross_server=True,
                    )
                except OAuthError as exc:
                    failed_count += 1
                    log.warning(
                        "Moonys Security pull failed guild=%s user=%s: %s",
                        guild.id,
                        record.user_id,
                        exc,
                    )
                else:
                    if restored:
                        pulled_count += 1
                    elif not view.stopped.is_set():
                        already_in_count += 1
                processed += 1
                remaining = max(0, total - processed)
                if processed % PULL_PROGRESS_INTERVAL == 0 and remaining > 0:
                    await attempt(
                        "Cập nhật tiến độ kéo thành viên",
                        progress.edit(
                            embed=self.pull_status(
                                total=total,
                                pulled=pulled_count,
                                already_in=already_in_count,
                                failed=failed_count,
                                remaining=remaining,
                                role=role,
                            ),
                        ),
                    )
        finally:
            view.stop()
            remaining = max(0, total - processed)
            heading = (
                "🛑 Đã dừng lượt kéo thành viên"
                if view.stopped.is_set()
                else "✅ Hoàn tất kéo thành viên sang nhà mới"
            )
            if remaining > 0 and not view.stopped.is_set():
                heading = "⚠️ Lượt kéo thành viên bị gián đoạn"
            await attempt(
                "Chốt tiến độ kéo thành viên",
                progress.edit(
                    embed=self.pull_status(
                        total=total,
                        pulled=pulled_count,
                        already_in=already_in_count,
                        failed=failed_count,
                        remaining=remaining,
                        heading=heading,
                        role=role,
                    ),
                    view=None,
                ),
            )

    @staticmethod
    def pull_status(
        total: int,
        pulled: int,
        already_in: int,
        failed: int,
        remaining: int | None = None,
        heading: str = "🚀 Đang kéo thành viên sang nhà mới",
        role: discord.Role | None = None,
    ) -> discord.Embed:
        rem = remaining if remaining is not None else max(0, total - (pulled + failed))
        role_line = (
            f"\n• 🏷️ **Role tự động cấp:** {role.mention}" if role is not None else ""
        )
        return EmbedFactory.build(
            heading,
            (
                f"• ✅ **Đã chuyển sang nhà mới:** **{pulled}**\n"
                f"• ⏭️ **Đã có sẵn trong server:** **{already_in}**\n"
                f"• ❌ **Token hết hạn / User chặn:** **{failed}**\n"
                f"• ⏳ **Còn lại trong hàng đợi:** **{rem}**"
                f"{role_line}"
            ),
            Tone.WARN if failed else Tone.SUCCESS if rem == 0 else Tone.BRAND,
        )

    @is_guild_owner()
    @app_commands.command(
        name="migrate-notice",
        description="Đăng thông báo chuyển sang Server Moonys mới kèm nút tham gia 1-click.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        new_invite_url="Link mời Discord của Server Moonys mới (VD: https://discord.gg/...)",
        channel="Kênh đăng thông báo (bỏ trống sẽ đăng tại kênh hiện tại)",
    )
    async def migrate_notice(
        self,
        interaction: discord.Interaction,
        new_invite_url: str,
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = guild_of(interaction)
        target = channel or interaction.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread)):
            raise Problem(
                "Hãy chọn một kênh văn bản hợp lệ để đăng thông báo chuyển nhà."
            )
        _, embed, view = build_migrate_notice_payload(guild, new_invite_url, lang="vi")
        sent = await api(
            "Đăng thông báo chuyển nhà",
            target.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )
        await respond(
            interaction,
            "✅ Đã đăng Thông Báo Chuyển Nhà",
            f"Thông báo đã được gửi tại {target.mention} ([Xem tin nhắn]({sent.jump_url})).",
            Tone.SUCCESS,
            private=True,
            lang="vi",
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
