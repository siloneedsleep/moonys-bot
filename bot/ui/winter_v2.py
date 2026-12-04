from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import discord

from bot.database.models import (
    SecretSantaConfig,
    SecretSantaEntry,
    UserWinterData,
    WinterConfig,
)
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.checks import is_owner_equivalent
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.cogs.winter import Winter

SNOWMAN_THRESHOLDS: tuple[int, ...] = (
    100,
    250,
    500,
    900,
    1400,
    2000,
    2800,
    3800,
    5000,
)
PODIUM_BADGES: tuple[str, ...] = ("🥇", "🥈", "🥉")
LEADERBOARD_PAGE_SIZE = 10


@dataclass(frozen=True, slots=True)
class GiftboxResult:
    tier_key: Literal["pouch", "frost", "chest"]
    coins: int
    snowflakes: int
    xp: int
    streak: int
    bonus_pct: int
    bonus_item: str | None
    total_snowflakes: int


@dataclass(frozen=True, slots=True)
class SnowballResult:
    outcome: Literal["hit", "crit", "miss"]
    coins: int
    xp: int
    snowflakes: int
    thrown: int
    hits: int
    target_received: int


@dataclass(frozen=True, slots=True)
class SnowmanDonateResult:
    donated: int
    coins: int
    xp: int
    old_level: int
    new_level: int
    total_pool: int
    remaining_snowflakes: int
    user_total_donated: int


def snowman_level_for_snowflakes(total: int) -> int:
    clamped = max(0, int(total))
    return 1 + sum(1 for threshold in SNOWMAN_THRESHOLDS if clamped >= threshold)


def snowman_tier_progress(total: int) -> tuple[int, int, int, int]:
    clamped = max(0, int(total))
    level = snowman_level_for_snowflakes(clamped)
    if level >= 10:
        cap = SNOWMAN_THRESHOLDS[-1]
        return 10, cap, cap, 100
    prev_mark = 0 if level == 1 else SNOWMAN_THRESHOLDS[level - 2]
    next_mark = SNOWMAN_THRESHOLDS[level - 1]
    span = max(1, next_mark - prev_mark)
    pct = max(0, min(100, round((clamped - prev_mark) * 100 / span)))
    return level, prev_mark, next_mark, pct


def format_snowman_progress(cfg: WinterConfig, lang: str = DEFAULT_LANGUAGE) -> str:
    total = cfg.snowman_snowflakes
    derived_lv, prev_mark, next_mark, pct = snowman_tier_progress(total)
    level = max(cfg.snowman_level, derived_lv)
    if level >= 10:
        bar = render_progress_bar(1, 1, width=14)
        return t(
            lang,
            "winter.snowman.progress_max",
            level=10,
            bar=bar,
            total=f"{total:,}",
        )
    bar = render_progress_bar(total - prev_mark, next_mark - prev_mark, width=14)
    return t(
        lang,
        "winter.snowman.progress_line",
        level=level,
        bar=bar,
        pct=pct,
        current=f"{total:,}",
        target=f"{next_mark:,}",
    )


def format_accuracy(hits: int, thrown: int) -> str:
    if thrown <= 0:
        return "0.0%"
    return f"{(hits * 100.0 / thrown):.1f}%"


