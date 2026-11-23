from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import discord

from bot.database.models import GuildConfig
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import guild_of, require_guild_owner
from bot.utils.discord_io import Problem, api, failure
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys

Switch = Literal["anti_raid_enabled", "anti_nuke_enabled", "anti_scam_enabled"]
ChannelField = Literal["logs", "alerts"]
NO_MENTIONS = discord.AllowedMentions.none()
SWITCHES: tuple[tuple[Switch, str], ...] = (
    ("anti_raid_enabled", "Anti-Raid"),
    ("anti_nuke_enabled", "Anti-Nuke"),
    ("anti_scam_enabled", "Anti-Scam"),
)


class ThresholdModal(MoonModal):
    def __init__(self, panel: SecurityPanelView, config: GuildConfig) -> None:
        super().__init__(
            title=t(config.language, "guard.panel.thresholds"), timeout=300
        )
        self.panel = panel
        self.fields: dict[str, discord.ui.TextInput] = {}
        for key, value in (
            ("join_limit", config.join_limit),
            ("join_window", config.join_window),
            ("age_days", config.age_days),
            ("nuke_limit", config.nuke_limit),
        ):
            field: discord.ui.TextInput = discord.ui.TextInput(
                default=str(value), max_length=4
            )
            self.fields[key] = field
            self.add_item(
                discord.ui.Label(
                    text=t(config.language, f"guard.panel.{key}"), component=field
                )
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        try:
            values = {key: int(field.value) for key, field in self.fields.items()}
        except ValueError as exc:
            raise Problem.from_key("guard.panel.err.range") from exc
        if not (
            1 <= values["join_limit"] <= 1000
            and 1 <= values["join_window"] <= 3600
            and 0 <= values["age_days"] <= 3650
            and 1 <= values["nuke_limit"] <= 100
        ):
            raise Problem.from_key("guard.panel.err.range")
        await self.panel.update(interaction, values)


class Toggle(discord.ui.Button["SecurityPanelView"]):
    def __init__(self, field: Switch, label: str, enabled: bool) -> None:
        super().__init__(
            label=label,
            style=discord.ButtonStyle.success
            if enabled
            else discord.ButtonStyle.secondary,
        )
        self.field = field

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.toggle(interaction, self.field)


class ThresholdButton(discord.ui.Button["SecurityPanelView"]):
    def __init__(self, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        config = await self.view.bot.db.config(self.view.guild_id)
        await interaction.response.send_modal(ThresholdModal(self.view, config))


class GuardChannelSelect(discord.ui.ChannelSelect["SecurityPanelView"]):
    def __init__(self, field: ChannelField, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, f"guard.panel.{field}"),
            min_values=0,
            max_values=1,
            channel_types=[discord.ChannelType.text],
        )
        self.field = field

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        channel_id = self.values[0].id if self.values else 0
        await self.view.update(interaction, {self.field: channel_id})


class TrustedRoleSelect(discord.ui.RoleSelect["SecurityPanelView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "guard.panel.trusted_roles"), max_values=25
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.toggle_trust(
            interaction, roles={role.id for role in self.values}
        )


class TrustedUserSelect(discord.ui.UserSelect["SecurityPanelView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "guard.panel.trusted_users"), max_values=25
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.toggle_trust(
            interaction,
            users={user.id for user in self.values if not user.bot},
            bots={user.id for user in self.values if user.bot},
        )


class SecurityPanelView(discord.ui.LayoutView):
    def __init__(
        self, bot: Moonys, guild_id: int, owner: int, config: GuildConfig
    ) -> None:
        super().__init__(timeout=300)
        self.bot, self.guild_id, self.owner = bot, guild_id, owner
        lang = config.language
        box = discord.ui.Container(
            discord.ui.TextDisplay(t(lang, "guard.panel.title")),
            discord.ui.TextDisplay(
                t(
                    lang,
                    "guard.panel.summary",
                    count=config.join_limit,
                    window=config.join_window,
                    age=config.age_days,
                    nuke=config.nuke_limit,
                    logs=f"<#{config.logs}>"
                    if config.logs
                    else t(lang, "guard.panel.unset"),
                    alerts=f"<#{config.alerts}>"
                    if config.alerts
                    else t(lang, "guard.panel.unset"),
                )
            ),
            discord.ui.ActionRow(
                *(
                    Toggle(
                        field,
                        f"{label} · {t(lang, 'setup.on' if getattr(config, field) else 'setup.off')}",
                        getattr(config, field),
                    )
                    for field, label in SWITCHES
                )
            ),
            discord.ui.ActionRow(ThresholdButton(t(lang, "guard.panel.thresholds"))),
            discord.ui.ActionRow(GuardChannelSelect("logs", lang)),
            discord.ui.ActionRow(GuardChannelSelect("alerts", lang)),
            ComponentV2Factory.separator(),
            discord.ui.TextDisplay(
                t(
                    lang,
                    "guard.panel.trusted",
                    roles=self.display(config.trusted_roles, "@&", lang),
                    users=self.display(config.whitelisted_user_ids, "@", lang),
                    bots=self.display(config.trusted_bot_ids, "@", lang),
                )
            ),
            discord.ui.ActionRow(TrustedRoleSelect(lang)),
            discord.ui.ActionRow(TrustedUserSelect(lang)),
            ComponentV2Factory.footer(),
            accent_color=V2Palette.DANGER,
        )
        self.add_item(box)

    @staticmethod
    def display(ids: list[int], mention_prefix: str, lang: str) -> str:
        if not ids:
            return t(lang, "guard.panel.unset")
        result = " ".join(f"<{mention_prefix}{item}>" for item in ids[:8])
        return result + (f" +{len(ids) - 8}" if len(ids) > 8 else "")

    async def authorize(self, interaction: discord.Interaction) -> None:
        guild = guild_of(interaction)
        if interaction.user.id != self.owner or guild.id != self.guild_id:
            raise Problem.from_key("guard.panel.err.owner")
        await require_guild_owner(self.bot, guild, interaction.user)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def render(
        self, interaction: discord.Interaction, config: GuildConfig
    ) -> None:
        await api(
            "Cập nhật bảng chống raid",
            interaction.edit_original_response(
                view=SecurityPanelView(self.bot, self.guild_id, self.owner, config),
                allowed_mentions=NO_MENTIONS,
            ),
        )
        self.stop()

    async def update(
        self, interaction: discord.Interaction, changes: dict[str, int]
    ) -> None:
        await interaction.response.defer()
        async with self.bot.locks.for_key(("setup", self.guild_id)):
            if "logs" in changes or "alerts" in changes:
                current = await self.bot.db.config(self.guild_id)
                if current.trap and current.trap in (
                    changes.get("logs"),
                    changes.get("alerts"),
                ):
                    raise Problem.from_key("setup.err.outside_trap")
            config = await self.bot.db.configure(self.guild_id, **changes)
            await self.render(interaction, config)

    async def toggle(self, interaction: discord.Interaction, field: Switch) -> None:
        await interaction.response.defer()
        async with self.bot.locks.for_key(("setup", self.guild_id)):
            config = await self.bot.db.config(self.guild_id)
            updated = await self.bot.db.configure(
                self.guild_id, **{field: not getattr(config, field)}
            )
            await self.render(interaction, updated)

    async def toggle_trust(
        self,
        interaction: discord.Interaction,
        *,
        roles: set[int] | None = None,
        users: set[int] | None = None,
        bots: set[int] | None = None,
    ) -> None:
        await interaction.response.defer()
        async with self.bot.locks.for_key(("setup", self.guild_id)):
            config = await self.bot.db.config(self.guild_id)
            if roles and roles & {self.guild_id, config.quarantine_role}:
                raise Problem.from_key("guard.panel.err.trusted_role")
            updated = await self.bot.db.configure(
                self.guild_id,
                trusted_roles=sorted(set(config.trusted_roles) ^ (roles or set())),
                whitelisted_user_ids=sorted(
                    set(config.whitelisted_user_ids) ^ (users or set())
                ),
                trusted_bot_ids=sorted(set(config.trusted_bot_ids) ^ (bots or set())),
            )
            await self.render(interaction, updated)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await failure(interaction, error)
