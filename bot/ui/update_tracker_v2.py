from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import discord

from bot.database.models import UpdateProgressRecord
from bot.services.gemini_service import GeminiError
from bot.services.update_tracker import (
    ReleaseDraft,
    generate_release,
    parse_update_duration,
    progress_percent,
    render_update_progress_block,
)
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
)
from bot.utils.checks import _is_bot_owner_only
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.cogs.update_tracker import UpdateTracker


async def notice(interaction: discord.Interaction, text: str, *, danger: bool = False) -> None:
    view = ComponentV2Factory.build_card(
        title="🌙 Moonys", sections=[text],
        accent_color=V2Palette.DANGER if danger else V2Palette.BRAND,
    )
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def update_card(record: UpdateProgressRecord, guild: discord.Guild | None, now: float, *, ping: bool = False) -> BaseV2LayoutView:
    percentage = progress_percent(record, now)
    accent = V2Palette.DANGER if record.status == "cancelled" else V2Palette.SUCCESS if percentage == 100 else V2Palette.WARNING if percentage >= 80 else V2Palette.BRAND
    box = ComponentV2Factory.build_container(
        title=discord.utils.escape_mentions(record.release_name),
        subtitle="🟢 ĐÃ HOÀN TẤT" if record.status == "completed" else "🔴 ĐÃ HỦY" if record.status == "cancelled" else "🟣 ĐANG CẬP NHẬT",
        sections=[discord.utils.escape_mentions(record.body_markdown)],
        thumbnail_url=guild_icon_url(guild) if guild else None,
        banner_url=record.banner_url,
        accent_color=accent,
        footer_text=None,
        max_text_budget=3300,
    )
    box.add_item(ComponentV2Factory.separator())
    box.add_item(discord.ui.TextDisplay(render_update_progress_block(record, now)))
    view = BaseV2LayoutView(timeout=None)
    if ping and record.notify_role_id:
        view.add_item(discord.ui.TextDisplay(f"<@&{record.notify_role_id}>"))
    view.add_item(box)
    return view


class OpenUpdateButton(discord.ui.Button[Any]):
    def __init__(self, modal: UpdateDraftModal, owner_id: int) -> None:
        super().__init__(label="✍️ Nhập chi tiết cập nhật", style=discord.ButtonStyle.primary)
        self.modal, self.owner_id = modal, owner_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id or not await _is_bot_owner_only(self.modal.cog.bot, interaction.user):
            await notice(interaction, "Chỉ Owner BOT đã mở bảng mới được thao tác.", danger=True)
            return
        await interaction.response.send_modal(self.modal)


class UpdateDraftModal(discord.ui.Modal, title="Soạn cập nhật Moonys"):
    def __init__(self, cog: UpdateTracker, owner_id: int, channel_id: int, role_id: int | None, banner: str | None, duration: int | None) -> None:
        super().__init__(timeout=600)
        self.cog, self.owner_id, self.channel_id = cog, owner_id, channel_id
        self.role_id, self.banner, self.duration = role_id, banner, duration
        self.version: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Phiên bản / gợi ý tên", required=False, max_length=180)
        self.notes: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Danh sách thay đổi thô", style=discord.TextStyle.paragraph, max_length=3000)
        self.impact: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Ghi chú & ảnh hưởng hệ thống", required=False, style=discord.TextStyle.paragraph, max_length=1000)
        self.when: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Thời gian tiến trình (15m, 1h30m)", required=duration is None, max_length=100)
        for item in (self.version, self.notes, self.impact, self.when):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id or not await _is_bot_owner_only(self.cog.bot, interaction.user) or interaction.guild is None:
            await notice(interaction, "Chỉ Owner BOT mới được tạo cập nhật.", danger=True)
            return
        try:
            raw_duration = str(self.when).strip()
            duration = parse_update_duration(raw_duration) if raw_duration else self.duration
            if duration is None:
                raise ValueError("Hãy nhập thời gian tiến trình.")
            notes = str(self.notes).strip()
            if not notes:
                raise ValueError("Hãy nhập danh sách thay đổi.")
        except ValueError as exc:
            await notice(interaction, str(exc), danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        lang = await guild_lang(self.cog.bot, interaction.guild.id)
        try:
            draft = await generate_release(
                self.cog.bot.settings.gemini_api_key,
                self.cog.bot.settings.gemini_update_model
                or self.cog.bot.settings.gemini_status_model,
                str(self.version),
                notes,
                str(self.impact),
                pool=getattr(self.cog.bot, "gemini_pool", None),
                fallback_model=self.cog.bot.settings.gemini_model,
            )
        except GeminiError as exc:
            await notice(interaction, t(lang, exc.key), danger=True)
            return
        view = UpdatePreview(self.cog, interaction.guild, self.owner_id, self.channel_id, self.role_id, self.banner, duration, draft, str(self.version), notes, str(self.impact), lang)
        message = await interaction.followup.send(view=view, ephemeral=True, wait=True, allowed_mentions=discord.AllowedMentions.none())
        view.message = message

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any] | None = None) -> None:
        await notice(interaction, "Không thể soạn bản cập nhật. Hãy thử lại sau.", danger=True)