async def _winter_ephemeral_notice(
    interaction: discord.Interaction,
    title: str,
    body: str,
    *,
    accent: int = V2Palette.WINTER,
    lang: str = DEFAULT_LANGUAGE,
) -> None:
    card = ComponentV2Factory.build_card(
        title=title,
        sections=[body],
        accent_color=accent,
        lang=lang,
    )
    if interaction.response.is_done():
        await interaction.followup.send(
            view=card,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            view=card,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def build_giftbox_card(
    member: discord.abc.User,
    guild: discord.Guild,
    result: GiftboxResult,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    tier_title = t(lang, f"winter.giftbox.tier.{result.tier_key}")
    rewards = [
        f"🪙 **+{result.coins:,} MoonCoin**",
        f"❄️ **+{result.snowflakes:,} {t(lang, 'winter.currency')}**",
    ]
    if result.xp > 0:
        rewards.append(f"✨ **+{result.xp:,} XP**")
    if result.bonus_item:
        item_label = t(lang, f"economy.item_name.{result.bonus_item}")
        rewards.append(f"🎁 **+1 {item_label}**")
    sections = [
        t(
            lang,
            "winter.giftbox.opened_body",
            user=discord.utils.escape_mentions(member.display_name),
            tier=tier_title,
            rewards="\n".join(f"❅ {line}" for line in rewards),
        ),
        t(
            lang,
            "winter.giftbox.streak_line",
            streak=result.streak,
            bonus=result.bonus_pct,
            balance=f"{result.total_snowflakes:,}",
        ),
    ]
    return ComponentV2Factory.build_card(
        title=t(lang, "winter.giftbox.title"),
        subtitle=tier_title,
        sections=sections,
        thumbnail_url=user_avatar_url(member),
        accent_color=V2Palette.FROST if result.tier_key == "chest" else V2Palette.WINTER,
        footer_text=t(lang, "winter.footer"),
        brand=guild.name,
        lang=lang,
    )


def build_snowball_card(
    attacker: discord.abc.User,
    target: discord.Member,
    guild: discord.Guild,
    result: SnowballResult,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    narration = t(
        lang,
        f"winter.snowball.narration.{result.outcome}",
        attacker=attacker.mention,
        target=target.mention,
    )
    if result.outcome == "miss":
        reward_line = t(lang, "winter.snowball.reward_miss")
    else:
        reward_line = t(
            lang,
            "winter.snowball.reward_hit",
            coins=f"{result.coins:,}",
            xp=f"{result.xp:,}",
            snowflakes=f"{result.snowflakes:,}",
        )
    stats_line = t(
        lang,
        "winter.snowball.stats_line",
        hits=result.hits,
        thrown=result.thrown,
        acc=format_accuracy(result.hits, result.thrown),
        received=result.target_received,
    )
    return ComponentV2Factory.build_card(
        title=t(lang, f"winter.snowball.title.{result.outcome}"),
        sections=[narration, reward_line, stats_line],
        thumbnail_url=user_avatar_url(target),
        accent_color=V2Palette.FROST if result.outcome == "crit" else V2Palette.WINTER,
        footer_text=t(lang, "winter.footer"),
        brand=guild.name,
        lang=lang,
    )


def build_snowman_milestone_card(
    guild: discord.Guild,
    builder: discord.abc.User,
    new_level: int,
    total_snowflakes: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "winter.snowman.milestone_title", level=new_level),
        subtitle=t(lang, "winter.snowman.milestone_subtitle", server=guild.name),
        sections=[
            t(
                lang,
                "winter.snowman.milestone_body",
                user=builder.mention,
                level=new_level,
                total=f"{total_snowflakes:,}",
            )
        ],
        thumbnail_url=user_avatar_url(builder) or guild_icon_url(guild),
        accent_color=V2Palette.FROST,
        footer_text=t(lang, "winter.footer"),
        brand=guild.name,
        lang=lang,
    )


class _HubActionButton(discord.ui.Button["WinterHubView"]):
    def __init__(
        self,
        action: Literal["giftbox", "donate10", "leaderboard"],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class WinterHubView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        author_id: int,
        cfg: WinterConfig,
        user_data: UserWinterData,
        *,
        lang: str = DEFAULT_LANGUAGE,
        notice_line: str | None = None,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=180.0)
        self.cog = cog
        self.guild = guild
        self.cfg = cfg
        self.user_data = user_data
        self.notice_line = notice_line
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            accent=V2Palette.WARNING,
            lang=self.lang,
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        status_text = (
            t(self.lang, "winter.status.active")
            if self.cfg.enabled
            else t(self.lang, "winter.status.inactive")
        )
        acc = format_accuracy(
            self.user_data.snowballs_hit, self.user_data.snowballs_thrown
        )
        sections: list[str] = [
            t(
                self.lang,
                "winter.hub.personal",
                status=status_text,
                snowflakes=f"{self.user_data.snowflakes:,}",
                donated=f"{self.user_data.snowflakes_donated:,}",
                streak=self.user_data.giftbox_streak,
                hits=self.user_data.snowballs_hit,
                thrown=self.user_data.snowballs_thrown,
                acc=acc,
                received=self.user_data.snowballs_received,
            ),
            format_snowman_progress(self.cfg, self.lang),
        ]
        if self.notice_line:
            sections.append(self.notice_line)
        rows = [
            discord.ui.ActionRow(
                _HubActionButton(
                    "giftbox",
                    t(self.lang, "winter.btn.open_giftbox"),
                    discord.ButtonStyle.primary,
                    disabled=not self.cfg.enabled,
                ),
                _HubActionButton(
                    "donate10",
                    t(self.lang, "winter.btn.donate_10"),
                    discord.ButtonStyle.success,
                    disabled=not self.cfg.enabled or self.user_data.snowflakes <= 0,
                ),
                _HubActionButton(
                    "leaderboard",
                    t(self.lang, "winter.btn.leaderboard"),
                    discord.ButtonStyle.secondary,
                ),
            )
        ]
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.hub.title"),
                subtitle=t(self.lang, "winter.hub.subtitle", server=self.guild.name),
                sections=sections,
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.WINTER,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_action(
        self,
        interaction: discord.Interaction,
        action: Literal["giftbox", "donate10", "leaderboard"],
    ) -> None:
        if action == "leaderboard":
            await interaction.response.defer()
            entries = await self.cog.bot.db.list_user_winter_data(self.guild.id)
            board = WinterLeaderboardView(
                self.cog,
                self.guild,
                interaction.user.id,
                entries,
                mode="snowman",
                page=1,
                lang=self.lang,
            )
            await interaction.edit_original_response(
                view=board, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        if action == "giftbox":
            try:
                result = await self.cog.claim_giftbox_for_user(
                    self.guild, interaction.user.id
                )
            except Problem as exc:
                await _winter_ephemeral_notice(
                    interaction,
                    t(self.lang, "winter.giftbox.title"),
                    exc.render(self.lang),
                    accent=V2Palette.WARNING,
                    lang=self.lang,
                )
                return
            await interaction.response.defer()
            self.cfg = await self.cog.bot.db.get_winter_config(self.guild.id)
            self.user_data = await self.cog.bot.db.get_user_winter_data(
                self.guild.id, interaction.user.id
            )
            tier_title = t(self.lang, f"winter.giftbox.tier.{result.tier_key}")
            extra_item = (
                f" · +1 {t(self.lang, f'economy.item_name.{result.bonus_item}')}"
                if result.bonus_item
                else ""
            )
            self.notice_line = t(
                self.lang,
                "winter.hub.giftbox_inline",
                tier=tier_title,
                coins=f"{result.coins:,}",
                snowflakes=f"{result.snowflakes:,}",
                extra=extra_item,
            )
            self._rebuild()
            await interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        try:
            fallback_ch = (
                interaction.channel
                if isinstance(interaction.channel, discord.TextChannel)
                else None
            )
            donated = await self.cog.donate_to_snowman(
                self.guild,
                interaction.user,
                amount=10,
                cap_to_balance=True,
                fallback_channel=fallback_ch,
                lang=self.lang,
            )
        except Problem as exc:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.snowman.title"),
                exc.render(self.lang),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return
        await interaction.response.defer()
        self.cfg = await self.cog.bot.db.get_winter_config(self.guild.id)
        self.user_data = await self.cog.bot.db.get_user_winter_data(
            self.guild.id, interaction.user.id
        )
        self.notice_line = t(
            self.lang,
            "winter.snowman.donated_inline",
            amount=f"{donated.donated:,}",
            coins=f"{donated.coins:,}",
            xp=f"{donated.xp:,}",
        )
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class _SnowmanContributeButton(discord.ui.Button["WinterSnowmanView"]):
    def __init__(
        self,
        mode: Literal["5", "25", "all"],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.mode = mode

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_contribute(interaction, self.mode)


class WinterSnowmanView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        author_id: int,
        cfg: WinterConfig,
        user_data: UserWinterData,
        top_builders: list[UserWinterData],
        *,
        lang: str = DEFAULT_LANGUAGE,
        receipt_line: str | None = None,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=180.0)
        self.cog = cog
        self.guild = guild
        self.cfg = cfg
        self.user_data = user_data
        self.top_builders = top_builders
        self.receipt_line = receipt_line
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            accent=V2Palette.WARNING,
            lang=self.lang,
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        active_builders = [b for b in self.top_builders if b.snowflakes_donated > 0][:3]
        if active_builders:
            builder_lines = [
                f"{PODIUM_BADGES[idx]} <@{entry.user_id}> — **{entry.snowflakes_donated:,}** ❄️"
                for idx, entry in enumerate(active_builders)
            ]
            top_block = (
                f"**{t(self.lang, 'winter.snowman.top_builders')}**\n"
                + "\n".join(builder_lines)
            )
        else:
            top_block = (
                f"**{t(self.lang, 'winter.snowman.top_builders')}**\n"
                + t(self.lang, "winter.snowman.no_builders")
            )

        wallet_line = t(
            self.lang,
            "winter.snowman.wallet_line",
            snowflakes=f"{self.user_data.snowflakes:,}",
            donated=f"{self.user_data.snowflakes_donated:,}",
        )
        sections = [format_snowman_progress(self.cfg, self.lang), top_block, wallet_line]
        if self.receipt_line:
            sections.append(self.receipt_line)

        bal = self.user_data.snowflakes
        enabled = self.cfg.enabled
        rows = [
            discord.ui.ActionRow(
                _SnowmanContributeButton(
                    "5",
                    "+5 ❄️",
                    discord.ButtonStyle.secondary,
                    disabled=not enabled or bal < 5,
                ),
                _SnowmanContributeButton(
                    "25",
                    "+25 ❄️",
                    discord.ButtonStyle.primary,
                    disabled=not enabled or bal < 25,
                ),
                _SnowmanContributeButton(
                    "all",
                    t(self.lang, "winter.btn.donate_all"),
                    discord.ButtonStyle.success,
                    disabled=not enabled or bal <= 0,
                ),
            )
        ]
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.snowman.title"),
                subtitle=t(self.lang, "winter.snowman.subtitle", server=self.guild.name),
                sections=sections,
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.WINTER,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_contribute(
        self, interaction: discord.Interaction, mode: Literal["5", "25", "all"]
    ) -> None:
        fallback_ch = (
            interaction.channel
            if isinstance(interaction.channel, discord.TextChannel)
            else None
        )
        try:
            if mode == "all":
                result = await self.cog.donate_to_snowman(
                    self.guild,
                    interaction.user,
                    amount=None,
                    donate_all=True,
                    fallback_channel=fallback_ch,
                    lang=self.lang,
                )
            else:
                result = await self.cog.donate_to_snowman(
                    self.guild,
                    interaction.user,
                    amount=int(mode),
                    fallback_channel=fallback_ch,
                    lang=self.lang,
                )
        except Problem as exc:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.snowman.title"),
                exc.render(self.lang),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return

        await interaction.response.defer()
        self.cfg = await self.cog.bot.db.get_winter_config(self.guild.id)
        self.user_data = await self.cog.bot.db.get_user_winter_data(
            self.guild.id, interaction.user.id
        )
        all_rows = await self.cog.bot.db.list_user_winter_data(self.guild.id)
        all_rows.sort(
            key=lambda item: (-item.snowflakes_donated, -item.snowflakes, item.user_id)
        )
        self.top_builders = all_rows[:3]
        self.receipt_line = t(
            self.lang,
            "winter.snowman.donated_inline",
            amount=f"{result.donated:,}",
            coins=f"{result.coins:,}",
            xp=f"{result.xp:,}",
        )
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class _LeaderboardTabButton(discord.ui.Button["WinterLeaderboardView"]):
    def __init__(
        self,
        action: Literal["snowman", "snowball", "prev", "next"],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_nav(interaction, self.action)


class WinterLeaderboardView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        author_id: int,
        entries: list[UserWinterData],
        *,
        mode: Literal["snowman", "snowball"] = "snowman",
        page: int = 1,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=180.0)
        self.cog = cog
        self.guild = guild
        self.entries = entries
        self.mode: Literal["snowman", "snowball"] = mode
        self.page = max(1, page)
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            accent=V2Palette.WARNING,
            lang=self.lang,
        )
        return False

    def _sorted_entries(self) -> list[UserWinterData]:
        if self.mode == "snowman":
            filtered = [e for e in self.entries if e.snowflakes_donated > 0]
            filtered.sort(
                key=lambda e: (-e.snowflakes_donated, -e.snowflakes, e.user_id)
            )
            return filtered
        filtered = [e for e in self.entries if e.snowballs_hit > 0 or e.snowballs_thrown > 0]
        filtered.sort(
            key=lambda e: (
                -e.snowballs_hit,
                -(e.snowballs_hit / max(1, e.snowballs_thrown)),
                e.user_id,
            )
        )
        return filtered

    def _rebuild(self) -> None:
        self.clear_items()
        ranked = self._sorted_entries()
        total_pages = max(1, math.ceil(len(ranked) / LEADERBOARD_PAGE_SIZE))
        self.page = min(max(1, self.page), total_pages)
        start = (self.page - 1) * LEADERBOARD_PAGE_SIZE
        chunk = ranked[start : start + LEADERBOARD_PAGE_SIZE]

        if not chunk:
            board_text = t(self.lang, "winter.top.empty")
        else:
            lines: list[str] = []
            for offset, item in enumerate(chunk):
                pos = start + offset + 1
                badge = PODIUM_BADGES[pos - 1] if pos <= 3 else f"`#{pos:02d}`"
                if self.mode == "snowman":
                    lines.append(
                        f"{badge} <@{item.user_id}> — **{item.snowflakes_donated:,}** ❄️"
                    )
                else:
                    acc = format_accuracy(item.snowballs_hit, item.snowballs_thrown)
                    lines.append(
                        t(
                            self.lang,
                            "winter.top.snowball_row",
                            badge=badge,
                            user_id=item.user_id,
                            hits=f"{item.snowballs_hit:,}",
                            thrown=f"{item.snowballs_thrown:,}",
                            acc=acc,
                        )
                    )
            board_text = "\n".join(lines)

        tab_row = discord.ui.ActionRow(
            _LeaderboardTabButton(
                "snowman",
                t(self.lang, "winter.top.tab_snowman"),
                (
                    discord.ButtonStyle.primary
                    if self.mode == "snowman"
                    else discord.ButtonStyle.secondary
                ),
            ),
            _LeaderboardTabButton(
                "snowball",
                t(self.lang, "winter.top.tab_snowball"),
                (
                    discord.ButtonStyle.primary
                    if self.mode == "snowball"
                    else discord.ButtonStyle.secondary
                ),
            ),
        )
        action_rows: list[discord.ui.ActionRow[Any]] = [tab_row]
        if total_pages > 1:
            action_rows.append(
                discord.ui.ActionRow(
                    _LeaderboardTabButton(
                        "prev",
                        "◀️",
                        discord.ButtonStyle.secondary,
                        disabled=self.page <= 1,
                    ),
                    _LeaderboardTabButton(
                        "next",
                        "▶️",
                        discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages,
                    ),
                )
            )

        subtitle_key = (
            "winter.top.subtitle_snowman"
            if self.mode == "snowman"
            else "winter.top.subtitle_snowball"
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.top.title"),
                subtitle=t(self.lang, subtitle_key),
                sections=[
                    board_text,
                    t(
                        self.lang,
                        "winter.top.page_line",
                        page=self.page,
                        pages=total_pages,
                        total=len(ranked),
                    ),
                ],
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=action_rows,
                accent_color=V2Palette.WINTER,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_nav(
        self,
        interaction: discord.Interaction,
        action: Literal["snowman", "snowball", "prev", "next"],
    ) -> None:
        await interaction.response.defer()
        self.entries = await self.cog.bot.db.list_user_winter_data(self.guild.id)
        if action in ("snowman", "snowball"):
            self.mode = action
            self.page = 1
        elif action == "prev":
            self.page = max(1, self.page - 1)
        else:
            self.page += 1
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class _WinterConfigChannelSelect(discord.ui.ChannelSelect["WinterConfigView"]):
    def __init__(self, placeholder: str) -> None:
        super().__init__(
            placeholder=placeholder[:100],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        selected = self.values[0].id if self.values else None
        await self.view.handle_channel_select(interaction, selected)


class _WinterConfigRoleSelect(discord.ui.RoleSelect["WinterConfigView"]):
    def __init__(self, placeholder: str) -> None:
        super().__init__(
            placeholder=placeholder[:100],
            min_values=0,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        selected = self.values[0] if self.values else None
        await self.view.handle_role_select(interaction, selected)


class _WinterConfigButton(discord.ui.Button["WinterConfigView"]):
    def __init__(
        self,
        action: Literal[
            "toggle_enabled",
            "toggle_theme",
            "ask_closeout",
            "confirm_closeout",
            "ask_reset",
            "confirm_reset",
            "cancel_confirm",
        ],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_button(interaction, self.action)


class WinterConfigView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        author_id: int,
        cfg: WinterConfig,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=300.0)
        self.cog = cog
        self.guild = guild
        self.cfg = cfg
        self.pending_confirm: Literal["reset", "closeout"] | None = None
        self.notice_text: str | None = None
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id and await is_owner_equivalent(
            self.cog.bot, self.guild, interaction.user
        ):
            return True
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            accent=V2Palette.DANGER,
            lang=self.lang,
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        channel_text = (
            f"<#{self.cfg.announcement_channel_id}>"
            if self.cfg.announcement_channel_id
            else t(self.lang, "winter.config.channel_default")
        )
        role_text = (
            f"<@&{self.cfg.event_role_id}>"
            if self.cfg.event_role_id
            else t(self.lang, "winter.config.role_none")
        )
        sections = [
            t(
                self.lang,
                "winter.config.summary",
                enabled=(
                    t(self.lang, "winter.config.on")
                    if self.cfg.enabled
                    else t(self.lang, "winter.config.off")
                ),
                theme=(
                    t(self.lang, "winter.config.on")
                    if self.cfg.winter_theme_enabled
                    else t(self.lang, "winter.config.off")
                ),
                channel=channel_text,
                snowman_lv=self.cfg.snowman_level,
                snowman_flakes=f"{self.cfg.snowman_snowflakes:,}",
            )
            + f"\n❅ {t(self.lang, 'winter.config.role_line', role=role_text)}"
        ]
        if self.notice_text:
            sections.append(self.notice_text)

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(
                _WinterConfigChannelSelect(t(self.lang, "winter.config.select_channel"))
            ),
            discord.ui.ActionRow(
                _WinterConfigRoleSelect(t(self.lang, "winter.config.select_role"))
            ),
            discord.ui.ActionRow(
                _WinterConfigButton(
                    "toggle_enabled",
                    t(
                        self.lang,
                        (
                            "winter.config.btn_disable_event"
                            if self.cfg.enabled
                            else "winter.config.btn_enable_event"
                        ),
                    ),
                    (
                        discord.ButtonStyle.danger
                        if self.cfg.enabled
                        else discord.ButtonStyle.success
                    ),
                ),
                _WinterConfigButton(
                    "toggle_theme",
                    t(
                        self.lang,
                        (
                            "winter.config.btn_disable_theme"
                            if self.cfg.winter_theme_enabled
                            else "winter.config.btn_enable_theme"
                        ),
                    ),
                    discord.ButtonStyle.primary,
                ),
            ),
        ]
        if self.pending_confirm == "reset":
            rows.append(
                discord.ui.ActionRow(
                    _WinterConfigButton(
                        "confirm_reset",
                        t(self.lang, "winter.config.btn_confirm_reset"),
                        discord.ButtonStyle.danger,
                    ),
                    _WinterConfigButton(
                        "cancel_confirm",
                        t(self.lang, "winter.config.btn_cancel_reset"),
                        discord.ButtonStyle.secondary,
                    ),
                )
            )
        elif self.pending_confirm == "closeout":
            rows.append(
                discord.ui.ActionRow(
                    _WinterConfigButton(
                        "confirm_closeout",
                        t(self.lang, "winter.config.btn_confirm_closeout"),
                        discord.ButtonStyle.danger,
                    ),
                    _WinterConfigButton(
                        "cancel_confirm",
                        t(self.lang, "winter.config.btn_cancel_reset"),
                        discord.ButtonStyle.secondary,
                    ),
                )
            )
        else:
            rows.append(
                discord.ui.ActionRow(
                    _WinterConfigButton(
                        "ask_closeout",
                        t(self.lang, "winter.config.btn_closeout"),
                        discord.ButtonStyle.primary,
                        disabled=self.cfg.season_closed,
                    ),
                    _WinterConfigButton(
                        "ask_reset",
                        t(self.lang, "winter.config.btn_ask_reset"),
                        discord.ButtonStyle.secondary,
                    ),
                )
            )

        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.config.title"),
                subtitle=t(self.lang, "winter.config.subtitle", server=self.guild.name),
                sections=sections,
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.WINTER,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_channel_select(
        self, interaction: discord.Interaction, channel_id: int | None
    ) -> None:
        await interaction.response.defer()
        self.cfg = await self.cog.bot.db.update_winter_config(
            self.guild.id, announcement_channel_id=channel_id
        )
        self.pending_confirm = None
        self.notice_text = t(self.lang, "winter.config.saved_channel")
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_role_select(
        self, interaction: discord.Interaction, role: discord.Role | None
    ) -> None:
        if role is not None and (
            role.is_default()
            or role.managed
            or role.permissions.administrator
            or role.permissions.manage_guild
        ):
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.config.title"),
                t(self.lang, "winter.config.err_unsafe_role"),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return
        await interaction.response.defer()
        self.cfg = await self.cog.bot.db.update_winter_config(
            self.guild.id, event_role_id=role.id if role else None
        )
        self.pending_confirm = None
        self.notice_text = t(self.lang, "winter.config.saved_role")
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_button(
        self,
        interaction: discord.Interaction,
        action: Literal[
            "toggle_enabled",
            "toggle_theme",
            "ask_closeout",
            "confirm_closeout",
            "ask_reset",
            "confirm_reset",
            "cancel_confirm",
        ],
    ) -> None:
        await interaction.response.defer()
        if action == "toggle_enabled":
            self.cfg = await self.cog.bot.db.update_winter_config(
                self.guild.id,
                enabled=not self.cfg.enabled,
                season_closed=False if not self.cfg.enabled else self.cfg.season_closed,
            )
            self.pending_confirm = None
            self.notice_text = t(self.lang, "winter.config.saved_toggle")
        elif action == "toggle_theme":
            self.cfg = await self.cog.bot.db.update_winter_config(
                self.guild.id, winter_theme_enabled=not self.cfg.winter_theme_enabled
            )
            self.pending_confirm = None
            self.notice_text = t(self.lang, "winter.config.saved_theme")
        elif action == "ask_reset":
            self.pending_confirm = "reset"
            self.notice_text = t(self.lang, "winter.config.confirm_warning")
        elif action == "ask_closeout":
            self.pending_confirm = "closeout"
            self.notice_text = t(self.lang, "winter.config.confirm_closeout_warning")
        elif action == "cancel_confirm":
            self.pending_confirm = None
            self.notice_text = None
        elif action == "confirm_reset":
            self.cfg = await self.cog.bot.db.reset_winter_season(self.guild.id)
            self.pending_confirm = None
            self.notice_text = t(self.lang, "winter.config.reset_done")
        elif action == "confirm_closeout":
            fallback_ch = (
                interaction.channel
                if isinstance(interaction.channel, discord.TextChannel)
                else None
            )
            self.cfg, users, coins = await self.cog.closeout_season(
                self.guild, fallback_channel=fallback_ch, lang=self.lang
            )
            self.pending_confirm = None
            self.notice_text = t(
                self.lang,
                "winter.config.closeout_done",
                users=users,
                coins=f"{coins:,}",
            )
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


WINTER_SHOP_COIN_RATE = 15
WINTER_SHOP_VIP_FRAME_COST = 120
WINTER_SHOP_LUCK_CHARM_COST = 40
WINTER_SHOP_ROLE_COST = 200


class _WinterShopActionButton(discord.ui.Button["WinterShopView"]):
    def __init__(
        self,
        action: Literal["ex_10", "ex_all", "vip_frame", "luck_charm", "event_role"],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_shop_action(interaction, self.action)


class WinterShopView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        author_id: int,
        cfg: WinterConfig,
        user_data: UserWinterData,
        *,
        lang: str = DEFAULT_LANGUAGE,
        receipt_line: str | None = None,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=180.0)
        self.cog = cog
        self.guild = guild
        self.cfg = cfg
        self.user_data = user_data
        self.receipt_line = receipt_line
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "v2.err.owner_only"),
            accent=V2Palette.WARNING,
            lang=self.lang,
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        flakes = self.user_data.snowflakes
        frame_status = (
            t(self.lang, "winter.shop.owned")
            if self.user_data.vip_frost_frame
            else f"{WINTER_SHOP_VIP_FRAME_COST} ❄️"
        )
        role_obj = (
            self.guild.get_role(self.cfg.event_role_id)
            if self.cfg.event_role_id
            else None
        )
        if role_obj is None:
            role_line = t(self.lang, "winter.shop.role_unconfigured")
        elif self.user_data.bought_event_role:
            role_line = t(
                self.lang,
                "winter.shop.role_owned",
                role=role_obj.mention,
            )
        else:
            role_line = t(
                self.lang,
                "winter.shop.role_available",
                role=role_obj.mention,
                cost=WINTER_SHOP_ROLE_COST,
            )

        catalog = t(
            self.lang,
            "winter.shop.catalog",
            rate=WINTER_SHOP_COIN_RATE,
            frame_status=frame_status,
            charm_cost=WINTER_SHOP_LUCK_CHARM_COST,
            charms=self.user_data.winter_luck_charms,
            role_line=role_line,
        )
        balance_line = t(
            self.lang,
            "winter.shop.balance",
            snowflakes=f"{flakes:,}",
            worth=f"{flakes * WINTER_SHOP_COIN_RATE:,}",
        )
        sections = [balance_line, catalog]
        if self.receipt_line:
            sections.append(self.receipt_line)

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(
                _WinterShopActionButton(
                    "ex_10",
                    t(self.lang, "winter.shop.btn_ex_10"),
                    discord.ButtonStyle.primary,
                    disabled=flakes < 10,
                ),
                _WinterShopActionButton(
                    "ex_all",
                    t(self.lang, "winter.shop.btn_ex_all"),
                    discord.ButtonStyle.success,
                    disabled=flakes <= 0,
                ),
            ),
            discord.ui.ActionRow(
                _WinterShopActionButton(
                    "vip_frame",
                    t(
                        self.lang,
                        "winter.shop.btn_vip_frame",
                        cost=WINTER_SHOP_VIP_FRAME_COST,
                    ),
                    discord.ButtonStyle.secondary,
                    disabled=self.user_data.vip_frost_frame
                    or flakes < WINTER_SHOP_VIP_FRAME_COST,
                ),
                _WinterShopActionButton(
                    "luck_charm",
                    t(
                        self.lang,
                        "winter.shop.btn_luck_charm",
                        cost=WINTER_SHOP_LUCK_CHARM_COST,
                    ),
                    discord.ButtonStyle.secondary,
                    disabled=flakes < WINTER_SHOP_LUCK_CHARM_COST,
                ),
                _WinterShopActionButton(
                    "event_role",
                    t(
                        self.lang,
                        "winter.shop.btn_event_role",
                        cost=WINTER_SHOP_ROLE_COST,
                    ),
                    discord.ButtonStyle.secondary,
                    disabled=role_obj is None
                    or self.user_data.bought_event_role
                    or flakes < WINTER_SHOP_ROLE_COST,
                ),
            ),
        ]
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.shop.title"),
                subtitle=t(self.lang, "winter.shop.subtitle", server=self.guild.name),
                sections=sections,
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.FROST,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_shop_action(
        self,
        interaction: discord.Interaction,
        action: Literal["ex_10", "ex_all", "vip_frame", "luck_charm", "event_role"],
    ) -> None:
        member = self.guild.get_member(interaction.user.id)
        if member is None:
            return
        try:
            if action == "ex_10" or action == "ex_all":
                receipt = await self.cog.exchange_snowflakes_for_user(
                    self.guild,
                    member.id,
                    amount=10 if action == "ex_10" else None,
                    exchange_all=(action == "ex_all"),
                    lang=self.lang,
                )
            else:
                receipt = await self.cog.purchase_winter_item_for_user(
                    self.guild, member, action, lang=self.lang
                )
        except Problem as exc:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.shop.title"),
                exc.render(self.lang),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return

        await interaction.response.defer()
        self.cfg = await self.cog.bot.db.get_winter_config(self.guild.id)
        self.user_data = await self.cog.bot.db.get_user_winter_data(
            self.guild.id, member.id
        )
        self.receipt_line = receipt
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class SecretSantaRegisterModal(discord.ui.Modal):
    def __init__(self, parent_view: SecretSantaView, lang: str) -> None:
        super().__init__(title=t(lang, "winter.santa.modal_title")[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.wish_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=t(lang, "winter.santa.modal_wish_label")[:45],
            style=discord.TextStyle.paragraph,
            placeholder=t(lang, "winter.santa.modal_wish_ph")[:100],
            required=True,
            min_length=3,
            max_length=250,
        )
        self.gift_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=t(lang, "winter.santa.modal_gift_label")[:45],
            style=discord.TextStyle.short,
            placeholder="0 - 500000",
            default="0",
            required=False,
            max_length=10,
        )
        self.add_item(self.wish_input)
        self.add_item(self.gift_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_gift = str(self.gift_input.value or "0").strip().replace(",", "")
        if not raw_gift:
            amount = 0
        else:
            try:
                amount = int(raw_gift)
            except ValueError:
                await _winter_ephemeral_notice(
                    interaction,
                    t(self.lang, "winter.santa.title"),
                    t(self.lang, "winter.santa.err_invalid_gift"),
                    accent=V2Palette.WARNING,
                    lang=self.lang,
                )
                return
        if amount < 0 or amount > 500_000:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.santa.title"),
                t(self.lang, "winter.santa.err_invalid_gift"),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return
        await self.parent_view.finish_registration(
            interaction, str(self.wish_input.value).strip(), amount
        )


class _SecretSantaButton(discord.ui.Button["SecretSantaView"]):
    def __init__(
        self,
        action: Literal["register", "cancel", "draw", "reset_round"],
        label: str,
        style: discord.ButtonStyle,
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class SecretSantaView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Winter,
        guild: discord.Guild,
        santa_cfg: SecretSantaConfig,
        entries: list[SecretSantaEntry],
        *,
        lang: str = DEFAULT_LANGUAGE,
        status_note: str | None = None,
    ) -> None:
        super().__init__(author_id=None, lang=lang, timeout=300.0)
        self.cog = cog
        self.guild = guild
        self.santa_cfg = santa_cfg
        self.entries = entries
        self.status_note = status_note
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        count = len(self.entries)
        total_gift_pool = sum(item.gift_amount for item in self.entries)
        state_str = (
            t(self.lang, "winter.santa.state_drawn")
            if self.santa_cfg.drawn
            else t(self.lang, "winter.santa.state_open")
        )
        sections = [
            t(
                self.lang,
                "winter.santa.body",
                round_id=self.santa_cfg.round_id,
                state=state_str,
                count=count,
                pool=f"{total_gift_pool:,}",
            )
        ]
        if self.status_note:
            sections.append(self.status_note)

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(
                _SecretSantaButton(
                    "register",
                    t(self.lang, "winter.santa.btn_register"),
                    discord.ButtonStyle.success,
                    disabled=self.santa_cfg.drawn,
                ),
                _SecretSantaButton(
                    "cancel",
                    t(self.lang, "winter.santa.btn_cancel"),
                    discord.ButtonStyle.danger,
                    disabled=self.santa_cfg.drawn,
                ),
            ),
            discord.ui.ActionRow(
                _SecretSantaButton(
                    "draw",
                    t(self.lang, "winter.santa.btn_draw"),
                    discord.ButtonStyle.primary,
                    disabled=self.santa_cfg.drawn or count < 2,
                ),
                _SecretSantaButton(
                    "reset_round",
                    t(self.lang, "winter.santa.btn_reset"),
                    discord.ButtonStyle.secondary,
                ),
            ),
        ]
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "winter.santa.title"),
                subtitle=t(self.lang, "winter.santa.subtitle", server=self.guild.name),
                sections=sections,
                thumbnail_url=guild_icon_url(self.guild),
                action_rows=rows,
                accent_color=V2Palette.WINTER,
                footer_text=t(self.lang, "winter.footer"),
                brand=self.guild.name,
            )
        )

    async def finish_registration(
        self, interaction: discord.Interaction, wish_note: str, gift_amount: int
    ) -> None:
        try:
            msg = await self.cog.register_santa_for_user(
                self.guild,
                interaction.user.id,
                wish_note=wish_note,
                gift_amount=gift_amount,
                lang=self.lang,
            )
        except Problem as exc:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.santa.title"),
                exc.render(self.lang),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return

        await interaction.response.defer()
        self.santa_cfg = await self.cog.bot.db.get_secret_santa_config(self.guild.id)
        self.entries = await self.cog.bot.db.list_secret_santa_entries(self.guild.id)
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )
        await _winter_ephemeral_notice(
            interaction,
            t(self.lang, "winter.santa.title"),
            msg,
            accent=V2Palette.SUCCESS,
            lang=self.lang,
        )

    async def handle_action(
        self,
        interaction: discord.Interaction,
        action: Literal["register", "cancel", "draw", "reset_round"],
    ) -> None:
        if action == "register":
            existing = await self.cog.bot.db.get_secret_santa_entry(
                self.guild.id, interaction.user.id
            )
            if existing is not None:
                await _winter_ephemeral_notice(
                    interaction,
                    t(self.lang, "winter.santa.title"),
                    t(self.lang, "winter.santa.err_already_registered"),
                    accent=V2Palette.WARNING,
                    lang=self.lang,
                )
                return
            await interaction.response.send_modal(
                SecretSantaRegisterModal(self, self.lang)
            )
            return

        if action == "cancel":
            try:
                msg = await self.cog.cancel_santa_for_user(
                    self.guild, interaction.user.id, lang=self.lang
                )
            except Problem as exc:
                await _winter_ephemeral_notice(
                    interaction,
                    t(self.lang, "winter.santa.title"),
                    exc.render(self.lang),
                    accent=V2Palette.WARNING,
                    lang=self.lang,
                )
                return
            await interaction.response.defer()
            self.santa_cfg = await self.cog.bot.db.get_secret_santa_config(
                self.guild.id
            )
            self.entries = await self.cog.bot.db.list_secret_santa_entries(
                self.guild.id
            )
            self._rebuild()
            await interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.santa.title"),
                msg,
                accent=V2Palette.WINTER,
                lang=self.lang,
            )
            return

        if not await is_owner_equivalent(
            self.cog.bot, self.guild, interaction.user
        ):
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "errors.action_unavailable"),
                t(self.lang, "v2.err.owner_only"),
                accent=V2Palette.DANGER,
                lang=self.lang,
            )
            return

        if action == "reset_round":
            await interaction.response.defer()
            self.santa_cfg = await self.cog.bot.db.reset_secret_santa_round(
                self.guild.id, now=float(self.cog.clock())
            )
            self.entries = []
            self.status_note = t(
                self.lang,
                "winter.santa.round_reset",
                round_id=self.santa_cfg.round_id,
            )
            self._rebuild()
            await interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        try:
            fallback_ch = (
                interaction.channel
                if isinstance(interaction.channel, discord.TextChannel)
                else None
            )
            await interaction.response.defer()
            summary = await self.cog.draw_santa_for_guild(
                self.guild, fallback_channel=fallback_ch, lang=self.lang
            )
        except Problem as exc:
            await _winter_ephemeral_notice(
                interaction,
                t(self.lang, "winter.santa.title"),
                exc.render(self.lang),
                accent=V2Palette.WARNING,
                lang=self.lang,
            )
            return

        self.santa_cfg = await self.cog.bot.db.get_secret_santa_config(self.guild.id)
        self.entries = await self.cog.bot.db.list_secret_santa_entries(self.guild.id)
        self.status_note = summary
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


