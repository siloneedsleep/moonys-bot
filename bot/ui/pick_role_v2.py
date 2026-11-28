from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any, Self, cast

import discord

from bot.database.models import PickRolePanel, QuarantineSnapshot
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    sanitize_url,
)
from bot.utils.checks import check_bot_owner, check_guild_owner
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "ban_members",
             "kick_members", "manage_webhooks", "mention_everyone", "moderate_members")


def safe_role(role: discord.Role, guild: discord.Guild) -> bool:
    return bool(guild.me and role.guild.id == guild.id and not role.is_default() and not role.managed
                and role.tags is None and role < guild.me.top_role
                and not any(getattr(role.permissions, permission, False) for permission in DANGEROUS))


async def admin_allowed(bot: Moonys, guild: discord.Guild, user: discord.abc.User) -> bool:
    if await check_guild_owner(bot, guild, user):
        return True
    member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
    return bool(member and member.guild_permissions.manage_roles)


async def feedback(interaction: discord.Interaction, message: str) -> None:
    view = ComponentV2Factory.build_card(title="Moonys", sections=[message], accent_color=V2Palette.BRAND)
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def apply_roles(interaction: discord.Interaction, guild_id: int, panel_id: int, selected: list[int], *, button: bool) -> None:
    bot = cast("Moonys", interaction.client)
    guild = interaction.guild
    lang = await guild_lang(bot, guild_id)
    if guild is None or guild.id != guild_id or not isinstance(interaction.user, discord.Member):
        await feedback(interaction, t(lang, "pick.unavailable"))
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    async with bot.locks.for_key(("case", guild_id, interaction.user.id)):
        panel = await bot.db.find(PickRolePanel, guild_id, panel_id)
        if panel is None or not panel.message_id or interaction.message is None or panel.message_id != interaction.message.id or panel.channel_id != interaction.channel_id:
            await feedback(interaction, t(lang, "pick.unavailable"))
            return
        if (panel.ui_style == "buttons") != button or panel.selection_mode not in {"multiple", "unique", "add_only"}:
            await feedback(interaction, t(lang, "pick.unavailable"))
            return
        if await bot.db.find(QuarantineSnapshot, guild_id, interaction.user.id) is not None:
            await feedback(interaction, t(lang, "pick.quarantined"))
            return
        try:
            member = await guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            await feedback(interaction, t(lang, "pick.unavailable"))
            return
        cfg = await bot.db.config(guild_id)
        if cfg.quarantine_role_id and any(role.id == cfg.quarantine_role_id for role in member.roles):
            await feedback(interaction, t(lang, "pick.quarantined"))
            return
        if panel.required_role_id and all(role.id != panel.required_role_id for role in member.roles):
            await feedback(interaction, t(lang, "pick.required"))
            return
        allowed: set[int] = {entry["role_id"] for entry in panel.entries if isinstance(entry.get("role_id"), int)}
        if (not selected and (button or panel.selection_mode != "multiple")) or len(selected) != len(set(selected)) or not set(selected) <= allowed:
            await feedback(interaction, t(lang, "pick.unavailable"))
            return
        if panel.selection_mode == "unique" and len(selected) != 1:
            await feedback(interaction, t(lang, "pick.unavailable"))
            return
        roles = [guild.get_role(role_id) for role_id in selected]
        if any(role is None or not safe_role(role, guild) for role in roles):
            await feedback(interaction, t(lang, "pick.unsafe"))
            return
        selected_roles = cast(list[discord.Role], roles)
        current = {role.id for role in member.roles}
        if button and panel.selection_mode != "add_only" and selected[0] in current:
            remove_ids, add_ids = set(selected), set()
        elif panel.selection_mode == "unique":
            remove_ids, add_ids = (allowed & current) - set(selected), set(selected) - current
        elif button or panel.selection_mode == "add_only":
            remove_ids, add_ids = set(), set(selected) - current
        else:
            remove_ids, add_ids = (allowed & current) - set(selected), set(selected) - current
        touched = [guild.get_role(role_id) for role_id in remove_ids | add_ids]
        if any(role is None or not safe_role(role, guild) for role in touched):
            await feedback(interaction, t(lang, "pick.unsafe"))
            return
        try:
            if remove_ids or add_ids:
                final_roles = [role for role in member.roles if not role.is_default() and role.id not in remove_ids]
                final_roles.extend(role for role in selected_roles if role.id in add_ids)
                await member.edit(roles=final_roles, reason="Moonys self-service role panel")
        except discord.HTTPException:
            await feedback(interaction, t(lang, "pick.failed"))
            return
        added = ", ".join(f"<@&{rid}>" for rid in sorted(add_ids)) or "—"
        removed = ", ".join(f"<@&{rid}>" for rid in sorted(remove_ids)) or "—"
        await feedback(interaction, t(lang, "pick.result", added=added, removed=removed))


class PickRoleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pr_btn:(?P<guild>\d+):(?P<panel>\d+):(?P<role>\d+)"):
    def __init__(self, guild: int, panel: int, role: int, label: str = "Role") -> None:
        super().__init__(discord.ui.Button(label=label[:80], style=discord.ButtonStyle.secondary,
                                           custom_id=f"pr_btn:{guild}:{panel}:{role}"))
        self.guild_id, self.panel_id, self.role_id = guild, panel, role

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(int(match["guild"]), int(match["panel"]), int(match["role"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await apply_roles(interaction, self.guild_id, self.panel_id, [self.role_id], button=True)


class PickRoleSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"pr_sel:(?P<guild>\d+):(?P<panel>\d+)"):
    def __init__(self, guild: int, panel: int, item: discord.ui.Select) -> None:
        super().__init__(item)
        self.guild_id, self.panel_id = guild, panel

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(int(match["guild"]), int(match["panel"]), cast(discord.ui.Select, item))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            selected = [int(value) for value in self.item.values]
        except ValueError:
            await feedback(interaction, t(await guild_lang(cast("Moonys", interaction.client), self.guild_id), "pick.unavailable"))
            return
        await apply_roles(interaction, self.guild_id, self.panel_id, selected, button=False)


def panel_view(panel: PickRolePanel, guild: discord.Guild) -> BaseV2LayoutView:
    rows: list[discord.ui.ActionRow[Any]] = []
    entries = [entry for entry in panel.entries[:25] if guild.get_role(entry.get("role_id", 0))]
    if panel.ui_style == "buttons":
        buttons = [PickRoleButton(guild.id, panel.id, entry["role_id"], entry.get("label") or cast(discord.Role, guild.get_role(entry["role_id"])).name) for entry in entries]
        rows = [discord.ui.ActionRow(*buttons[i:i + 5]) for i in range(0, len(buttons), 5)]
    elif entries:
        options = [discord.SelectOption(label=(entry.get("label") or cast(discord.Role, guild.get_role(entry["role_id"])).name)[:100], value=str(entry["role_id"])) for entry in entries]
        select: discord.ui.Select[Any] = discord.ui.Select(custom_id=f"pr_sel:{guild.id}:{panel.id}", options=options,
                                   min_values=0 if panel.selection_mode == "multiple" else 1, max_values=1 if panel.selection_mode == "unique" else len(options), placeholder="Chọn vai trò")
        rows = [discord.ui.ActionRow(PickRoleSelect(guild.id, panel.id, select))]
    return ComponentV2Factory.build_card(title=panel.title, sections=[panel.description], thumbnail_url=panel.thumbnail_url,
        banner_url=panel.banner_url, accent_color=panel.accent_color, action_rows=rows, timeout=None)


class BuilderRoleSelect(discord.ui.RoleSelect["PickRoleBuilder"]):
    def __init__(self, builder: PickRoleBuilder, required: bool = False) -> None:
        self.required = required
        ids = [builder.panel.required_role_id] if required and builder.panel.required_role_id else [e["role_id"] for e in builder.panel.entries] if not required else []
        defaults = [role for rid in ids if (role := builder.guild.get_role(rid)) is not None]
        super().__init__(placeholder="Vai trò bắt buộc (có thể bỏ trống)" if required else "Chọn các vai trò thành viên được nhận",
                         min_values=0, max_values=1 if required else 25, default_values=defaults)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        builder = self.view
        if not await builder.authorized(interaction):
            return
        async with builder.lock:
            if builder.done:
                await feedback(interaction, t(builder.lang, "pick.closed"))
                return
            roles = [builder.guild.get_role(role.id) for role in self.values]
            if any(role is None or (not self.required and not safe_role(role, builder.guild)) for role in roles):
                await feedback(interaction, t(builder.lang, "pick.unsafe"))
                return
            if (not self.required and isinstance(interaction.user, discord.Member)
                and interaction.user.id != builder.guild.owner_id and not await check_bot_owner(builder.bot, interaction.user)
                and any(role >= interaction.user.top_role for role in roles if role is not None)):
                await feedback(interaction, t(builder.lang, "pick.unsafe"))
                return
            if self.required:
                builder.panel.required_role_id = roles[0].id if roles and roles[0] else 0
            else:
                previous = {entry["role_id"]: entry for entry in builder.panel.entries}
                builder.panel.entries = [previous.get(role.id, {"role_id": role.id, "label": role.name[:80], "emoji": ""}) for role in roles if role]
            builder.build()
            await interaction.response.edit_message(view=builder, allowed_mentions=discord.AllowedMentions.none())


class PanelModal(discord.ui.Modal, title="Tùy chỉnh bảng vai trò"):
    def __init__(self, builder: PickRoleBuilder) -> None:
        super().__init__(timeout=300)
        self.builder = builder
        self.title_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tiêu đề", default=builder.panel.title, max_length=200)
        self.description_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Mô tả", default=builder.panel.description, style=discord.TextStyle.paragraph, max_length=1600)
        self.color_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Màu hex", default=f"{builder.panel.accent_color:06X}", max_length=7)
        self.thumbnail_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Ảnh thu nhỏ URL", default=builder.panel.thumbnail_url or None, required=False, max_length=500)
        self.banner_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Banner URL", default=builder.panel.banner_url or None, required=False, max_length=500)
        for item in (self.title_input, self.description_input, self.color_input, self.thumbnail_input, self.banner_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        builder = self.builder
        if not await builder.authorized(interaction):
            return
        color = str(self.color_input).strip().lstrip("#")
        thumb, banner = str(self.thumbnail_input).strip(), str(self.banner_input).strip()
        if not re.fullmatch(r"[0-9A-Fa-f]{6}", color) or (thumb and not sanitize_url(thumb)) or (banner and not sanitize_url(banner)):
            await feedback(interaction, t(builder.lang, "pick.invalid"))
            return
        async with builder.lock:
            if builder.done:
                await feedback(interaction, t(builder.lang, "pick.closed"))
                return
            panel = builder.panel
            panel.title = str(self.title_input).strip()
            panel.description = str(self.description_input).strip()
            panel.accent_color, panel.thumbnail_url, panel.banner_url = int(color, 16), thumb, banner
            builder.build()
            await interaction.response.edit_message(view=builder, allowed_mentions=discord.AllowedMentions.none())


class BuilderAction(discord.ui.Button["PickRoleBuilder"]):
    def __init__(self, action: str, label: str, style: discord.ButtonStyle) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        builder = self.view
        if not await builder.authorized(interaction):
            return
        if self.action == "edit":
            await interaction.response.send_modal(PanelModal(builder))
            return
        if self.action == "publish":
            await builder.publish(interaction)
            return
        async with builder.lock:
            if builder.done:
                await feedback(interaction, t(builder.lang, "pick.closed"))
                return
            if self.action == "cancel":
                builder.done = True
                builder.stop()
                await interaction.response.edit_message(view=ComponentV2Factory.build_card(title=t(builder.lang, "pick.title"), sections=[t(builder.lang, "pick.cancelled")]))
                return
            if self.action == "style":
                builder.panel.ui_style = "select" if builder.panel.ui_style == "buttons" else "buttons"
            elif self.action == "mode":
                modes = ("multiple", "unique", "add_only")
                builder.panel.selection_mode = modes[(modes.index(builder.panel.selection_mode) + 1) % len(modes)]
            builder.build()
            await interaction.response.edit_message(view=builder, allowed_mentions=discord.AllowedMentions.none())


class PickRoleBuilder(BaseV2LayoutView):
    def __init__(self, bot: Moonys, guild: discord.Guild, owner_id: int, panel: PickRolePanel, lang: str) -> None:
        super().__init__(author_id=None, lang=lang, timeout=600)
        self.bot, self.guild, self.owner_id, self.panel = bot, guild, owner_id, panel
        self.lock = asyncio.Lock()
        self.build()

    async def authorized(self, interaction: discord.Interaction) -> bool:
        if self.done or interaction.user.id != self.owner_id or not await admin_allowed(self.bot, self.guild, interaction.user):
            await feedback(interaction, t(self.lang, "pick.denied"))
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_timeout(self) -> None:
        async with self.lock:
            await super().on_timeout()
            self.done = True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await feedback(interaction, t(self.lang, "pick.failed"))

    def build(self) -> None:
        self.clear_items()
        entries = ", ".join(f"<@&{entry['role_id']}>" for entry in self.panel.entries) or "—"
        self.add_item(ComponentV2Factory.build_container(title=self.panel.title, sections=[self.panel.description, entries],
            accent_color=self.panel.accent_color, thumbnail_url=self.panel.thumbnail_url, banner_url=self.panel.banner_url))
        self.add_item(ComponentV2Factory.build_container(title=t(self.lang, "pick.builder"),
            sections=[t(self.lang, "pick.settings", style=self.panel.ui_style, mode=self.panel.selection_mode, channel=f"<#{self.panel.channel_id}>")],
            action_rows=[discord.ui.ActionRow(BuilderRoleSelect(self)), discord.ui.ActionRow(BuilderRoleSelect(self, required=True)),
                discord.ui.ActionRow(BuilderAction("style", t(self.lang, "pick.style"), discord.ButtonStyle.secondary),
                    BuilderAction("mode", t(self.lang, "pick.mode"), discord.ButtonStyle.secondary),
                    BuilderAction("edit", t(self.lang, "pick.edit"), discord.ButtonStyle.secondary),
                    BuilderAction("publish", t(self.lang, "pick.publish"), discord.ButtonStyle.success),
                    BuilderAction("cancel", t(self.lang, "pick.cancel"), discord.ButtonStyle.danger))],
            accent_color=V2Palette.SLATE, footer_text=None))

    async def publish(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        async with self.lock:
            if self.done:
                await feedback(interaction, t(self.lang, "pick.closed"))
                return
            panel = self.panel
            channel = self.guild.get_channel(panel.channel_id)
            roles = [self.guild.get_role(entry["role_id"]) for entry in panel.entries]
            if not isinstance(channel, discord.TextChannel) or not roles or any(role is None or not safe_role(role, self.guild) for role in roles):
                await feedback(interaction, t(self.lang, "pick.unsafe"))
                return
            if (isinstance(interaction.user, discord.Member) and interaction.user.id != self.guild.owner_id
                and not await check_bot_owner(self.bot, interaction.user)
                and any(role >= interaction.user.top_role for role in roles if role is not None)):
                await feedback(interaction, t(self.lang, "pick.unsafe"))
                return
            try:
                async with self.bot.locks.for_key(("pickrole-panel", self.guild.id, panel.id)):
                    if panel.message_id:
                        existing = await self.bot.db.find(PickRolePanel, self.guild.id, panel.id)
                        if existing is None or existing.message_id != panel.message_id:
                            await feedback(interaction, t(self.lang, "pick.unavailable"))
                            return
                        message = await channel.fetch_message(panel.message_id)
                        await message.edit(view=panel_view(panel, self.guild), allowed_mentions=discord.AllowedMentions.none())
                        await self.bot.db.save(panel)
                    else:
                        message = await channel.send(view=panel_view(panel, self.guild), allowed_mentions=discord.AllowedMentions.none())
                        panel.message_id = message.id
                        await self.bot.db.save(panel)
            except discord.HTTPException:
                await feedback(interaction, t(self.lang, "pick.failed"))
                return
            self.done = True
            self.stop()
            done = ComponentV2Factory.build_card(title=t(self.lang, "pick.title"), sections=[t(self.lang, "pick.saved", url=message.jump_url, panel_id=panel.id)], accent_color=V2Palette.SUCCESS)
            await interaction.edit_original_response(view=done, allowed_mentions=discord.AllowedMentions.none())