class UpdateChannelSelect(discord.ui.ChannelSelect["UpdatePreview"]):
    def __init__(self) -> None:
        super().__init__(placeholder="📢 Chọn kênh đăng", channel_types=[discord.ChannelType.text, discord.ChannelType.news])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await interaction.response.defer()
        async with self.view.lock:
            if self.view.done:
                await notice(interaction, "Bản nháp đã đóng.", danger=True)
                return
            self.view.channel_id = self.values[0].id
            self.view.build()
            await interaction.edit_original_response(view=self.view, allowed_mentions=discord.AllowedMentions.none())


class UpdateRoleSelect(discord.ui.RoleSelect["UpdatePreview"]):
    def __init__(self) -> None:
        super().__init__(placeholder="🔔 Chọn hoặc bỏ role thông báo", min_values=0, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await interaction.response.defer()
        async with self.view.lock:
            if self.view.done:
                await notice(interaction, "Bản nháp đã đóng.", danger=True)
                return
            role = self.values[0] if self.values else None
            if role is not None and role.id == self.view.guild.id:
                await notice(interaction, "Không dùng @everyone làm role thông báo.", danger=True)
                return
            self.view.role_id = role.id if role else None
            self.view.build()
            await interaction.edit_original_response(view=self.view, allowed_mentions=discord.AllowedMentions.none())


class UpdateEditModal(discord.ui.Modal, title="Sửa nội dung cập nhật"):
    def __init__(self, parent: UpdatePreview) -> None:
        super().__init__(timeout=300)
        self.parent_view = parent
        self.heading: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tiêu đề", default=parent.draft.release_name, max_length=180)
        self.content: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Nội dung", default=parent.manual_body or parent.draft.body(), style=discord.TextStyle.paragraph, max_length=2600)
        self.add_item(self.heading)
        self.add_item(self.content)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.parent_view
        if not await view.authorized(interaction):
            return
        await interaction.response.defer()
        async with view.lock:
            if view.done:
                await notice(interaction, "Bản nháp đã đóng.", danger=True)
                return
            view.draft.release_name = str(self.heading).strip()[:180]
            view.manual_body = str(self.content).strip()[:2600]
            if not view.draft.release_name or not view.manual_body:
                await notice(interaction, "Tiêu đề và nội dung không được để trống.", danger=True)
                return
            view.build()
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any] | None = None) -> None:
        await notice(interaction, "Không thể lưu bản nháp. Hãy thử lại.", danger=True)


