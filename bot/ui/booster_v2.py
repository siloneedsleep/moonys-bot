from __future__ import annotations

import re
from typing import Any

import discord

from bot.database.models import BoosterConfig, LevelingConfig
from bot.services.booster import thank_you_card
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, sanitize_url
from bot.ui.v2_factory import private_notice as notice
from bot.utils.checks import is_owner_equivalent
from bot.utils.discord_io import Problem


class BoosterChannelSelect(discord.ui.ChannelSelect[Any]):
    def __init__(self, dashboard: BoosterDashboard) -> None:
        super().__init__(placeholder="📢 Chọn kênh cảm ơn", channel_types=[discord.ChannelType.text, discord.ChannelType.news], min_values=0)
        self.dashboard = dashboard

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.dashboard.update({"channel_id": self.values[0].id if self.values else None})
        await self.dashboard.refresh(interaction)


class BoosterToggle(discord.ui.Button[Any]):
    def __init__(self, dashboard: BoosterDashboard, field: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.dashboard, self.field = dashboard, field

    async def callback(self, interaction: discord.Interaction) -> None:
        old = getattr(self.dashboard.config, self.field)
        value = {"member": "server", "server": "none", "none": "member"}.get(old, "member") if self.field == "thumbnail_mode" else not old
        await self.dashboard.update({self.field: value})
        await self.dashboard.refresh(interaction)


class BoosterContentModal(discord.ui.Modal, title="Nội dung cảm ơn Booster"):
    def __init__(self, dashboard: BoosterDashboard) -> None:
        super().__init__()
        self.dashboard = dashboard
        cfg = dashboard.config
        self.heading: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tiêu đề", default=cfg.title, max_length=220)
        self.description: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Lời cảm ơn và biến", default=cfg.description, style=discord.TextStyle.paragraph, max_length=1800)
        self.banner: discord.ui.TextInput[Any] = discord.ui.TextInput(label="URL banner (tùy chọn)", default=cfg.banner_url or "", required=False, max_length=500)
        self.color: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Màu #RRGGBB", default=f"#{cfg.accent_color:06X}", max_length=7)
        for item in (self.heading, self.description, self.banner, self.color):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        color, banner = str(self.color).strip(), str(self.banner).strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color) or (banner and not sanitize_url(banner)):
            await notice(interaction, "Màu phải có dạng #RRGGBB và banner phải là URL http(s) hợp lệ.", danger=True)
            return
        await self.dashboard.update({"title": str(self.heading).strip(), "description": str(self.description).strip(),
                                     "banner_url": banner or None, "accent_color": int(color[1:], 16)})
        await self.dashboard.refresh(interaction)


class BoosterRewardsModal(discord.ui.Modal, title="Quà cảm ơn Booster"):
    def __init__(self, dashboard: BoosterDashboard) -> None:
        super().__init__()
        self.dashboard = dashboard
        self.coins: discord.ui.TextInput[Any] = discord.ui.TextInput(label="MoonCoin", default=str(dashboard.config.reward_mooncoin), max_length=11)
        self.xp: discord.ui.TextInput[Any] = discord.ui.TextInput(label="XP thành viên", default=str(dashboard.config.reward_xp), max_length=11)
        self.add_item(self.coins)
        self.add_item(self.xp)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.dashboard.authorized(interaction):
            return
        try:
            coins, xp = int(str(self.coins)), int(str(self.xp))
            if not (0 <= coins <= 1_000_000_000 and 0 <= xp <= 1_000_000_000):
                raise ValueError
        except ValueError:
            await notice(interaction, "Quà phải là số nguyên từ 0 đến 1.000.000.000.", danger=True)
            return
        await self.dashboard.update({"reward_mooncoin": coins, "reward_xp": xp})
        await self.dashboard.refresh(interaction)


class BoosterAction(discord.ui.Button[Any]):
    def __init__(self, dashboard: BoosterDashboard, kind: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary if kind == "test" else discord.ButtonStyle.secondary)
        self.dashboard, self.kind = dashboard, kind

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.kind == "content":
            await interaction.response.send_modal(BoosterContentModal(self.dashboard))
        elif self.kind == "rewards":
            await interaction.response.send_modal(BoosterRewardsModal(self.dashboard))
        else:
            await self.dashboard.send_test(interaction)


