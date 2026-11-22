from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import discord

from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, failure
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.cogs.security_verify import SecurityVerify


class SecurityRoleSelect(discord.ui.RoleSelect["SecurityStartView"]):
    def __init__(self) -> None:
        super().__init__(placeholder="Chọn Role Member chính thức của server...")

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.select_role(interaction, self.values[0])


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
        self.selection: discord.ui.TextDisplay[SecurityStartView] = (
            discord.ui.TextDisplay("**Vai trò đã chọn** · Chưa chọn")
        )
        self.confirm = SecurityConfirmButton()
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    "## 🛡️ Kích hoạt Moonys Security\n"
                    "Sau khi xác nhận, bot sẽ khóa các kênh chung và gỡ vai trò Member "
                    "của thành viên hiện tại để họ xác minh lại. Kênh riêng giữ quyền "
                    "truy cập theo vai trò riêng của kênh. Chủ máy chủ và quản trị viên "
                    "vẫn có quyền truy cập theo cơ chế của Discord.\n"
                    "**Chỉ có thể kích hoạt một lần cho mỗi máy chủ.**"
                ),
                discord.ui.Separator(),
                self.selection,
                discord.ui.ActionRow(SecurityRoleSelect()),
                discord.ui.ActionRow(self.confirm),
                accent_color=Tone.BRAND.value,
            )
        )

    async def select_role(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        role = await self.cog.member_role(role.guild, role.id)
        self.role_id = role.id
        self.selection.content = f"**Vai trò đã chọn** · {role.mention}"
        self.confirm.disabled = False
        await api(
            "Cập nhật vai trò xác minh", interaction.response.edit_message(view=self)
        )

    async def activate(self, interaction: discord.Interaction) -> None:
        role_id = self.role_id
        if role_id is None:
            raise Problem("Hãy chọn vai trò Member trước khi kích hoạt.")
        await self.cog.activate(interaction, self, role_id)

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

    @discord.ui.button(label="Dừng", emoji="🛑", style=discord.ButtonStyle.danger)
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
