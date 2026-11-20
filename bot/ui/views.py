from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Protocol, Self, cast

import discord

from bot.utils.checks import restriction
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.embed_factory import EmbedFactory, Tone

if TYPE_CHECKING:
    from bot.main import Moonys

Result = tuple[str, str, Tone]
Choice = tuple[str, str, discord.ButtonStyle]
Handler = Callable[[discord.Interaction, str], Awaitable[Result]]


class MoonModal(discord.ui.Modal):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item | None = None,
    ) -> None:
        await failure(interaction, error)


class ChoiceButton(discord.ui.Button):
    def __init__(self, label: str, value: str, style: discord.ButtonStyle) -> None:
        super().__init__(label=label, style=style)
        self.value = value

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, ChoiceView)
        await self.view.choose(interaction, self.value)


class ChoiceView(discord.ui.View):
    def __init__(
        self,
        bot: Moonys,
        user: int,
        category: str,
        choices: Sequence[Choice],
        handler: Handler,
        *,
        repeat: bool = False,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.user = user
        self.category = category
        self.handler = handler
        self.repeat = repeat
        self.lock = asyncio.Lock()
        self.done = False
        for label, value, style in choices:
            self.add_item(ChoiceButton(label, value, style))

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        if interaction.user.id != self.user:
            raise Problem("Only the member named in this prompt can use these buttons.")
        await api("Acknowledge choice", interaction.response.defer())
        async with self.lock:
            if self.done:
                raise Problem("This choice has already been recorded.")
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, self.category
            )
            if reason:
                raise Problem(reason)
            title, body, tone = await self.handler(interaction, value)
            self.done = not self.repeat
            if self.done:
                self.stop()
            await api(
                "Update result",
                interaction.edit_original_response(
                    embed=EmbedFactory.build(title, body, tone),
                    view=self if self.repeat else None,
                ),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)


ACTIONS = {
    "unlock": ("Unlock Server", discord.ButtonStyle.danger, "Security"),
    "logs": ("View Logs", discord.ButtonStyle.secondary, "Security"),
    "restore": ("Exonerate & Restore Roles", discord.ButtonStyle.success, "Quarantine"),
    "ban": ("Confirm Scam & Ban", discord.ButtonStyle.danger, "Quarantine"),
    "appeal": ("Appeal timeout", discord.ButtonStyle.primary, "Antiscam"),
}


class IncidentHandler(Protocol):
    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None: ...


class IncidentButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"moonys:(?P<action>unlock|logs|restore|ban|appeal):(?P<guild>[0-9]+):(?P<subject>[0-9]+):(?P<incident>[0-9]+)",
):
    def __init__(self, action: str, guild: int, subject: int, incident: int) -> None:
        label, style, _ = ACTIONS[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"moonys:{action}:{guild}:{subject}:{incident}",
            )
        )
        self.action, self.guild, self.subject, self.incident = (
            action,
            guild,
            subject,
            incident,
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> Self:
        return cls(
            match["action"],
            int(match["guild"]),
            int(match["subject"]),
            int(match["incident"]),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            bot = cast("Moonys", interaction.client)
            guild = bot.get_guild(self.guild)
            cog = bot.get_cog(ACTIONS[self.action][2])
            if (
                not guild
                or not cog
                or (interaction.guild_id and interaction.guild_id != self.guild)
            ):
                raise Problem("This server action is unavailable.")
            await cast(IncidentHandler, cog).handle_button(interaction, guild, self)
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def incident_view(
    guild: int, subject: int, incident: int, *actions: str
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(IncidentButton(action, guild, subject, incident))
    return view


class GiveawayHandler(Protocol):
    async def handle_join(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None: ...


class GiveawayJoinButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"moonys:gjoin:(?P<guild>[0-9]+):(?P<giveaway>[0-9]+)",
):
    def __init__(self, guild: int, giveaway: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="🎉 Tham gia",
                style=discord.ButtonStyle.primary,
                custom_id=f"moonys:gjoin:{guild}:{giveaway}",
            )
        )
        self.guild = guild
        self.giveaway = giveaway

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["guild"]), int(match["giveaway"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            bot = cast("Moonys", interaction.client)
            guild = bot.get_guild(self.guild)
            cog = bot.get_cog("Giveaway")
            if (
                not guild
                or not cog
                or (interaction.guild_id and interaction.guild_id != self.guild)
            ):
                raise Problem("This giveaway is unavailable.")
            await cast(GiveawayHandler, cog).handle_join(
                interaction, guild, self.giveaway
            )
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def giveaway_view(guild: int, giveaway: int, *, ended: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if ended:
        view.add_item(
            discord.ui.Button(
                label="🎉 Đã kết thúc",
                style=discord.ButtonStyle.secondary,
                custom_id=f"moonys:gend:{guild}:{giveaway}",
                disabled=True,
            )
        )
    else:
        view.add_item(GiveawayJoinButton(guild, giveaway))
    return view


HelpOption = tuple[str, str, str]
HelpRenderer = Callable[[str], Awaitable[discord.Embed]]


class HelpSelect(discord.ui.Select):
    def __init__(self, options: Sequence[HelpOption], current: str) -> None:
        super().__init__(
            placeholder="Select a category...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=label[:100],
                    value=key,
                    description=desc[:100] if desc else None,
                    default=key == current,
                )
                for key, label, desc in options[:25]
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, HelpView)
        if interaction.user.id != self.view.owner:
            raise Problem("Only the member who opened this help menu can use it.")
        if interaction.message is not None:
            self.view.message = interaction.message
        selected = self.values[0]
        for option in self.options:
            option.default = option.value == selected
        embed = await self.view.render(selected)
        await api(
            "Switch help category",
            interaction.response.edit_message(embed=embed, view=self.view),
        )


class HelpView(discord.ui.View):
    def __init__(
        self,
        owner: int,
        options: Sequence[HelpOption],
        render: HelpRenderer,
        *,
        initial: str = "overview",
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner = owner
        self.render = render
        self.message: discord.Message | None = None
        self.add_item(HelpSelect(options, initial))

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True
        if self.message is not None:
            await attempt("Disable expired help menu", self.message.edit(view=self))

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)
