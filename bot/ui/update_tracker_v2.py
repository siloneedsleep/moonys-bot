from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, Self, cast
from uuid import uuid4

import discord

from bot.database.models import UpdateDraft, UpdateProgressRecord
from bot.services.gemini_service import GeminiError
from bot.services.update_tracker import (
    ReleaseDraft,
    build_manual_release,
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
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang

if TYPE_CHECKING:
    from bot.cogs.update_tracker import UpdateTracker
    from bot.main import Moonys

DRAFT_GONE_MESSAGE = "Bản nháp cập nhật này đã được đăng hoặc đã bị hủy trước đó."
DRAFT_OWNER_DENIED = "Chỉ Owner BOT đã mở bản nháp mới được thao tác."
_DRAFT_ID_PATTERN = r"[0-9a-f]{8}"


async def notice(
    interaction: discord.Interaction, text: str, *, danger: bool = False
) -> None:
    view = ComponentV2Factory.build_card(
        title="🌙 Moonys",
        sections=[text],
        accent_color=V2Palette.DANGER if danger else V2Palette.BRAND,
    )
    if interaction.response.is_done():
        await interaction.followup.send(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
    else:
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


def draft_release(draft: UpdateDraft) -> ReleaseDraft:
    return build_manual_release(draft.version_title, draft.raw_changes, draft.notes)


def _resolve_context(
    interaction: discord.Interaction,
) -> tuple[Moonys, UpdateTracker | None, discord.Guild | None]:
    bot = cast("Moonys", interaction.client)
    cog = cast("UpdateTracker | None", bot.get_cog("UpdateTracker"))
    guild = interaction.guild
    if guild is None:
        gid = getattr(interaction, "guild_id", None)
        if isinstance(gid, int) and gid > 0:
            guild = bot.get_guild(gid)
    return bot, cog, guild


def _extract_selected_id(
    select_item: Any, interaction: discord.Interaction
) -> int | None:
    values = getattr(select_item, "values", None)
    if values:
        first = values[0]
        raw_id = getattr(first, "id", first)
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        raw_values = data.get("values")
        if isinstance(raw_values, list) and raw_values:
            try:
                return int(raw_values[0])
            except (TypeError, ValueError):
                return None
    return None


def update_card(
    record: UpdateProgressRecord,
    guild: discord.Guild | None,
    now: float,
    *,
    ping: bool = False,
) -> BaseV2LayoutView:
    percentage = progress_percent(record, now)
    accent = (
        V2Palette.DANGER
        if record.status == "cancelled"
        else V2Palette.SUCCESS
        if percentage == 100
        else V2Palette.WARNING
        if percentage >= 80
        else V2Palette.BRAND
    )
    box = ComponentV2Factory.build_container(
        title=discord.utils.escape_mentions(record.release_name),
        subtitle=(
            "🟢 ĐÃ HOÀN TẤT"
            if record.status == "completed"
            else "🔴 ĐÃ HỦY"
            if record.status == "cancelled"
            else "🟣 ĐANG CẬP NHẬT"
        ),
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
        super().__init__(
            label="✍️ Nhập chi tiết cập nhật", style=discord.ButtonStyle.primary
        )
        self.modal, self.owner_id = modal, owner_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id or not await _is_bot_owner_only(
            self.modal.cog.bot, interaction.user
        ):
            await notice(
                interaction,
                "Chỉ Owner BOT đã mở bảng mới được thao tác.",
                danger=True,
            )
            return
        await interaction.response.send_modal(self.modal)


class UpdateDraftModal(discord.ui.Modal, title="Soạn cập nhật Moonys"):
    def __init__(
        self,
        cog: UpdateTracker,
        owner_id: int,
        channel_id: int | None,
        role_id: int | None,
        banner: str | None,
        duration: int | None,
    ) -> None:
        super().__init__(timeout=600)
        self.cog, self.owner_id, self.channel_id = cog, owner_id, channel_id
        self.role_id, self.banner, self.duration = role_id, banner, duration
        self.version: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Tiêu đề / Phiên bản", required=False, max_length=180
        )
        self.notes: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Nội dung cập nhật",
            style=discord.TextStyle.paragraph,
            max_length=2500,
        )
        self.impact: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Ghi chú & ảnh hưởng (tùy chọn)",
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=800,
        )
        self.when: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Thời gian tiến trình (15m, 1h30m)",
            required=duration is None,
            max_length=100,
        )
        for item in (self.version, self.notes, self.impact, self.when):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if (
            interaction.user.id != self.owner_id
            or not await _is_bot_owner_only(self.cog.bot, interaction.user)
            or interaction.guild is None
        ):
            await notice(interaction, "Chỉ Owner BOT mới được tạo cập nhật.", danger=True)
            return
        try:
            raw_duration = str(self.when).strip()
            duration = (
                parse_update_duration(raw_duration) if raw_duration else self.duration
            )
            if duration is None:
                raise ValueError("Hãy nhập thời gian tiến trình.")
            raw_changes = str(self.notes).strip()
            if not raw_changes:
                raise ValueError("Hãy nhập danh sách thay đổi.")
        except ValueError as exc:
            await notice(interaction, str(exc), danger=True)
            return
        await interaction.response.defer(ephemeral=True)
        lang = await guild_lang(self.cog.bot, interaction.guild.id)
        target_cid = self.channel_id or interaction.channel_id
        version_title = str(self.version).strip()
        impact_notes = str(self.impact).strip()
        ai_manual_body: str | None = None
        pool = getattr(self.cog.bot, "gemini_pool", None)
        if pool is not None and pool.has_available_keys:
            try:
                ai_release = await self.cog.generate_ai_release(
                    raw_changes=raw_changes,
                    version_title=version_title,
                    notes=impact_notes,
                )
            except GeminiError:
                ai_release = None
            if ai_release is not None:
                if not version_title:
                    version_title = ai_release.release_name
                rendered_body = ai_release.body()
                if rendered_body:
                    ai_manual_body = rendered_body

        draft_record: UpdateDraft | None = None
        for _ in range(5):
            candidate_id = uuid4().hex[:8]
            candidate = UpdateDraft(
                guild_id=interaction.guild.id,
                id=int(candidate_id, 16),
                draft_id=candidate_id,
                owner_id=self.owner_id,
                version_title=version_title,
                raw_changes=raw_changes,
                notes=impact_notes,
                manual_body=ai_manual_body,
                duration_seconds=duration,
                target_channel_id=target_cid,
                ping_role_id=self.role_id,
                banner_url=self.banner,
                created_at=self.cog.clock(),
            )
            try:
                await self.cog.bot.db.create_update_draft(candidate)
                draft_record = candidate
                break
            except ValueError:
                continue
        if draft_record is None:
            await notice(
                interaction,
                "Không thể khởi tạo mã bản nháp. Hãy thử lại.",
                danger=True,
            )
            return
        view = UpdatePreview.from_draft(
            self.cog, interaction.guild, draft_record, lang=lang
        )
        message = await interaction.followup.send(
            view=view,
            ephemeral=True,
            wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = message

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any] | None = None,
    ) -> None:
        await notice(
            interaction, "Không thể soạn bản cập nhật. Hãy thử lại sau.", danger=True
        )


