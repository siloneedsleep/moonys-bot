from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, Self, cast

import discord

from bot.database.models import GiveawayTemplateConfig
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import require_guild_owner, restriction
from bot.utils.discord_io import Problem, api, attempt, failure, lang_of
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.emoji_helper import resolve_single_emoji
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
        await api("Xác nhận lựa chọn", interaction.response.defer())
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
                "Cập nhật kết quả",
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


def incident_v2_view(
    title: str,
    body: str,
    guild_id: int,
    subject: int,
    incident: int,
    *actions: str,
    accent_color: int | V2Palette = V2Palette.DANGER,
    emoji: str = "",
    subtitle: str | None = None,
    thumbnail_url: str | None = None,
    footer_text: str | None = "",
    brand: str = "Moonys Community",
    outside_text: str | None = None,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    rows: list[discord.ui.ActionRow[Any]] = []
    if actions:
        buttons = [
            IncidentButton(action, guild_id, subject, incident, lang=lang)
            for action in actions
        ]
        rows.append(discord.ui.ActionRow(*buttons))
    return ComponentV2Factory.build_card(
        title=title,
        emoji=emoji,
        subtitle=subtitle,
        sections=[body] if body.strip() else [],
        thumbnail_url=thumbnail_url,
        action_rows=rows,
        accent_color=accent_color,
        footer_text=footer_text,
        brand=brand,
        outside_text=outside_text,
        timeout=None,
        lang=lang,
    )


def parse_button_emoji(
    raw: str | None,
    *,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> discord.PartialEmoji | None:
    cleaned = resolve_single_emoji(raw, guild, bot=bot)
    if not cleaned:
        return None
    try:
        parsed = discord.PartialEmoji.from_str(cleaned)
    except (TypeError, ValueError):
        return None
    if parsed.is_custom_emoji():
        return parsed
    if (
        parsed.name
        and len(parsed.name) <= 16
        and not any(ch.isspace() or ch in "<>:" for ch in parsed.name)
        and not parsed.name.isascii()
    ):
        return parsed
    return None


class GiveawayHandler(Protocol):
    async def handle_join(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None: ...

    async def handle_list(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None: ...


class GiveawayJoinButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"(?:gw_join:|gw:join:|moonys:gjoin:(?P<guild>[0-9]+):)(?P<msg_id>[0-9]+)",
):
    def __init__(
        self,
        guild: int,
        giveaway: int,
        *,
        count: int = 0,
        lang: str = DEFAULT_LANGUAGE,
        label: str | None = None,
        emoji: str | None = None,
    ) -> None:
        button_label = (
            f"{label} ({count})"
            if label is not None
            else t(lang, "buttons.giveaway_join", count=count)
        )
        button_emoji = parse_button_emoji(emoji) if label is not None else None
        super().__init__(
            discord.ui.Button(
                label=button_label[:80],
                emoji=button_emoji,
                style=discord.ButtonStyle.primary,
                custom_id=f"gw_join:{giveaway}",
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
            giveaway_id = self.giveaway or (
                interaction.message.id if interaction.message is not None else 0
            )
            if (
                not guild
                or not cog
                or not giveaway_id
                or (
                    self.guild
                    and interaction.guild_id
                    and interaction.guild_id != self.guild
                )
            ):
                raise Problem.from_key("buttons.giveaway_unavailable")
            await cast(GiveawayHandler, cog).handle_join(
                interaction, guild, giveaway_id
            )
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


class GiveawayListButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gw_list:(?P<msg_id>[0-9]+)",
):
    def __init__(
        self,
        guild: int,
        giveaway: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
        label: str | None = None,
        emoji: str | None = "📋",
    ) -> None:
        button_label = (label or t(lang, "buttons.giveaway_list"))[:80]
        super().__init__(
            discord.ui.Button(
                label=button_label,
                emoji=parse_button_emoji(emoji),
                style=discord.ButtonStyle.secondary,
                custom_id=f"gw_list:{giveaway}",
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
        return cls(interaction.guild_id or 0, int(match["msg_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            bot = cast("Moonys", interaction.client)
            guild = interaction.guild or bot.get_guild(self.guild)
            cog = bot.get_cog("Giveaway")
            giveaway_id = self.giveaway or (
                interaction.message.id if interaction.message is not None else 0
            )
            if not guild or not cog or not giveaway_id:
                raise Problem.from_key("buttons.giveaway_unavailable")
            await cast(GiveawayHandler, cog).handle_list(
                interaction, guild, giveaway_id
            )
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def giveaway_button_items(
    guild: int,
    giveaway: int,
    *,
    count: int = 0,
    ended: bool = False,
    preview: bool = False,
    lang: str = DEFAULT_LANGUAGE,
    template: GiveawayTemplateConfig | None = None,
    guild_obj: discord.Guild | None = None,
    bot: discord.Client | None = None,
) -> tuple[discord.ui.Item[Any], discord.ui.Item[Any]]:
    use_custom = template is not None and template.customized
    if preview:
        tpl = template or GiveawayTemplateConfig()
        if ended:
            join_item: discord.ui.Item[Any] = discord.ui.Button(
                label=t(lang, "buttons.giveaway_ended", count=count)[:80],
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
        else:
            join_item = discord.ui.Button(
                label=f"{tpl.join_button_label} ({count})"[:80],
                emoji=parse_button_emoji(
                    tpl.join_button_emoji, guild=guild_obj, bot=bot
                ),
                style=discord.ButtonStyle.primary,
                disabled=True,
            )
        list_item: discord.ui.Item[Any] = discord.ui.Button(
            label=tpl.list_button_label[:80],
            emoji=parse_button_emoji(tpl.list_button_emoji, guild=guild_obj, bot=bot),
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        return join_item, list_item

    join_emoji = (
        resolve_single_emoji(template.join_button_emoji, guild_obj, bot=bot)
        if use_custom and template
        else None
    )
    list_emoji = (
        resolve_single_emoji(template.list_button_emoji, guild_obj, bot=bot)
        if use_custom and template
        else "📋"
    )
    if ended:
        ended_label = t(lang, "buttons.giveaway_ended", count=count)
        join_item = discord.ui.Button(
            label=ended_label[:80],
            style=discord.ButtonStyle.secondary,
            custom_id=f"gw_ended:{giveaway}",
            disabled=True,
        )
    else:
        join_item = GiveawayJoinButton(
            guild,
            giveaway,
            count=count,
            lang=lang,
            label=template.join_button_label if use_custom and template else None,
            emoji=join_emoji,
        )
    list_item = GiveawayListButton(
        guild,
        giveaway,
        lang=lang,
        label=template.list_button_label if use_custom and template else None,
        emoji=list_emoji,
    )
    return join_item, list_item


def giveaway_view(
    guild: int,
    giveaway: int,
    *,
    count: int = 0,
    ended: bool = False,
    lang: str = DEFAULT_LANGUAGE,
    template: GiveawayTemplateConfig | None = None,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    join_item, list_item = giveaway_button_items(
        guild,
        giveaway,
        count=count,
        ended=ended,
        lang=lang,
        template=template,
    )
    view.add_item(join_item)
    view.add_item(list_item)
    return view


class RulesHandler(Protocol):
    async def handle_rules_agree(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        role_id: int,
    ) -> None: ...


class RulesAgreeButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"rules:agree:(?P<role_id>[0-9]+)",
):
    def __init__(
        self,
        role_id: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=t(lang, "rules.btn.agree")[:80],
                style=discord.ButtonStyle.success,
                custom_id=f"rules:agree:{role_id}",
            )
        )
        self.role_id = role_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["role_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            bot = cast("Moonys", interaction.client)
            guild = interaction.guild
            cog = bot.get_cog("Admin")
            if not guild or not cog:
                raise Problem.from_key("buttons.server_unavailable")
            await cast(RulesHandler, cog).handle_rules_agree(
                interaction, guild, self.role_id
            )
        except Exception as exc:  # noqa: BLE001 - DynamicItem callbacks bypass View.on_error.
            await failure(interaction, exc)


def rules_view(role_id: int, *, lang: str = DEFAULT_LANGUAGE) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(RulesAgreeButton(role_id, lang=lang))
    return view


def verify_gate_view(guild_id: int) -> discord.ui.View:
    from bot.cogs.verify_start import VerifyGateButton

    view = discord.ui.View(timeout=None)
    view.add_item(VerifyGateButton(guild_id))
    return view


class GiveawayEntrantsView(discord.ui.View):
    def __init__(
        self,
        owner: int,
        pages: Sequence[discord.Embed],
        *,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 60.0,
        interaction: discord.Interaction | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.owner = owner
        self.pages = list(pages)
        self.lang = lang
        self.index = 0
        self.message: discord.Message | None = None
        self.interaction: discord.Interaction | None = interaction
        self.prev_button: discord.ui.Button = discord.ui.Button(
            label="◀", style=discord.ButtonStyle.secondary
        )
        self.indicator: discord.ui.Button = discord.ui.Button(
            label=t(lang, "giveaway.list_modal.page", page=1, total=len(self.pages)),
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        self.next_button: discord.ui.Button = discord.ui.Button(
            label="▶", style=discord.ButtonStyle.secondary
        )
        self.prev_button.callback = self._prev  # type: ignore[method-assign]
        self.next_button.callback = self._next  # type: ignore[method-assign]
        self.add_item(self.prev_button)
        self.add_item(self.indicator)
        self.add_item(self.next_button)
        self._sync()

    def _sync(self) -> None:
        self.prev_button.disabled = self.index <= 0
        self.next_button.disabled = self.index >= len(self.pages) - 1
        self.indicator.label = t(
            self.lang,
            "giveaway.list_modal.page",
            page=self.index + 1,
            total=len(self.pages),
        )

    async def _step(self, interaction: discord.Interaction, delta: int) -> None:
        if interaction.user.id != self.owner:
            raise Problem.from_key("giveaway.list_modal.owner_only")
        if interaction.message is not None:
            self.message = interaction.message
        self.index = max(0, min(len(self.pages) - 1, self.index + delta))
        self._sync()
        await api(
            "Chuyển trang danh sách tham gia",
            interaction.response.edit_message(embed=self.pages[self.index], view=self),
        )

    async def _prev(self, interaction: discord.Interaction) -> None:
        await self._step(interaction, -1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self._step(interaction, 1)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            await attempt("Khóa danh sách đã hết hạn", self.message.edit(view=self))
        elif self.interaction is not None:
            await attempt(
                "Khóa danh sách đã hết hạn",
                self.interaction.edit_original_response(view=self),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)


HelpOption = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class HelpPage:
    title: str
    subtitle: str
    sections: list[str]
    accent_color: int = int(V2Palette.BRAND)
    thumbnail_url: str | None = None
    footer_text: str = ""


HelpRenderer = Callable[[str], Awaitable[HelpPage]]
HelpLangToggler = Callable[
    [discord.Interaction, str],
    Awaitable[tuple[str, Sequence[HelpOption], HelpPage]],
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
        self.view.page_index = 0
        for option in self.options:
            option.default = option.value == selected
        page = await self.view.render(selected)
        self.view.apply_page(page)
        await api(
            "Chuyển danh mục trợ giúp",
            interaction.response.edit_message(view=self.view),
        )


class HelpLanguageButton(discord.ui.Button):
    def __init__(self, lang: str = DEFAULT_LANGUAGE) -> None:
        super().__init__(
            label=t(lang, "lang.toggle_button"),
            style=discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, HelpView)
        bot = cast("Moonys", interaction.client)
        await require_guild_owner(bot, interaction.guild, interaction.user)
        if interaction.message is not None:
            self.view.message = interaction.message
        if self.view.toggle_language is None:
            raise Problem.from_key("buttons.server_unavailable")
        new_lang, new_options, page = await self.view.toggle_language(
            interaction, self.view.current
        )
        self.view.lang = new_lang
        self.label = t(new_lang, "lang.toggle_button")
        self.view.select.apply_locale(new_options, self.view.current, new_lang)
        self.view.apply_page(page)
        await api(
            "Đổi ngôn ngữ trợ giúp",
            interaction.response.edit_message(view=self.view),
        )


class HelpView(BaseV2LayoutView):
    def __init__(
        self,
        owner: int,
        options: Sequence[HelpOption],
        render: HelpRenderer,
        *,
        initial: str = "overview",
        initial_page: HelpPage | None = None,
        timeout: float = 60.0,
        lang: str = DEFAULT_LANGUAGE,
        toggle_language: HelpLangToggler | None = None,
    ) -> None:
        super().__init__(author_id=None, lang=lang, timeout=timeout)
        self.owner = owner
        self.render = render
        self.current = initial
        self.page_index = 0
        self.toggle_language = toggle_language
        self.select = HelpSelect(options, initial, lang=lang)
        self.lang_button: HelpLanguageButton | None = (
            HelpLanguageButton(lang=lang) if toggle_language is not None else None
        )
        self.apply_page(
            initial_page
            or HelpPage(
                title=t(lang, "help.title"),
                subtitle="",
                sections=[],
                accent_color=int(V2Palette.BRAND),
            )
        )

    def apply_page(self, page: HelpPage) -> None:
        self.clear_items()
        # Reserve room for the header, footer and controls inside the V2 budget.
        pages: list[list[str]] = [[]]
        used = 0
        for section in page.sections:
            remaining = section
            while remaining:
                end = min(len(remaining), 2600)
                if end < len(remaining):
                    boundary = remaining.rfind("\n", 0, end)
                    if boundary < 0:
                        boundary = remaining.rfind(" ", 0, end)
                    if boundary > 0:
                        end = boundary + 1
                block, remaining = remaining[:end], remaining[end:]
                if used + len(block) + 2 > 2600 and pages[-1]:
                    pages.append([])
                    used = 0
                pages[-1].append(block)
                used += len(block) + 2
        self.page_index = min(self.page_index, len(pages) - 1)
        rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(self.select)]
        if len(pages) > 1:
            rows.append(discord.ui.ActionRow(
                HelpPageButton(-1, t(self.lang, "help.page_previous"), self.page_index == 0),
                HelpPageButton(1, t(self.lang, "help.page_next"), self.page_index == len(pages) - 1),
            ))
        if self.lang_button is not None:
            rows.append(discord.ui.ActionRow(self.lang_button))
        self.add_item(
            ComponentV2Factory.build_container(
                title=page.title,
                subtitle=(page.subtitle + " · " + t(
                    self.lang, "help.page_number", page=self.page_index + 1, total=len(pages)
                )) if len(pages) > 1 else page.subtitle or None,
                sections=pages[self.page_index],
                thumbnail_url=page.thumbnail_url,
                action_rows=rows,
                accent_color=page.accent_color,
                footer_text=page.footer_text,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return True


class HelpPageButton(discord.ui.Button):
    def __init__(self, step: int, label: str, disabled: bool) -> None:
        super().__init__(label=label, disabled=disabled, style=discord.ButtonStyle.secondary)
        self.step = step

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, HelpView)
        if interaction.user.id != self.view.owner:
            raise Problem.from_key("help.owner_only")
        page = await self.view.render(self.view.current)
        self.view.page_index = max(0, self.view.page_index + self.step)
        self.view.apply_page(page)
        await ComponentV2Factory.edit_v2(interaction, self.view)
