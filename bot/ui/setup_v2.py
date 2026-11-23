from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.antiscam import Antiscam
from bot.cogs.giveaway import validate_emoji, validate_image_url
from bot.cogs.quarantine import configure_room, validate_role
from bot.database.models import GuildConfig, LockdownSnapshot
from bot.ui.greeter_v2 import GreeterPanelView
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import guild_of, require_guild_owner
from bot.utils.discord_io import Problem, api, failure
from bot.utils.i18n import next_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

PAGES = (
    "setup.page.0",
    "setup.page.1",
    "setup.page.2",
    "setup.page.3",
)
FIELDS = {
    "trap": "setup.field.trap",
    "logs": "setup.field.logs",
    "alerts": "setup.field.alerts",
    "room": "setup.field.room",
    "quarantine_role": "setup.field.quarantine_role",
    "staff_roles": "setup.field.staff_roles",
    "trusted_roles": "setup.field.trusted_roles",
    "channels": "setup.field.channels",
}


def mentions(keys: list[int], lang: str, roles: bool = False) -> str:
    return ", ".join(f"<@&{k}>" if roles else f"<#{k}>" for k in keys if k) or t(
        lang, "setup.none"
    )


class PageSelect(discord.ui.Select):
    def __init__(self, page: int, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "setup.page_placeholder"),
            options=[
                discord.SelectOption(
                    label=t(lang, key), value=str(i), default=i == page
                )
                for i, key in enumerate(PAGES)
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        await self.view.refresh(interaction, page=int(self.values[0]))


class ChannelField(discord.ui.ChannelSelect):
    def __init__(self, name: str, lang: str) -> None:
        self.field = name
        filters = [discord.ChannelType.text]
        if name != "room":
            filters.append(discord.ChannelType.news)
        if name == "channels":
            filters += [
                discord.ChannelType.forum,
                discord.ChannelType.voice,
                discord.ChannelType.stage_voice,
            ]
        super().__init__(
            channel_types=filters,
            placeholder=t(lang, FIELDS[name]),
            min_values=0 if name == "channels" else 1,
            max_values=25 if name == "channels" else 1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        ids = [channel.id for channel in self.values]
        await self.view.update(
            interaction, self.field, ids if self.field == "channels" else ids[0]
        )


class RoleField(discord.ui.RoleSelect):
    def __init__(self, name: str, lang: str) -> None:
        self.field = name
        many = name.endswith("roles")
        super().__init__(
            placeholder=t(lang, FIELDS[name]),
            min_values=0 if many else 1,
            max_values=25 if many else 1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        if any(role.is_default() for role in self.values):
            raise Problem.from_key("setup.err.everyone_role")
        ids = [role.id for role in self.values]
        await self.view.update(
            interaction, self.field, ids if self.field.endswith("roles") else ids[0]
        )


class SetupButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
    ) -> None:
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        if self.action == "settings":
            config = await self.view.bot.db.config(guild_of(interaction).id)
            await api(
                "Mở cài đặt module",
                interaction.response.send_modal(SettingsModal(self.view, config)),
            )
        elif self.action == "giveaway_theme":
            config = await self.view.bot.db.config(guild_of(interaction).id)
            await api(
                "Mở cài đặt giao diện Giveaway",
                interaction.response.send_modal(GiveawayThemeModal(self.view, config)),
            )
        elif self.action == "welcome_panel":
            guild = guild_of(interaction)
            config = await self.view.bot.db.config(guild.id)
            panel = GreeterPanelView(self.view.bot, guild, interaction.user.id, config)
            await api(
                "Mở bảng cấu hình Chào mừng & Tạm biệt",
                interaction.response.send_message(view=panel, ephemeral=True),
            )
        elif self.action == "refresh":
            await self.view.refresh(interaction)
        else:
            await self.view.update(interaction, self.action, None)


class GiveawayThemeModal(MoonModal):
    def __init__(self, panel: SetupView, config: GuildConfig) -> None:
        lang = config.language
        super().__init__(title=t(lang, "setup.giveaway_modal.title"), timeout=300)
        self.panel = panel
        self.banner: discord.ui.TextInput = discord.ui.TextInput(
            default=config.giveaway_banner_url or "",
            required=False,
            max_length=500,
        )
        self.thumbnail: discord.ui.TextInput = discord.ui.TextInput(
            default=config.giveaway_thumbnail_url or "",
            required=False,
            max_length=500,
        )
        self.header_emoji: discord.ui.TextInput = discord.ui.TextInput(
            default=config.giveaway_header_emoji or "🎉",
            required=False,
            max_length=64,
        )
        self.bullet_emoji: discord.ui.TextInput = discord.ui.TextInput(
            default=config.giveaway_bullet_emoji or "🔹",
            required=False,
            max_length=64,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "setup.giveaway_modal.banner"), component=self.banner
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "setup.giveaway_modal.thumbnail"), component=self.thumbnail
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "setup.giveaway_modal.header_emoji"),
                component=self.header_emoji,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "setup.giveaway_modal.bullet_emoji"),
                component=self.bullet_emoji,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        guild = guild_of(interaction)
        banner = validate_image_url(self.banner.value)
        thumb = validate_image_url(self.thumbnail.value)
        header_emoji = validate_emoji(
            self.header_emoji.value, "🎉", guild=guild, bot=self.panel.bot
        )
        bullet_emoji = validate_emoji(
            self.bullet_emoji.value, "🔹", guild=guild, bot=self.panel.bot
        )
        config = await self.panel.bot.db.config(guild.id)
        updates: dict[str, Any] = {
            "giveaway_banner_url": banner,
            "giveaway_thumbnail_url": thumb,
            "giveaway_header_emoji": header_emoji,
            "giveaway_bullet_emoji": bullet_emoji,
        }
        if config.giveaway_template.customized:
            updates["giveaway_template"] = replace(
                config.giveaway_template,
                banner_url=banner,
                thumbnail_url=thumb,
            )
        await self.panel.update(interaction, "settings", updates)