def build_secret_santa_dm_card(
    guild: discord.Guild,
    wish_note: str,
    gift_amount: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    gift_line = (
        t(lang, "winter.santa.dm_gift_coins", coins=f"{gift_amount:,}")
        if gift_amount > 0
        else t(lang, "winter.santa.dm_gift_warmth")
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "winter.santa.dm_title"),
        subtitle=guild.name,
        sections=[
            t(
                lang,
                "winter.santa.dm_body",
                wish=discord.utils.escape_mentions(wish_note),
            ),
            gift_line,
        ],
        thumbnail_url=guild_icon_url(guild),
        accent_color=V2Palette.FROST,
        footer_text=t(lang, "winter.footer"),
        brand=guild.name,
        lang=lang,
    )


def build_winter_closeout_card(
    guild: discord.Guild,
    top_builders: list[UserWinterData],
    top_snipers: list[UserWinterData],
    converted_users: int,
    total_coins: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    builder_lines = (
        "\n".join(
            f"{PODIUM_BADGES[i]} <@{u.user_id}> — **{u.snowflakes_donated:,}** ❄️"
            for i, u in enumerate(top_builders[:3])
        )
        if top_builders
        else t(lang, "winter.snowman.no_builders")
    )
    sniper_lines = (
        "\n".join(
            f"{PODIUM_BADGES[i]} <@{u.user_id}> — **{u.snowballs_hit:,}** 🎯"
            for i, u in enumerate(top_snipers[:3])
        )
        if top_snipers
        else t(lang, "winter.top.empty")
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "winter.closeout.title"),
        subtitle=t(lang, "winter.closeout.subtitle", server=guild.name),
        sections=[
            f"**{t(lang, 'winter.snowman.top_builders')}**\n{builder_lines}",
            f"**{t(lang, 'winter.top.tab_snowball')}**\n{sniper_lines}",
            t(
                lang,
                "winter.closeout.summary",
                users=converted_users,
                coins=f"{total_coins:,}",
            ),
        ],
        thumbnail_url=guild_icon_url(guild),
        accent_color=V2Palette.GOLD,
        footer_text=t(lang, "winter.footer"),
        brand=guild.name,
        lang=lang,
    )