class UpdateEditModal(discord.ui.Modal, title="Sửa nội dung cập nhật"):
    def __init__(self, draft: UpdateDraft) -> None:
        super().__init__(timeout=300)
        self.draft_id = draft.draft_id
        release = draft_release(draft)
        self.heading: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Tiêu đề", default=release.release_name, max_length=180
        )
        self.content: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Nội dung",
            default=draft.manual_body or release.body(),
            style=discord.TextStyle.paragraph,
            max_length=2600,
        )
        self.add_item(self.heading)
        self.add_item(self.content)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        heading = str(self.heading).strip()[:180]
        content = str(self.content).strip()[:2600]
        if not heading or not content:
            await notice(
                interaction, "Tiêu đề và nội dung không được để trống.", danger=True
            )
            return
        async with bot.locks.for_key(("update_draft", guild.id, self.draft_id)):
            draft = await bot.db.get_update_draft(guild.id, self.draft_id)
            if draft is None:
                await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
                return
            if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
                bot, interaction.user
            ):
                await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
                return
            await interaction.response.defer()
            draft.version_title = heading
            draft.manual_body = content
            await bot.db.update_update_draft(draft)
            updated_view = UpdatePreview.from_draft(cog, guild, draft)
            await interaction.edit_original_response(
                view=updated_view, allowed_mentions=discord.AllowedMentions.none()
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any] | None = None,
    ) -> None:
        await notice(interaction, "Không thể lưu bản nháp. Hãy thử lại.", danger=True)


