from __future__ import annotations

import math
from typing import Any

import discord

from bot.config import DEFAULT_LEVEL_UP_CHANNEL_ID
from bot.database.models import LevelingConfig
from bot.services.leveling import safe_reward_role
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory
from bot.ui.v2_factory import private_notice as notice
from bot.utils.checks import is_owner_equivalent


def _default_level_up_channel_id(bot: Any) -> int:
    settings = getattr(bot, "settings", None)
    configured = getattr(settings, "level_up_channel_id", None)
    return (
        int(configured)
        if isinstance(configured, int) and configured > 0
        else DEFAULT_LEVEL_UP_CHANNEL_ID
    )


class LeaderboardButton(discord.ui.Button[Any]):
    def __init__(self, dashboard: LeaderboardView, delta: int, disabled: bool) -> None:
        super().__init__(label="◀" if delta < 0 else "▶", disabled=disabled)
        self.dashboard, self.delta = dashboard, delta

    async def callback(self, interaction: discord.Interaction) -> None:
        self.dashboard.page += self.delta
        self.dashboard.render()
        await interaction.response.edit_message(view=self.dashboard)


class LeaderboardView(BaseV2LayoutView):
    def __init__(self, author_id: int, guild: discord.Guild, rows: list[dict[str, Any]], page: int = 1) -> None:
        super().__init__(author_id=author_id)
        self.guild, self.rows, self.page = guild, rows, page - 1
        self.render()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await notice(interaction, "Chỉ người mở bảng mới đổi được trang.", danger=True)
        return False

    def render(self) -> None:
        self.clear_items()
        pages = max(1, (len(self.rows) + 9) // 10)
        self.page = max(0, min(self.page, pages - 1))
        lines = []
        for index, row in enumerate(self.rows[self.page * 10:self.page * 10 + 10], self.page * 10 + 1):
            member = self.guild.get_member(row["id"])
            name = discord.utils.escape_mentions(member.display_name) if member else f"ID {row['id']}"
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(index, f"**#{index}**")
            if bool(row.get("infinite_exp")):
                lines.append(f"{medal} {name} · Lv. ∞ • ∞ EXP · {row.get('voice_minutes', 0) / 60:.1f}h voice")
            else:
                lines.append(f"{medal} {name} · Cấp {row.get('level', 0)} · {row.get('xp', 0):,} XP · {row.get('voice_minutes', 0) / 60:.1f}h voice")
        rank = next((index for index, row in enumerate(self.rows, 1) if row.get("id") == self.author_id), None)
        caption = f"Thứ hạng của bạn: **#{rank}**" if rank else "Bạn chưa có thứ hạng."
        self.add_item(ComponentV2Factory.build_container(title=f"🏆 Bảng cấp độ · {self.page + 1}/{pages}",
            sections=["\n".join(lines) or "Chưa có dữ liệu.", caption], action_rows=[discord.ui.ActionRow(
                LeaderboardButton(self, -1, self.page == 0), LeaderboardButton(self, 1, self.page >= pages - 1))]))


class RatesModal(discord.ui.Modal, title="Thiết lập XP"):
    def __init__(self, dashboard: LevelConfigView) -> None:
        super().__init__()
        self.dashboard = dashboard
        cfg = dashboard.config
        self.rates: discord.ui.TextInput[Any] = discord.ui.TextInput(label="XP chat tối thiểu, tối đa", default=f"{cfg.xp_per_message_min},{cfg.xp_per_message_max}", max_length=20)
        self.cooldown: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Cooldown chat (giây)", default=str(cfg.message_cooldown_seconds), max_length=6)
        self.voice: discord.ui.TextInput[Any] = discord.ui.TextInput(label="XP mỗi phút voice", default=str(cfg.voice_xp_per_minute), max_length=6)
        self.booster: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Hệ số XP booster (1–10)", default=str(cfg.booster_xp_multiplier), max_length=10)
        for item in (self.rates, self.cooldown, self.voice, self.booster):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        try:
            low, high = map(int, str(self.rates).split(","))
            cooldown, voice, booster = int(str(self.cooldown)), int(str(self.voice)), float(str(self.booster))
            if not (0 <= low <= high <= 10000 and 0 <= cooldown <= 86400 and 0 <= voice <= 10000 and math.isfinite(booster) and 1 <= booster <= 10):
                raise ValueError
        except ValueError:
            await notice(interaction, "Thông số XP hoặc hệ số booster không hợp lệ.", danger=True)
            return
        await self.dashboard.update({"xp_per_message_min": low, "xp_per_message_max": high, "message_cooldown_seconds": cooldown,
                                     "voice_xp_per_minute": voice, "booster_xp_multiplier": booster})
        await self.dashboard.refresh(interaction)


class RewardModal(discord.ui.Modal, title="Phần thưởng cấp độ"):
    level: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Cấp độ", max_length=6)
    role: discord.ui.TextInput[Any] = discord.ui.TextInput(label="ID vai trò (0 để xóa)", max_length=22)

    def __init__(self, dashboard: LevelConfigView) -> None:
        super().__init__()
        self.dashboard = dashboard

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        try:
            level, role_id = int(str(self.level)), int(str(self.role))
            if not 0 <= level <= 100000 or role_id < 0:
                raise ValueError
            role = self.dashboard.guild.get_role(role_id) if role_id else None
            if role_id and (role is None or not safe_reward_role(role, self.dashboard.guild)):
                raise ValueError
        except ValueError:
            await notice(interaction, "Cấp hoặc vai trò không hợp lệ / không an toàn.", danger=True)
            return
        await self.dashboard.reward(level, role_id)
        await self.dashboard.refresh(interaction)


class LevelChannelSelect(discord.ui.ChannelSelect[Any]):
    def __init__(self, dashboard: LevelConfigView, ignored: bool) -> None:
        kinds = [discord.ChannelType.text, discord.ChannelType.news]
        if ignored:
            kinds += [discord.ChannelType.voice, discord.ChannelType.stage_voice]
        super().__init__(placeholder="Kênh bỏ qua XP" if ignored else "Kênh thông báo lên cấp", channel_types=kinds, min_values=0, max_values=25 if ignored else 1)
        self.dashboard, self.ignored = dashboard, ignored

    async def callback(self, interaction: discord.Interaction) -> None:
        default_cid = _default_level_up_channel_id(self.dashboard.bot)
        values: dict[str, Any] = (
            {"ignored_channel_ids": [channel.id for channel in self.values]}
            if self.ignored
            else {"level_up_channel_id": self.values[0].id if self.values else default_cid}
        )
        await self.dashboard.update(values)
        await self.dashboard.refresh(interaction)


class LevelToggle(discord.ui.Button[Any]):
    def __init__(self, dashboard: LevelConfigView, field: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.dashboard, self.field = dashboard, field

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.dashboard.update({self.field: not getattr(self.dashboard.config, self.field)})
        await self.dashboard.refresh(interaction)


class LevelResetChannelButton(discord.ui.Button[Any]):
    def __init__(self, dashboard: LevelConfigView) -> None:
        super().__init__(
            label="🔄 Đặt lại kênh mặc định",
            style=discord.ButtonStyle.secondary,
        )
        self.dashboard = dashboard

    async def callback(self, interaction: discord.Interaction) -> None:
        default_cid = _default_level_up_channel_id(self.dashboard.bot)
        await self.dashboard.update({"level_up_channel_id": default_cid})
        await self.dashboard.refresh(interaction)


class LevelAction(discord.ui.Button[Any]):
    def __init__(self, dashboard: LevelConfigView, rates: bool) -> None:
        super().__init__(label="⚙️ XP & hệ số" if rates else "🎁 Vai trò thưởng")
        self.dashboard, self.rates = dashboard, rates

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(RatesModal(self.dashboard) if self.rates else RewardModal(self.dashboard))


class LevelConfigView(BaseV2LayoutView):
    def __init__(self, bot: Any, guild: discord.Guild, author_id: int, config: LevelingConfig) -> None:
        super().__init__(author_id=author_id)
        self.bot, self.guild, self.config = bot, guild, config
        self.render()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id and await is_owner_equivalent(self.bot, interaction.guild, interaction.user):
            return True
        await notice(interaction, "Chỉ chủ server hoặc chủ bot đã mở bảng được thao tác.", danger=True)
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

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.render()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    def render(self) -> None:
        self.clear_items()
        cfg = self.config
        status = lambda value: "BẬT" if value else "TẮT"
        active_channel_id = cfg.level_up_channel_id or _default_level_up_channel_id(self.bot)
        channel = f"<#{active_channel_id}>"
        ignored = ", ".join(f"<#{item}>" for item in cfg.ignored_channel_ids) or "Không"
        rewards = "\n".join(f"Cấp {level}: <@&{role}>" for level, role in sorted(cfg.role_rewards.items())) or "Chưa có phần thưởng."
        info = (f"Hệ thống: {status(cfg.enabled)} · Chat: {status(cfg.chat_enabled)} · Voice: {status(cfg.voice_enabled)}\n"
                f"Chat {cfg.xp_per_message_min}–{cfg.xp_per_message_max} XP / {cfg.message_cooldown_seconds}s · Voice {cfg.voice_xp_per_minute} XP/phút\n"
                f"Booster: ×{cfg.booster_xp_multiplier:g} · Thông báo: {status(cfg.announce_level_up)} · Vai trò cộng dồn: {status(cfg.stack_role_rewards)}\n"
                f"Kênh: {channel} · Bỏ qua: {ignored}\n{rewards}")
        toggles = [LevelToggle(self, field, f"{name}: {status(getattr(cfg, field))}") for field, name in
                   (("enabled", "Hệ thống"), ("chat_enabled", "Chat"), ("voice_enabled", "Voice"), ("announce_level_up", "Thông báo"), ("stack_role_rewards", "Cộng dồn"))]
        self.add_item(ComponentV2Factory.build_container(title="⚙️ Thiết lập cấp độ", sections=[info], action_rows=[
            discord.ui.ActionRow(LevelChannelSelect(self, False)), discord.ui.ActionRow(LevelChannelSelect(self, True)),
            discord.ui.ActionRow(*toggles), discord.ui.ActionRow(LevelAction(self, True), LevelAction(self, False), LevelResetChannelButton(self))]))
