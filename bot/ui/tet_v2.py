from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import discord

from bot.database.models import LixiEnvelope, TetConfig, UserTetData
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    guild_icon_url,
    user_avatar_url,
)
from bot.utils.checks import is_owner_equivalent
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    import random

    from bot.cogs.tet import BauCuaTable, Tet
    from bot.main import Moonys

BauCuaFace = Literal["bau", "cua", "tom", "ca", "ga", "nai"]
FortuneTierKey = Literal["dai_cat", "trung_cat", "tieu_cat", "binh_an", "tieu_hung"]
TetBoardMode = Literal["lixi", "baucua"]


@dataclass(frozen=True, slots=True)
class BauCuaDoorSpec:
    key: BauCuaFace
    emoji: str
    label_key: str


BAUCUA_DOORS: tuple[BauCuaDoorSpec, ...] = (
    BauCuaDoorSpec("bau", "🎃", "tet.baucua.face.bau"),
    BauCuaDoorSpec("cua", "🦀", "tet.baucua.face.cua"),
    BauCuaDoorSpec("tom", "🦐", "tet.baucua.face.tom"),
    BauCuaDoorSpec("ca", "🐟", "tet.baucua.face.ca"),
    BauCuaDoorSpec("ga", "🐓", "tet.baucua.face.ga"),
    BauCuaDoorSpec("nai", "🦌", "tet.baucua.face.nai"),
)
BAUCUA_DOOR_MAP: dict[str, BauCuaDoorSpec] = {spec.key: spec for spec in BAUCUA_DOORS}
BAUCUA_FACE_KEYS: tuple[BauCuaFace, ...] = tuple(spec.key for spec in BAUCUA_DOORS)


@dataclass(frozen=True, slots=True)
class FortuneTierSpec:
    key: FortuneTierKey
    weight: int
    emoji: str
    buff_min: int
    buff_max: int


FORTUNE_TIERS: tuple[FortuneTierSpec, ...] = (
    FortuneTierSpec("dai_cat", 15, "✨", 23, 25),
    FortuneTierSpec("trung_cat", 40, "🌸", 19, 22),
    FortuneTierSpec("tieu_cat", 30, "🎋", 16, 19),
    FortuneTierSpec("binh_an", 10, "☁️", 15, 17),
    FortuneTierSpec("tieu_hung", 5, "⚡", 15, 16),
)
FORTUNE_TIER_MAP: dict[str, FortuneTierSpec] = {spec.key: spec for spec in FORTUNE_TIERS}


@dataclass(frozen=True, slots=True)
class FortuneReading:
    tier_key: FortuneTierKey
    tai_loc: str
    tinh_duyen: str
    loi_khuyen: str
    buff_type: Literal["xp_boost", "work_boost"]
    buff_percent: int
    buff_until: float
    ai_generated: bool = False


@dataclass(slots=True)
class BauCuaPlayerOutcome:
    user_id: int
    staked: int
    payout: int
    net_profit: int


@dataclass(slots=True)
class BauCuaSettlement:
    guild_id: int
    channel_id: int
    rolled: tuple[BauCuaFace, BauCuaFace, BauCuaFace]
    total_pot: int
    outcomes: list[BauCuaPlayerOutcome] = field(default_factory=list)


def calculate_baucua_payout(stake: int, matches: int) -> int:
    clean_stake = max(0, int(stake))
    clean_matches = int(matches)
    if clean_stake <= 0 or clean_matches <= 0:
        return 0
    return clean_stake * (min(3, clean_matches) + 1)


