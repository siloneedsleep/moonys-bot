from __future__ import annotations

from typing import Any

import discord

from bot.database.models import AuditLogConfig
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory
from bot.utils.checks import is_owner_equivalent


class AuditConfigView(BaseV2LayoutView):
    def __init__(self, bot: Any, guild: discord.Guild, author_id: int, config: AuditLogConfig) -> None:
        super().__init__(author_id=author_id)
        self.bot, self.guild, self.config = bot, guild, config
        self.category = "master"
        self.render()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id and await is_owner_equivalent(self.bot, interaction.guild, interaction.user):
            return True
        await interaction.response.send_message("Chỉ chủ server hoặc chủ bot có thể thực hiện.", ephemeral=True)
        return False

    async def update(self, values: dict[str, Any]) -> None:
        async def change(tx: Any) -> AuditLogConfig:
            config = await tx.get(AuditLogConfig, self.guild.id)
            for name, value in values.items():
                setattr(config, name, value)
            await tx.put(config)
            return config
        self.config = await self.bot.db.mutate(self.guild.id, (0,), change)

    def render(self) -> None:
        self.clear_items()
        labels = {"master": "Mặc định", "message": "Tin nhắn", "member": "Thành viên", "voice": "Voice", "server": "Server"}
        category: discord.ui.Select[Any] = discord.ui.Select(placeholder="Chọn loại nhật ký", options=[discord.SelectOption(label=label, value=key, default=key == self.category) for key, label in labels.items()])
        picker: discord.ui.ChannelSelect[Any] = discord.ui.ChannelSelect(placeholder=f"Kênh: {labels[self.category]}", channel_types=[discord.ChannelType.text], min_values=0)
        toggle: discord.ui.Button[Any] = discord.ui.Button(label="Bật / Tắt", style=discord.ButtonStyle.primary)
        bots: discord.ui.Button[Any] = discord.ui.Button(label="Bỏ qua bot")
        create: discord.ui.Button[Any] = discord.ui.Button(label="⚡ Tạo kênh nhật ký")
        async def choose(interaction: discord.Interaction) -> None:
            self.category = category.values[0]
            self.render()
            await interaction.response.edit_message(view=self)
        async def channel_selected(interaction: discord.Interaction) -> None:
            channel = picker.values[0] if picker.values else None
            target = self.guild.get_channel(channel.id) if channel else None
            if target and target.permissions_for(self.guild.default_role).view_channel:
                await interaction.response.send_message("Hãy chọn kênh riêng tư mà @everyone không xem được.", ephemeral=True)
                return
            await self.update({f"{self.category}_log_channel_id": channel.id if channel else None})
            self.render()
            await interaction.response.edit_message(view=self)
        async def flip(interaction: discord.Interaction) -> None:
            await self.update({"enabled": not self.config.enabled})
            self.render()
            await interaction.response.edit_message(view=self)
        async def flip_bots(interaction: discord.Interaction) -> None:
            await self.update({"ignore_bots": not self.config.ignore_bots})
            self.render()
            await interaction.response.edit_message(view=self)
        async def auto(interaction: discord.Interaction) -> None:
            if not self.guild.me:
                await interaction.response.send_message("Không tìm thấy thành viên bot.", ephemeral=True)
                return
            await interaction.response.defer()
            try:
                channel = await self.guild.create_text_channel("moonys-logs", overwrites={
                    self.guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    self.guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True)}, reason="Moonys audit logs")
            except discord.HTTPException:
                await interaction.followup.send("Không thể tạo kênh; kiểm tra quyền của bot.", ephemeral=True)
                return
            await self.update({"master_log_channel_id": channel.id})
            self.render()
            await interaction.edit_original_response(view=self)
        category.callback, picker.callback = choose, channel_selected  # type: ignore[method-assign]
        toggle.callback, bots.callback, create.callback = flip, flip_bots, auto  # type: ignore[method-assign]
        cfg = self.config
        lines = [f"Hệ thống: {'🟢 Bật' if cfg.enabled else '🔴 Tắt'} · Bỏ qua bot: {'Bật' if cfg.ignore_bots else 'Tắt'}"]
        for key, label in labels.items():
            channel_id = getattr(cfg, f"{key}_log_channel_id")
            lines.append(f"{label}: {f'<#{channel_id}>' if channel_id else 'Chưa chọn'}")
        self.add_item(ComponentV2Factory.build_container(title="📋 Thiết lập nhật ký", sections=["\n".join(lines)],
                      action_rows=[discord.ui.ActionRow(category), discord.ui.ActionRow(picker), discord.ui.ActionRow(toggle, bots, create)]))
