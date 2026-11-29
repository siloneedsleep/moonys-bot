from __future__ import annotations

from typing import Any

import discord

from bot.database.models import LevelingConfig
from bot.services.leveling import safe_reward_role
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory
from bot.utils.checks import is_owner_equivalent


class LeaderboardView(BaseV2LayoutView):
    def __init__(self, author_id: int, guild: discord.Guild, rows: list[dict[str, Any]]) -> None:
        super().__init__(author_id=author_id)
        self.guild, self.rows, self.page = guild, rows, 0
        self.render()

    def render(self) -> None:
        self.clear_items()
        pages = max(1, (len(self.rows) + 9) // 10)
        self.page = max(0, min(self.page, pages - 1))
        lines = []
        for index, row in enumerate(self.rows[self.page * 10:self.page * 10 + 10], self.page * 10 + 1):
            member = self.guild.get_member(row["id"])
            name = discord.utils.escape_mentions(member.display_name) if member else f"ID {row['id']}"
            lines.append(f"**#{index}** {name} · Cấp {row.get('level', 0)} · {row.get('xp', 0):,} XP")
        previous: discord.ui.Button[Any] = discord.ui.Button(label="◀", disabled=self.page == 0)
        following: discord.ui.Button[Any] = discord.ui.Button(label="▶", disabled=self.page >= pages - 1)
        async def move(interaction: discord.Interaction, delta: int) -> None:
            self.page += delta
            self.render()
            await interaction.response.edit_message(view=self)
        async def back(interaction: discord.Interaction) -> None:
            await move(interaction, -1)
        async def forward(interaction: discord.Interaction) -> None:
            await move(interaction, 1)
        previous.callback, following.callback = back, forward  # type: ignore[method-assign]
        self.add_item(ComponentV2Factory.build_container(title=f"🏆 Bảng cấp độ · {self.page + 1}/{pages}",
                      sections=["\n".join(lines) or "Chưa có dữ liệu."], action_rows=[discord.ui.ActionRow(previous, following)]))


class RatesModal(discord.ui.Modal, title="Thiết lập XP"):
    rates: discord.ui.TextInput[Any] = discord.ui.TextInput(label="XP chat tối thiểu, tối đa", default="15,25", max_length=20)
    cooldown: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Cooldown chat (giây)", default="60", max_length=6)
    voice: discord.ui.TextInput[Any] = discord.ui.TextInput(label="XP mỗi phút voice", default="10", max_length=6)

    def __init__(self, view: LevelConfigView) -> None:
        super().__init__()
        self.dashboard = view
        self.rates.default = f"{view.config.xp_per_message_min},{view.config.xp_per_message_max}"
        self.cooldown.default = str(view.config.message_cooldown_seconds)
        self.voice.default = str(view.config.voice_xp_per_minute)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        try:
            low, high = map(int, self.rates.value.split(","))
            cooldown, voice = int(self.cooldown.value), int(self.voice.value)
            if not (0 <= low <= high <= 10000 and 0 <= cooldown <= 86400 and 0 <= voice <= 10000):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Thông số không hợp lệ.", ephemeral=True)
            return
        await self.dashboard.update({"xp_per_message_min": low, "xp_per_message_max": high,
                                     "message_cooldown_seconds": cooldown, "voice_xp_per_minute": voice})
        self.dashboard.render()
        await interaction.response.edit_message(view=self.dashboard)


class RewardModal(discord.ui.Modal, title="Phần thưởng cấp độ"):
    level: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Cấp độ", max_length=6)
    role: discord.ui.TextInput[Any] = discord.ui.TextInput(label="ID vai trò (0 để xóa)", max_length=22)

    def __init__(self, view: LevelConfigView) -> None:
        super().__init__()
        self.dashboard = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        try:
            level, role_id = int(self.level.value), int(self.role.value)
            if not 0 <= level <= 100000 or role_id < 0:
                raise ValueError
            role = self.dashboard.guild.get_role(role_id) if role_id else None
            if role_id and (role is None or not safe_reward_role(role, self.dashboard.guild)):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Cấp hoặc vai trò không hợp lệ / không an toàn.", ephemeral=True)
            return
        await self.dashboard.reward(level, role_id)
        self.dashboard.render()
        await interaction.response.edit_message(view=self.dashboard)


class LevelConfigView(BaseV2LayoutView):
    def __init__(self, bot: Any, guild: discord.Guild, author_id: int, config: LevelingConfig) -> None:
        super().__init__(author_id=author_id)
        self.bot, self.guild, self.config = bot, guild, config
        self.render()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id and await is_owner_equivalent(self.bot, interaction.guild, interaction.user):
            return True
        await interaction.response.send_message("Chỉ chủ server hoặc chủ bot có thể thực hiện.", ephemeral=True)
        return False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def update(self, values: dict[str, Any]) -> None:
        async def change(tx: Any) -> LevelingConfig:
            config = await tx.get(LevelingConfig, self.guild.id)
            for key, value in values.items():
                setattr(config, key, value)
            await tx.put(config)
            return config
        self.config = await self.bot.db.mutate(self.guild.id, (0,), change)

    async def reward(self, level: int, role_id: int) -> None:
        async def change(tx: Any) -> LevelingConfig:
            config = await tx.get(LevelingConfig, self.guild.id)
            if role_id:
                config.role_rewards[level] = role_id
            else:
                config.role_rewards.pop(level, None)
            await tx.put(config)
            return config
        self.config = await self.bot.db.mutate(self.guild.id, (0,), change)

    def render(self) -> None:
        self.clear_items()
        cfg = self.config
        picker: discord.ui.ChannelSelect[Any] = discord.ui.ChannelSelect(placeholder="Kênh thông báo lên cấp", channel_types=[discord.ChannelType.text], min_values=0)
        async def select(interaction: discord.Interaction) -> None:
            await self.update({"level_up_channel_id": picker.values[0].id if picker.values else None})
            self.render()
            await interaction.response.edit_message(view=self)
        picker.callback = select  # type: ignore[method-assign]
        toggle: discord.ui.Button[Any] = discord.ui.Button(label="Bật / tắt", style=discord.ButtonStyle.primary)
        rates: discord.ui.Button[Any] = discord.ui.Button(label="XP & cooldown")
        rewards: discord.ui.Button[Any] = discord.ui.Button(label="Phần thưởng")
        stack: discord.ui.Button[Any] = discord.ui.Button(label="Cộng dồn vai trò")
        async def on_toggle(interaction: discord.Interaction) -> None:
            await self.update({"enabled": not self.config.enabled})
            self.render()
            await interaction.response.edit_message(view=self)
        async def on_rates(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(RatesModal(self))
        async def on_rewards(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(RewardModal(self))
        async def on_stack(interaction: discord.Interaction) -> None:
            await self.update({"stack_role_rewards": not self.config.stack_role_rewards})
            self.render()
            await interaction.response.edit_message(view=self)
        toggle.callback, rates.callback, rewards.callback, stack.callback = on_toggle, on_rates, on_rewards, on_stack  # type: ignore[method-assign]
        info = (f"{'🟢 Bật' if cfg.enabled else '🔴 Tắt'} · Chat {cfg.xp_per_message_min}–{cfg.xp_per_message_max} XP / {cfg.message_cooldown_seconds}s\n"
                f"Voice {cfg.voice_xp_per_minute} XP/phút · Kênh: {f'<#{cfg.level_up_channel_id}>' if cfg.level_up_channel_id else 'Chưa chọn'}\n"
                f"Cộng dồn: {'Bật' if cfg.stack_role_rewards else 'Tắt'}\n" +
                ("\n".join(f"Cấp {level}: <@&{role}>" for level, role in sorted(cfg.role_rewards.items())) or "Chưa có phần thưởng."))
        self.add_item(ComponentV2Factory.build_container(title="⚙️ Thiết lập cấp độ", sections=[info],
                      action_rows=[discord.ui.ActionRow(picker), discord.ui.ActionRow(toggle, rates, rewards, stack)]))