def split_lixi_share(
    remaining_amount: int,
    slots_left: int,
    rng: random.Random,
) -> int:
    rem = max(0, int(remaining_amount))
    slots = max(1, int(slots_left))
    if rem <= 0:
        return 0
    if slots <= 1 or rem <= slots:
        return rem if slots <= 1 else 1
    upper_reserve = rem - (slots - 1)
    twice_avg = max(1, (rem * 2) // slots)
    high = min(upper_reserve, twice_avg)
    low = max(1, min(high, rem // (slots * 4)))
    return int(rng.randint(low, high))


def roll_fortune_tier(rng: random.Random) -> FortuneTierSpec:
    total_weight = sum(spec.weight for spec in FORTUNE_TIERS)
    pick = rng.uniform(0.0, float(total_weight))
    upto = 0.0
    for spec in FORTUNE_TIERS:
        upto += spec.weight
        if pick <= upto:
            return spec
    return FORTUNE_TIERS[1]


async def send_tet_ephemeral(
    interaction: discord.Interaction,
    *,
    title: str,
    body: str,
    accent_color: int = int(V2Palette.TET_RED),
) -> None:
    view = ComponentV2Factory.build_card(
        title=title,
        sections=[body],
        accent_color=accent_color,
    )
    if interaction.response.is_done():
        await interaction.followup.send(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def handle_tet_ui_error(
    interaction: discord.Interaction,
    error: Exception,
    lang: str = DEFAULT_LANGUAGE,
) -> None:
    original = getattr(error, "original", error)
    if isinstance(original, Problem):
        body = original.render(lang)
    else:
        body = t(lang, "errors.unhandled")
    await send_tet_ephemeral(
        interaction,
        title=t(lang, "errors.action_unavailable"),
        body=body,
        accent_color=int(V2Palette.DANGER),
    )


class LixiClaimButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^tet:lixi:(?P<envelope_id>[0-9a-f]{10})$",
):
    def __init__(
        self,
        envelope_id: str,
        *,
        label: str | None = None,
        disabled: bool = False,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        clean_id = envelope_id.strip().lower()
        btn_label = label or t(lang, "tet.lixi.btn_claim")
        super().__init__(
            discord.ui.Button(
                label=clamp_text(btn_label, 80),
                emoji="🧧",
                style=(
                    discord.ButtonStyle.secondary
                    if disabled
                    else discord.ButtonStyle.danger
                ),
                custom_id=f"tet:lixi:{clean_id}",
                disabled=disabled,
            )
        )
        self.envelope_id = clean_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        existing_label = getattr(item, "label", None)
        existing_disabled = bool(getattr(item, "disabled", False))
        return cls(
            match["envelope_id"],
            label=existing_label,
            disabled=existing_disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        cog = cast("Tet | None", bot.get_cog("Tet"))
        if cog is None:
            await send_tet_ephemeral(
                interaction,
                title="🧧 Lì Xì",
                body=t(DEFAULT_LANGUAGE, "errors.module_unavailable", module="Tet"),
                accent_color=int(V2Palette.DANGER),
            )
            return
        await cog.handle_lixi_claim(interaction, self.envelope_id)


def build_lixi_envelope_view(
    env: LixiEnvelope,
    *,
    sender_avatar_url: str | None = None,
    lang: str = DEFAULT_LANGUAGE,
    expired: bool = False,
) -> BaseV2LayoutView:
    claimed_count = len(env.claimed_by)
    is_closed = env.closed or claimed_count >= env.max_claims or env.remaining_amount <= 0 or expired

    note_display = discord.utils.escape_mentions(env.note) if env.note else t(lang, "tet.lixi.default_note")
    header_lines = [
        t(lang, "tet.lixi.sender_line", sender_id=env.sender_id),
        f"> 💬 *{note_display}*",
    ]

    stats_lines = [
        t(
            lang,
            "tet.lixi.pool_line",
            total=f"{env.total_amount:,}",
            remaining=f"{env.remaining_amount:,}",
        ),
        t(
            lang,
            "tet.lixi.slots_line",
            claimed=claimed_count,
            max_claims=env.max_claims,
        ),
    ]
    if not is_closed:
        stats_lines.append(
            t(lang, "tet.lixi.expires_line", expires_ts=int(env.expires_at))
        )
    elif expired and claimed_count < env.max_claims:
        stats_lines.append(t(lang, "tet.lixi.status_expired"))
    else:
        stats_lines.append(t(lang, "tet.lixi.status_completed"))

    sections: list[str] = ["\n".join(header_lines), "\n".join(stats_lines)]

    if env.claimed_by:
        sorted_claims = sorted(
            ((int(uid), amt) for uid, amt in env.claimed_by.items()),
            key=lambda pair: (-pair[1], pair[0]),
        )
        top_uid, top_amt = sorted_claims[0]
        claim_lines = [
            t(lang, "tet.lixi.luckiest_line", user_id=top_uid, amount=f"{top_amt:,}")
        ]
        preview = [
            f"• <@{uid}>: **+{amt:,}** MoonCoin"
            for uid, amt in sorted_claims[:8]
        ]
        if len(sorted_claims) > 8:
            preview.append(
                t(lang, "tet.lixi.more_claimers", extra=len(sorted_claims) - 8)
            )
        claim_lines.extend(preview)
        sections.append("\n".join(claim_lines))

    btn_label = (
        t(lang, "tet.lixi.btn_closed")
        if is_closed
        else t(lang, "tet.lixi.btn_claim")
    )
    claim_btn = LixiClaimButton(
        env.envelope_id,
        label=btn_label,
        disabled=is_closed,
        lang=lang,
    )
    accent = (
        int(V2Palette.SLATE)
        if expired and claimed_count == 0
        else (int(V2Palette.TET_GOLD) if is_closed else int(V2Palette.TET_RED))
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "tet.lixi.title"),
        sections=sections,
        thumbnail_url=sender_avatar_url,
        accent_color=accent,
        footer_text=f"ID: {env.envelope_id}",
        brand="Moonys Xuân Đinh Mùi 2027",
        action_rows=[discord.ui.ActionRow(claim_btn)],
        timeout=None,
    )


class BauCuaStakeModal(discord.ui.Modal):
    def __init__(
        self,
        view: BauCuaTableView,
        *,
        min_bet: int,
        max_bet: int,
        current_stake: int,
        lang: str,
    ) -> None:
        super().__init__(
            title=clamp_text(t(lang, "tet.baucua.modal_title"), 45),
            timeout=120,
        )
        self.table_view = view
        self.lang = lang
        self.amount_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=clamp_text(
                t(
                    lang,
                    "tet.baucua.modal_label",
                    min_bet=f"{min_bet:,}",
                    max_bet=f"{max_bet:,}",
                ),
                45,
            ),
            default=str(current_stake),
            placeholder=f"{min_bet} - {max_bet}",
            min_length=1,
            max_length=12,
            required=True,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.amount_input.value or "").strip().replace(",", "").replace("_", "")
        try:
            stake = int(raw)
        except ValueError:
            await send_tet_ephemeral(
                interaction,
                title=t(self.lang, "tet.baucua.title"),
                body=t(
                    self.lang,
                    "tet.err.baucua_bet_range",
                    min_bet=f"{self.table_view.table.min_bet:,}",
                    max_bet=f"{self.table_view.table.max_bet:,}",
                ),
                accent_color=int(V2Palette.DANGER),
            )
            return
        await self.table_view.cog.set_baucua_user_stake(
            interaction, self.table_view, stake
        )


class _BauCuaDoorButton(discord.ui.Button["BauCuaTableView"]):
    def __init__(self, spec: BauCuaDoorSpec, label: str, *, disabled: bool) -> None:
        super().__init__(
            label=clamp_text(label, 80),
            emoji=spec.emoji,
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )
        self.door_key: BauCuaFace = spec.key

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        await self.view.cog.handle_baucua_door_click(
            interaction, self.view, self.door_key
        )


class _BauCuaChangeStakeButton(discord.ui.Button["BauCuaTableView"]):
    def __init__(self, label: str, *, disabled: bool) -> None:
        super().__init__(
            label=clamp_text(label, 80),
            emoji="💰",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        table = self.view.table
        if table.settled:
            await send_tet_ephemeral(
                interaction,
                title=t(self.view.lang, "tet.baucua.title"),
                body=t(self.view.lang, "tet.err.baucua_closed"),
                accent_color=int(V2Palette.WARNING),
            )
            return
        current = table.user_stakes.get(interaction.user.id, table.default_stake)
        await interaction.response.send_modal(
            BauCuaStakeModal(
                self.view,
                min_bet=table.min_bet,
                max_bet=table.max_bet,
                current_stake=current,
                lang=self.view.lang,
            )
        )


class BauCuaTableView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Tet,
        table: BauCuaTable,
        *,
        guild: discord.Guild | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(timeout=90)
        self.cog = cog
        self.table = table
        self.guild = guild
        self.lang = lang
        self.rebuild()

    def rebuild(self) -> None:
        self.clear_items()
        door_totals: dict[BauCuaFace, int] = {spec.key: 0 for spec in BAUCUA_DOORS}
        for user_doors in self.table.bets.values():
            for door, amt in user_doors.items():
                door_totals[door] = door_totals.get(door, 0) + amt
        total_pot = sum(door_totals.values())
        player_count = len(self.table.bets)

        info_lines = [
            t(
                self.lang,
                "tet.baucua.board_header",
                host_id=self.table.host_id,
                ends_ts=int(self.table.ends_at),
            ),
            t(
                self.lang,
                "tet.baucua.board_limits",
                default_bet=f"{self.table.default_stake:,}",
                min_bet=f"{self.table.min_bet:,}",
                max_bet=f"{self.table.max_bet:,}",
            ),
            t(
                self.lang,
                "tet.baucua.board_pot",
                pot=f"{total_pot:,}",
                players=player_count,
            ),
        ]

        door_lines = [
            f"{spec.emoji} **{t(self.lang, spec.label_key)}**: `{door_totals[spec.key]:,}` MC"
            for spec in BAUCUA_DOORS
        ]
        grid_text = (
            " · ".join(door_lines[:3]) + "\n" + " · ".join(door_lines[3:])
        )

        row_top = discord.ui.ActionRow(
            *(
                _BauCuaDoorButton(
                    spec,
                    t(self.lang, spec.label_key),
                    disabled=self.table.settled,
                )
                for spec in BAUCUA_DOORS[:3]
            )
        )
        row_bottom = discord.ui.ActionRow(
            *(
                _BauCuaDoorButton(
                    spec,
                    t(self.lang, spec.label_key),
                    disabled=self.table.settled,
                )
                for spec in BAUCUA_DOORS[3:]
            )
        )
        row_ctrl = discord.ui.ActionRow(
            _BauCuaChangeStakeButton(
                t(self.lang, "tet.baucua.btn_change_bet"),
                disabled=self.table.settled,
            )
        )

        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "tet.baucua.title"),
                sections=["\n".join(info_lines), grid_text],
                thumbnail_url=guild_icon_url(self.guild),
                accent_color=int(V2Palette.TET_RED),
                footer_text=t(self.lang, "tet.baucua.footer"),
                brand="Moonys Xuân Đinh Mùi 2027",
                action_rows=[row_top, row_bottom, row_ctrl],
            )
        )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        del item
        await handle_tet_ui_error(interaction, error, self.lang)


def build_baucua_result_card(
    settlement: BauCuaSettlement,
    *,
    guild: discord.Guild | None = None,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    dice_parts = [
        f"{BAUCUA_DOOR_MAP[face].emoji} **{t(lang, BAUCUA_DOOR_MAP[face].label_key)}**"
        for face in settlement.rolled
    ]
    roll_section = "\n".join(
        [
            t(lang, "tet.baucua.result_roll", dice="  •  ".join(dice_parts)),
            t(
                lang,
                "tet.baucua.result_pot",
                pot=f"{settlement.total_pot:,}",
                players=len(settlement.outcomes),
            ),
        ]
    )

    if not settlement.outcomes:
        player_section = t(lang, "tet.baucua.result_no_bets")
    else:
        ordered = sorted(
            settlement.outcomes,
            key=lambda item: (-item.net_profit, -item.payout, item.user_id),
        )
        lines: list[str] = []
        for out in ordered[:12]:
            if out.net_profit > 0:
                lines.append(
                    t(
                        lang,
                        "tet.baucua.result_win_line",
                        user_id=out.user_id,
                        payout=f"{out.payout:,}",
                        profit=f"{out.net_profit:,}",
                    )
                )
            elif out.net_profit == 0:
                lines.append(
                    t(
                        lang,
                        "tet.baucua.result_even_line",
                        user_id=out.user_id,
                        payout=f"{out.payout:,}",
                    )
                )
            else:
                lines.append(
                    t(
                        lang,
                        "tet.baucua.result_lose_line",
                        user_id=out.user_id,
                        loss=f"{abs(out.net_profit):,}",
                    )
                )
        if len(ordered) > 12:
            lines.append(
                t(lang, "tet.baucua.result_more", extra=len(ordered) - 12)
            )
        player_section = "\n".join(lines)

    return ComponentV2Factory.build_card(
        title=t(lang, "tet.baucua.result_title"),
        sections=[roll_section, player_section],
        thumbnail_url=guild_icon_url(guild),
        accent_color=int(V2Palette.TET_GOLD),
        footer_text=t(lang, "tet.baucua.footer"),
        brand="Moonys Xuân Đinh Mùi 2027",
    )


def build_fortune_card(
    user: discord.abc.User,
    reading: FortuneReading,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    spec = FORTUNE_TIER_MAP[reading.tier_key]
    tier_name = t(lang, f"tet.fortune.tier.{reading.tier_key}")
    buff_label = t(lang, f"tet.fortune.buff.{reading.buff_type}")

    header_section = "\n".join(
        [
            t(
                lang,
                "tet.fortune.user_line",
                user_id=user.id,
                emoji=spec.emoji,
                tier=tier_name,
            ),
            t(
                lang,
                "tet.fortune.buff_line",
                percent=reading.buff_percent,
                buff_label=buff_label,
                until_ts=int(reading.buff_until),
            ),
        ]
    )

    detail_section = "\n\n".join(
        [
            f"💰 **{t(lang, 'tet.fortune.field_wealth')}**\n{reading.tai_loc}",
            f"💞 **{t(lang, 'tet.fortune.field_love')}**\n{reading.tinh_duyen}",
            f"🧭 **{t(lang, 'tet.fortune.field_advice')}**\n{reading.loi_khuyen}",
        ]
    )

    source_note = (
        t(lang, "tet.fortune.footer_ai")
        if reading.ai_generated
        else t(lang, "tet.fortune.footer_classic")
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "tet.fortune.title", emoji=spec.emoji, tier=tier_name),
        sections=[header_section, detail_section],
        thumbnail_url=user_avatar_url(user),
        accent_color=int(V2Palette.TET_GOLD),
        footer_text=source_note,
        brand="Moonys Xuân Đinh Mùi 2027",
    )


class _TetTopTabButton(discord.ui.Button["TetLeaderboardView"]):
    def __init__(self, mode: TetBoardMode, label: str, emoji: str, *, active: bool) -> None:
        super().__init__(
            label=clamp_text(label, 80),
            emoji=emoji,
            style=(
                discord.ButtonStyle.danger
                if active
                else discord.ButtonStyle.secondary
            ),
            disabled=active,
        )
        self.mode: TetBoardMode = mode

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        self.view.mode = self.mode
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class TetLeaderboardView(BaseV2LayoutView):
    def __init__(
        self,
        *,
        author_id: int,
        guild: discord.Guild,
        records: list[UserTetData],
        caller_data: UserTetData,
        mode: TetBoardMode = "lixi",
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, timeout=180)
        self.guild = guild
        self.records = records
        self.caller_data = caller_data
        self.mode: TetBoardMode = mode
        self.lang = lang
        self.rebuild()

    def _member_label(self, user_id: int) -> str:
        member = self.guild.get_member(user_id)
        if member is not None:
            return f"**{discord.utils.escape_mentions(member.display_name)}** (<@{user_id}>)"
        return f"<@{user_id}>"

    def rebuild(self) -> None:
        self.clear_items()
        medals = ("🥇", "🥈", "🥉")
        if self.mode == "lixi":
            board_title = t(self.lang, "tet.top.title_lixi")
            ranked = sorted(
                (r for r in self.records if r.lixi_sent_total > 0),
                key=lambda r: (-r.lixi_sent_total, -r.lixi_received_total, r.id),
            )[:10]
            lines = [
                f"{medals[idx] if idx < 3 else f'`#{idx + 1}`'} {self._member_label(r.id)} — **{r.lixi_sent_total:,}** MC"
                for idx, r in enumerate(ranked)
            ]
            accent = int(V2Palette.TET_RED)
        else:
            board_title = t(self.lang, "tet.top.title_baucua")
            ranked = sorted(
                (
                    r
                    for r in self.records
                    if r.baucua_net_profit > 0 or r.baucua_wins > 0
                ),
                key=lambda r: (-r.baucua_net_profit, -r.baucua_wins, r.id),
            )[:10]
            lines = [
                t(
                    self.lang,
                    "tet.top.baucua_entry",
                    rank=medals[idx] if idx < 3 else f"`#{idx + 1}`",
                    user=self._member_label(r.id),
                    profit=f"{r.baucua_net_profit:+,}",
                    wins=r.baucua_wins,
                )
                for idx, r in enumerate(ranked)
            ]
            accent = int(V2Palette.TET_GOLD)

        body_text = "\n".join(lines) if lines else t(self.lang, "tet.top.empty")
        me_text = t(
            self.lang,
            "tet.top.caller_summary",
            sent=f"{self.caller_data.lixi_sent_total:,}",
            received=f"{self.caller_data.lixi_received_total:,}",
            wins=self.caller_data.baucua_wins,
            profit=f"{self.caller_data.baucua_net_profit:+,}",
        )

        row = discord.ui.ActionRow(
            _TetTopTabButton(
                "lixi",
                t(self.lang, "tet.top.tab_lixi"),
                "🧧",
                active=self.mode == "lixi",
            ),
            _TetTopTabButton(
                "baucua",
                t(self.lang, "tet.top.tab_baucua"),
                "🎲",
                active=self.mode == "baucua",
            ),
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=board_title,
                sections=[body_text, me_text],
                thumbnail_url=guild_icon_url(self.guild),
                accent_color=accent,
                brand="Moonys Xuân Đinh Mùi 2027",
                action_rows=[row],
            )
        )


class TetBetLimitsModal(discord.ui.Modal):
    def __init__(self, config_view: TetConfigView) -> None:
        lang = config_view.lang
        super().__init__(
            title=clamp_text(t(lang, "tet.config.modal_title"), 45),
            timeout=180,
        )
        self.config_view = config_view
        self.min_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=clamp_text(t(lang, "tet.config.modal_min_label"), 45),
            default=str(config_view.cfg.baucua_min_bet),
            min_length=1,
            max_length=10,
            required=True,
        )
        self.max_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label=clamp_text(t(lang, "tet.config.modal_max_label"), 45),
            default=str(config_view.cfg.baucua_max_bet),
            min_length=1,
            max_length=12,
            required=True,
        )
        self.add_item(self.min_input)
        self.add_item(self.max_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = self.config_view.lang
        if not await is_owner_equivalent(
            self.config_view.bot, self.config_view.guild, interaction.user
        ):
            await send_tet_ephemeral(
                interaction,
                title=t(lang, "errors.action_unavailable"),
                body=t(lang, "errors.no_access"),
                accent_color=int(V2Palette.DANGER),
            )
            return
        try:
            min_bet = int(str(self.min_input.value or "").strip().replace(",", ""))
            max_bet = int(str(self.max_input.value or "").strip().replace(",", ""))
        except ValueError:
            await send_tet_ephemeral(
                interaction,
                title=t(lang, "tet.config.title"),
                body=t(lang, "tet.config.err_invalid_limits"),
                accent_color=int(V2Palette.DANGER),
            )
            return
        if min_bet < 1 or max_bet < min_bet or max_bet > 100_000_000:
            await send_tet_ephemeral(
                interaction,
                title=t(lang, "tet.config.title"),
                body=t(lang, "tet.config.err_invalid_limits"),
                accent_color=int(V2Palette.DANGER),
            )
            return
        self.config_view.cfg = await self.config_view.bot.db.update_tet_config(
            self.config_view.guild.id,
            baucua_min_bet=min_bet,
            baucua_max_bet=max_bet,
        )
        self.config_view.rebuild()
        await interaction.response.edit_message(
            view=self.config_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetToggleEnabledButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, enabled: bool, lang: str) -> None:
        super().__init__(
            label=clamp_text(
                t(
                    lang,
                    "tet.config.btn_disable" if enabled else "tet.config.btn_enable",
                ),
                80,
            ),
            emoji="🧧",
            style=(
                discord.ButtonStyle.danger
                if enabled
                else discord.ButtonStyle.success
            ),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            enabled=not self.view.cfg.enabled,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetToggleThemeButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, active: bool, lang: str) -> None:
        super().__init__(
            label=clamp_text(
                t(
                    lang,
                    "tet.config.btn_theme_off"
                    if active
                    else "tet.config.btn_theme_on",
                ),
                80,
            ),
            emoji="🌸",
            style=(
                discord.ButtonStyle.secondary
                if active
                else discord.ButtonStyle.primary
            ),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            tet_theme_enabled=not self.view.cfg.tet_theme_enabled,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetLimitsModalButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            label=clamp_text(t(lang, "tet.config.btn_limits"), 80),
            emoji="💰",
            style=discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        await interaction.response.send_modal(TetBetLimitsModal(self.view))


class _TetClearChannelButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, lang: str, *, disabled: bool) -> None:
        super().__init__(
            label=clamp_text(t(lang, "tet.config.btn_clear_channel"), 80),
            emoji="🗑️",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            announcement_channel_id=None,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetToggleDropsButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, active: bool, lang: str) -> None:
        super().__init__(
            label=clamp_text(
                t(
                    lang,
                    "tet.config.btn_drops_off" if active else "tet.config.btn_drops_on",
                ),
                80,
            ),
            emoji="🌿",
            style=(
                discord.ButtonStyle.secondary if active else discord.ButtonStyle.success
            ),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            tet_ingredient_drops_enabled=not self.view.cfg.tet_ingredient_drops_enabled,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetGrantTestIngredientsButton(discord.ui.Button["TetConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            label=clamp_text(t(lang, "tet.config.btn_grant_test_ing"), 80),
            emoji="🎁",
            style=discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None:
            return
        from bot.database.models import TET_INGREDIENT_KEYS, UserTetInventory

        async def _grant(tx: Any) -> UserTetInventory:
            inv = await tx.get(
                UserTetInventory, self.view.guild.id, interaction.user.id  # type: ignore[union-attr]
            )
            for key in TET_INGREDIENT_KEYS:
                inv.ingredients[key] = inv.ingredients.get(key, 0) + 10
            await tx.put(inv)
            return inv

        await self.view.bot.db.mutate(
            self.view.guild.id, (interaction.user.id,), _grant
        )
        await send_tet_ephemeral(
            interaction,
            title=t(self.view.lang, "tet.config.title"),
            body=t(self.view.lang, "tet.config.granted_test_ing"),
            accent_color=int(V2Palette.SUCCESS),
        )


class _TetVipRoleSelect(discord.ui.RoleSelect["TetConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=clamp_text(t(lang, "tet.config.vip_role_placeholder"), 100),
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None or not self.values:
            return
        picked = self.values[0]
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            tet_vip_role_id=picked.id,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class _TetAnnouncementChannelSelect(discord.ui.ChannelSelect["TetConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=clamp_text(t(lang, "tet.config.channel_placeholder"), 100),
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.view is None or not self.values:
            return
        picked = self.values[0]
        self.view.cfg = await self.view.bot.db.update_tet_config(
            self.view.guild.id,
            announcement_channel_id=picked.id,
        )
        self.view.rebuild()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class TetConfigView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        author_id: int,
        cfg: TetConfig,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, timeout=300)
        self.bot = bot
        self.guild = guild
        self.cfg = cfg
        self.lang = lang
        self.rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if await is_owner_equivalent(self.bot, self.guild, interaction.user):
            return True
        await send_tet_ephemeral(
            interaction,
            title=t(self.lang, "errors.action_unavailable"),
            body=t(self.lang, "errors.no_access"),
            accent_color=int(V2Palette.DANGER),
        )
        return False

    def rebuild(self) -> None:
        self.clear_items()
        status_text = (
            t(self.lang, "tet.config.state_on")
            if self.cfg.enabled
            else t(self.lang, "tet.config.state_off")
        )
        theme_text = (
            t(self.lang, "tet.config.state_on")
            if self.cfg.tet_theme_enabled
            else t(self.lang, "tet.config.state_off")
        )
        channel_text = (
            f"<#{self.cfg.announcement_channel_id}>"
            if self.cfg.announcement_channel_id
            else t(self.lang, "tet.config.none")
        )
        vip_role_text = (
            f"<@&{self.cfg.tet_vip_role_id}>"
            if self.cfg.tet_vip_role_id
            else t(self.lang, "tet.config.none")
        )
        drops_text = (
            t(self.lang, "tet.config.state_on")
            if self.cfg.tet_ingredient_drops_enabled
            else t(self.lang, "tet.config.state_off")
        )
        summary = t(
            self.lang,
            "tet.config.summary",
            enabled=status_text,
            theme=theme_text,
            min_bet=f"{self.cfg.baucua_min_bet:,}",
            max_bet=f"{self.cfg.baucua_max_bet:,}",
            channel=channel_text,
            vip_role=vip_role_text,
            drops=drops_text,
        )

        row_btns = discord.ui.ActionRow(
            _TetToggleEnabledButton(self.cfg.enabled, self.lang),
            _TetToggleThemeButton(self.cfg.tet_theme_enabled, self.lang),
            _TetToggleDropsButton(self.cfg.tet_ingredient_drops_enabled, self.lang),
            _TetLimitsModalButton(self.lang),
            _TetClearChannelButton(
                self.lang,
                disabled=self.cfg.announcement_channel_id is None,
            ),
        )
        row_ch = discord.ui.ActionRow(_TetAnnouncementChannelSelect(self.lang))
        row_vip = discord.ui.ActionRow(_TetVipRoleSelect(self.lang))
        row_owner = discord.ui.ActionRow(_TetGrantTestIngredientsButton(self.lang))

        accent = (
            int(V2Palette.TET_RED)
            if self.cfg.enabled
            else int(V2Palette.SLATE)
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "tet.config.title"),
                sections=[summary],
                thumbnail_url=guild_icon_url(self.guild),
                accent_color=accent,
                brand="Moonys Xuân Đinh Mùi 2027",
                action_rows=[row_btns, row_ch, row_vip, row_owner],
            )
        )