class UpdateAction(discord.ui.Button["UpdatePreview"]):
    def __init__(self, action: str, label: str, style: discord.ButtonStyle) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if self.action == "edit":
            await interaction.response.send_modal(UpdateEditModal(view))
            return
        await interaction.response.defer()
        async with view.lock:
            if view.done:
                await notice(interaction, "Bản nháp đã đóng.", danger=True)
                return
            if self.action == "rewrite":
                try:
                    view.draft = await generate_release(
                        view.bot.settings.gemini_api_key,
                        view.bot.settings.gemini_update_model
                        or view.bot.settings.gemini_status_model,
                        view.version,
                        view.notes,
                        view.impact,
                        pool=getattr(view.bot, "gemini_pool", None),
                        fallback_model=view.bot.settings.gemini_model,
                    )
                except GeminiError as exc:
                    await notice(interaction, t(view.lang, exc.key), danger=True)
                    return
                view.manual_body = None
                view.build()
                await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
                return
            if self.action == "publish":
                try:
                    record, message = await view.cog.publish(view)
                except (discord.HTTPException, discord.RateLimited, ValueError, TypeError, OSError, TimeoutError):
                    await notice(interaction, "Không thể đăng thông báo. Hãy kiểm tra kênh và thử lại.", danger=True)
                    return
                text = f"Đã đăng tiến trình `{record.tracker_id}`: [Mở thông báo]({message.jump_url})"
            else:
                text = "Đã hủy bản nháp cập nhật."
            view.done = True
            view.stop()
            result = ComponentV2Factory.build_card(title="🌙 Cập nhật Moonys", sections=[text], accent_color=V2Palette.SUCCESS)
            await interaction.edit_original_response(view=result, allowed_mentions=discord.AllowedMentions.none())


class UpdatePreview(BaseV2LayoutView):
    def __init__(self, cog: UpdateTracker, guild: discord.Guild, owner_id: int, channel_id: int, role_id: int | None, banner: str | None, duration: int, draft: ReleaseDraft, version: str, notes: str, impact: str, lang: str) -> None:
        super().__init__(author_id=None, lang=lang, timeout=600)
        self.cog, self.bot, self.guild, self.owner_id = cog, cog.bot, guild, owner_id
        self.channel_id, self.role_id, self.banner, self.duration = channel_id, role_id, banner, duration
        self.draft, self.version, self.notes, self.impact = draft, version, notes, impact
        self.manual_body: str | None = None
        self.lock = asyncio.Lock()
        self.build()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        if self.done or interaction.user.id != self.owner_id or not await _is_bot_owner_only(self.bot, interaction.user):
            await notice(interaction, "Chỉ Owner BOT đã mở bản nháp mới được thao tác.", danger=True)
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, "Không thể cập nhật bản nháp. Hãy thử lại.", danger=True)

    def build(self) -> None:
        self.clear_items()
        now = time.time()
        record = UpdateProgressRecord(self.guild.id, 0, channel_id=self.channel_id, creator_id=self.owner_id,
            release_name=self.draft.release_name, body_markdown=self.manual_body or self.draft.body(),
            banner_url=self.banner, notify_role_id=self.role_id, started_at=now, end_at=now + self.duration)
        sample = update_card(record, self.guild, now)
        for item in list(sample.children):
            sample.remove_item(item)
            self.add_item(item)
        self.add_item(ComponentV2Factory.build_container(
            sections=[f"Kênh: <#{self.channel_id}> · Role: {f'<@&{self.role_id}>' if self.role_id else 'Không'} · Thời gian: {self.duration}s"],
            action_rows=[
                discord.ui.ActionRow(UpdateChannelSelect()),
                discord.ui.ActionRow(UpdateRoleSelect()),
                discord.ui.ActionRow(
                    UpdateAction("publish", "🚀 Đăng & chạy", discord.ButtonStyle.success),
                    UpdateAction("rewrite", "🔄 Viết lại", discord.ButtonStyle.primary),
                    UpdateAction("edit", "✏️ Sửa", discord.ButtonStyle.secondary),
                    UpdateAction("cancel", "❌ Hủy", discord.ButtonStyle.danger),
                ),
            ], accent_color=V2Palette.SLATE, footer_text=None,
        ))