class SettingsModal(MoonModal):
    def __init__(self, panel: SetupView, config: GuildConfig) -> None:
        lang = config.language
        super().__init__(title=t(lang, "setup.modal.title"), timeout=300)
        self.panel = panel
        self.fields: list[discord.ui.TextInput] = []
        values = (
            (t(lang, "setup.modal.economy"), "on" if config.economy else "off"),
            (t(lang, "setup.modal.marriage"), "on" if config.marriage else "off"),
            (t(lang, "setup.modal.raid"), f"{config.join_limit}/{config.join_window}"),
            (t(lang, "setup.modal.age"), str(config.age_days)),
            (t(lang, "setup.modal.nuke"), str(config.nuke_limit)),
        )
        for label, value in values:
            item: discord.ui.TextInput = discord.ui.TextInput(
                default=value, max_length=16
            )
            self.fields.append(item)
            self.add_item(discord.ui.Label(text=label, component=item))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        economy, marriage, raid, age, nuke = [
            f.value.lower().strip() for f in self.fields
        ]
        on_values = ("on", "bật", "bat")
        off_values = ("off", "tắt", "tat")
        valid_toggle = on_values + off_values
        if economy not in valid_toggle or marriage not in valid_toggle:
            raise Problem.from_key("setup.err.on_off")
        try:
            limit, window = map(int, raid.split("/"))
            age_days, nuke_limit = int(age), int(nuke)
        except ValueError as exc:
            raise Problem.from_key("setup.err.numbers") from exc
        if not (
            1 <= limit <= 1000
            and 1 <= window <= 3600
            and 0 <= age_days <= 3650
            and 1 <= nuke_limit <= 100
        ):
            raise Problem.from_key("setup.err.ranges")
        await self.panel.update(
            interaction,
            "settings",
            {
                "economy": economy in on_values,
                "marriage": marriage in on_values,
                "join_limit": limit,
                "join_window": window,
                "age_days": age_days,
                "nuke_limit": nuke_limit,
            },
        )


