from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.antiscam import Antiscam
from bot.cogs.quarantine import configure_room, validate_role
from bot.database.models import GuildConfig, LockdownSnapshot
from bot.ui.views import MoonModal
from bot.utils.checks import guild_of, require_guild_owner
from bot.utils.discord_io import Problem, api, failure
from bot.utils.embed_factory import Tone

if TYPE_CHECKING:
    from bot.main import Moonys

PAGES = (
    "Security channels",
    "Quarantine & roles",
    "Command channels",
    "Modules & thresholds",
)
FIELDS = {
    "trap": "Honeypot channel",
    "logs": "Security log channel",
    "alerts": "Staff alerts channel",
    "room": "Interrogation parent channel",
    "quarantine_role": "Quarantine role",
    "staff_roles": "Staff roles",
    "trusted_roles": "Anti-nuke exempt roles",
    "channels": "Economy and marriage channels",
}


def mentions(keys: list[int], roles: bool = False) -> str:
    return ", ".join(f"<@&{k}>" if roles else f"<#{k}>" for k in keys if k) or "None"


class PageSelect(discord.ui.Select):
    def __init__(self, page: int) -> None:
        super().__init__(
            placeholder="Setup page",
            options=[
                discord.SelectOption(label=label, value=str(i), default=i == page)
                for i, label in enumerate(PAGES)
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        await self.view.refresh(interaction, page=int(self.values[0]))


class ChannelField(discord.ui.ChannelSelect):
    def __init__(self, name: str) -> None:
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
            placeholder=FIELDS[name],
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
    def __init__(self, name: str) -> None:
        self.field = name
        many = name.endswith("roles")
        super().__init__(
            placeholder=FIELDS[name],
            min_values=0 if many else 1,
            max_values=25 if many else 1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        if any(role.is_default() for role in self.values):
            raise Problem("Select a role other than @everyone.")
        ids = [role.id for role in self.values]
        await self.view.update(
            interaction, self.field, ids if self.field.endswith("roles") else ids[0]
        )


class SetupButton(discord.ui.Button):
    def __init__(self, action: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SetupView)
        if self.action == "settings":
            config = await self.view.bot.db.config(guild_of(interaction).id)
            await api(
                "Open module settings",
                interaction.response.send_modal(SettingsModal(self.view, config)),
            )
        elif self.action == "refresh":
            await self.view.refresh(interaction)
        else:
            await self.view.update(interaction, self.action, None)


class SettingsModal(MoonModal, title="Modules & security thresholds"):
    def __init__(self, panel: SetupView, config: GuildConfig) -> None:
        super().__init__(timeout=300)
        self.panel = panel
        self.fields: list[discord.ui.TextInput] = []
        values = (
            ("Economy module (on/off)", "on" if config.economy else "off"),
            ("Marriage module (on/off)", "on" if config.marriage else "off"),
            ("Raid joins / seconds", f"{config.join_limit}/{config.join_window}"),
            ("Minimum account age in days", str(config.age_days)),
            ("Safe staff actions per 60 seconds", str(config.nuke_limit)),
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
        if economy not in ("on", "off") or marriage not in ("on", "off"):
            raise Problem("Enter on or off for each module.")
        try:
            limit, window = map(int, raid.split("/"))
            age_days, nuke_limit = int(age), int(nuke)
        except ValueError as exc:
            raise Problem(
                "Use whole numbers and enter raid velocity as joins/seconds."
            ) from exc
        if not (
            1 <= limit <= 1000
            and 1 <= window <= 3600
            and 0 <= age_days <= 3650
            and 1 <= nuke_limit <= 100
        ):
            raise Problem(
                "Use 1–1000 joins, 1–3600 seconds, 0–3650 days and 1–100 staff actions."
            )
        await self.panel.update(
            interaction,
            "settings",
            {
                "economy": economy == "on",
                "marriage": marriage == "on",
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
        box: discord.ui.Container = discord.ui.Container(accent_color=Tone.BRAND.value)
        box.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(f"## Moonys setup\n{PAGES[page]}"),
                accessory=SetupButton("refresh", "Refresh"),
            )
        )
        box.add_item(discord.ui.ActionRow(PageSelect(page)))
        box.add_item(discord.ui.Separator())
        if page == 0:
            self.field_rows(box, config, ("trap", "logs", "alerts"))
            box.add_item(
                discord.ui.ActionRow(SetupButton("create", "Auto-create honeypot"))
            )
        elif page == 1:
            self.field_rows(
                box, config, ("room", "quarantine_role", "staff_roles", "trusted_roles")
            )
        elif page == 2:
            box.add_item(
                discord.ui.TextDisplay(
                    f"**{config.mode}** • Applies to economy and marriage commands. Threads follow their parent channel."
                )
            )
            self.field_rows(box, config, ("channels",))
            label = "Use whitelist" if config.mode == "BLACKLIST" else "Use blacklist"
            box.add_item(discord.ui.ActionRow(SetupButton("mode", label)))
        else:
            box.add_item(
                discord.ui.TextDisplay(
                    f"Economy **{'on' if config.economy else 'off'}** • Marriage **{'on' if config.marriage else 'off'}**\n"
                    f"Lock after more than **{config.join_limit} joins / {config.join_window}s**. Flag accounts younger than **{config.age_days} days**.\n"
                    f"Strip roles after more than **{config.nuke_limit} audited actions / 60s**."
                )
            )
            box.add_item(
                discord.ui.ActionRow(
                    SetupButton("settings", "Edit modules and thresholds")
                )
            )
        self.add_item(box)

    @staticmethod
    def field_rows(
        box: discord.ui.Container, config: GuildConfig, names: tuple[str, ...]
    ) -> None:
        for name in names:
            roles = "role" in name
            value = getattr(config, name)
            selected = mentions(value if isinstance(value, list) else [value], roles)
            box.add_item(discord.ui.TextDisplay(f"**{FIELDS[name]}** • {selected}"))
            box.add_item(
                discord.ui.ActionRow(RoleField(name) if roles else ChannelField(name))
            )

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, interaction.guild, interaction.user)
        if interaction.user.id != self.owner or interaction.guild is None:
            raise Problem("Open your own setup panel in the server.")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self, interaction: discord.Interaction, page: int | None = None
    ) -> None:
        if not interaction.response.is_done():
            await api("Acknowledge setup", interaction.response.defer())
        config = await self.bot.db.config(guild_of(interaction).id)
        await api(
            "Refresh setup",
            interaction.edit_original_response(
                view=SetupView(
                    self.bot, self.owner, config, self.page if page is None else page
                ),
            ),
        )

    async def update(
        self, interaction: discord.Interaction, name: str, value: Any
    ) -> None:
        await api("Acknowledge setup", interaction.response.defer())
        guild = guild_of(interaction)
        async with self.bot.locks.for_key(("setup", guild.id)):
            config = await self.bot.db.config(guild.id)
            if name == "mode":
                await self.bot.db.configure(
                    guild.id,
                    mode="WHITELIST" if config.mode == "BLACKLIST" else "BLACKLIST",
                )
            elif name == "settings":
                await self.bot.db.configure(guild.id, **value)
            else:
                if name not in (
                    "channels",
                    "logs",
                    "alerts",
                ) and await self.bot.db.find(LockdownSnapshot, guild.id):
                    raise Problem(
                        "Restore the panic snapshot before changing security channels or roles."
                    )
                if name == "trap" and value in (
                    config.room,
                    config.logs,
                    config.alerts,
                ):
                    raise Problem("The honeypot needs a dedicated channel.")
                if name in ("room", "logs", "alerts") and value == config.trap:
                    raise Problem("Choose a channel outside the honeypot.")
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
                        raise Problem(
                            "Keep the quarantine role separate from staff and trusted roles."
                        )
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
