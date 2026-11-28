from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Self, cast

import discord

from bot.database.models import TempVoiceRoom
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    user_avatar_url,
)
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.cogs.temp_voice import TempVoice
    from bot.main import Moonys


async def notice(interaction: discord.Interaction, text: str) -> None:
    view = ComponentV2Factory.build_card(title="🔊 Phòng voice", sections=[text])
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


BUTTONS = (("rename", "✏️ Đổi tên"), ("limit", "👥 Giới hạn"), ("lock", "🔒 Khóa / Mở"),
           ("hide", "👻 Ẩn / Hiện"), ("bitrate", "🔊 Bitrate"), ("permit", "✅ Cho phép"),
           ("block", "🚫 Chặn / Đuổi"), ("unblock", "🔄 Gỡ chặn"), ("owner", "👑 Chủ phòng"), ("save", "💾 Lưu mặc định"))


class TempVoiceButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tv_(?P<action>rename|limit|lock|hide|bitrate|permit|block|unblock|owner|save):(?P<channel>\d+)"):
    def __init__(self, action: str, channel_id: int, label: str = "Phòng voice") -> None:
        super().__init__(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"tv_{action}:{channel_id}"))
        self.action, self.channel_id = action, channel_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(match["action"], int(match["channel"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("TempVoice | None", cast("Moonys", interaction.client).get_cog("TempVoice"))
        if cog is None:
            await notice(interaction, "Hệ thống phòng tạm hiện không khả dụng.")
            return
        await cog.button(interaction, self.channel_id, self.action)


def room_panel(room: TempVoiceRoom, owner: discord.Member | None, lang: str = "vi") -> BaseV2LayoutView:
    state = t(lang, "tempvoice.locked" if room.locked else "tempvoice.unlocked") + " • " + t(lang, "tempvoice.hidden" if room.hidden else "tempvoice.visible")
    owner_line = f"<@{room.owner_id}>" + (t(lang, "tempvoice.owner_left") if room.owner_left_at else "")
    text = t(lang, "tempvoice.summary", owner=owner_line, name=discord.utils.escape_markdown(room.name), state=state,
             limit=room.user_limit or t(lang, "tempvoice.unlimited"), bitrate=room.bitrate // 1000,
             permitted=len(room.permitted_user_ids), blocked=len(room.blocked_user_ids))
    buttons = [TempVoiceButton(action, room.channel_id, t(lang, "tempvoice." + action)) for action, _label in BUTTONS]
    rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(*buttons[:5]), discord.ui.ActionRow(*buttons[5:])]
    return ComponentV2Factory.build_card(title=t(lang, "tempvoice.panel"), sections=[text],
        thumbnail_url=user_avatar_url(owner), accent_color=V2Palette.BRAND, action_rows=rows, timeout=None)


class RoomValueModal(discord.ui.Modal, title="Chỉnh phòng voice"):
    def __init__(self, cog: TempVoice, channel_id: int, action: str) -> None:
        super().__init__()
        self.cog, self.channel_id, self.action = cog, channel_id, action
        self.value: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tên phòng" if action == "rename" else "Giới hạn người (0–99)", max_length=100 if action == "rename" else 2)
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.perform(interaction, self.channel_id, self.action, str(self.value))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:  # type: ignore[override]
        await notice(interaction, "Không thể hoàn tất thao tác. Vui lòng thử lại.")


class MemberPicker(discord.ui.UserSelect["PickerView"]):
    def __init__(self) -> None:
        super().__init__(placeholder="Chọn một thành viên", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.cog.perform(interaction, self.view.channel_id, self.view.action, self.values[0].id)


class BitratePicker(discord.ui.Select["PickerView"]):
    def __init__(self, maximum: int) -> None:
        options = [discord.SelectOption(label=f"{value} kbps", value=str(value * 1000)) for value in (32, 64, 96, 128, 256, 384) if value * 1000 <= maximum]
        if not options:
            options = [discord.SelectOption(label=f"{maximum // 1000} kbps", value=str(maximum))]
        super().__init__(placeholder="Chọn bitrate", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.cog.perform(interaction, self.view.channel_id, "bitrate", int(self.values[0]))


class PickerView(BaseV2LayoutView):
    def __init__(self, cog: TempVoice, channel_id: int, action: str, actor_id: int, maximum: int) -> None:
        super().__init__(author_id=actor_id, timeout=120)
        self.cog, self.channel_id, self.action = cog, channel_id, action
        select = BitratePicker(maximum) if action == "bitrate" else MemberPicker()
        self.add_item(ComponentV2Factory.build_container(title="🔊 Chọn thiết lập", action_rows=[discord.ui.ActionRow(select)]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await notice(interaction, "Chỉ người mở bảng mới được thao tác.")
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, "Không thể hoàn tất thao tác. Vui lòng thử lại.")


class SetupChannelSelect(discord.ui.ChannelSelect["TempVoiceSetup"]):
    def __init__(self, category: bool) -> None:
        self.category = category
        super().__init__(placeholder="Chọn danh mục phòng" if category else "Chọn kênh tạo phòng", channel_types=[discord.ChannelType.category if category else discord.ChannelType.voice])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        async with view.lock:
            cfg = await view.bot.db.get_temp_voice_config(view.guild.id)
            if not self.category and await view.bot.db.get_temp_voice_room(self.values[0].id):
                await notice(interaction, "Không thể dùng phòng tạm làm kênh tạo phòng.")
                return
            if self.category:
                cfg.category_id = self.values[0].id
            else:
                cfg.hub_channel_id = self.values[0].id
            await view.bot.db.upsert_temp_voice_config(cfg)
            await view.build()
            await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class DefaultsModal(discord.ui.Modal, title="Mặc định phòng voice"):
    def __init__(self, view: TempVoiceSetup) -> None:
        super().__init__()
        self.parent = view
        self.name_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tên ({user}, {count})", default=view.config.default_name_template, max_length=100)
        self.limit_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Giới hạn người (0–99)", default=str(view.config.default_user_limit), max_length=2)
        self.bitrate_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Bitrate kbps (8–384)", default=str(view.config.default_bitrate // 1000), max_length=3)
        self.max_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Số phòng tối đa (1–50)", default=str(view.config.max_rooms_per_guild), max_length=2)
        for item in (self.name_input, self.limit_input, self.bitrate_input, self.max_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.parent.authorized(interaction):
            return
        try:
            limit, bitrate, maximum = int(str(self.limit_input)), int(str(self.bitrate_input)), int(str(self.max_input))
            if not (0 <= limit <= 99 and 8 <= bitrate <= 384 and 1 <= maximum <= 50 and str(self.name_input).strip()):
                raise ValueError
        except ValueError:
            await notice(interaction, "Giá trị không hợp lệ; hãy kiểm tra lại giới hạn và bitrate.")
            return
        async with self.parent.lock:
            cfg = await self.parent.bot.db.get_temp_voice_config(self.parent.guild.id)
            cfg.default_name_template, cfg.default_user_limit, cfg.default_bitrate, cfg.max_rooms_per_guild = str(self.name_input).strip(), limit, bitrate * 1000, maximum
            await self.parent.bot.db.upsert_temp_voice_config(cfg)
            await self.parent.build()
            await interaction.response.edit_message(view=self.parent, allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:  # type: ignore[override]
        await notice(interaction, "Không thể lưu thiết lập. Vui lòng thử lại.")


class SetupButton(discord.ui.Button["TempVoiceSetup"]):
    def __init__(self, action: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if self.action == "defaults":
            await interaction.response.send_modal(DefaultsModal(view))
            return
        await interaction.response.defer()
        async with view.lock:
            cfg = await view.bot.db.get_temp_voice_config(view.guild.id)
            if self.action == "toggle":
                cfg.enabled = not cfg.enabled
                await view.bot.db.upsert_temp_voice_config(cfg)
            elif self.action == "cleanup":
                await view.cog.engine.reconcile(view.guild)
            elif self.action == "create":
                category = await view.guild.create_category("🔊・PHÒNG VOICE TỰ ĐỘNG", reason="Moonys • thiết lập phòng voice")
                hub = None
                try:
                    hub = await view.guild.create_voice_channel("➕・Tạo Phòng Voice", category=category, reason="Moonys • thiết lập phòng voice")
                    cfg.category_id, cfg.hub_channel_id = category.id, hub.id
                    await view.bot.db.upsert_temp_voice_config(cfg)
                except Exception:
                    if hub is not None:
                        await hub.delete(reason="Moonys • hoàn tác thiết lập")
                    await category.delete(reason="Moonys • hoàn tác thiết lập")
                    raise
            await view.build()
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())


class TempVoiceSetup(BaseV2LayoutView):
    def __init__(self, cog: TempVoice, guild: discord.Guild, actor_id: int) -> None:
        import asyncio

        from bot.database.models import TempVoiceConfig
        super().__init__(author_id=actor_id, timeout=600)
        self.cog, self.bot, self.guild = cog, cog.bot, guild
        self.config = TempVoiceConfig(guild.id)
        self.lock = asyncio.Lock()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        from bot.utils.checks import check_guild_owner
        if interaction.user.id != self.author_id or not await check_guild_owner(self.bot, self.guild, interaction.user):
            await notice(interaction, "Chỉ chủ server hoặc chủ bot mở bảng mới được thao tác.")
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, "Không thể hoàn tất thao tác. Hãy kiểm tra quyền của bot.")

    async def build(self) -> None:
        self.config = await self.bot.db.get_temp_voice_config(self.guild.id)
        cfg = self.config
        count = len(await self.bot.db.list_temp_voice_rooms(self.guild.id))
        summary = (f"{'🟢 ĐANG BẬT' if cfg.enabled else '🔴 ĐANG TẮT'}\nKênh tạo: <#{cfg.hub_channel_id}> • Danh mục: <#{cfg.category_id}>\n"
                   f"Phòng: {count}/{cfg.max_rooms_per_guild} • Giới hạn: {cfg.default_user_limit or 'không giới hạn'} • {cfg.default_bitrate // 1000} kbps\n"
                   f"Tên: {discord.utils.escape_markdown(cfg.default_name_template)} • Bị chặn: {len(cfg.blacklisted_user_ids)}")
        rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(SetupChannelSelect(False)), discord.ui.ActionRow(SetupChannelSelect(True)),
            discord.ui.ActionRow(SetupButton("create", "⚡ Tự tạo"), SetupButton("defaults", "⚙️ Mặc định"), SetupButton("toggle", "🔘 Bật / Tắt"), SetupButton("cleanup", "🧹 Dọn phòng"))]
        self.clear_items()
        self.add_item(ComponentV2Factory.build_container(title="🔊 Thiết lập phòng voice", sections=[summary], action_rows=rows))
