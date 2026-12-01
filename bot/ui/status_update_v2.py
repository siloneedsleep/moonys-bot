from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import discord

from bot.services.gemini_service import GeminiError
from bot.services.status_update import Announcement, generate_status, role_text
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    sanitize_url,
    user_avatar_url,
)
from bot.utils.checks import check_guild_owner
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys


def announcement_card(draft: Announcement, guild: discord.Guild, bot: Moonys, role_id: int | None) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(title=draft.title, subtitle=draft.subtitle, sections=[role_text(draft, role_id)],
        thumbnail_url=guild_icon_url(guild) or user_avatar_url(bot.user), banner_url=draft.banner,
        accent_color=draft.color, footer_text=draft.footer, brand=guild.name)


async def notice(interaction: discord.Interaction, message: str) -> None:
    view = ComponentV2Factory.build_card(title="Moonys", sections=[message], accent_color=V2Palette.WARNING)
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True)
    else:
        await interaction.response.send_message(view=view, ephemeral=True)


class ChannelPicker(discord.ui.ChannelSelect["StatusPreview"]):
    def __init__(self) -> None:
        super().__init__(placeholder="📢 Chọn kênh đăng thông báo", channel_types=[discord.ChannelType.text, discord.ChannelType.news])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        async with self.view.lock:
            if self.view.done:
                await notice(interaction, t(self.view.lang, "status.closed"))
                return
            self.view.channel_id = self.values[0].id
            self.view.build()
            await interaction.response.edit_message(view=self.view, allowed_mentions=discord.AllowedMentions.none())


