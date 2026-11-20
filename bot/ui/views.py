from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Protocol, Self, cast

import discord

from bot.utils.checks import require_guild_owner, restriction
from bot.utils.discord_io import Problem, api, attempt, failure, lang_of
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t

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
            raise Problem.from_key("buttons.choice_owner_only")
        await api("Acknowledge choice", interaction.response.defer())
        async with self.lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, self.category
            )
            if reason:
                raise Problem(reason)
            lang = await lang_of(interaction)
            title, body, tone = await self.handler(interaction, value)
            self.done = not self.repeat
            if self.done:
                self.stop()
            await api(
                "Update result",
                interaction.edit_original_response(
                    embed=EmbedFactory.build(title, body, tone, lang=lang),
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


ACTIONS: dict[str, tuple[str, discord.ButtonStyle, str]] = {
    "unlock": ("buttons.unlock", discord.ButtonStyle.danger, "Security"),
    "logs": ("buttons.logs", discord.ButtonStyle.secondary, "Security"),
    "restore": ("buttons.restore", discord.ButtonStyle.success, "Quarantine"),
    "ban": ("buttons.ban", discord.ButtonStyle.danger, "Quarantine"),
    "appeal": ("buttons.appeal", discord.ButtonStyle.primary, "Antiscam"),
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
    def __init__(
        self,
        action: str,
        guild: int,
        subject: int,
        incident: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        label_key, style, _ = ACTIONS[action]
        super().__init__(
            discord.ui.Button(
                label=t(lang, label_key),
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
                raise Problem.from_key("buttons.server_unavailable")
            await cast(IncidentHandler, cog).handle_button(interaction, guild, self)
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def incident_view(
    guild: int,
    subject: int,
    incident: int,
    *actions: str,
    lang: str = DEFAULT_LANGUAGE,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in actions:
        view.add_item(IncidentButton(action, guild, subject, incident, lang=lang))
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
    template=r"(?:gw:join:|moonys:gjoin:(?P<guild>[0-9]+):)(?P<msg_id>[0-9]+)",
):
    def __init__(
        self,
        guild: int,
        giveaway: int,
        *,
        count: int = 0,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t(lang, "buttons.giveaway_join", count=count),
                style=discord.ButtonStyle.primary,
                custom_id=f"gw:join:{giveaway}",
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
        guild_str = match.groupdict().get("guild")
        guild_id = int(guild_str) if guild_str else (interaction.guild_id or 0)
        return cls(guild_id, int(match["msg_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            bot = cast("Moonys", interaction.client)
            guild = interaction.guild or bot.get_guild(self.guild)
            cog = bot.get_cog("Giveaway")
            if (
                not guild
                or not cog
                or (
                    self.guild
                    and interaction.guild_id
                    and interaction.guild_id != self.guild
                )
            ):
                raise Problem.from_key("buttons.giveaway_unavailable")
            await cast(GiveawayHandler, cog).handle_join(
                interaction, guild, self.giveaway
            )
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def giveaway_view(
    guild: int,
    giveaway: int,
    *,
    count: int = 0,
    ended: bool = False,
    lang: str = DEFAULT_LANGUAGE,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if ended:
        view.add_item(
            discord.ui.Button(
                label=t(lang, "buttons.giveaway_ended", count=count),
                style=discord.ButtonStyle.secondary,
                custom_id=f"gw:ended:{giveaway}",
                disabled=True,
            )
        )
    else:
        view.add_item(GiveawayJoinButton(guild, giveaway, count=count, lang=lang))
    return view


HelpOption = tuple[str, str, str]
HelpRenderer = Callable[[str], Awaitable[discord.Embed]]
HelpLangToggler = Callable[
    [discord.Interaction, str],
    Awaitable[tuple[str, Sequence[HelpOption], discord.Embed]],
]


class HelpSelect(discord.ui.Select):
    def __init__(
        self,
        options: Sequence[HelpOption],
        current: str,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(
            placeholder=t(lang, "help.select_placeholder"),
            min_values=1,
            max_values=1,
            options=self._build_options(options, current),
            row=0,
        )

    @staticmethod
    def _build_options(
        options: Sequence[HelpOption], current: str
    ) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=label[:100],
                value=key,
                description=desc[:100] if desc else None,
                default=key == current,
            )
            for key, label, desc in options[:25]
        ]

    def apply_locale(
        self, options: Sequence[HelpOption], current: str, lang: str
    ) -> None:
        self.placeholder = t(lang, "help.select_placeholder")
        self.options = self._build_options(options, current)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, HelpView)
        if interaction.user.id != self.view.owner:
            raise Problem.from_key("help.owner_only")
        if interaction.message is not None:
            self.view.message = interaction.message
        selected = self.values[0]
        self.view.current = selected
        for option in self.options:
            option.default = option.value == selected
        embed = await self.view.render(selected)
        await api(
            "Switch help category",
            interaction.response.edit_message(embed=embed, view=self.view),
        )


class HelpLanguageButton(discord.ui.Button):
    def __init__(self, lang: str = DEFAULT_LANGUAGE) -> None:
        super().__init__(
            label=t(lang, "lang.toggle_button"),
            style=discord.ButtonStyle.primary,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, HelpView)
        bot = cast("Moonys", interaction.client)
        await require_guild_owner(bot, interaction.guild, interaction.user)
        if interaction.message is not None:
            self.view.message = interaction.message
        if self.view.toggle_language is None:
            raise Problem.from_key("buttons.server_unavailable")
        new_lang, new_options, embed = await self.view.toggle_language(
            interaction, self.view.current
        )
        self.view.lang = new_lang
        self.label = t(new_lang, "lang.toggle_button")
        self.view.select.apply_locale(new_options, self.view.current, new_lang)
        await api(
            "Switch help language",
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
        lang: str = DEFAULT_LANGUAGE,
        toggle_language: HelpLangToggler | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner = owner
        self.render = render
        self.current = initial
        self.lang = lang
        self.toggle_language = toggle_language
        self.message: discord.Message | None = None
        self.select = HelpSelect(options, initial, lang=lang)
        self.add_item(self.select)
        if toggle_language is not None:
            self.lang_button: HelpLanguageButton | None = HelpLanguageButton(lang=lang)
            self.add_item(self.lang_button)
        else:
            self.lang_button = None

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
