from __future__ import annotations

import asyncio
import logging
from io import BytesIO
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pymongo.errors import AutoReconnect

from bot.database.adapter import Transaction
from bot.database.models import (
    DailyQuestProgress,
    GuildConfig,
    LotteryPool,
    UserEconomy,
)
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    ensure_not_in_debt,
    is_infinite_keyword,
    parse_wager_amount,
    record_daily_action,
)
from bot.services.games import (
    HIGHLOW_HINT_MAX,
    HIGHLOW_HINT_MIN,
    MINES_MAX_COUNT,
    MINES_TOTAL_TILES,
    SYMBOLS,
    WEIGHTS,
    PvpRound,
    Round,
    RpsChoice,
    apply_big_win_wealth_tax,
    blackjack_payout,
    create_deck,
    dealer_should_hit,
    draw_card,
    hand_value,
    highlow_multiplier,
    highlow_payout,
    lottery_payout_from_pool,
    mines_multiplier,
    mines_payout,
    parse_rps_choice,
    resolve_blackjack_hands,
    resolve_rps,
    resolve_rps_pvp,
    slots_payout,
    snail_race_payout,
)
from bot.ui.games_v2 import (
    TABLE_COLOR,
    blackjack_image,
    game_card,
    game_container,
    result_status,
)
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import MoonCog, guild_of, hybrid, restriction
from bot.utils.discord_io import Problem, attempt
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
_DEFAULT_DRAW_CARD = draw_card


class GameButton(discord.ui.Button[Any]):
    def __init__(self, key: str, label: str, disabled: bool = False):
        style = discord.ButtonStyle.secondary
        if key in {"hit", "cash"}:
            style = discord.ButtonStyle.success
        elif key in {"stand", "forfeit"}:
            style = discord.ButtonStyle.danger
        elif key in {"scissors", "rock", "paper"}:
            style = discord.ButtonStyle.primary
        super().__init__(label=label, disabled=disabled, style=style)
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, Table)
        await self.view.play(interaction, self.key)