class RolePicker(discord.ui.RoleSelect["StatusPreview"]):
    def __init__(self) -> None:
        super().__init__(placeholder="🔔 Chọn hoặc bỏ role thông báo", min_values=0, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        async with self.view.lock:
            if self.view.done:
                await notice(interaction, t(self.view.lang, "status.closed"))
                return
            self.view.role_id = self.values[0].id if self.values else None
            self.view.build()
            await interaction.response.edit_message(view=self.view, allowed_mentions=discord.AllowedMentions.none())


class EditModal(discord.ui.Modal, title="Sửa thông báo"):
    def __init__(self, parent: StatusPreview) -> None:
        super().__init__(timeout=300)
        self.parent = parent
        self.title_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tiêu đề", default=parent.draft.title, max_length=200)
        self.body_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Nội dung", default=parent.draft.body, style=discord.TextStyle.paragraph, max_length=2700)
        self.banner_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Banner URL", default=parent.draft.banner or None, required=False, max_length=500)
        self.color_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Màu hex", default=f"{parent.draft.color:06X}", max_length=7)
        for child in (self.title_input, self.body_input, self.banner_input, self.color_input):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.parent.authorized(interaction):
            return
        banner = str(self.banner_input).strip()
        color = str(self.color_input).strip().lstrip("#")
        if (banner and not sanitize_url(banner)) or len(color) != 6:
            await notice(interaction, t(self.parent.lang, "status.invalid"))
            return
        try:
            parsed = int(color, 16)
        except ValueError:
            await notice(interaction, t(self.parent.lang, "status.invalid"))
            return
        async with self.parent.lock:
            if self.parent.done:
                await notice(interaction, t(self.parent.lang, "status.closed"))
                return
            self.parent.draft.title = str(self.title_input).strip()
            self.parent.draft.body = str(self.body_input).strip()
            self.parent.draft.banner = banner
            self.parent.draft.color = parsed
            self.parent.build()
            await interaction.response.edit_message(view=self.parent, allowed_mentions=discord.AllowedMentions.none())


class RewriteModal(discord.ui.Modal, title="Viết lại thông báo"):
    instruction: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Chỉ dẫn thêm", required=False, max_length=500, style=discord.TextStyle.paragraph)

    def __init__(self, parent: StatusPreview) -> None:
        super().__init__(timeout=300)
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.parent.authorized(interaction):
            return
        await interaction.response.defer()
        async with self.parent.lock:
            if self.parent.done:
                await notice(interaction, t(self.parent.lang, "status.closed"))
                return
            try:
                draft = await generate_status(
                    self.parent.bot.settings.gemini_api_key,
                    self.parent.bot.settings.gemini_status_model,
                    self.parent.notes,
                    str(self.instruction),
                    pool=getattr(self.parent.bot, "gemini_pool", None),
                    fallback_model=self.parent.bot.settings.gemini_model,
                )
            except GeminiError as exc:
                await notice(interaction, t(self.parent.lang, exc.key))
                return
            draft.banner, draft.color = self.parent.draft.banner, self.parent.draft.color
            self.parent.draft = draft
            self.parent.build()
            await interaction.edit_original_response(view=self.parent, allowed_mentions=discord.AllowedMentions.none())


class StatusAction(discord.ui.Button["StatusPreview"]):
    def __init__(self, action: str, label: str, style: discord.ButtonStyle, disabled: bool = False) -> None:
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if self.action == "edit":
            await interaction.response.send_modal(EditModal(view))
        elif self.action == "rewrite":
            await interaction.response.send_modal(RewriteModal(view))
        else:
            await view.finish(interaction, self.action == "publish")


class StatusPreview(BaseV2LayoutView):
    def __init__(self, bot: Moonys, guild: discord.Guild, author_id: int, draft: Announcement,
                 notes: str, role_id: int | None, lang: str) -> None:
        super().__init__(author_id=None, lang=lang, timeout=600)
        self.bot, self.guild, self.owner_id = bot, guild, author_id
        self.draft, self.notes, self.role_id = draft, notes, role_id
        self.channel_id: int | None = None
        self.lock = asyncio.Lock()
        self.build()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        if self.done or interaction.user.id != self.owner_id or not await check_guild_owner(self.bot, self.guild, interaction.user):
            await notice(interaction, t(self.lang, "status.denied"))
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_timeout(self) -> None:
        async with self.lock:
            await super().on_timeout()
            self.done = True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, t(self.lang, "pick.failed"))

    def build(self) -> None:
        self.clear_items()
        self.add_item(ComponentV2Factory.build_container(title=self.draft.title, subtitle=self.draft.subtitle,
            sections=[role_text(self.draft, self.role_id)], thumbnail_url=guild_icon_url(self.guild) or user_avatar_url(self.bot.user),
            banner_url=self.draft.banner, accent_color=self.draft.color, footer_text=self.draft.footer, brand=self.guild.name))
        self.add_item(ComponentV2Factory.build_container(sections=[t(self.lang, "status.selection", channel=f"<#{self.channel_id}>" if self.channel_id else "—", role=f"<@&{self.role_id}>" if self.role_id else "—")],
            action_rows=[discord.ui.ActionRow(ChannelPicker()), discord.ui.ActionRow(RolePicker()), discord.ui.ActionRow(
                StatusAction("publish", t(self.lang, "status.publish"), discord.ButtonStyle.success, not self.channel_id),
                StatusAction("rewrite", t(self.lang, "status.rewrite"), discord.ButtonStyle.primary),
                StatusAction("edit", t(self.lang, "status.edit"), discord.ButtonStyle.secondary),
                StatusAction("cancel", t(self.lang, "status.cancel"), discord.ButtonStyle.danger),
            )], accent_color=V2Palette.SLATE, footer_text=None))

    async def finish(self, interaction: discord.Interaction, publish: bool) -> None:
        await interaction.response.defer()
        async with self.lock:
            if self.done:
                await notice(interaction, t(self.lang, "status.closed"))
                return
            if publish:
                channel = self.guild.get_channel(self.channel_id or 0)
                if not isinstance(channel, discord.TextChannel):
                    await notice(interaction, t(self.lang, "status.channel_invalid"))
                    return
                role = self.guild.get_role(self.role_id) if self.role_id else None
                if self.role_id and role is None:
                    await notice(interaction, t(self.lang, "status.role_invalid"))
                    return
                try:
                    sent = await channel.send(view=announcement_card(self.draft, self.guild, self.bot, self.role_id),
                        allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role] if role else [], replied_user=False))
                except discord.HTTPException:
                    await notice(interaction, t(self.lang, "pick.failed"))
                    return
                body = t(self.lang, "status.published", url=sent.jump_url)
            else:
                body = t(self.lang, "status.cancelled")
            self.done = True
            self.stop()
            view = ComponentV2Factory.build_card(title=t(self.lang, "status.title"), sections=[body], accent_color=V2Palette.SUCCESS)
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
