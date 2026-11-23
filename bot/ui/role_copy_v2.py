from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

import discord

from bot.services.role_copy import ROLE_LIMIT, RoleCopyPlan, RoleCopyProgress
from bot.utils.checks import require_bot_owner
from bot.utils.discord_io import Problem, failure
from bot.utils.embed_factory import Tone
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys

NO_MENTIONS = discord.AllowedMentions.none()


def safe_name(value: str) -> str:
    return discord.utils.escape_mentions(
        discord.utils.escape_markdown(" ".join(value.splitlines()))
    )


class RoleCopyButton(discord.ui.Button["OwnerRoleCopyView"]):
    def __init__(
        self,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
        action: Callable[[discord.Interaction], Awaitable[None]],
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)


def pages_for(lines: Iterable[str]) -> list[str]:
    pages: list[str] = []
    page = ""
    for line in lines:
        if len(page) + len(line) + 1 > 1750:
            pages.append(page)
            page = ""
        page += line + "\n"
    if page:
        pages.append(page)
    return pages


class OwnerRoleCopyView(discord.ui.LayoutView):
    def __init__(self, bot: Moonys, owner_id: int, lang: str, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.owner_id = owner_id
        self.lang = lang

    def text(self, key: str, **params: object) -> str:
        return t(self.lang, f"role_copy.{key}", **params)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("role_copy.err.owner")
        await require_bot_owner(self.bot, interaction.user)
        return True

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        await failure(interaction, error)


class RoleCopyDetails(OwnerRoleCopyView):
    def __init__(
        self, bot: Moonys, owner_id: int, lang: str, lines: Iterable[str]
    ) -> None:
        super().__init__(bot, owner_id, lang, timeout=300)
        self.pages = pages_for(lines)
        self.page = 0
        self.render()

    def render(self) -> None:
        self.clear_items()
        box: discord.ui.Container[OwnerRoleCopyView] = discord.ui.Container(
            discord.ui.TextDisplay(
                self.text("details_page", page=self.page + 1, total=len(self.pages))
            ),
            discord.ui.TextDisplay(self.pages[self.page]),
            accent_color=Tone.BRAND.value,
        )
        if len(self.pages) > 1:
            box.add_item(
                discord.ui.ActionRow(
                    RoleCopyButton(
                        self.text("prev"),
                        "◀️",
                        discord.ButtonStyle.secondary,
                        self.prev,
                        disabled=self.page == 0,
                    ),
                    RoleCopyButton(
                        self.text("next"),
                        "▶️",
                        discord.ButtonStyle.secondary,
                        self.next,
                        disabled=self.page == len(self.pages) - 1,
                    ),
                )
            )
        self.add_item(box)

    async def prev(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.render()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_MENTIONS)

    async def next(self, interaction: discord.Interaction) -> None:
        self.page = min(len(self.pages) - 1, self.page + 1)
        self.render()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_MENTIONS)


