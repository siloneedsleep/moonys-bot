from __future__ import annotations

import asyncio
import logging
import re
import secrets
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import discord
from discord.ext import commands

from bot.database.models import GuildConfig, VerifyChannelSnapshot
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.verify_start_v2 import (
    SecurityWhitelistView,
    VerifyStartSetupView,
    build_static_v2_notice,
    build_verify_gate_view,
)
from bot.utils.checks import MoonCog, guild_of, hybrid, is_guild_owner
from bot.utils.discord_io import Problem, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import t
from bot.utils.security_helpers import trusted_owner_ids

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

_VERIFY_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_LOCKS_MUTEX = asyncio.Lock()


async def get_verify_user_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (guild_id, user_id)
    async with _LOCKS_MUTEX:
        lock = _VERIFY_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _VERIFY_LOCKS[key] = lock
        return lock


def validate_verify_member_role(
    guild: discord.Guild, role: discord.Role | None
) -> discord.Role:
    if role is None:
        raise Problem("Không tìm thấy vai trò xác minh.")
    default_role = getattr(guild, "default_role", None)
    default_role_id = (
        getattr(default_role, "id", None) if default_role is not None else None
    )
    if (
        bool(role.is_default())
        or role.id == guild.id
        or (default_role_id is not None and role.id == default_role_id)
    ):
        raise Problem("Không thể sử dụng vai trò @everyone làm vai trò xác minh.")
    if bool(role.managed):
        raise Problem(
            "Không thể sử dụng vai trò được quản lý tự động bởi bot hoặc tích hợp."
        )
    if getattr(role, "tags", None) is not None:
        raise Problem("Không thể sử dụng vai trò có gắn thẻ hệ thống (Role Tags).")
    me = getattr(guild, "me", None)
    if me is not None and hasattr(me, "top_role") and role >= me.top_role:
        raise Problem("Vai trò xác minh phải nằm dưới vai trò cao nhất của bot.")
    perms = role.permissions
    if (
        perms.administrator
        or perms.manage_guild
        or perms.manage_roles
        or perms.manage_channels
        or perms.ban_members
        or perms.kick_members
        or perms.manage_webhooks
    ):
        raise Problem(
            "Vai trò xác minh không được chứa quyền hạn quản trị nguy hiểm (Admin, Manage Roles/Channels/Guild, Kick/Ban/Webhooks)."
        )
    return role


def _protected_channel_ids(cfg: GuildConfig, gate_id: int | None) -> set[int | None]:
    return {cfg.logs, cfg.alerts, cfg.trap, cfg.room, gate_id}


def classify_channel_lock_action(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    cfg: GuildConfig,
    verify_channel_id: int | None,
) -> Literal["SKIP_EXEMPT", "SKIP_ALREADY_PRIVATE", "LOCK_FOR_VERIFY"]:
    exempt_ids: set[int] = set()

    if verify_channel_id:
        exempt_ids.add(int(verify_channel_id))

    raw_exempt = getattr(cfg, "verify_exempt_channel_ids", []) or []
    for cid in raw_exempt:
        cid_int = int(cid)
        exempt_ids.add(cid_int)
        cat = guild.get_channel(cid_int)
        if isinstance(cat, discord.CategoryChannel) or hasattr(cat, "channels"):
            for child in getattr(cat, "channels", []):
                exempt_ids.add(child.id)

    sec_log = getattr(cfg, "security_log_channel_id", None) or getattr(cfg, "logs", 0)
    if sec_log:
        exempt_ids.add(int(sec_log))

    staff_alerts = getattr(cfg, "staff_alerts_channel_id", None) or getattr(cfg, "alerts", 0)
    if staff_alerts:
        exempt_ids.add(int(staff_alerts))

    honeypot = getattr(cfg, "honeypot_channel_id", None) or getattr(cfg, "trap", 0)
    if honeypot:
        exempt_ids.add(int(honeypot))

    quarantine = getattr(cfg, "quarantine_channel_id", None) or getattr(cfg, "room", 0)
    if quarantine:
        exempt_ids.add(int(quarantine))

    cat_id = getattr(channel, "category_id", None)
    if cat_id and cat_id in exempt_ids:
        exempt_ids.add(channel.id)

    if channel.id in exempt_ids:
        return "SKIP_EXEMPT"

    everyone_role = guild.default_role
    if (
        everyone_role is None
        or channel.overwrites_for(everyone_role).view_channel is False
        or not channel.permissions_for(everyone_role).view_channel
    ):
        return "SKIP_ALREADY_PRIVATE"

    return "LOCK_FOR_VERIFY"


