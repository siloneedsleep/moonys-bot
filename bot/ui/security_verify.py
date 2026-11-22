from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import discord

from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, failure
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.cogs.security_verify import SecurityVerify

ROLE_SELECT_PLACEHOLDER = "1️⃣ Chọn Role Member chính thức (Bắt buộc)..."
EXEMPT_SELECT_PLACEHOLDER = (
    "2️⃣ Whitelist Danh mục / Kênh miễn trừ khóa (Tùy chọn, vd: #rules, #ticket)..."
)
EXEMPT_CHANNEL_TYPES: tuple[discord.ChannelType, ...] = (
    discord.ChannelType.category,
    discord.ChannelType.text,
    discord.ChannelType.voice,
    discord.ChannelType.forum,
    discord.ChannelType.stage_voice,
)


def is_category_target(channel: object) -> bool:
    return (
        isinstance(channel, discord.CategoryChannel)
        or getattr(channel, "type", None) == discord.ChannelType.category
    )


def format_exempt_targets(
    guild: discord.Guild | None,
    exempt_channel_ids: Sequence[int],
    channel_lookup: Mapping[int, Any] | None = None,
) -> str:
    clean_ids = list(
        dict.fromkeys(int(cid) for cid in exempt_channel_ids if int(cid) > 0)
    )
    if not clean_ids:
        return "Không có (Khóa toàn bộ kênh chung)"
    lookup = channel_lookup or {}
    parts: list[str] = []
    for cid in clean_ids:
        target = lookup.get(cid)
        if target is None and guild is not None:
            target = guild.get_channel(cid)
        if target is not None and is_category_target(target):
            name = getattr(target, "name", str(cid))
            parts.append(f"📁 {name}")
        elif target is not None and getattr(target, "name", None):
            parts.append(f"<#{cid}> (`#{target.name}`)")
        else:
            parts.append(f"<#{cid}>")
    return ", ".join(parts)