class RoleCopyPreview(OwnerRoleCopyView):
    def __init__(
        self,
        bot: Moonys,
        owner_id: int,
        lang: str,
        source: discord.Guild,
        target: discord.Guild,
        plan: RoleCopyPlan,
        start: Callable[[discord.Interaction, RoleCopyPreview], Awaitable[None]],
    ) -> None:
        super().__init__(bot, owner_id, lang, timeout=300)
        self.source = source
        self.target = target
        self.source_plan = plan
        self.start = start
        self.copy_permissions = True
        self.sync_hierarchy = True
        self.icons_supported = "ROLE_ICONS" in target.features
        self.copy_icons = self.icons_supported
        self.busy = False
        self.plan = plan
        self.render()

    def toggle_label(self, key: str, setting: bool) -> str:
        return self.text(key, state=self.text("on" if setting else "off"))

    def render(self, *, cancelled: bool = False) -> None:
        self.clear_items()
        if cancelled:
            self.add_item(
                discord.ui.Container(discord.ui.TextDisplay(self.text("cancelled")))
            )
            return
        plan = self.plan
        names = [safe_name(role.name) for role in plan.to_create[:15]]
        lines = [
            self.text(
                "route",
                source=safe_name(self.source.name),
                source_id=self.source.id,
                target=safe_name(self.target.name),
                target_id=self.target.id,
            ),
            self.text(
                "preview_counts",
                planned=len(plan.to_create),
                existing=len(plan.skipped_existing),
                system=len(plan.skipped_system),
                current=plan.current_count,
                final=plan.current_count + len(plan.to_create),
                limit=ROLE_LIMIT,
            ),
        ]
        if names:
            names = [name[:85] for name in names]
            if len(plan.to_create) > 15:
                names.append(self.text("more", count=len(plan.to_create) - 15))
            lines.append("\n".join(f"• {name}" for name in names))
        if plan.skipped_capacity:
            lines.append(self.text("cap_warning", count=len(plan.skipped_capacity)))
        if plan.trimmed_count:
            lines.append(self.text("trim_warning", count=plan.trimmed_count))
        if not self.icons_supported:
            lines.append(self.text("icons_unavailable"))
        box: discord.ui.Container[OwnerRoleCopyView] = discord.ui.Container(
            discord.ui.TextDisplay(self.text("title")),
            *(discord.ui.TextDisplay(line) for line in lines),
            discord.ui.Separator(spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(
                RoleCopyButton(
                    self.toggle_label("permissions", self.copy_permissions),
                    "🔐",
                    discord.ButtonStyle.secondary,
                    self.toggle_permissions,
                ),
                RoleCopyButton(
                    self.toggle_label("hierarchy", self.sync_hierarchy),
                    "📐",
                    discord.ButtonStyle.secondary,
                    self.toggle_hierarchy,
                ),
                RoleCopyButton(
                    self.toggle_label("icons", self.copy_icons),
                    "🎨",
                    discord.ButtonStyle.secondary,
                    self.toggle_icons,
                    disabled=not self.icons_supported,
                ),
            ),
            discord.ui.ActionRow(
                RoleCopyButton(
                    self.text("start"),
                    "🚀",
                    discord.ButtonStyle.success,
                    self.confirm,
                    disabled=not plan.to_create,
                ),
                RoleCopyButton(
                    self.text("details"),
                    "📋",
                    discord.ButtonStyle.secondary,
                    self.details,
                ),
                RoleCopyButton(
                    self.text("cancel"), "❌", discord.ButtonStyle.danger, self.cancel
                ),
            ),
            accent_color=Tone.BRAND.value,
        )
        self.add_item(box)

    def check_available(self) -> None:
        if self.busy or self.is_finished():
            raise Problem.from_key("role_copy.err.in_progress")

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.render()
        await interaction.response.edit_message(view=self, allowed_mentions=NO_MENTIONS)

    async def toggle_permissions(self, interaction: discord.Interaction) -> None:
        self.check_available()
        self.copy_permissions = not self.copy_permissions
        self.plan = (
            self.source_plan
            if self.copy_permissions
            else replace(
                self.source_plan,
                to_create=tuple(
                    replace(role, permissions=0, trimmed=False)
                    for role in self.source_plan.to_create
                ),
            )
        )
        await self.refresh(interaction)

    async def toggle_hierarchy(self, interaction: discord.Interaction) -> None:
        self.check_available()
        self.sync_hierarchy = not self.sync_hierarchy
        await self.refresh(interaction)

    async def toggle_icons(self, interaction: discord.Interaction) -> None:
        self.check_available()
        self.copy_icons = self.icons_supported and not self.copy_icons
        await self.refresh(interaction)

    async def details(self, interaction: discord.Interaction) -> None:
        groups = (
            ("create", tuple(role.name for role in self.plan.to_create)),
            ("existing", self.plan.skipped_existing),
            ("system", self.plan.skipped_system),
            ("capacity", self.plan.skipped_capacity),
        )
        lines: list[str] = []
        for key, names in groups:
            lines.append(f"**{self.text(f'list_{key}', count=len(names))}**")
            lines.extend(f"• {safe_name(name)}" for name in names)
        view = RoleCopyDetails(self.bot, self.owner_id, self.lang, lines)
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    async def confirm(self, interaction: discord.Interaction) -> None:
        self.check_available()
        if not self.plan.to_create:
            raise Problem.from_key("role_copy.err.empty")
        self.busy = True
        try:
            await self.start(interaction, self)
        finally:
            self.busy = False

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.check_available()
        self.stop()
        self.render(cancelled=True)
        await interaction.response.edit_message(view=self, allowed_mentions=NO_MENTIONS)


class RoleCopyDashboard(OwnerRoleCopyView):
    def __init__(
        self,
        preview: RoleCopyPreview,
        progress: RoleCopyProgress,
        abort_event: asyncio.Event,
    ) -> None:
        super().__init__(preview.bot, preview.owner_id, preview.lang, timeout=900)
        self.plan = preview.plan
        self.progress = progress
        self.abort_event = abort_event
        self.render()

    def render(self, *, finished: bool = False) -> None:
        self.clear_items()
        run = self.progress
        box: discord.ui.Container[OwnerRoleCopyView] = discord.ui.Container(
            accent_color=Tone.BRAND.value
        )
        if finished:
            box.add_item(discord.ui.TextDisplay(self.text(f"status_{run.status}")))
            box.add_item(
                discord.ui.TextDisplay(
                    self.text(
                        "result",
                        created=len(run.created),
                        existing=len(self.plan.skipped_existing) + run.skipped_existing,
                        system=len(self.plan.skipped_system) + run.skipped_system,
                        failed=len(run.failures),
                        elapsed=run.elapsed,
                        remaining=run.total - run.processed,
                    )
                )
            )
            if self.plan.skipped_capacity:
                box.add_item(
                    discord.ui.TextDisplay(
                        self.text("cap_warning", count=len(self.plan.skipped_capacity))
                    )
                )
            if run.hierarchy_warning:
                box.add_item(discord.ui.TextDisplay(self.text("hierarchy_warning")))
            if run.failures:
                lines = self.failure_lines()
                first = pages_for(lines)[0]
                box.add_item(discord.ui.TextDisplay(first))
                if len(first.splitlines()) < len(lines):
                    box.add_item(
                        discord.ui.ActionRow(
                            RoleCopyButton(
                                self.text("details"),
                                "📋",
                                discord.ButtonStyle.secondary,
                                self.failure_details,
                            )
                        )
                    )
        else:
            percent = run.processed * 100 // run.total
            cells = percent // 10
            box.add_item(
                discord.ui.TextDisplay(
                    self.text(
                        "progress",
                        bar="█" * cells + "░" * (10 - cells),
                        percent=percent,
                        processed=run.processed,
                        total=run.total,
                        elapsed=run.elapsed,
                        role=safe_name(run.current_name)
                        if run.current_name
                        else self.text("preparing"),
                    )
                )
            )
            box.add_item(
                discord.ui.ActionRow(
                    RoleCopyButton(
                        self.text("stop"),
                        "🛑",
                        discord.ButtonStyle.danger,
                        self.abort,
                        disabled=self.abort_event.is_set(),
                    )
                )
            )
        self.add_item(box)

    def failure_lines(self) -> list[str]:
        return [
            f"• {safe_name(item.name)} · {self.text(f'failure_{item.key}', code=item.code)}"
            for item in self.progress.failures
        ]

    async def failure_details(self, interaction: discord.Interaction) -> None:
        view = RoleCopyDetails(self.bot, self.owner_id, self.lang, self.failure_lines())
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    async def abort(self, interaction: discord.Interaction) -> None:
        self.abort_event.set()
        await interaction.response.defer()