def is_strip_exempt_member(
    guild: discord.Guild,
    member: discord.Member,
    cfg: GuildConfig,
    owner_id: int | None = None,
) -> bool:
    if member.bot:
        return True
    if guild.owner_id and member.id == guild.owner_id:
        return True
    if member.id in trusted_owner_ids(None, guild):
        return True
    if owner_id and member.id == owner_id:
        return True
    perms = getattr(member, "guild_permissions", None)
    if perms and perms.administrator:
        return True
    whitelist = getattr(cfg, "whitelisted_user_ids", []) or []
    if member.id in whitelist:
        return True
    me = guild.me
    return bool(
        me is not None
        and hasattr(member, "top_role")
        and hasattr(me, "top_role")
        and member.top_role >= me.top_role
    )


def generate_captcha_code(length: int = 6) -> str:
    charset = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    return "".join(secrets.choice(charset) for _ in range(length))


class CaptchaVerifyModal(discord.ui.Modal, title="Xác minh Captcha"):
    def __init__(
        self,
        expected_code: str,
        guild: discord.Guild,
        member: discord.Member,
        role: discord.Role,
        lock: asyncio.Lock,
    ) -> None:
        super().__init__(title="Cổng xác minh • Captcha")
        self.expected_code = expected_code
        self.guild = guild
        self.member = member
        self.role = role
        self.lock = lock
        self.captcha_input: discord.ui.TextInput = discord.ui.TextInput(
            label=f"Nhập mã xác minh: {expected_code}",
            placeholder=f"Nhập chính xác 6 ký tự: {expected_code}",
            min_length=6,
            max_length=6,
            required=True,
        )
        self.add_item(self.captcha_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        entered = str(self.captcha_input.value).strip().upper()
        if entered != self.expected_code.upper():
            await interaction.response.send_message(
                f"❌ Mã Captcha không chính xác (bạn đã nhập: `{entered}`). Vui lòng bấm lại nút xác minh để nhận mã mới.",
                ephemeral=True,
            )
            return

        async with self.lock:
            if self.role in self.member.roles:
                await interaction.response.send_message(
                    "ℹ️ Bạn đã có vai trò xác minh từ trước rồi!",
                    ephemeral=True,
                )
                return

            try:
                await self.member.add_roles(
                    self.role,
                    reason="Moonys BOT • Hoàn tất xác minh cổng thành viên (Captcha)",
                )
                await interaction.response.send_message(
                    f"✅ Xác minh Captcha thành công! Bạn đã được cấp vai trò **{self.role.name}** và mở khóa máy chủ.",
                    ephemeral=True,
                )
            except discord.Forbidden:
                await interaction.response.send_message(
                    "❌ Bot không có đủ quyền để cấp vai trò cho bạn. Vui lòng liên hệ ban quản trị.",
                    ephemeral=True,
                )
            except discord.HTTPException as exc:
                await interaction.response.send_message(
                    f"❌ Đã xảy ra lỗi khi cấp vai trò: {exc}",
                    ephemeral=True,
                )


class VerifyGateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"verify:gate:(?P<guild_id>\d+)",
):
    def __init__(
        self,
        guild_id: int,
        *,
        label: str = "Xác minh ngay",
        emoji: str | None = "✅",
        style: discord.ButtonStyle = discord.ButtonStyle.success,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                custom_id=f"verify:gate:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        guild = interaction.guild or bot.get_guild(self.guild_id)
        if guild is None:
            await interaction.response.send_message(
                "❌ Không tìm thấy máy chủ hoặc bot không còn trong máy chủ.",
                ephemeral=True,
            )
            return

        user = interaction.user
        member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
        if member is None:
            await interaction.response.send_message(
                "❌ Không tìm thấy thông tin thành viên của bạn trên máy chủ.",
                ephemeral=True,
            )
            return

        lock = (
            bot.locks.for_key(("verify", guild.id, member.id))
            if hasattr(bot, "locks")
            else await get_verify_user_lock(guild.id, member.id)
        )

        async with lock:
            cfg = await bot.db.config(guild.id)
            if not cfg.verify_initialized or not cfg.verify_member_role_id:
                await interaction.response.send_message(
                    "❌ Hệ thống cổng xác minh chưa được kích hoạt hoặc chưa cấu hình vai trò thành viên.",
                    ephemeral=True,
                )
                return

            quarantine_role_id = cfg.quarantine_role_id or getattr(cfg, "quarantine_role", None)
            if quarantine_role_id and any(r.id == quarantine_role_id for r in member.roles):
                await interaction.response.send_message(
                    "⚠️ Tài khoản của bạn hiện đang trong trạng thái cách ly và không thể thực hiện xác minh.",
                    ephemeral=True,
                )
                return

            member_role = guild.get_role(cfg.verify_member_role_id)
            if member_role is None:
                await interaction.response.send_message(
                    "❌ Vai trò xác minh đã cấu hình không còn tồn tại trên máy chủ.",
                    ephemeral=True,
                )
                return

            if member_role in member.roles:
                await interaction.response.send_message(
                    "ℹ️ Bạn đã hoàn tất xác minh từ trước rồi!",
                    ephemeral=True,
                )
                return

            try:
                validate_verify_member_role(guild, member_role)
            except Problem as err:
                await interaction.response.send_message(
                    f"❌ Không thể thực hiện xác minh: {err}",
                    ephemeral=True,
                )
                return

            mode = getattr(cfg, "verify_mode", "button")
            if mode == "captcha":
                code = generate_captcha_code()
                modal = CaptchaVerifyModal(code, guild, member, member_role, lock)
                await interaction.response.send_modal(modal)
                return

            try:
                await member.add_roles(
                    member_role,
                    reason="Moonys BOT • Hoàn tất xác minh cổng thành viên (Nút bấm)",
                )
                await interaction.response.send_message(
                    f"✅ Xác minh thành công! Bạn đã được cấp vai trò **{member_role.name}** và mở khóa máy chủ.",
                    ephemeral=True,
                )
            except discord.Forbidden:
                await interaction.response.send_message(
                    "❌ Bot không có đủ quyền để cấp vai trò cho bạn. Vui lòng liên hệ ban quản trị kiểm tra thứ bậc vai trò của bot.",
                    ephemeral=True,
                )
            except discord.HTTPException as exc:
                await interaction.response.send_message(
                    f"❌ Đã xảy ra lỗi khi cấp vai trò xác minh: {exc}",
                    ephemeral=True,
                )


def verify_gate_view(guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(VerifyGateButton(guild_id))
    return view


class VerifyStart(MoonCog):
    async def _sync_channel_access(
        self,
        guild: discord.Guild,
        channel: discord.abc.GuildChannel,
        cfg: GuildConfig,
        member_role: discord.Role | None,
        *,
        restoring: bool = False,
    ) -> Literal["locked", "restored", "skipped"]:
        # Editing a category also edits its synced children, including private and
        # exempt channels. Apply the gate to individual non-exempt channels.
        if isinstance(channel, discord.CategoryChannel):
            return "skipped"
        if channel.id in _protected_channel_ids(cfg, cfg.verify_channel_id):
            return "skipped"
        everyone = guild.default_role
        if everyone is None:
            return "skipped"
        async with self.bot.locks.for_key(("panic", guild.id)):
            action = classify_channel_lock_action(guild, channel, cfg, cfg.verify_channel_id)
            snapshot = await self.bot.db.find(VerifyChannelSnapshot, guild.id, channel.id)
            restore = restoring or action == "SKIP_EXEMPT"
            if restore and snapshot is None:
                return "skipped"
            if snapshot is not None:
                role = guild.get_role(snapshot.role_id)
                if not restore and (member_role is None or member_role.id != snapshot.role_id):
                    return "skipped"
            else:
                role = member_role
            if role is None and not restore:
                return "skipped"
            everyone_view = channel.overwrites_for(everyone).view_channel
            member_view = channel.overwrites_for(role).view_channel if role else None
            if snapshot is None:
                if action != "LOCK_FOR_VERIFY" or role is None or member_view is False:
                    return "skipped"
                snapshot = VerifyChannelSnapshot(
                    guild.id, channel.id, role.id, everyone_view, member_view
                )
                await self.bot.db.save(snapshot)

            async def set_view(target: discord.Role, view: bool | None) -> bool:
                overwrite = channel.overwrites_for(target)
                if overwrite.view_channel is view:
                    return False
                overwrite.update(view_channel=view)
                await channel.set_permissions(
                    target, overwrite=None if overwrite.is_empty() else overwrite,
                    reason="Moonys BOT • Đồng bộ quyền xem kênh xác minh",
                )
                return True

            if restore:
                # An administrator's explicit deny for this role takes precedence.
                if role and member_view is False:
                    return "skipped"
                if everyone_view is False:
                    await set_view(everyone, snapshot.everyone_view)
                if role and member_view is True:
                    await set_view(role, snapshot.member_view)
                await self.bot.db.delete(snapshot)
                return "restored"
            # Grant on a still-public channel before closing it. After an interruption
            # a retry can complete the deny without reopening a private channel.
            assert role is not None
            if action == "SKIP_ALREADY_PRIVATE" or member_view is False:
                return "skipped"
            await set_view(role, True)
            await set_view(everyone, False)
            return "locked"

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        cfg = await self.bot.db.config(guild.id)
        if not cfg.verify_initialized or not cfg.verify_lock_new_channels:
            return

        try:
            role = guild.get_role(cfg.verify_member_role_id) if cfg.verify_member_role_id else None
            await self._sync_channel_access(guild, channel, cfg, role)
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Không thể tự động khóa kênh mới %s tại guild %s: %s",
                channel.id,
                guild.id,
                exc,
            )

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        guild_id = payload.guild_id
        if not guild_id:
            return
        cfg = await self.bot.db.config(guild_id)
        if (
            cfg.verify_initialized
            and cfg.verify_message_id
            and payload.message_id == cfg.verify_message_id
        ):
            await self.bot.db.configure(guild_id, verify_message_id=None)
            log.info(
                "Tin nhắn cổng xác minh tại guild %s đã bị xóa. Đã xóa verify_message_id khỏi cấu hình.",
                guild_id,
            )

    @is_guild_owner()
    @hybrid(name="start")
    async def start(self, ctx: commands.Context) -> None:
        """Khởi động và kích hoạt hệ thống cổng xác minh thành viên (Components V2)."""
        guild = guild_of(ctx)
        cfg = await self.bot.db.config(guild.id)
        if cfg.verify_initialized:
            await respond(
                ctx,
                "⚠️ Cổng xác minh",
                t(cfg.language, "verify.already_initialized"),
                tone=Tone.WARN,
                private=True,
            )
            return

        view = VerifyStartSetupView(
            self.bot,
            ctx.author.id,
            guild,
            on_confirm=self._handle_start_confirm,
            lang=cfg.language,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, private=True, action="Mở bảng cài đặt xác minh"
        )

    async def _handle_start_confirm(
        self, interaction: discord.Interaction, view: VerifyStartSetupView
    ) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        guild = interaction.guild or view.guild
        if guild is None or view.selected_role is None:
            notice = build_static_v2_notice(
                "❌ Dữ liệu không hợp lệ hoặc không tìm thấy máy chủ.",
                accent_color=int(V2Palette.DANGER),
            )
            await interaction.edit_original_response(view=notice)
            return

        cfg = await self.bot.db.config(guild.id)

        # 1. Reuse existing channel containing "xác-minh" or "verify" before creating
        verify_channel: discord.TextChannel | None = None
        for chan in getattr(guild, "text_channels", []):
            lower_name = chan.name.lower()
            if "xác-minh" in lower_name or "verify" in lower_name:
                verify_channel = chan
                break

        if verify_channel is None:
            overwrites: dict[Any, discord.PermissionOverwrite] = {}
            if guild.default_role is not None:
                overwrites[guild.default_role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=False, read_message_history=True
                )
            if view.selected_role is not None:
                overwrites[view.selected_role] = discord.PermissionOverwrite(
                    view_channel=False
                )
            if guild.me is not None:
                overwrites[guild.me] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                    manage_messages=True,
                )
            verify_channel = await guild.create_text_channel(
                "✅・xác-minh",
                overwrites=overwrites,
                reason="Moonys BOT • Tạo kênh cổng xác minh thành viên",
            )

        # 2. Post & pin the Components V2 verification card first
        gate_view = build_verify_gate_view(guild, lang=view.lang)
        sent_msg = await ComponentV2Factory.send_v2(
            verify_channel,
            gate_view,
            action="Đăng thẻ cổng xác minh",
        )
        if sent_msg is not None:
            try:
                await sent_msg.pin(
                    reason="Moonys BOT • Ghim thẻ cổng xác minh thành viên"
                )
            except (discord.HTTPException, discord.Forbidden):
                pass

        # 3. Lock "LOCK_FOR_VERIFY" channels safely
        exempt_ids = list(view.exempt_channel_ids)
        temp_cfg = GuildConfig(
            guild_id=guild.id,
            logs=cfg.logs,
            alerts=cfg.alerts,
            trap=cfg.trap,
            room=cfg.room,
            verify_channel_id=verify_channel.id,
            verify_exempt_channel_ids=exempt_ids,
        )
        locked_count = 0
        skipped_onboarding = 0

        for channel in getattr(guild, "channels", []):
            try:
                if await self._sync_channel_access(guild, channel, temp_cfg, view.selected_role) == "locked":
                    locked_count += 1
                    await asyncio.sleep(0.25)
            except discord.HTTPException as exc:
                if getattr(exc, "code", None) == 350003:
                    skipped_onboarding += 1
                    continue
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is not None:
                    if retry_after > 25:
                        log.warning(
                            "Bỏ qua khóa kênh %s do dính rate limit dài: %ss",
                            channel.id,
                            retry_after,
                        )
                        continue
                    await asyncio.sleep(retry_after)
                    try:
                        if await self._sync_channel_access(guild, channel, temp_cfg, view.selected_role) == "locked":
                            locked_count += 1
                    except (discord.Forbidden, discord.HTTPException) as retry_exc:
                        log.warning(
                            "Không thể khóa kênh %s khi thử lại: %s",
                            channel.id,
                            retry_exc,
                        )
                else:
                    log.warning("Lỗi khóa kênh %s: %s", channel.id, exc)

        # 4. Strip member_role from non-exempt humans if enabled
        stripped_count = 0
        if view.strip_old_roles and view.selected_role is not None:
            owner_id = self.bot.settings.owner_id
            for member in getattr(guild, "members", []):
                if view.selected_role in member.roles:
                    if is_strip_exempt_member(guild, member, cfg, owner_id):
                        continue
                    try:
                        await member.remove_roles(
                            view.selected_role,
                            reason="Moonys BOT • Gỡ role Member cũ để yêu cầu xác minh qua cổng",
                        )
                        stripped_count += 1
                        await asyncio.sleep(0.1)
                    except (discord.Forbidden, discord.HTTPException) as strip_exc:
                        log.warning(
                            "Không thể gỡ role cho %s: %s", member.id, strip_exc
                        )

        # 5. Set verify_initialized = True ONLY after verify card is successfully published
        await self.bot.db.configure(
            guild.id,
            verify_initialized=True,
            verify_member_role_id=view.selected_role.id,
            verify_channel_id=verify_channel.id,
            verify_message_id=sent_msg.id if sent_msg else None,
            verify_exempt_channel_ids=exempt_ids,
            verify_mode=view.mode,
            verify_lock_new_channels=view.lock_new_channels,
        )

        view.stop()
        summary = (
            f"✅ **Đã kích hoạt Cổng Xác Minh Thành Viên thành công!**\n"
            f"• Kênh xác minh: <#{verify_channel.id}>\n"
            f"• Vai trò Member: <@&{view.selected_role.id}>\n"
            f"• Chế độ xác minh: `{view.mode}`\n"
            f"• Số kênh đã khóa: `{locked_count}`\n"
            f"• Bỏ qua Onboarding: `{skipped_onboarding}` kênh\n"
            f"• Gỡ role Member cũ: `{stripped_count}` thành viên"
        )
        await interaction.edit_original_response(
            view=build_static_v2_notice(summary, accent_color=int(V2Palette.SUCCESS))
        )

    @is_guild_owner()
    @hybrid(name="security-whitelist")
    async def security_whitelist(self, ctx: commands.Context) -> None:
        """Quản lý danh sách kênh miễn trừ và cấu hình cổng xác minh."""
        guild = guild_of(ctx)
        cfg = await self.bot.db.config(guild.id)
        if not cfg.verify_initialized:
            await respond(
                ctx,
                "ℹ️ Cổng xác minh",
                t(cfg.language, "verify.not_initialized"),
                tone=Tone.WARN,
                private=True,
            )
            return

        view = SecurityWhitelistView(
            self.bot,
            ctx.author.id,
            guild,
            cfg,
            on_repost=self._handle_whitelist_repost,
            on_sync_channels=self._handle_whitelist_sync,
            on_reset_confirm=self._handle_whitelist_reset,
            lang=cfg.language,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, private=True, action="Mở bảng quản lý whitelist"
        )

    async def _handle_whitelist_repost(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return
        cfg = await self.bot.db.config(guild.id)
        chan_id = cfg.verify_channel_id
        target_chan: discord.TextChannel | None = None
        if chan_id:
            target_chan = cast("discord.TextChannel | None", guild.get_channel(chan_id))
        if target_chan is None:
            for c in getattr(guild, "text_channels", []):
                if "xác-minh" in c.name.lower() or "verify" in c.name.lower():
                    target_chan = c
                    break
        if target_chan is None:
            await interaction.followup.send(
                "❌ Không tìm thấy kênh xác minh để đăng lại thẻ.",
                ephemeral=True,
            )
            return

        gate_view = build_verify_gate_view(guild, lang=cfg.language)
        sent = await ComponentV2Factory.send_v2(
            target_chan, gate_view, action="Đăng lại thẻ xác minh"
        )
        if sent is not None:
            try:
                await sent.pin(reason="Moonys BOT • Ghim lại thẻ cổng xác minh")
            except (discord.HTTPException, discord.Forbidden):
                pass
            await self.bot.db.configure(
                guild.id,
                verify_message_id=sent.id,
                verify_channel_id=target_chan.id,
            )
            await interaction.followup.send(
                f"✅ Đã đăng lại và ghim thẻ xác minh vào kênh <#{target_chan.id}>!",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "❌ Không thể gửi thẻ xác minh vào kênh.",
                ephemeral=True,
            )

    async def _handle_whitelist_sync(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return
        cfg = await self.bot.db.config(guild.id)
        locked = 0
        opened = 0
        member_role = (
            guild.get_role(cfg.verify_member_role_id)
            if cfg.verify_member_role_id
            else None
        )

        for channel in getattr(guild, "channels", []):
            try:
                change = await self._sync_channel_access(guild, channel, cfg, member_role)
                locked += change == "locked"
                opened += change == "restored"
                if change != "skipped":
                    await asyncio.sleep(0.2)
            except (discord.Forbidden, discord.HTTPException) as sync_exc:
                log.warning("Không thể đồng bộ quyền xem kênh %s: %s", channel.id, sync_exc)

        await interaction.followup.send(
            f"✅ **Đồng bộ quyền kênh hoàn tất!**\n• Đã khóa: `{locked}` kênh\n• Đã mở (miễn trừ): `{opened}` kênh",
            ephemeral=True,
        )

    async def _handle_whitelist_reset(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return
        cfg = await self.bot.db.config(guild.id)
        for row in await self.bot.db.ranked(VerifyChannelSnapshot, guild.id, None):
            channel = guild.get_channel(row["id"])
            if channel is not None:
                await self._sync_channel_access(guild, channel, cfg, None, restoring=True)
        await self.bot.db.configure(
            guild.id,
            verify_initialized=False,
            verify_message_id=None,
        )
        cfg = await self.bot.db.config(guild.id)
        msg = f"✅ {t(cfg.language, 'verify.reset_success')}"
        await interaction.edit_original_response(
            view=build_static_v2_notice(msg, accent_color=int(V2Palette.SUCCESS))
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(VerifyStart(bot))