class SecurityRoleSelect(discord.ui.RoleSelect["SecurityStartView"]):
    def __init__(self) -> None:
        super().__init__(
            placeholder=ROLE_SELECT_PLACEHOLDER,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.select_role(interaction, self.values[0])


class SecurityExemptChannelSelect(discord.ui.ChannelSelect[Any]):
    def __init__(self) -> None:
        super().__init__(
            placeholder=EXEMPT_SELECT_PLACEHOLDER,
            min_values=0,
            max_values=25,
            channel_types=list(EXEMPT_CHANNEL_TYPES),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.select_exempt_channels(interaction, list(self.values))


class SecurityConfirmButton(discord.ui.Button["SecurityStartView"]):
    def __init__(self) -> None:
        super().__init__(
            label="Xác nhận & Kích hoạt Bảo mật",
            emoji="🚀",
            style=discord.ButtonStyle.danger,
            disabled=True,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.activate(interaction)


class SecurityStartView(discord.ui.LayoutView):
    def __init__(self, cog: SecurityVerify, owner_id: int) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.owner_id = owner_id
        self.role_id: int | None = None
        self.exempt_channel_ids: list[int] = []
        self.channel_cache: dict[int, Any] = {}
        self.role_select = SecurityRoleSelect()
        self.exempt_select = SecurityExemptChannelSelect()
        self.selection: discord.ui.TextDisplay[SecurityStartView] = (
            discord.ui.TextDisplay(self.render_selection(None))
        )
        self.confirm = SecurityConfirmButton()
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "## 🛡️ Kích hoạt Moonys Security\n"
                    "Sau khi xác nhận, bot sẽ khóa các kênh chung và gỡ vai trò Member "
                    "của thành viên hiện tại để họ xác minh lại. Các **Danh mục (Category)** "
                    "và **Kênh** được chọn trong danh sách Whitelist miễn trừ sẽ giữ nguyên "
                    "quyền xem công khai (ví dụ: `#rules`, `#ticket`).\n"
                    "**Chỉ có thể kích hoạt một lần cho mỗi máy chủ.**"
                ),
                discord.ui.Separator(),
                self.selection,
                discord.ui.ActionRow(self.role_select),
                discord.ui.ActionRow(self.exempt_select),
                discord.ui.ActionRow(self.confirm),
                accent_color=Tone.BRAND.value,
            )
        )

    def render_selection(self, guild: discord.Guild | None) -> str:
        role_text = f"<@&{self.role_id}>" if self.role_id is not None else "Chưa chọn"
        exempt_text = format_exempt_targets(
            guild, self.exempt_channel_ids, self.channel_cache
        )
        return (
            f"**Vai trò đã chọn** · {role_text}\n"
            f"**Danh mục / Kênh miễn trừ khóa ({len(self.exempt_channel_ids)})** · {exempt_text}"
        )

    async def select_role(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        role = await self.cog.member_role(role.guild, role.id)
        self.role_id = role.id
        self.selection.content = self.render_selection(role.guild)
        self.confirm.disabled = False
        await api(
            "Cập nhật vai trò xác minh", interaction.response.edit_message(view=self)
        )

    async def select_exempt_channels(
        self, interaction: discord.Interaction, channels: Sequence[Any]
    ) -> None:
        selected_ids: list[int] = []
        for ch in channels:
            cid = int(ch.id)
            if cid > 0 and cid not in selected_ids:
                selected_ids.append(cid)
                self.channel_cache[cid] = ch
        self.exempt_channel_ids = selected_ids
        self.selection.content = self.render_selection(interaction.guild)
        await api(
            "Cập nhật danh sách miễn trừ khóa",
            interaction.response.edit_message(view=self),
        )

    async def activate(self, interaction: discord.Interaction) -> None:
        role_id = self.role_id
        if role_id is None:
            raise Problem("Hãy chọn vai trò Member trước khi kích hoạt.")
        await self.cog.activate(
            interaction, self, role_id, tuple(self.exempt_channel_ids)
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            raise Problem("Hãy dùng bảng thiết lập do chính bạn mở.")
        await require_guild_owner(self.cog.bot, interaction.guild, interaction.user)
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)


class SecurityWhitelistSyncButton(discord.ui.Button["SecurityWhitelistView"]):
    def __init__(self) -> None:
        super().__init__(
            label="Đồng bộ Quyền kênh",
            emoji="🔄",
            style=discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.sync_current(interaction)


class SecurityWhitelistClearButton(discord.ui.Button["SecurityWhitelistView"]):
    def __init__(self, *, disabled: bool = False) -> None:
        super().__init__(
            label="Xóa toàn bộ Whitelist",
            emoji="🧹",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.clear_all(interaction)


class SecurityWhitelistView(discord.ui.LayoutView):
    def __init__(
        self,
        cog: SecurityVerify,
        owner_id: int,
        guild: discord.Guild | None,
        exempt_channel_ids: Sequence[int] = (),
    ) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.owner_id = owner_id
        self.exempt_channel_ids: list[int] = list(
            dict.fromkeys(int(cid) for cid in exempt_channel_ids if int(cid) > 0)
        )
        self.channel_cache: dict[int, Any] = {}
        self.exempt_select = SecurityExemptChannelSelect()
        self.sync_button = SecurityWhitelistSyncButton()
        self.clear_button = SecurityWhitelistClearButton(
            disabled=not self.exempt_channel_ids
        )
        self.selection: discord.ui.TextDisplay[SecurityWhitelistView] = (
            discord.ui.TextDisplay(self.render_selection(guild))
        )
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "## 🛡️ Quản lý Whitelist Danh mục & Kênh\n"
                    "Cập nhật danh sách **Danh mục (Category)** và **Kênh** miễn trừ khỏi "
                    "chế độ khóa xác minh mà không cần chạy lại `/start`. Khi chọn danh mục, "
                    "toàn bộ kênh con bên trong sẽ tự động được miễn trừ."
                ),
                discord.ui.Separator(),
                self.selection,
                discord.ui.ActionRow(self.exempt_select),
                discord.ui.ActionRow(self.sync_button, self.clear_button),
                accent_color=Tone.BRAND.value,
            )
        )

    def render_selection(
        self, guild: discord.Guild | None, *, status: str | None = None
    ) -> str:
        exempt_text = format_exempt_targets(
            guild, self.exempt_channel_ids, self.channel_cache
        )
        text = (
            f"**Danh mục / Kênh miễn trừ khóa ({len(self.exempt_channel_ids)})** · "
            f"{exempt_text}"
        )
        if status:
            text += f"\n{status}"
        return text

    def set_exempt_channels(
        self,
        guild: discord.Guild | None,
        exempt_channel_ids: Sequence[int],
        *,
        status: str | None = None,
    ) -> None:
        self.exempt_channel_ids = list(
            dict.fromkeys(int(cid) for cid in exempt_channel_ids if int(cid) > 0)
        )
        self.clear_button.disabled = not self.exempt_channel_ids
        self.selection.content = self.render_selection(guild, status=status)

    async def select_exempt_channels(
        self, interaction: discord.Interaction, channels: Sequence[Any]
    ) -> None:
        selected_ids: list[int] = []
        for ch in channels:
            cid = int(ch.id)
            if cid > 0 and cid not in selected_ids:
                selected_ids.append(cid)
                self.channel_cache[cid] = ch
        await self.cog.update_whitelist(interaction, self, selected_ids)

    async def sync_current(self, interaction: discord.Interaction) -> None:
        await self.cog.update_whitelist(
            interaction, self, tuple(self.exempt_channel_ids)
        )

    async def clear_all(self, interaction: discord.Interaction) -> None:
        await self.cog.update_whitelist(interaction, self, ())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            raise Problem("Hãy dùng bảng thiết lập do chính bạn mở.")
        await require_guild_owner(self.cog.bot, interaction.guild, interaction.user)
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)


class VerifyView(discord.ui.View):
    def __init__(self, cog: SecurityVerify) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Xác minh ngay",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="moonys_sec:verify_btn",
    )
    async def verify(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self.cog.verify(interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)


class PullView(discord.ui.View):
    def __init__(self, cog: SecurityVerify, owner_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.owner_id = owner_id
        self.stopped = asyncio.Event()

    @discord.ui.button(
        label="Dừng kéo mem", emoji="🛑", style=discord.ButtonStyle.danger
    )
    async def stop_pull(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.user.id != self.owner_id:
            raise Problem("Người đã chạy /pull mới có thể dừng lượt này.")
        await require_guild_owner(self.cog.bot, interaction.guild, interaction.user)
        await api("Dừng khôi phục thành viên", interaction.response.defer())
        self.stopped.set()

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)