class Table(BaseV2LayoutView):
    def __init__(
        self,
        ledger: Any,
        game: Round,
        kind: str,
        lang: str,
        count: int,
        player_name: str = "",
    ):
        super().__init__(author_id=game.user, lang=lang, timeout=45)
        self.ledger = ledger
        self.game = game
        self.kind = kind
        self.player_name = (
            player_name
            if isinstance(player_name, str) and player_name
            else str(game.user)
        )
        self.credit: int | None = None
        self.timed_out = False
        self.image_bytes: bytes | None = None
        self.lock = asyncio.Lock()
        rng = ledger.random
        self.deck: list[tuple[int, int]] = []
        self.hand: list[int] = []
        self.dealer: list[int] = []
        self.hand_suits: list[int] = []
        self.dealer_suits: list[int] = []
        self.mines: set[int] = set()
        self.opened: set[int] = set()
        self.hint = 0
        self.hidden = 0
        self.rps_player: RpsChoice | None = None
        self.rps_bot: RpsChoice | None = None
        if kind == "blackjack":
            self.deck = create_deck(rng)
            for _ in range(2):
                rank, suit = self._deal_card()
                self.hand.append(rank)
                self.hand_suits.append(suit)
            for _ in range(2):
                rank, suit = self._deal_card()
                self.dealer.append(rank)
                self.dealer_suits.append(suit)
        elif kind == "mines":
            if not 1 <= count <= MINES_MAX_COUNT:
                raise Problem.from_key("owo.mines_range")
            self.mines = set(rng.sample(range(MINES_TOTAL_TILES), count))
        elif kind == "rps":
            pass
        else:
            self.hint = rng.randint(HIGHLOW_HINT_MIN, HIGHLOW_HINT_MAX)
            self.hidden = rng.randint(1, 100)
        self.render()

    def _deal_card(self) -> tuple[int, int]:
        rng = self.ledger.random
        if draw_card is _DEFAULT_DRAW_CARD:
            if not self.deck:
                self.deck = create_deck(rng)
            return self.deck.pop()
        rank = draw_card(rng)
        for index, (deck_rank, suit) in enumerate(self.deck):
            if deck_rank == rank:
                self.deck.pop(index)
                return rank, suit
        return rank, rng.randrange(4)

    def rows(self) -> list[discord.ui.ActionRow[Any]]:
        if self.kind == "mines":
            buttons = [
                GameButton(
                    str(i),
                    "💣"
                    if self.done and i in self.mines
                    else "💎"
                    if i in self.opened
                    else str(i + 1),
                    self.done or i in self.opened,
                )
                for i in range(MINES_TOTAL_TILES)
            ]
            grid_rows = [
                discord.ui.ActionRow(*buttons[i : i + 3])
                for i in range(0, MINES_TOTAL_TILES, 3)
            ]
            control_row = discord.ui.ActionRow(
                GameButton(
                    "cash",
                    t(self.lang, "owo.cash"),
                    self.done or not self.opened,
                ),
                GameButton(
                    "forfeit",
                    t(self.lang, "owo.stop_mines"),
                    self.done,
                ),
            )
            return [*grid_rows, control_row]

        if self.kind == "rps":
            return [
                discord.ui.ActionRow(
                    *(
                        GameButton(
                            key,
                            t(self.lang, "owo." + key),
                            self.done,
                        )
                        for key in ("scissors", "rock", "paper")
                    )
                )
            ]

        if self.kind == "highlow":
            return [
                discord.ui.ActionRow(
                    *(
                        GameButton(
                            key,
                            f"{t(self.lang, 'owo.' + key)} (x{highlow_multiplier(self.hint, key):.2f})",
                            self.done,
                        )
                        for key in ("up", "down", "equal")
                    )
                )
            ]

        return [
            discord.ui.ActionRow(
                *(
                    GameButton(
                        key,
                        t(self.lang, "owo." + key),
                        self.done
                        or (
                            key == "double"
                            and (
                                len(self.hand) != 2
                                or self.game.wager * 2 > self.game.max_entry
                            )
                        ),
                    )
                    for key in ("hit", "stand", "double")
                )
            )
        ]

    def render(self, result: str = "") -> None:
        color = TABLE_COLOR
        status = result or t(self.lang, "game.turn")
        if self.credit is not None:
            status, color = result_status(self.lang, self.game.wager, self.credit)
            if self.timed_out:
                status = t(self.lang, "owo.forfeit") + "\n" + status
        details: list[str] = []
        footer_text: str | None = None
        if self.kind == "blackjack":
            footer_text = t(self.lang, "game.blackjack_footer")
            dealer = list(zip(self.dealer, self.dealer_suits, strict=True))
            visible_dealer: list[tuple[int, int] | None] = (
                list(dealer) if self.done else [dealer[0], None]
            )
            dealer_score = (
                str(hand_value(self.dealer))
                if self.done
                else f"{hand_value(self.dealer[:1])}+?"
            )
            self.image_bytes = blackjack_image(
                t(self.lang, "game.dealer"),
                self.player_name,
                visible_dealer,
                list(zip(self.hand, self.hand_suits, strict=True)),
                dealer_score,
                str(hand_value(self.hand)),
            )
            if self.done and hand_value(self.hand) > 21:
                status = t(self.lang, "game.bust") + "\n" + status
            elif self.done and len(self.hand) == 2 and hand_value(self.hand) == 21:
                status = "🃏 Blackjack!\n" + status
            elif self.done and len(self.dealer) == 2 and hand_value(self.dealer) == 21:
                status = t(self.lang, "game.dealer_blackjack") + "\n" + status
        elif self.kind == "mines":
            cur_mult = (
                mines_multiplier(len(self.mines), len(self.opened))
                if self.opened
                else 0.0
            )
            details = [
                t(
                    self.lang,
                    "game.mines_end" if self.done else "game.mines",
                    mines=len(self.mines),
                    safe=len(self.opened),
                    mult=f"{cur_mult:.2f}",
                    credit=self.safe_credit(),
                )
            ]
        elif self.kind == "rps":
            footer_text = t(self.lang, "game.rps_footer")
            if self.rps_player is not None and self.rps_bot is not None:
                details = [
                    t(
                        self.lang,
                        "game.rps_round",
                        player_move=t(self.lang, "owo." + self.rps_player),
                        bot_move=t(self.lang, "owo." + self.rps_bot),
                    )
                ]
            else:
                details = [t(self.lang, "game.rps_pick")]
        else:
            details = [
                t(
                    self.lang,
                    "game.highlow",
                    hint=self.hint,
                    hidden=self.hidden if self.done else "?",
                )
            ]
        self.clear_items()
        self.add_item(
            game_container(
                discord.utils.escape_markdown(self.player_name),
                self.game.wager,
                self.kind,
                self.lang,
                details=details,
                status=status,
                color=color,
                image_url="attachment://blackjack.png" if self.image_bytes else None,
                footer_text=footer_text,
            )
        )
        for row in self.rows():
            self.add_item(row)

    def files(self) -> list[discord.File]:
        return (
            [discord.File(BytesIO(self.image_bytes), filename="blackjack.png")]
            if self.image_bytes
            else []
        )

    def safe_credit(self) -> int:
        return (
            mines_payout(self.game.wager, len(self.mines), len(self.opened))
            if self.opened
            else 0
        )

    async def settle(self, credit: int, *, timeout: bool = False) -> None:
        final_credit = await self.ledger.games.finish(self.game, credit)
        self.credit = final_credit
        self.timed_out = timeout
        self.done = True
        self.stop()
        self.render(
            t(self.lang, "owo.forfeit")
            if timeout
            else t(self.lang, "owo.result", credit=final_credit)
        )

    async def blackjack_move(self, key: str) -> int | None:
        if key not in {"hit", "stand", "double"}:
            raise Problem.from_key("buttons.choice_recorded")
        if key == "double":
            if len(self.hand) != 2:
                raise Problem.from_key("buttons.choice_recorded")
            await self.ledger.games.double(self.game)
        if key != "stand":
            rank, suit = self._deal_card()
            self.hand.append(rank)
            self.hand_suits.append(suit)
        total = hand_value(self.hand)
        if total > 21:
            return 0
        if key == "hit" and total < 21:
            return None
        while dealer_should_hit(self.dealer):
            rank, suit = self._deal_card()
            self.dealer.append(rank)
            self.dealer_suits.append(suit)
        other = hand_value(self.dealer)
        return resolve_blackjack_hands(self.game.wager, total, other)

    async def play(self, interaction: discord.Interaction, key: str) -> None:
        if not await self.interaction_check(interaction):
            return
        if interaction.message is not None:
            self.message = interaction.message
        await interaction.response.defer()
        async with self.lock:
            if self.done:
                return
            reason = await restriction(
                cast("Moonys", interaction.client),
                interaction.user,
                interaction.channel,
                "ECONOMY",
            )
            if reason:
                raise Problem(reason)
            credit: int | None = None
            if self.kind == "highlow":
                credit = highlow_payout(self.game.wager, self.hint, self.hidden, key)
            elif self.kind == "rps":
                if key not in {"rock", "paper", "scissors"}:
                    raise Problem.from_key("buttons.choice_recorded")
                player_move = cast(RpsChoice, key)
                bot_move, _outcome, credit = resolve_rps(
                    self.ledger.random, player_move, self.game.wager
                )
                self.rps_player = player_move
                self.rps_bot = bot_move
            elif self.kind == "blackjack":
                credit = await self.blackjack_move(key)
            elif key == "cash":
                if not self.opened:
                    raise Problem.from_key("buttons.choice_recorded")
                credit = self.safe_credit()
            elif key == "forfeit":
                credit = 0
            else:
                if not key.isdigit():
                    raise Problem.from_key("buttons.choice_recorded")
                tile = int(key)
                if not 0 <= tile < MINES_TOTAL_TILES or tile in self.opened:
                    raise Problem.from_key("buttons.choice_recorded")
                if tile in self.mines:
                    credit = 0
                else:
                    self.opened.add(tile)
                    if len(self.opened) + len(self.mines) == MINES_TOTAL_TILES:
                        credit = self.safe_credit()
            if credit is None:
                self.render()
            else:
                await self.settle(credit)
            await ComponentV2Factory.edit_v2(
                interaction, self, attachments=self.files()
            )

    async def on_timeout(self) -> None:
        async with self.lock:
            if not self.done:
                await self.settle(0, timeout=True)
                if self.message is not None:
                    await attempt(
                        "Đóng bàn chơi hết giờ",
                        self.message.edit(view=self, attachments=self.files()),
                    )
                elif self.interaction is not None:
                    await attempt(
                        "Đóng bàn chơi hết giờ",
                        self.interaction.edit_original_response(
                            view=self, attachments=self.files()
                        ),
                    )