class SetupView(discord.ui.LayoutView):
    def __init__(
        self, bot: Moonys, owner: int, config: GuildConfig, page: int = 0
    ) -> None:
        super().__init__(timeout=600)
        self.bot, self.owner, self.page = bot, owner, page
        lang = config.language
        box: discord.ui.Container = discord.ui.Container(accent_color=V2Palette.BRAND)
        box.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(
                    t(lang, "setup.title", page=t(lang, PAGES[page]))
                ),
                accessory=SetupButton("refresh", t(lang, "setup.btn.refresh")),
            )
        )
        box.add_item(discord.ui.ActionRow(PageSelect(page, lang)))
        box.add_item(
            discord.ui.ActionRow(
                SetupButton(
                    "language",
                    t(lang, "lang.toggle_button"),
                    style=discord.ButtonStyle.success,
                ),
                SetupButton(
                    "giveaway_theme",
                    t(lang, "setup.btn.giveaway_theme"),
                    style=discord.ButtonStyle.secondary,
                ),
                SetupButton(
                    "welcome_panel",
                    t(lang, "setup.btn.welcome_panel"),
                    style=discord.ButtonStyle.primary,
                ),
            )
        )
        box.add_item(ComponentV2Factory.separator())
        if page == 0:
            self.field_rows(box, config, ("trap", "logs", "alerts"), lang)
            box.add_item(
                discord.ui.ActionRow(
                    SetupButton("create", t(lang, "setup.btn.create_trap"))
                )
            )
        elif page == 1:
            self.field_rows(
                box,
                config,
                ("room", "quarantine_role", "staff_roles", "trusted_roles"),
                lang,
            )
        elif page == 2:
            box.add_item(
                discord.ui.TextDisplay(
                    t(lang, "setup.filter_summary", mode=config.mode)
                )
            )
            self.field_rows(box, config, ("channels",), lang)
            label = t(
                lang,
                "setup.btn.use_whitelist"
                if config.mode == "BLACKLIST"
                else "setup.btn.use_blacklist",
            )
            box.add_item(discord.ui.ActionRow(SetupButton("mode", label)))
        else:
            box.add_item(
                discord.ui.TextDisplay(
                    t(
                        lang,
                        "setup.thresholds_summary",
                        economy=t(lang, "setup.on" if config.economy else "setup.off"),
                        marriage=t(
                            lang, "setup.on" if config.marriage else "setup.off"
                        ),
                        language=t(lang, f"lang.name.{lang}"),
                        join_limit=config.join_limit,
                        join_window=config.join_window,
                        age_days=config.age_days,
                        punishment=t(
                            lang, f"setup.punishment.{config.anti_nuke_punishment}"
                        ),
                        wl_users=len(config.whitelisted_user_ids),
                        wl_bots=len(config.trusted_bot_ids),
                    )
                )
            )
            punish_label = t(
                lang,
                "setup.btn.punish_ban"
                if config.anti_nuke_punishment == "strip"
                else "setup.btn.punish_strip",
            )
            punish_style = (
                discord.ButtonStyle.danger
                if config.anti_nuke_punishment == "strip"
                else discord.ButtonStyle.secondary
            )
            box.add_item(
                discord.ui.ActionRow(
                    SetupButton("settings", t(lang, "setup.btn.edit_settings")),
                    SetupButton("punishment", punish_label, style=punish_style),
                )
            )
        box.add_item(ComponentV2Factory.footer())
        self.add_item(box)

    @staticmethod
    def field_rows(
        box: discord.ui.Container,
        config: GuildConfig,
        names: tuple[str, ...],
        lang: str,
    ) -> None:
        for name in names:
            roles = "role" in name
            value = getattr(config, name)
            selected = mentions(
                value if isinstance(value, list) else [value], lang, roles
            )
            box.add_item(
                discord.ui.TextDisplay(f"**{t(lang, FIELDS[name])}** • {selected}")
            )
            box.add_item(
                discord.ui.ActionRow(
                    RoleField(name, lang) if roles else ChannelField(name, lang)
                )
            )

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, interaction.guild, interaction.user)
        if interaction.user.id != self.owner or interaction.guild is None:
            raise Problem.from_key("setup.err.own_panel")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self, interaction: discord.Interaction, page: int | None = None
    ) -> None:
        if not interaction.response.is_done():
            await api("Xác nhận bảng cài đặt", interaction.response.defer())
        config = await self.bot.db.config(guild_of(interaction).id)
        await api(
            "Làm mới bảng cài đặt",
            interaction.edit_original_response(
                view=SetupView(
                    self.bot, self.owner, config, self.page if page is None else page
                ),
            ),
        )

    async def update(
        self, interaction: discord.Interaction, name: str, value: Any
    ) -> None:
        await api("Xác nhận bảng cài đặt", interaction.response.defer())
        guild = guild_of(interaction)
        async with self.bot.locks.for_key(("setup", guild.id)):
            config = await self.bot.db.config(guild.id)
            if name in (
                "trap",
                "create",
                "room",
                "logs",
                "alerts",
                "quarantine_role",
                "staff_roles",
                "trusted_roles",
                "punishment",
            ):
                await require_guild_owner(self.bot, guild, interaction.user)
            if name == "language":
                await self.bot.db.configure(
                    guild.id, language=next_lang(config.language)
                )
            elif name == "mode":
                await self.bot.db.configure(
                    guild.id,
                    mode="WHITELIST" if config.mode == "BLACKLIST" else "BLACKLIST",
                )
            elif name == "punishment":
                await self.bot.db.configure(
                    guild.id,
                    anti_nuke_punishment=(
                        "ban" if config.anti_nuke_punishment == "strip" else "strip"
                    ),
                )
            elif name == "settings":
                security_fields = {
                    "join_limit",
                    "join_window",
                    "age_days",
                    "nuke_limit",
                }
                if any(
                    key in value and value[key] != getattr(config, key)
                    for key in security_fields
                ):
                    await require_guild_owner(self.bot, guild, interaction.user)
                await self.bot.db.configure(guild.id, **value)

            else:
                if name not in (
                    "channels",
                    "logs",
                    "alerts",
                ) and await self.bot.db.find(LockdownSnapshot, guild.id):
                    raise Problem.from_key("setup.err.restore_panic_first")
                if name == "trap" and value in (
                    config.room,
                    config.logs,
                    config.alerts,
                ):
                    raise Problem.from_key("setup.err.dedicated_trap")
                if name in ("room", "logs", "alerts") and value == config.trap:
                    raise Problem.from_key("setup.err.outside_trap")
                trap = self.bot.cog(Antiscam)
                if name in ("trap", "create"):
                    await trap.ensure_trap(
                        guild, selected=value or 0, create=name == "create"
                    )
                else:
                    new = replace(config, **{name: value})
                    if name == "quarantine_role":
                        validate_role(guild.get_role(value))
                    if new.quarantine_role in (*new.staff_roles, *new.trusted_roles):
                        raise Problem.from_key("setup.err.quarantine_separate")
                    if (
                        name in ("room", "quarantine_role", "staff_roles")
                        and new.room
                        and new.quarantine_role
                    ):
                        await configure_room(self.bot, guild, new)
                    await self.bot.db.configure(guild.id, **{name: value})
                    if name == "staff_roles" and config.trap:
                        await trap.ensure_trap(guild)
        await self.refresh(interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)