class UpdateDraftChannelSelect(
    discord.ui.DynamicItem[discord.ui.ChannelSelect[Any]],
    template=rf"upd:ch:(?P<draft_id>{_DRAFT_ID_PATTERN})",
):
    def __init__(
        self,
        draft_id: str,
        *,
        disabled: bool = False,
        item: discord.ui.ChannelSelect[Any] | None = None,
    ) -> None:
        select = item or discord.ui.ChannelSelect(
            custom_id=f"upd:ch:{draft_id}",
            placeholder="📢 Chọn kênh đăng",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            disabled=disabled,
        )
        select.disabled = disabled
        super().__init__(select)
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(
            match["draft_id"], item=cast(discord.ui.ChannelSelect[Any], item)
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        selected_channel_id = _extract_selected_id(self.item, interaction)
        if selected_channel_id is None:
            await notice(interaction, "Kênh đã chọn không hợp lệ.", danger=True)
            return
        async with bot.locks.for_key(("update_draft", guild.id, self.draft_id)):
            draft = await bot.db.get_update_draft(guild.id, self.draft_id)
            if draft is None:
                await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
                return
            if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
                bot, interaction.user
            ):
                await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
                return
            await interaction.response.defer()
            draft.target_channel_id = selected_channel_id
            await bot.db.update_update_draft(draft)
            updated_view = UpdatePreview.from_draft(cog, guild, draft)
            await interaction.edit_original_response(
                view=updated_view, allowed_mentions=discord.AllowedMentions.none()
            )


class UpdateDraftRoleSelect(
    discord.ui.DynamicItem[discord.ui.RoleSelect[Any]],
    template=rf"upd:role:(?P<draft_id>{_DRAFT_ID_PATTERN})",
):
    def __init__(
        self,
        draft_id: str,
        *,
        disabled: bool = False,
        item: discord.ui.RoleSelect[Any] | None = None,
    ) -> None:
        select = item or discord.ui.RoleSelect(
            custom_id=f"upd:role:{draft_id}",
            placeholder="🔔 Chọn hoặc bỏ role thông báo",
            min_values=0,
            max_values=1,
            disabled=disabled,
        )
        select.disabled = disabled
        super().__init__(select)
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["draft_id"], item=cast(discord.ui.RoleSelect[Any], item))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        selected_role_id = _extract_selected_id(self.item, interaction)
        if selected_role_id is not None and selected_role_id == guild.id:
            await notice(
                interaction, "Không dùng @everyone làm role thông báo.", danger=True
            )
            return
        async with bot.locks.for_key(("update_draft", guild.id, self.draft_id)):
            draft = await bot.db.get_update_draft(guild.id, self.draft_id)
            if draft is None:
                await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
                return
            if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
                bot, interaction.user
            ):
                await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
                return
            await interaction.response.defer()
            draft.ping_role_id = selected_role_id
            await bot.db.update_update_draft(draft)
            updated_view = UpdatePreview.from_draft(cog, guild, draft)
            await interaction.edit_original_response(
                view=updated_view, allowed_mentions=discord.AllowedMentions.none()
            )


class UpdateDraftRunButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=rf"upd:run:(?P<draft_id>{_DRAFT_ID_PATTERN})",
):
    def __init__(self, draft_id: str, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="🚀 Đăng & chạy",
                style=discord.ButtonStyle.success,
                custom_id=f"upd:run:{draft_id}",
                disabled=disabled,
            )
        )
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["draft_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        async with bot.locks.for_key(("update_draft", guild.id, self.draft_id)):
            draft = await bot.db.get_update_draft(guild.id, self.draft_id)
            if draft is None:
                await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
                return
            if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
                bot, interaction.user
            ):
                await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
                return
            await interaction.response.defer()
            try:
                record, message = await cog.publish_draft(
                    draft, guild, fallback_channel_id=interaction.channel_id
                )
            except (
                discord.HTTPException,
                discord.RateLimited,
                ValueError,
                TypeError,
                OSError,
                TimeoutError,
            ):
                await notice(
                    interaction,
                    "Không thể đăng thông báo. Hãy kiểm tra kênh và thử lại.",
                    danger=True,
                )
                return
            await bot.db.delete_update_draft(guild.id, self.draft_id)
            done_view = UpdatePreview.from_draft(
                cog,
                guild,
                draft,
                disabled=True,
                status_note=(
                    f"✅ Dạ papa, con đã đăng tiến trình `{record.tracker_id}` rồi ạ: "
                    f"[Mở thông báo]({message.jump_url})"
                ),
            )
            await interaction.edit_original_response(
                view=done_view, allowed_mentions=discord.AllowedMentions.none()
            )


class UpdateDraftEditButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=rf"upd:edit:(?P<draft_id>{_DRAFT_ID_PATTERN})",
):
    def __init__(self, draft_id: str, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="✏️ Sửa",
                style=discord.ButtonStyle.secondary,
                custom_id=f"upd:edit:{draft_id}",
                disabled=disabled,
            )
        )
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["draft_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        draft = await bot.db.get_update_draft(guild.id, self.draft_id)
        if draft is None:
            await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
            return
        if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
            bot, interaction.user
        ):
            await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
            return
        await interaction.response.send_modal(UpdateEditModal(draft))


class UpdateDraftCancelButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=rf"upd:cancel:(?P<draft_id>{_DRAFT_ID_PATTERN})",
):
    def __init__(self, draft_id: str, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="❌ Hủy",
                style=discord.ButtonStyle.danger,
                custom_id=f"upd:cancel:{draft_id}",
                disabled=disabled,
            )
        )
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["draft_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot, cog, guild = _resolve_context(interaction)
        if guild is None or cog is None:
            await notice(
                interaction, "Hệ thống cập nhật hiện không khả dụng.", danger=True
            )
            return
        async with bot.locks.for_key(("update_draft", guild.id, self.draft_id)):
            draft = await bot.db.get_update_draft(guild.id, self.draft_id)
            if draft is None:
                await notice(interaction, DRAFT_GONE_MESSAGE, danger=True)
                return
            if interaction.user.id != draft.owner_id or not await _is_bot_owner_only(
                bot, interaction.user
            ):
                await notice(interaction, DRAFT_OWNER_DENIED, danger=True)
                return
            await interaction.response.defer()
            await bot.db.delete_update_draft(guild.id, self.draft_id)
            cancelled_view = UpdatePreview.from_draft(
                cog,
                guild,
                draft,
                disabled=True,
                status_note="🛑 Dạ papa, con đã hủy bản nháp cập nhật này rồi ạ.",
            )
            await interaction.edit_original_response(
                view=cancelled_view, allowed_mentions=discord.AllowedMentions.none()
            )


class UpdatePreview(BaseV2LayoutView):
    def __init__(
        self,
        cog: UpdateTracker,
        guild: discord.Guild,
        owner_id: int,
        channel_id: int | None,
        role_id: int | None,
        banner: str | None,
        duration: int,
        draft: ReleaseDraft,
        version: str,
        notes: str,
        impact: str,
        lang: str = DEFAULT_LANGUAGE,
        *,
        draft_id: str = "00000000",
        manual_body: str | None = None,
        disabled: bool = False,
        status_note: str | None = None,
    ) -> None:
        super().__init__(author_id=None, lang=lang, timeout=None)
        self.cog, self.bot, self.guild, self.owner_id = cog, cog.bot, guild, owner_id
        self.channel_id, self.role_id, self.banner, self.duration = (
            channel_id,
            role_id,
            banner,
            duration,
        )
        self.draft, self.version, self.notes, self.impact = (
            draft,
            version,
            notes,
            impact,
        )
        self.draft_id = (
            draft_id
            if len(draft_id) == 8 and all(c in "0123456789abcdef" for c in draft_id)
            else "00000000"
        )
        self.manual_body = manual_body
        self.disabled = disabled
        self.status_note = status_note
        self.done = disabled
        self.build()

    @classmethod
    def from_draft(
        cls,
        cog: UpdateTracker,
        guild: discord.Guild,
        record: UpdateDraft,
        *,
        lang: str = DEFAULT_LANGUAGE,
        disabled: bool = False,
        status_note: str | None = None,
    ) -> Self:
        return cls(
            cog,
            guild,
            record.owner_id,
            record.target_channel_id,
            record.ping_role_id,
            record.banner_url,
            record.duration_seconds,
            draft_release(record),
            record.version_title,
            record.raw_changes,
            record.notes,
            lang,
            draft_id=record.draft_id,
            manual_body=record.manual_body,
            disabled=disabled,
            status_note=status_note,
        )

    def to_draft_record(self) -> UpdateDraft:
        return UpdateDraft(
            guild_id=self.guild.id,
            id=int(self.draft_id, 16),
            draft_id=self.draft_id,
            owner_id=self.owner_id,
            version_title=self.version or self.draft.release_name,
            raw_changes=self.notes,
            notes=self.impact,
            manual_body=self.manual_body or self.draft.body(),
            duration_seconds=self.duration,
            target_channel_id=self.channel_id,
            ping_role_id=self.role_id,
            banner_url=self.banner,
            created_at=time.time(),
        )

    def build(self) -> None:
        self.clear_items()
        now = time.time()
        record = UpdateProgressRecord(
            self.guild.id,
            0,
            channel_id=self.channel_id or 0,
            creator_id=self.owner_id,
            release_name=self.draft.release_name,
            body_markdown=self.manual_body or self.draft.body(),
            banner_url=self.banner,
            notify_role_id=self.role_id,
            started_at=now,
            end_at=now + self.duration,
        )
        sample = update_card(record, self.guild, now)
        for item in list(sample.children):
            sample.remove_item(item)
            self.add_item(item)
        channel_label = f"<#{self.channel_id}>" if self.channel_id else "Kênh hiện tại"
        role_label = f"<@&{self.role_id}>" if self.role_id else "Không"
        summary_lines = [
            f"Mã nháp: `{self.draft_id}` · Kênh: {channel_label} · Role: {role_label} · Thời gian: {self.duration}s"
        ]
        if self.status_note:
            summary_lines.append(self.status_note)
        self.add_item(
            ComponentV2Factory.build_container(
                sections=summary_lines,
                action_rows=[
                    discord.ui.ActionRow(
                        UpdateDraftChannelSelect(self.draft_id, disabled=self.disabled)
                    ),
                    discord.ui.ActionRow(
                        UpdateDraftRoleSelect(self.draft_id, disabled=self.disabled)
                    ),
                    discord.ui.ActionRow(
                        UpdateDraftRunButton(self.draft_id, disabled=self.disabled),
                        UpdateDraftEditButton(self.draft_id, disabled=self.disabled),
                        UpdateDraftCancelButton(self.draft_id, disabled=self.disabled),
                    ),
                ],
                accent_color=V2Palette.SUCCESS if self.status_note and self.status_note.startswith("✅") else V2Palette.SLATE,
                footer_text=None,
            )
        )
