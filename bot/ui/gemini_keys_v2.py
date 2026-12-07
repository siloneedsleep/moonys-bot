from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    private_notice,
)
from bot.utils.checks import require_bot_owner
from bot.utils.discord_io import RankDenied
from bot.utils.gemini_pool import GeminiKeyPool, PoolStatusSnapshot
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys


class _GeminiPoolActionButton(discord.ui.Button[Any]):
    def __init__(
        self,
        panel: GeminiKeysPanelView,
        action_key: str,
        *,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label, emoji=emoji, style=style)
        self.panel = panel
        self.action_key = action_key

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.panel.handle_action(interaction, self.action_key)


class GeminiKeysPanelView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild | None,
        author_id: int,
        pool: GeminiKeyPool,
        snapshot: PoolStatusSnapshot,
        *,
        lang: str = DEFAULT_LANGUAGE,
        status_note: str | None = None,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=300.0)
        self.bot = bot
        self.guild = guild
        self.pool = pool
        self.snapshot = snapshot
        self.status_note = status_note
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        lang = self.lang
        snap = self.snapshot

        settings = self.bot.settings
        status_model = settings.gemini_update_model or settings.gemini_status_model
        metrics_block = "\n".join(
            [
                t(lang, "gkeys.file_line", path=snap.keys_file),
                t(
                    lang,
                    "gkeys.counts_line",
                    total=snap.total_keys,
                    healthy=snap.healthy_count,
                    cooling=snap.cooling_count,
                    dead=snap.dead_count,
                ),
                t(
                    lang,
                    "gkeys.models_line",
                    primary=self.pool.default_primary_model,
                    fallback=self.pool.default_fallback_model or "—",
                    ask_model=settings.gemini_model,
                    status_model=status_model,
                ),
                t(lang, "gkeys.served_line", served=snap.total_requests_served),
            ]
        )

        sections: list[str] = [metrics_block]

        if snap.total_keys == 0:
            sections.append(t(lang, "gkeys.empty_hint"))
        else:
            if snap.cooling_keys:
                cooling_lines = [
                    f"• `{src}` • `{masked}` — {reason} *(còn ~{rem}s)*"
                    for src, masked, rem, reason in snap.cooling_keys[:15]
                ]
                sections.append(
                    f"{t(lang, 'gkeys.cooling_header')}\n" + "\n".join(cooling_lines)
                )
            if snap.dead_keys:
                dead_lines = [
                    f"• `{src}` • `{masked}` — {reason}"
                    for src, masked, reason in snap.dead_keys[:15]
                ]
                sections.append(
                    f"{t(lang, 'gkeys.dead_header')}\n" + "\n".join(dead_lines)
                )
            if not snap.cooling_keys and not snap.dead_keys:
                sections.append(t(lang, "gkeys.all_healthy"))

        if self.status_note:
            sections.append(f"✅ {self.status_note}")

        action_row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
            _GeminiPoolActionButton(
                self,
                "reload",
                label=t(lang, "gkeys.btn.reload"),
                emoji="🔄",
                style=discord.ButtonStyle.primary,
            ),
            _GeminiPoolActionButton(
                self,
                "reset",
                label=t(lang, "gkeys.btn.reset"),
                emoji="♻️",
                style=discord.ButtonStyle.secondary,
            ),
        )

        container = ComponentV2Factory.build_container(
            title=t(lang, "gkeys.title"),
            emoji="🔑",
            subtitle=t(lang, "gkeys.subtitle"),
            sections=sections,
            thumbnail_url=guild_icon_url(self.guild) if self.guild else None,
            action_rows=[action_row],
            accent_color=V2Palette.BRAND,
            footer_text=t(lang, "gkeys.footer"),
            brand=self.guild.name if self.guild else "Moonys BOT",
        )
        self.add_item(container)

    async def handle_action(
        self, interaction: discord.Interaction, action_key: str
    ) -> None:
        try:
            await require_bot_owner(self.bot, interaction.user, interaction.guild)
        except RankDenied as exc:
            await private_notice(interaction, exc.render_body(self.lang), danger=True)
            return

        await interaction.response.defer()
        if action_key == "reload":
            total = await self.pool.reload()
            self.status_note = t(self.lang, "gkeys.note.reloaded", count=total)
        elif action_key == "reset":
            cleared = await self.pool.reset_errors()
            self.status_note = t(self.lang, "gkeys.note.reset", count=cleared)
        else:
            return

        self.snapshot = await self.pool.snapshot()
        self._rebuild()
        await ComponentV2Factory.edit_v2(
            interaction, self, allowed_mentions=discord.AllowedMentions.none()
        )