class BoosterDashboard(BaseV2LayoutView):
    def __init__(self, bot: Any, guild: discord.Guild, author_id: int, config: BoosterConfig) -> None:
        super().__init__(author_id=author_id, timeout=300)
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
        async def change(tx: Any) -> BoosterConfig:
            config = await tx.get(BoosterConfig, self.guild.id)
            for key, value in values.items():
                setattr(config, key, value)
            await tx.put(config)
            return config
        self.config = await self.bot.db.mutate(self.guild.id, (0,), change)

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.render()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def send_test(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.user, discord.Member):
            await notice(interaction, "Không tìm thấy thành viên thử nghiệm.", danger=True)
            return
        channel = self.guild.get_channel(self.config.channel_id) if self.config.channel_id else interaction.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            await notice(interaction, "Hãy chọn một kênh văn bản hợp lệ.", danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        level_cfg = await self.bot.db.get(LevelingConfig, self.guild.id)
        try:
            await ComponentV2Factory.send_v2(channel, thank_you_card(self.guild, interaction.user, self.config, level_cfg, ping=False), allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, Problem):
            await notice(interaction, "Không thể gửi thử; hãy kiểm tra quyền gửi tin của bot.", danger=True)
            return
        await notice(interaction, "Đã gửi bản thử; không cộng quà hay XP.")

    def render(self) -> None:
        self.clear_items()
        cfg = self.config
        status = lambda value: "BẬT" if value else "TẮT"
        channel = f"<#{cfg.channel_id}>" if cfg.channel_id else "Chưa chọn"
        info = (f"{'🟢 Đang bật' if cfg.enabled else '🔴 Đang tắt'} · Kênh: {channel}\n"
                f"🔔 Ping: {status(cfg.ping_booster)} · 💌 DM: {status(cfg.dm_thank_you)} · 🖼️ Ảnh: {cfg.thumbnail_mode}\n"
                f"🎁 {cfg.reward_mooncoin:,} MoonCoin · {cfg.reward_xp:,} XP\n"
                f"**Tiêu đề:** {discord.utils.escape_mentions(cfg.title)}\n"
                "Biến: `{user}` `{username}` `{server}` `{boost_count}` `{boost_tier}` `{booster_role}` `{reward_coin}` `{xp_multiplier}`")
        toggles = [BoosterToggle(self, "enabled", f"Hệ thống: {status(cfg.enabled)}"),
                   BoosterToggle(self, "ping_booster", f"Ping: {status(cfg.ping_booster)}"),
                   BoosterToggle(self, "dm_thank_you", f"DM: {status(cfg.dm_thank_you)}"),
                   BoosterToggle(self, "thumbnail_mode", f"Ảnh: {cfg.thumbnail_mode}")]
        actions = [BoosterAction(self, "content", "✏️ Nội dung & banner"), BoosterAction(self, "rewards", "🎁 Chỉnh quà"), BoosterAction(self, "test", "🧪 Gửi thử")]
        self.add_item(ComponentV2Factory.build_container(title="💖 Thiết lập Booster", sections=[info],
            accent_color=cfg.accent_color, action_rows=[discord.ui.ActionRow(BoosterChannelSelect(self)), discord.ui.ActionRow(*toggles), discord.ui.ActionRow(*actions)]))


class BoosterPageButton(discord.ui.Button[Any]):
    def __init__(self, dashboard: BoosterListView, delta: int, disabled: bool) -> None:
        super().__init__(label="◀" if delta < 0 else "▶", disabled=disabled)
        self.dashboard, self.delta = dashboard, delta

    async def callback(self, interaction: discord.Interaction) -> None:
        self.dashboard.page += self.delta
        self.dashboard.render()
        await interaction.response.edit_message(view=self.dashboard)


class BoosterListView(BaseV2LayoutView):
    def __init__(self, author_id: int, status: str, lines: list[str]) -> None:
        super().__init__(author_id=author_id)
        self.status, self.lines, self.page = status, lines, 0
        self.render()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await notice(interaction, "Chỉ người mở bảng mới đổi được trang.", danger=True)
        return False

    def render(self) -> None:
        self.clear_items()
        pages = max(1, (len(self.lines) + 9) // 10)
        self.page = max(0, min(self.page, pages - 1))
        rows = [discord.ui.ActionRow(BoosterPageButton(self, -1, self.page == 0), BoosterPageButton(self, 1, self.page == pages - 1))] if pages > 1 else []
        body = "\n".join(self.lines[self.page * 10:self.page * 10 + 10]) or "Chưa có thành viên boost."
        self.add_item(ComponentV2Factory.build_container(title=f"💖 Booster · {self.page + 1}/{pages}", sections=[self.status, body], accent_color=0xF47FFF, action_rows=rows))
