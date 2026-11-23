from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

import discord

from bot.cogs.giveaway import parse_hex_color, validate_image_url
from bot.database.models import GreeterConfig, GuildConfig
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import check_guild_owner, require_admin
from bot.utils.discord_io import Problem, api, attempt, failure, respond
from bot.utils.embed_factory import Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.greeter_helper import (
    GreeterSlot,
    GreeterTab,
    dispatch_greeter_slot,
    get_slot_settings,
    parse_color_and_thumbnail,
    render_greeter_text,
    update_slot_settings,
)
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys

TAB_KEYS: tuple[GreeterTab, ...] = ("welcome_1", "welcome_2", "goodbye", "autorole")
MAX_AUTO_ROLES = 5


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _slot_status_line(greeter: GreeterConfig, slot: GreeterSlot, lang: str) -> str:
    cfg = get_slot_settings(greeter, slot)
    state = t(lang, "greeter.state_on" if cfg.enabled else "greeter.state_off")
    channel_text = (
        f"<#{cfg.channel_id}>" if cfg.channel_id else t(lang, "greeter.not_set")
    )
    mode = t(lang, "greeter.mode_embed" if cfg.use_embed else "greeter.mode_text")
    label = t(lang, f"greeter.slot_name.{slot}")
    return f"• **{label}:** {state} • {channel_text} • {mode}"


def render_greeter_dashboard(
    guild: discord.Guild,
    greeter: GreeterConfig,
    tab: GreeterTab,
    *,
    sample_member: discord.Member | None,
    lang: str = DEFAULT_LANGUAGE,
    notice: str | None = None,
) -> str:
    roles_text = (
        ", ".join(f"<@&{rid}>" for rid in greeter.auto_role_ids)
        if greeter.auto_role_ids
        else t(lang, "greeter.not_set")
    )
    lines = [
        t(lang, "greeter.panel_heading"),
        _slot_status_line(greeter, "welcome_1", lang),
        _slot_status_line(greeter, "welcome_2", lang),
        _slot_status_line(greeter, "goodbye", lang),
        t(lang, "greeter.autorole_summary", roles=roles_text),
    ]
    if notice:
        lines.append(f"\n> {notice}")
    return "\n".join(lines)