class RpsPvpButton(discord.ui.Button[Any]):
    def __init__(
        self,
        key: str,
        label: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, style=style, disabled=disabled)
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, RpsPvpView)
        await self.view.handle_action(interaction, self.key)


class RpsPvpView(BaseV2LayoutView):
    def __init__(
        self,
        ledger: Any,
        guild_id: int,
        challenger: discord.abc.User,
        opponent: discord.abc.User,
        wager: int,
        lang: str,
    ) -> None:
        super().__init__(author_id=None, lang=lang, timeout=60)
        self.ledger = ledger
        self.guild_id = guild_id
        self.challenger_id = challenger.id
        self.opponent_id = opponent.id
        self.challenger_name = discord.utils.escape_markdown(
            str(getattr(challenger, "display_name", challenger.id))
        )
        self.opponent_name = discord.utils.escape_markdown(
            str(getattr(opponent, "display_name", opponent.id))
        )
        self.wager = wager
        self.stage: str = "challenge"
        self.match: PvpRound | None = None
        self.choices: dict[int, RpsChoice] = {}
        self.status_text: str = ""
        self.detail_lines: list[str] = []
        self.accent: int = int(V2Palette.BRAND)
        self.lock = asyncio.Lock()
        self.render()

    def _rows(self) -> list[discord.ui.ActionRow[Any]]:
        if self.stage == "challenge":
            return [
                discord.ui.ActionRow(
                    RpsPvpButton(
                        "accept",
                        t(self.lang, "game.rps_pvp_accept"),
                        discord.ButtonStyle.success,
                        self.done,
                    ),
                    RpsPvpButton(
                        "decline",
                        t(self.lang, "game.rps_pvp_decline"),
                        discord.ButtonStyle.danger,
                        self.done,
                    ),
                )
            ]
        return [
            discord.ui.ActionRow(
                *(
                    RpsPvpButton(
                        key,
                        t(self.lang, "owo." + key),
                        discord.ButtonStyle.primary,
                        self.done,
                    )
                    for key in ("scissors", "rock", "paper")
                )
            )
        ]

    def render(self) -> None:
        sections: list[str] = []
        if self.stage == "challenge":
            sections.append(
                t(
                    self.lang,
                    "game.rps_pvp_challenge",
                    opponent_id=self.opponent_id,
                    challenger=self.challenger_name,
                    wager=self.wager,
                )
            )
        elif self.stage == "playing":
            sections.append(
                f"**{self.challenger_name}** vs **{self.opponent_name}** · **{self.wager:,} MC**"
            )
            sections.append(
                self.status_text
                or t(
                    self.lang,
                    "game.rps_pvp_waiting_both",
                    player_a=self.challenger_name,
                    player_b=self.opponent_name,
                )
            )
        else:
            sections.append(
                f"**{self.challenger_name}** vs **{self.opponent_name}** · **{self.wager:,} MC**"
            )
            sections.extend(self.detail_lines)
            if self.status_text:
                sections.append(self.status_text)

        self.clear_items()
        container = ComponentV2Factory.build_container(
            title=t(self.lang, "game.name.rps"),
            emoji="⚔️",
            sections=sections,
            accent_color=self.accent,
            footer_text=t(self.lang, "game.rps_pvp_footer"),
            include_header_divider=True,
        )
        self.add_item(container)
        for row in self._rows():
            self.add_item(row)

    async def _send_ephemeral_notice(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        color: int = int(V2Palette.BRAND),
    ) -> None:
        card = ComponentV2Factory.build_card(
            title=t(self.lang, "game.name.rps"),
            emoji="🔒",
            sections=[text],
            accent_color=color,
            footer_text=None,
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

    async def _edit_board(self, interaction: discord.Interaction) -> None:
        target_msg = self.message or interaction.message
        if target_msg is not None:
            await attempt("Cập nhật bàn Kéo Búa Bao PvP", target_msg.edit(view=self))
        else:
            await ComponentV2Factory.edit_v2(interaction, self)

    async def handle_action(
        self, interaction: discord.Interaction, key: str
    ) -> None:
        uid = interaction.user.id
        if interaction.message is not None and self.message is None:
            self.message = interaction.message

        if self.stage == "challenge":
            if key == "accept" and uid != self.opponent_id:
                await self._send_ephemeral_notice(
                    interaction,
                    t(
                        self.lang,
                        "game.rps_pvp_only_opponent",
                        opponent_id=self.opponent_id,
                    ),
                    color=int(V2Palette.WARNING),
                )
                return
            if key == "decline" and uid not in (self.challenger_id, self.opponent_id):
                await self._send_ephemeral_notice(
                    interaction,
                    t(self.lang, "game.rps_pvp_not_participant"),
                    color=int(V2Palette.WARNING),
                )
                return
            await interaction.response.defer()
            async with self.lock:
                if self.done or self.stage != "challenge":
                    return
                if key == "decline":
                    actor = (
                        self.opponent_name
                        if uid == self.opponent_id
                        else self.challenger_name
                    )
                    self.stage = "finished"
                    self.done = True
                    self.stop()
                    self.accent = int(V2Palette.DANGER)
                    self.status_text = t(
                        self.lang, "game.rps_pvp_declined", actor=actor
                    )
                    self.render()
                    await ComponentV2Factory.edit_v2(interaction, self)
                    return

                reason = await restriction(
                    cast("Moonys", interaction.client),
                    interaction.user,
                    interaction.channel,
                    "ECONOMY",
                )
                if reason:
                    raise Problem(reason)
                self.match = await self.ledger.games.begin_pvp(
                    self.guild_id,
                    self.challenger_id,
                    self.opponent_id,
                    self.wager,
                    kind="rps",
                    max_entry=ECON.RPS_MAX_ENTRY,
                )
                self.stage = "playing"
                self.accent = TABLE_COLOR
                self.status_text = ""
                self.render()
                await ComponentV2Factory.edit_v2(interaction, self)
            return

        if uid not in (self.challenger_id, self.opponent_id):
            await self._send_ephemeral_notice(
                interaction,
                t(self.lang, "game.rps_pvp_not_participant"),
                color=int(V2Palette.WARNING),
            )
            return
        if key not in {"rock", "paper", "scissors"}:
            raise Problem.from_key("buttons.choice_recorded")

        async with self.lock:
            if self.done or self.stage != "playing" or self.match is None:
                return
            if uid in self.choices:
                await self._send_ephemeral_notice(
                    interaction,
                    t(
                        self.lang,
                        "game.rps_pvp_already_picked",
                        move=t(self.lang, "owo." + self.choices[uid]),
                    ),
                    color=int(V2Palette.WARNING),
                )
                return

            move = cast(RpsChoice, key)
            self.choices[uid] = move
            await self._send_ephemeral_notice(
                interaction,
                t(
                    self.lang,
                    "game.rps_pvp_secret_picked",
                    move=t(self.lang, "owo." + move),
                ),
                color=int(V2Palette.SUCCESS),
            )

            if len(self.choices) < 2:
                picked_name = (
                    self.challenger_name
                    if uid == self.challenger_id
                    else self.opponent_name
                )
                waiting_name = (
                    self.opponent_name
                    if uid == self.challenger_id
                    else self.challenger_name
                )
                self.status_text = t(
                    self.lang,
                    "game.rps_pvp_waiting_one",
                    picked_name=picked_name,
                    waiting_name=waiting_name,
                )
                self.render()
                await self._edit_board(interaction)
                return

            move_a = self.choices[self.challenger_id]
            move_b = self.choices[self.opponent_id]
            outcome = resolve_rps_pvp(move_a, move_b)
            winner_id = (
                self.challenger_id
                if outcome == "a"
                else self.opponent_id
                if outcome == "b"
                else None
            )
            payout = await self.ledger.games.finish_pvp(
                self.match, winner_id, played=True
            )
            self.stage = "finished"
            self.done = True
            self.stop()
            self.detail_lines = [
                t(
                    self.lang,
                    "game.rps_pvp_reveal",
                    player_a=self.challenger_name,
                    move_a=t(self.lang, "owo." + move_a),
                    player_b=self.opponent_name,
                    move_b=t(self.lang, "owo." + move_b),
                )
            ]
            if winner_id is None:
                self.accent = int(V2Palette.WARNING)
                self.status_text = t(
                    self.lang, "game.rps_pvp_tie", wager=self.wager
                )
            else:
                winner_name = (
                    self.challenger_name
                    if winner_id == self.challenger_id
                    else self.opponent_name
                )
                self.accent = int(V2Palette.SUCCESS)
                self.status_text = t(
                    self.lang,
                    "game.rps_pvp_win",
                    winner=winner_name,
                    payout=payout,
                )
            self.render()
            await self._edit_board(interaction)

    async def on_timeout(self) -> None:
        async with self.lock:
            if self.done:
                return
            self.done = True
            self.stop()
            if self.stage == "challenge":
                self.stage = "finished"
                self.accent = int(V2Palette.SLATE)
                self.status_text = t(self.lang, "game.rps_pvp_expired")
            elif self.stage == "playing" and self.match is not None:
                self.stage = "finished"
                if len(self.choices) == 1:
                    winner_id = next(iter(self.choices))
                    payout = await self.ledger.games.finish_pvp(
                        self.match, winner_id, played=True
                    )
                    winner_name = (
                        self.challenger_name
                        if winner_id == self.challenger_id
                        else self.opponent_name
                    )
                    loser_name = (
                        self.opponent_name
                        if winner_id == self.challenger_id
                        else self.challenger_name
                    )
                    self.accent = int(V2Palette.WARNING)
                    self.status_text = t(
                        self.lang,
                        "game.rps_pvp_forfeit_win",
                        loser=loser_name,
                        winner=winner_name,
                        payout=payout,
                    )
                else:
                    await self.ledger.games.finish_pvp(
                        self.match, None, played=False
                    )
                    self.accent = int(V2Palette.SLATE)
                    self.status_text = t(
                        self.lang,
                        "game.rps_pvp_timeout_refund",
                        wager=self.wager,
                    )
            self.render()
            if self.message is not None:
                await attempt(
                    "Đóng bàn Kéo Búa Bao PvP hết giờ",
                    self.message.edit(view=self),
                )


class Gambling(MoonCog):
    async def cog_load(self) -> None:
        self.draw_lotteries.add_exception_type(OperationalError, AutoReconnect)
        self.draw_lotteries.start()

    async def cog_unload(self) -> None:
        self.draw_lotteries.cancel()

    async def table(
        self,
        ctx: commands.Context[Any],
        bet: str,
        kind: str,
        count: int = 3,
        *,
        max_entry: int | None = None,
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if kind == "mines" and not 1 <= count <= MINES_MAX_COUNT:
            raise Problem.from_key("owo.mines_range")
        ledger = self.bot.ledger
        game = await ledger.games.begin(
            guild.id, ctx.author.id, bet, kind=kind, max_entry=max_entry
        )
        settled = False
        try:
            view = Table(ledger, game, kind, lang, count, ctx.author.display_name)
            view.interaction = ctx.interaction
            if kind == "blackjack" and 21 in (
                hand_value(view.hand),
                hand_value(view.dealer),
            ):
                player = hand_value(view.hand) == 21
                dealer = hand_value(view.dealer) == 21
                await view.settle(
                    blackjack_payout(game.wager, "push")
                    if player and dealer
                    else blackjack_payout(game.wager, "natural")
                    if player
                    else 0
                )
                settled = True
            await ComponentV2Factory.send_v2(
                ctx,
                view,
                files=view.files(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except BaseException:
            if not settled:
                await ledger.games.finish(game, game.wager, played=False)
            raise

    @hybrid("ECONOMY", aliases=["bj"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 100,000, all, half, 1.5k)")
    async def blackjack(self, ctx: commands.Context[Any], bet: str) -> None:
        """Chơi xì dách 6 bộ bài với nhà cái (rút Soft 17, phí bàn 5%)."""
        await self.table(ctx, bet, "blackjack")

    @hybrid("ECONOMY")
    @app_commands.describe(
        bet="Số điểm MoonCoin đặt (50 - 100,000, all, half, 1.5k)",
        mines_count="Số ô mìn trên lưới 3x3 (1–8, mặc định 3)",
    )
    async def mines(
        self,
        ctx: commands.Context[Any],
        bet: str,
        mines_count: commands.Range[int, 1, 8] = 3,
    ) -> None:
        """Mở ô trên bàn 3x3 tìm kim cương và rút thưởng trước khi gặp mìn."""
        await self.table(ctx, bet, "mines", mines_count)

    @hybrid("ECONOMY", aliases=["hl"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 100,000, all, half, 1.5k)")
    async def highlow(self, ctx: commands.Context[Any], bet: str) -> None:
        """Đoán số ẩn (1–100) cao hơn, thấp hơn hoặc bằng gợi ý (15–85)."""
        await self.table(ctx, bet, "highlow")

    @commands.command(
        name="rps",
        aliases=["kbb", "keobuabao", "oan"],
        extras={"category": "ECONOMY"},
    )
    async def rps(
        self,
        ctx: commands.Context[Any],
        first: str,
        second: str | None = None,
    ) -> None:
        """Thách đấu Kéo Búa Bao với người chơi khác (`mkbb @user <tiền>`) hoặc đấu với bot (`mkbb <tiền>`)."""
        opponent: discord.Member | None = None
        bet: str | None = None
        choice: str | None = None
        converter = commands.MemberConverter()

        try:
            opponent = await converter.convert(ctx, first)
            bet = second
        except commands.BadArgument:
            bet = first
            if second is not None:
                try:
                    opponent = await converter.convert(ctx, second)
                except commands.BadArgument:
                    choice = second

        if opponent is not None:
            if opponent.id == ctx.author.id:
                raise Problem.from_key("owo.rps_self")
            if opponent.bot:
                raise Problem.from_key("owo.rps_bot_target")
            if not bet:
                raise Problem.from_key("owo.rps_bet")
            guild = guild_of(ctx)
            lang = await guild_lang(self.bot, guild.id)
            wager = await self.bot.ledger.games.preview_wager(
                guild.id,
                ctx.author.id,
                bet,
                kind="rps",
                max_entry=ECON.RPS_MAX_ENTRY,
            )
            pvp_view = RpsPvpView(
                self.bot.ledger,
                guild.id,
                ctx.author,
                opponent,
                wager,
                lang,
            )
            pvp_view.interaction = ctx.interaction
            sent = await ComponentV2Factory.send_v2(
                ctx,
                pvp_view,
                allowed_mentions=discord.AllowedMentions(users=[opponent]),
            )
            if sent is not None:
                pvp_view.message = sent
            return

        assert bet is not None
        if choice is None:
            await self.table(ctx, bet, "rps", max_entry=ECON.RPS_MAX_ENTRY)
            return
        player_move = parse_rps_choice(choice)
        if player_move is None:
            raise Problem.from_key("owo.rps_choice")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        game = await ledger.games.begin(
            guild.id,
            ctx.author.id,
            bet,
            kind="rps",
            max_entry=ECON.RPS_MAX_ENTRY,
        )
        settled = False
        try:
            bot_move, _outcome, credit = resolve_rps(
                ledger.random, player_move, game.wager
            )
            final_credit = await ledger.games.finish(game, credit)
            settled = True
        except BaseException:
            if not settled:
                await ledger.games.finish(game, game.wager, played=False)
            raise
        status, color = result_status(lang, game.wager, final_credit)
        view = game_card(
            discord.utils.escape_markdown(str(ctx.author.display_name)),
            game.wager,
            "rps",
            lang,
            details=[
                t(
                    lang,
                    "game.rps_round",
                    player_move=t(lang, "owo." + player_move),
                    bot_move=t(lang, "owo." + bot_move),
                )
            ],
            status=status,
            color=color,
            footer_text=t(lang, "game.rps_footer"),
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def animate(
        self, ctx: commands.Context[Any], bet: str, snail: int | None
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        kind = "slots" if snail is None else "snailgarden"
        game = await ledger.games.begin(
            guild.id, ctx.author.id, bet, kind=kind
        )
        player = discord.utils.escape_markdown(str(ctx.author.display_name))
        msg: discord.Message | None = None
        settled = False
        final_credit = 0
        try:
            view = game_card(
                player,
                game.wager,
                kind,
                lang,
                details=[
                    "🎰 ▫️ │ ▫️ │ ▫️" if snail is None else f"🐌 #{snail} · ① ② ③ ④"
                ],
            )
            msg = await ComponentV2Factory.send_v2(
                ctx, view, allowed_mentions=discord.AllowedMentions.none()
            )
            if snail is None:
                reels = ledger.random.choices(SYMBOLS, weights=WEIGHTS, k=3)
                for frame in (
                    f"🎰 {reels[0]} │ ▫️ │ ▫️",
                    f"🎰 {reels[0]} │ {reels[1]} │ ▫️",
                ):
                    await asyncio.sleep(0.75)
                    if msg:
                        await attempt(
                            "Cập nhật vòng quay Slots",
                            msg.edit(
                                view=game_card(
                                    player, game.wager, kind, lang, details=[frame]
                                )
                            ),
                        )
                await asyncio.sleep(0.75)
                result = f"🎰 {' │ '.join(reels)}"
                credit = slots_payout(reels, game.wager)
            else:
                order = ledger.random.sample(range(1, 5), 4)
                lanes: list[str] = []
                for tick in range(1, 5):
                    await asyncio.sleep(0.7)
                    lanes = [
                        f"#{lane} " + "·" * (tick * (4 - order.index(lane))) + "🐌"
                        for lane in range(1, 5)
                    ]
                    if msg and tick < 4:
                        await attempt(
                            "Cập nhật đường đua ốc sên",
                            msg.edit(
                                view=game_card(
                                    player,
                                    game.wager,
                                    kind,
                                    lang,
                                    details=[f"🐌 #{snail}", "\n".join(lanes)],
                                )
                            ),
                        )
                result = f"🐌 #{snail}\n" + "\n".join(lanes) + f"\n🏁 #{order[0]}"
                credit = snail_race_payout(
                    game.wager, snail == order[0], num_snails=4
                )
            final_credit = await ledger.games.finish(game, credit)
            settled = True
        except BaseException:
            if not settled:
                await ledger.games.finish(game, game.wager, played=False)
            raise
        if msg:
            status, color = result_status(lang, game.wager, final_credit)
            await attempt(
                "Hiển thị kết quả trò chơi",
                msg.edit(
                    view=game_card(
                        player,
                        game.wager,
                        kind,
                        lang,
                        details=[result],
                        status=status,
                        color=color,
                    )
                ),
            )

    @hybrid("ECONOMY", aliases=["sl"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 100,000, all, half, 1.5k)")
    async def slots(self, ctx: commands.Context[Any], bet: str) -> None:
        """Quay ba cuộn biểu tượng."""
        await self.animate(ctx, bet, None)

    @hybrid("ECONOMY", aliases=["sg", "snail"])
    @app_commands.describe(
        bet="Số điểm MoonCoin đặt (50 - 100,000, all, half, 1.5k)",
        snail="Làn ốc sên bạn chọn (1–4)",
    )
    async def snailgarden(
        self, ctx: commands.Context[Any], bet: str, snail: commands.Range[int, 1, 4]
    ) -> None:
        """Chọn một trong bốn ốc sên để đua (thắng nhận 3.40x sau phí đường đua 15%)."""
        await self.animate(ctx, bet, snail)

    @hybrid("ECONOMY", aliases=["lot"])
    @app_commands.describe(bet="Số điểm MoonCoin góp vào quỹ (50 - 100,000, all, half, 1.5k)")
    async def lottery(self, ctx: commands.Context[Any], bet: str) -> None:
        """Góp MoonCoin vào kỳ quay sáu giờ (đốt 15% quỹ chống lạm phát, nhận 85%)."""
        guild, uid = guild_of(ctx).id, ctx.author.id
        now = int(self.bot.ledger.clock())
        lang = await guild_lang(self.bot, guild)

        async def buy(tx: Transaction) -> tuple[int, str, str | None]:
            cfg = await tx.get(GuildConfig, guild)
            max_cap = max(
                ECON.MIN_ARCADE_ENTRY,
                min(ECON.LOTTERY_MAX_ENTRY, int(cfg.gambling_max_bet)),
            )
            pool = await tx.get(LotteryPool, guild)
            user = await tx.get(UserEconomy, guild, uid)
            ensure_not_in_debt(user)
            if user.infinite_balance:
                raise Problem.from_key("owo.lottery_infinite_blocked")
            if is_infinite_keyword(bet):
                raise Problem.from_key("owo.bet")
            if now < user.timers.get("next_game", 0):
                raise Problem.from_key(
                    "owo.wait", ready=user.timers["next_game"]
                )
            try:
                remaining = max_cap - pool.entries.get(str(uid), 0)
                effective_wallet = min(user.wallet, remaining)
                amt = parse_wager_amount(
                    bet,
                    effective_wallet,
                    min_entry=ECON.MIN_ARCADE_ENTRY,
                    max_entry=max_cap,
                )
            except ValueError as exc:
                raise Problem.from_key("owo.bet") from exc
            weight = pool.entries.get(str(uid), 0) + amt
            if weight > max_cap:
                raise Problem.from_key("owo.bet")
            if pool.closes and now >= pool.closes:
                raise Problem.from_key("owo.drawing")
            user.timers["next_game"] = now + ECON.GAMBLING_COOLDOWN_SECONDS
            pool.closes = pool.closes or (now // 21600 + 1) * 21600
            pool.ends_at = pool.closes
            pool.drawn = False
            pool.entries[str(uid)] = weight
            pool.total_pool = sum(pool.entries.values())
            add_wallet_cash(user, -amt)
            await tx.log_economy_ledger(
                guild,
                uid,
                delta=-amt,
                account="wallet",
                reason="lottery_entry",
                balance_after=user.wallet,
                ts=now,
            )
            progress = await tx.get(DailyQuestProgress, guild, uid)
            await record_daily_action(
                tx, user, progress, "game", now=now, rng=self.bot.ledger.random
            )
            await tx.put(progress)
            await tx.put(user)
            await tx.put(pool)
            total = pool.total_pool
            net_pool, _burned = lottery_payout_from_pool(total)
            detail = t(
                lang,
                "game.lottery",
                weight=weight,
                total=net_pool,
                chance=f"{100 * weight / total:.2f}",
                closes=pool.closes,
            )
            prev = (
                t(
                    lang,
                    "game.lottery_prev",
                    winner=pool.last_winner,
                    prize=pool.last_prize,
                )
                if pool.last_winner
                else None
            )
            return amt, detail, prev

        amount, detail, prev = await self.bot.db.mutate(guild, (0, uid), buy)
        details = [detail, prev] if prev else [detail]
        await ComponentV2Factory.send_v2(
            ctx,
            game_card(
                discord.utils.escape_markdown(str(ctx.author.display_name)),
                amount,
                "lottery",
                lang,
                details=details,
                status=t(lang, "game.entry_saved"),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @tasks.loop(seconds=30)
    async def draw_lotteries(self) -> None:
        now = int(self.bot.ledger.clock())
        for data in await self.bot.db.due(LotteryPool, now):
            pool = LotteryPool(**data)
            try:
                if not pool.entries:

                    async def clear_empty(
                        tx: Transaction, pool: LotteryPool = pool
                    ) -> None:
                        live = await tx.get(LotteryPool, pool.guild_id)
                        if not live.entries and live.closes == pool.closes:
                            live.closes = 0
                            live.ends_at = 0
                            await tx.put(live)

                    await self.bot.db.mutate(pool.guild_id, (0,), clear_empty)
                    continue

                winner = int(
                    self.bot.ledger.random.choices(
                        list(pool.entries), weights=list(pool.entries.values()), k=1
                    )[0]
                )

                async def draw(
                    tx: Transaction, pool: LotteryPool = pool, winner: int = winner
                ) -> None:
                    live = await tx.get(LotteryPool, pool.guild_id)
                    if (
                        not live.closes
                        or live.closes != pool.closes
                        or live.entries != pool.entries
                    ):
                        return
                    user = await tx.get(UserEconomy, pool.guild_id, winner)
                    gross_pool = sum(live.entries.values())
                    winner_stake = live.entries.get(str(winner), 0)
                    prize_after_burn, _burned = lottery_payout_from_pool(gross_pool)
                    final_prize, _tax = apply_big_win_wealth_tax(
                        winner_stake, prize_after_burn
                    )
                    live.last_winner, live.last_prize = winner, final_prize
                    if not user.infinite_balance and final_prize > 0:
                        add_wallet_cash(user, final_prize)
                        await tx.log_economy_ledger(
                            pool.guild_id,
                            winner,
                            delta=final_prize,
                            account="wallet",
                            reason="lottery_win",
                            balance_after=user.wallet,
                            ts=now,
                        )
                    live.entries.clear()
                    live.total_pool = 0
                    live.closes = 0
                    live.ends_at = 0
                    live.round_id += 1
                    await tx.put(live)
                    await tx.put(user)

                await self.bot.db.mutate(pool.guild_id, (0, winner), draw)
            except (OperationalError, AutoReconnect):
                raise
            except Exception:
                log.exception("Failed drawing lottery for guild %s", pool.guild_id)

    @draw_lotteries.before_loop
    async def wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Gambling(bot))