def render_greeter_tab_preview(
    guild: discord.Guild,
    greeter: GreeterConfig,
    tab: GreeterTab,
    *,
    sample_member: discord.Member | None,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> str:
    tab_title = t(lang, f"greeter.tab_title.{tab}")
    if tab == "autorole":
        roles_text = (
            "\n".join(f"• <@&{rid}>" for rid in greeter.auto_role_ids)
            if greeter.auto_role_ids
            else t(lang, "greeter.autorole_empty")
        )
        return (
            f"### {tab_title}\n"
            f"{t(lang, 'greeter.autorole_hint', max_roles=MAX_AUTO_ROLES)}\n"
            f"{roles_text}"
        )

    slot = cast(GreeterSlot, tab)
    cfg = get_slot_settings(greeter, slot)
    state = t(lang, "greeter.state_on" if cfg.enabled else "greeter.state_off")
    channel_text = (
        f"<#{cfg.channel_id}>" if cfg.channel_id else t(lang, "greeter.not_set")
    )
    mode = t(lang, "greeter.mode_embed" if cfg.use_embed else "greeter.mode_text")
    thumb_label = t(lang, f"greeter.thumb.{cfg.thumbnail_mode}")
    banner_label = (
        t(lang, "greeter.banner_set", url=cfg.banner_url)
        if cfg.banner_url
        else t(lang, "greeter.not_set")
    )

    if sample_member is not None:
        outside_preview = render_greeter_text(
            cfg.outside_text, sample_member, guild, lang=lang, bot=bot
        )
        title_preview = render_greeter_text(
            cfg.title, sample_member, guild, lang=lang, bot=bot
        )
        desc_preview = render_greeter_text(
            cfg.description, sample_member, guild, lang=lang, bot=bot
        )
        footer_preview = (
            render_greeter_text(
                cfg.footer, sample_member, guild, lang=lang, bot=bot
            )
            if cfg.footer
            else ""
        )
    else:
        outside_preview = resolve_emoji_shortcodes(cfg.outside_text, guild, bot=bot)
        title_preview = resolve_emoji_shortcodes(cfg.title, guild, bot=bot)
        desc_preview = resolve_emoji_shortcodes(cfg.description, guild, bot=bot)
        footer_preview = (
            resolve_emoji_shortcodes(cfg.footer, guild, bot=bot) if cfg.footer else ""
        )

    lines = [
        f"### {tab_title}",
        t(
            lang,
            "greeter.preview_meta",
            state=state,
            channel=channel_text,
            mode=mode,
            color=cfg.color,
            thumb=thumb_label,
            banner=banner_label,
        ),
        "",
        t(lang, "greeter.preview_header"),
        t(
            lang,
            "greeter.preview_outside",
            text=_truncate(outside_preview, 220) or t(lang, "greeter.empty_text"),
        ),
    ]
    if cfg.use_embed:
        lines.append(
            t(
                lang,
                "greeter.preview_title",
                text=_truncate(title_preview, 120) or t(lang, "greeter.empty_text"),
            )
        )
        lines.append(
            t(
                lang,
                "greeter.preview_desc",
                text=_truncate(desc_preview, 400) or t(lang, "greeter.empty_text"),
            )
        )
        if slot == "welcome_1":
            lines.append(
                t(
                    lang,
                    "greeter.preview_footer",
                    text=_truncate(footer_preview, 120)
                    or t(lang, "greeter.empty_text"),
                )
            )
    lines.append(t(lang, "greeter.placeholders_hint"))
    return "\n".join(lines)


class GreeterContentModal(MoonModal):
    def __init__(
        self,
        panel: GreeterPanelView,
        greeter: GreeterConfig,
        slot: GreeterSlot,
        lang: str,
    ) -> None:
        super().__init__(
            title=t(
                lang, "greeter.modal.title", slot=t(lang, f"greeter.slot_name.{slot}")
            )[:45],
            timeout=300,
        )
        self.panel = panel
        self.slot = slot
        cfg = get_slot_settings(greeter, slot)

        self.outside_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.outside_text,
            placeholder=t(lang, "greeter.modal.outside_placeholder"),
            required=False,
            max_length=1500,
        )
        self.title_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.title,
            placeholder=t(lang, "greeter.modal.title_placeholder"),
            required=False,
            max_length=256,
        )
        self.desc_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.description,
            style=discord.TextStyle.paragraph,
            placeholder=t(lang, "greeter.modal.desc_placeholder"),
            required=False,
            max_length=2000,
        )
        self.banner_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.banner_url or "",
            placeholder=t(lang, "greeter.modal.banner_placeholder"),
            required=False,
            max_length=500,
        )
        self.color_thumb_input: discord.ui.TextInput = discord.ui.TextInput(
            default=f"{cfg.color} | {cfg.thumbnail_mode}",
            placeholder="#C8B6FF | user (user / server / none)",
            required=False,
            max_length=40,
        )
        for label_key, item in (
            ("greeter.modal.outside_label", self.outside_input),
            ("greeter.modal.title_label", self.title_input),
            ("greeter.modal.desc_label", self.desc_input),
            ("greeter.modal.banner_label", self.banner_input),
            ("greeter.modal.color_thumb_label", self.color_thumb_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        current_cfg = await self.panel.bot.db.config(self.panel.guild.id)
        slot_cfg = get_slot_settings(current_cfg.greeter, self.slot)
        banner = validate_image_url(self.banner_input.value)
        color_hex, thumb_mode = parse_color_and_thumbnail(
            self.color_thumb_input.value,
            slot_cfg.color,
            slot_cfg.thumbnail_mode,
        )
        updated_greeter = update_slot_settings(
            current_cfg.greeter,
            self.slot,
            outside_text=self.outside_input.value.strip(),
            title=self.title_input.value.strip(),
            description=self.desc_input.value.strip(),
            banner_url=banner,
            color=color_hex,
            thumbnail_mode=thumb_mode,
        )
        saved = await self.panel.bot.db.configure(
            self.panel.guild.id, greeter=updated_greeter
        )
        await self.panel.refresh(
            interaction,
            saved,
            notice=t(self.panel.lang, "greeter.notice.content_saved"),
        )


class GreeterFooterModal(MoonModal):
    def __init__(
        self,
        panel: GreeterPanelView,
        greeter: GreeterConfig,
        lang: str,
    ) -> None:
        super().__init__(title=t(lang, "greeter.footer_modal.title")[:45], timeout=300)
        self.panel = panel
        self.footer_input: discord.ui.TextInput = discord.ui.TextInput(
            default=greeter.welcome_1_footer,
            placeholder="{server} • Chúc bạn có những phút giây vui vẻ!",
            required=False,
            max_length=256,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "greeter.footer_modal.label")[:45],
                component=self.footer_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        current_cfg = await self.panel.bot.db.config(self.panel.guild.id)
        updated = replace(
            current_cfg.greeter,
            welcome_1_footer=self.footer_input.value.strip(),
        )
        saved = await self.panel.bot.db.configure(self.panel.guild.id, greeter=updated)
        await self.panel.refresh(
            interaction,
            saved,
            notice=t(self.panel.lang, "greeter.notice.footer_saved"),
        )


class GreeterTabSelect(discord.ui.Select):
    def __init__(self, current: GreeterTab, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "greeter.select.tab_placeholder"),
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=t(lang, f"greeter.tab_opt.{key}")[:100],
                    value=key,
                    default=key == current,
                )
                for key in TAB_KEYS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GreeterPanelView)
        chosen = cast(GreeterTab, self.values[0])
        config = await self.view.bot.db.config(self.view.guild.id)
        await self.view.refresh(interaction, config, tab=chosen)


class GreeterChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, slot: GreeterSlot, lang: str) -> None:
        self.slot = slot
        super().__init__(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder=t(lang, f"greeter.select.channel_{slot}")[:150],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GreeterPanelView)
        selected = self.values[0]
        await self.view.set_channel(interaction, self.slot, selected.id)


class GreeterRoleSelect(discord.ui.RoleSelect):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "greeter.select.autorole")[:150],
            min_values=0,
            max_values=MAX_AUTO_ROLES,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GreeterPanelView)
        await self.view.set_auto_roles(interaction, list(self.values))


class GreeterActionButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, GreeterPanelView)
        await self.view.handle_action(interaction, self.action)


class GreeterPanelView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        owner_id: int,
        config: GuildConfig,
        *,
        tab: GreeterTab = "welcome_1",
        notice: str | None = None,
        message: discord.Message | None = None,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.owner_id = owner_id
        self.lang = config.language
        self.tab: GreeterTab = tab
        self.message = message
        self.done = False

        greeter = config.greeter
        sample_member = guild.get_member(owner_id)
        if tab == "autorole":
            accent = int(V2Palette.BRAND)
        else:
            slot_cfg = get_slot_settings(greeter, cast(GreeterSlot, tab))
            fallback = int(V2Palette.LOVE if tab == "goodbye" else V2Palette.BRAND)
            accent = parse_hex_color(slot_cfg.color, fallback).value

        box: discord.ui.Container = discord.ui.Container(accent_color=accent)
        box.add_item(
            discord.ui.TextDisplay(
                render_greeter_dashboard(
                    guild,
                    greeter,
                    tab,
                    sample_member=sample_member,
                    lang=self.lang,
                    notice=notice,
                )
            )
        )
        box.add_item(ComponentV2Factory.separator())
        box.add_item(
            discord.ui.TextDisplay(
                render_greeter_tab_preview(
                    guild,
                    greeter,
                    tab,
                    sample_member=sample_member,
                    lang=self.lang,
                    bot=self.bot,
                )
            )
        )
        box.add_item(ComponentV2Factory.separator())
        box.add_item(discord.ui.ActionRow(GreeterTabSelect(tab, self.lang)))

        if tab == "autorole":
            box.add_item(discord.ui.ActionRow(GreeterRoleSelect(self.lang)))
            box.add_item(
                discord.ui.ActionRow(
                    GreeterActionButton(
                        "clear_roles",
                        t(self.lang, "greeter.btn.clear_roles"),
                        emoji="🗑️",
                        style=discord.ButtonStyle.danger,
                        disabled=not greeter.auto_role_ids,
                    )
                )
            )
        else:
            slot = cast(GreeterSlot, tab)
            slot_cfg = get_slot_settings(greeter, slot)
            box.add_item(discord.ui.ActionRow(GreeterChannelSelect(slot, self.lang)))
            buttons: list[discord.ui.Item[Any]] = [
                GreeterActionButton(
                    "toggle",
                    t(self.lang, "greeter.btn.toggle"),
                    emoji="🔘",
                    style=(
                        discord.ButtonStyle.success
                        if slot_cfg.enabled
                        else discord.ButtonStyle.secondary
                    ),
                ),
                GreeterActionButton(
                    "mode",
                    t(self.lang, "greeter.btn.mode"),
                    emoji="🖼️",
                    style=discord.ButtonStyle.primary,
                ),
                GreeterActionButton(
                    "edit",
                    t(self.lang, "greeter.btn.edit"),
                    emoji="✏️",
                    style=discord.ButtonStyle.primary,
                ),
                GreeterActionButton(
                    "test",
                    t(self.lang, "greeter.btn.test"),
                    emoji="🧪",
                    style=discord.ButtonStyle.success,
                ),
            ]
            if slot == "welcome_1":
                buttons.append(
                    GreeterActionButton(
                        "footer",
                        t(self.lang, "greeter.btn.footer"),
                        emoji="🔖",
                        style=discord.ButtonStyle.secondary,
                    )
                )
            box.add_item(discord.ui.ActionRow(*buttons))

        box.add_item(ComponentV2Factory.footer(brand=guild.name))
        self.add_item(box)

    async def authorize(self, interaction: discord.Interaction) -> None:
        if not await check_guild_owner(self.bot, self.guild, interaction.user):
            require_admin(interaction.user)
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("greeter.err.owner_only")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self,
        interaction: discord.Interaction,
        config: GuildConfig,
        *,
        tab: GreeterTab | None = None,
        notice: str | None = None,
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        if not interaction.response.is_done():
            await api(
                "Xác nhận bảng cấu hình Chào mừng & Tạm biệt",
                interaction.response.defer(),
            )
        next_tab = self.tab if tab is None else tab
        refreshed = GreeterPanelView(
            self.bot,
            self.guild,
            self.owner_id,
            config,
            tab=next_tab,
            notice=notice,
            message=self.message,
        )
        updated = await api(
            "Làm mới bảng cấu hình Chào mừng & Tạm biệt",
            interaction.edit_original_response(view=refreshed),
        )
        if updated is not None:
            refreshed.message = updated
        self.done = True
        self.stop()

    async def set_channel(
        self, interaction: discord.Interaction, slot: GreeterSlot, channel_id: int
    ) -> None:
        await self.authorize(interaction)
        async with self.bot.locks.for_key(("greeter", self.guild.id)):
            config = await self.bot.db.config(self.guild.id)
            if channel_id == config.trap and config.trap:
                raise Problem.from_key("setup.err.outside_trap")
            updated = update_slot_settings(
                config.greeter,
                slot,
                channel_id=channel_id,
                enabled=True,
            )
            saved = await self.bot.db.configure(self.guild.id, greeter=updated)
        await self.refresh(
            interaction,
            saved,
            notice=t(
                saved.language,
                "greeter.notice.channel_set",
                slot=t(saved.language, f"greeter.slot_name.{slot}"),
                channel=f"<#{channel_id}>",
            ),
        )

    async def set_auto_roles(
        self, interaction: discord.Interaction, roles: list[discord.Role]
    ) -> None:
        await self.authorize(interaction)
        is_owner = await check_guild_owner(self.bot, self.guild, interaction.user)
        for role in roles:
            if role.is_default():
                raise Problem.from_key("setup.err.everyone_role")
            if role.managed:
                raise Problem.from_key("addrole.err.managed")
            if not role.is_assignable():
                raise Problem.from_key("addrole.err.hierarchy", role=role.mention)
            if (
                not is_owner
                and isinstance(interaction.user, discord.Member)
                and role >= interaction.user.top_role
            ):
                raise Problem.from_key("security.below_your_role")
        role_ids = [role.id for role in roles[:MAX_AUTO_ROLES]]
        async with self.bot.locks.for_key(("greeter", self.guild.id)):
            config = await self.bot.db.config(self.guild.id)
            updated = replace(config.greeter, auto_role_ids=role_ids)
            saved = await self.bot.db.configure(self.guild.id, greeter=updated)
        notice_key = (
            "greeter.notice.autorole_saved"
            if role_ids
            else "greeter.notice.autorole_cleared"
        )
        await self.refresh(
            interaction,
            saved,
            notice=t(saved.language, notice_key, count=len(role_ids)),
        )

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        await self.authorize(interaction)
        if action == "clear_roles":
            async with self.bot.locks.for_key(("greeter", self.guild.id)):
                config = await self.bot.db.config(self.guild.id)
                updated = replace(config.greeter, auto_role_ids=[])
                saved = await self.bot.db.configure(self.guild.id, greeter=updated)
            await self.refresh(
                interaction,
                saved,
                notice=t(saved.language, "greeter.notice.autorole_cleared", count=0),
            )
            return

        if self.tab == "autorole":
            return
        slot = cast(GreeterSlot, self.tab)

        if action == "edit":
            config = await self.bot.db.config(self.guild.id)
            await api(
                "Mở bảng sửa nội dung Chào mừng / Tạm biệt",
                interaction.response.send_modal(
                    GreeterContentModal(self, config.greeter, slot, config.language)
                ),
            )
            return

        if action == "footer" and slot == "welcome_1":
            config = await self.bot.db.config(self.guild.id)
            await api(
                "Mở bảng sửa Footer Welcome 1",
                interaction.response.send_modal(
                    GreeterFooterModal(self, config.greeter, config.language)
                ),
            )
            return

        if action == "toggle":
            async with self.bot.locks.for_key(("greeter", self.guild.id)):
                config = await self.bot.db.config(self.guild.id)
                slot_cfg = get_slot_settings(config.greeter, slot)
                next_enabled = not slot_cfg.enabled
                if next_enabled and not slot_cfg.channel_id:
                    raise Problem.from_key("greeter.err.no_channel")
                updated = update_slot_settings(
                    config.greeter, slot, enabled=next_enabled
                )
                saved = await self.bot.db.configure(self.guild.id, greeter=updated)
            state_label = t(
                saved.language,
                "greeter.state_on" if next_enabled else "greeter.state_off",
            )
            await self.refresh(
                interaction,
                saved,
                notice=t(
                    saved.language,
                    "greeter.notice.toggled",
                    slot=t(saved.language, f"greeter.slot_name.{slot}"),
                    state=state_label,
                ),
            )
            return

        if action == "mode":
            async with self.bot.locks.for_key(("greeter", self.guild.id)):
                config = await self.bot.db.config(self.guild.id)
                slot_cfg = get_slot_settings(config.greeter, slot)
                next_embed = not slot_cfg.use_embed
                updated = update_slot_settings(
                    config.greeter, slot, use_embed=next_embed
                )
                saved = await self.bot.db.configure(self.guild.id, greeter=updated)
            mode_label = t(
                saved.language,
                "greeter.mode_embed" if next_embed else "greeter.mode_text",
            )
            await self.refresh(
                interaction,
                saved,
                notice=t(
                    saved.language,
                    "greeter.notice.mode_changed",
                    slot=t(saved.language, f"greeter.slot_name.{slot}"),
                    mode=mode_label,
                ),
            )
            return

        if action == "test":
            config = await self.bot.db.config(self.guild.id)
            sample = (
                interaction.user
                if isinstance(interaction.user, discord.Member)
                else self.guild.get_member(interaction.user.id)
            )
            if sample is None:
                raise Problem.from_key("checks.guild_only")
            sent = await dispatch_greeter_slot(
                self.guild,
                config.greeter,
                slot,
                sample,
                lang=config.language,
                bot=self.bot,
                raise_on_error=True,
            )
            slot_cfg = get_slot_settings(config.greeter, slot)
            jump = getattr(sent, "jump_url", "")
            body = t(
                config.language,
                "greeter.test_sent_body",
                slot=t(config.language, f"greeter.slot_name.{slot}"),
                channel=f"<#{slot_cfg.channel_id}>",
                url=jump,
            )
            await respond(
                interaction,
                t(config.language, "greeter.test_sent_title"),
                body,
                Tone.SUCCESS,
                private=True,
                lang=config.language,
            )

    async def on_timeout(self) -> None:
        if self.done:
            return
        for child in self.walk_children():
            if isinstance(
                child,
                (
                    discord.ui.Button,
                    discord.ui.Select,
                    discord.ui.ChannelSelect,
                    discord.ui.RoleSelect,
                ),
            ):
                child.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng cấu hình Chào mừng & Tạm biệt hết hạn",
                self.message.edit(view=self),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)
