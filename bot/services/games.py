"""Rounds spend virtual MoonCoin from the wallet only with atomic ledger tracking."""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from bot.services.ledger import Ledger

from bot.database.adapter import Transaction
from bot.database.models import DailyQuestProgress, GuildConfig, UserEconomy
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    ensure_not_in_debt,
    is_infinite_keyword,
    parse_wager_amount,
    record_daily_action,
)
from bot.utils.discord_io import Problem

# ---------------------------------------------------------------------------
# 1. Slots (82.64% Analytical RTP; < 0.11% Combined Jackpot Hit Rate)
# ---------------------------------------------------------------------------
SYMBOLS: tuple[str, ...] = ("🍒", "🍋", "🍇", "🔔", "💎", "🌙")
WEIGHTS: tuple[int, ...] = (68, 6, 5, 5, 9, 7)
SLOTS_TRIPLE_CENTI: tuple[int, ...] = (250, 180, 450, 600, 1200, 1200)
SLOTS_MULTIPLIERS: tuple[float, ...] = (2.5, 1.8, 4.5, 6.0, 12.0, 12.0)
SLOTS_RARE_PAIR_SYMBOLS: frozenset[str] = frozenset({"🔔", "💎", "🌙"})
SLOTS_RARE_PAIR_CENTI: int = 60  # 0.60x partial refund only on rare pairs; common pairs pay 0x


def slots_payout(reels: list[str], bet: int) -> int:
    if len(reels) != 3 or any(symbol not in SYMBOLS for symbol in reels):
        raise ValueError("invalid slots reels")
    if reels[0] == reels[1] == reels[2]:
        centi = SLOTS_TRIPLE_CENTI[SYMBOLS.index(reels[0])]
        return (bet * centi) // 100
    for rare_sym in SLOTS_RARE_PAIR_SYMBOLS:
        if reels.count(rare_sym) == 2:
            return (bet * SLOTS_RARE_PAIR_CENTI) // 100
    return 0


# ---------------------------------------------------------------------------
# 2. Coinflip (42% Win Probability * 1.95x Return = 81.90% RTP)
# ---------------------------------------------------------------------------
COINFLIP_WIN_CHANCE_PCT: int = 42
COINFLIP_PAYOUT_CENTI: int = 195


def coinflip_payout(bet: int, won: bool) -> int:
    return (bet * COINFLIP_PAYOUT_CENTI) // 100 if won else 0


def resolve_coinflip(
    rng: random.Random, chosen_side: Literal["heads", "tails"], bet: int
) -> tuple[Literal["heads", "tails"], int]:
    other_side: Literal["heads", "tails"] = (
        "tails" if chosen_side == "heads" else "heads"
    )
    won = rng.randrange(100) < COINFLIP_WIN_CHANCE_PCT
    landed: Literal["heads", "tails"] = chosen_side if won else other_side
    return landed, coinflip_payout(bet, won)


# ---------------------------------------------------------------------------
# 3. Blackjack (6-Deck Shoe, Dealer Hits Soft 17, 1.25x Net BJ, 5% Table Rake)
# ---------------------------------------------------------------------------
BLACKJACK_DECKS: int = 6
BLACKJACK_NATURAL_CENTI: int = 225  # 1.25x net profit (2.25x gross return)
BLACKJACK_RAKE_CENTI: int = 5  # 5% table rake on winning hands


def create_deck(
    rng: random.Random, decks: int = BLACKJACK_DECKS
) -> list[tuple[int, int]]:
    """Build and shuffle a fresh multi-deck (rank, suit) shoe via CSPRNG."""
    deck = [
        (rank, suit)
        for _ in range(max(1, decks))
        for suit in range(4)
        for rank in range(1, 14)
    ]
    rng.shuffle(deck)
    return deck


def hand_value_and_soft(hand: list[int]) -> tuple[int, bool]:
    raw_total = sum(min(card, 10) for card in hand)
    is_soft = 1 in hand and raw_total <= 11
    return (raw_total + 10 if is_soft else raw_total), is_soft


def hand_value(hand: list[int]) -> int:
    return hand_value_and_soft(hand)[0]


def dealer_should_hit(hand: list[int]) -> bool:
    """H17 rule: Dealer hits on any total < 17 AND hits on Soft 17."""
    val, is_soft = hand_value_and_soft(hand)
    return val < 17 or (val == 17 and is_soft)


def blackjack_payout(
    wager: int, outcome: Literal["loss", "push", "win", "natural"]
) -> int:
    if outcome == "loss":
        return 0
    if outcome == "push":
        return wager
    gross = (
        (wager * BLACKJACK_NATURAL_CENTI) // 100
        if outcome == "natural"
        else 2 * wager
    )
    return (gross * (100 - BLACKJACK_RAKE_CENTI)) // 100


def resolve_blackjack_hands(
    wager: int, player_total: int, dealer_total: int
) -> int:
    """Resolve non-natural Blackjack totals: 5% win rake, dealer wins <=17 ties, 18..21 pushes."""
    if player_total > 21:
        return 0
    if dealer_total > 21 or player_total > dealer_total:
        return blackjack_payout(wager, "win")
    if player_total == dealer_total:
        return 0 if player_total <= 17 else blackjack_payout(wager, "push")
    return 0


# ---------------------------------------------------------------------------
# 4. Mines 3x3 (9 Tiles, 1..8 Mines, 0.86 Factor = 86% RTP, Capped at 25.00x)
# ---------------------------------------------------------------------------
MINES_TOTAL_TILES: int = 9
MINES_MAX_COUNT: int = 8
MINES_RTP_CENTI: int = 86
MINES_MAX_MULTIPLIER: float = 25.0
MINES_MAX_CENTI: int = 2500


def mines_multiplier_centi(mines: int, safe: int) -> int:
    if not 1 <= mines <= MINES_MAX_COUNT or safe < 0 or safe > MINES_TOTAL_TILES - mines:
        raise ValueError("invalid 3x3 mines parameters")
    if safe == 0:
        return 0
    raw_centi = (
        MINES_RTP_CENTI * math.comb(MINES_TOTAL_TILES, safe)
    ) // math.comb(MINES_TOTAL_TILES - mines, safe)
    return min(MINES_MAX_CENTI, raw_centi)


def mines_multiplier(mines: int, safe: int) -> float:
    return mines_multiplier_centi(mines, safe) / 100.0


def mines_payout(bet: int, mines: int, safe: int) -> int:
    if not 1 <= mines <= MINES_MAX_COUNT or safe < 0 or safe > MINES_TOTAL_TILES - mines:
        raise ValueError("invalid 3x3 mines parameters")
    if safe == 0:
        return 0
    return (bet * mines_multiplier_centi(mines, safe)) // 100


# ---------------------------------------------------------------------------
# 5. HighLow (Hint 15..85, Hidden 1..100, Dynamic 0.84 / win_prob = 84% RTP)
# ---------------------------------------------------------------------------
HIGHLOW_HINT_MIN: int = 15
HIGHLOW_HINT_MAX: int = 85
HIGHLOW_EQUAL_MULTIPLIER: float = 8.0


def highlow_multiplier(hint: int, choice: str) -> float:
    if choice == "equal":
        return HIGHLOW_EQUAL_MULTIPLIER
    if choice == "up":
        win_prob = max(0.01, (100 - hint) / 100.0)
    elif choice == "down":
        win_prob = max(0.01, (hint - 1) / 100.0)
    else:
        raise ValueError("invalid highlow choice")
    return min(2.4, max(1.15, round(0.84 / win_prob, 2)))


def highlow_payout(bet: int, hint: int, hidden: int, choice: str) -> int:
    if choice not in {"up", "down", "equal"}:
        raise ValueError("invalid highlow choice")
    answer = "up" if hidden > hint else "down" if hidden < hint else "equal"
    if choice != answer:
        return 0
    mult_centi = round(highlow_multiplier(hint, choice) * 100)
    return (bet * mult_centi) // 100


# ---------------------------------------------------------------------------
# 6. Snail Race & Lottery (15% Track/Pool Burn = 85% RTP) + 5% Big-Win Tax
# ---------------------------------------------------------------------------
SNAIL_TRACK_RETURN_CENTI: int = 85
LOTTERY_POOL_RETURN_CENTI: int = 85


def snail_race_payout(bet: int, won: bool, num_snails: int = 4) -> int:
    if not won:
        return 0
    return (bet * max(2, num_snails) * SNAIL_TRACK_RETURN_CENTI) // 100


def lottery_payout_from_pool(total_pool: int) -> tuple[int, int]:
    gross = max(0, int(total_pool))
    prize = (gross * LOTTERY_POOL_RETURN_CENTI) // 100
    return prize, gross - prize


def apply_big_win_wealth_tax(wager: int, gross_payout: int) -> tuple[int, int]:
    """Burn 5% Big-Win Wealth Tax on net winnings exceeding 500,000 MoonCoin."""
    payout = max(0, int(gross_payout))
    base_wager = max(0, int(wager))
    net_profit = payout - base_wager
    if net_profit <= ECON.BIG_WIN_TAX_THRESHOLD:
        return payout, 0
    taxable_excess = net_profit - ECON.BIG_WIN_TAX_THRESHOLD
    tax = max(1, (taxable_excess * ECON.BIG_WIN_TAX_BPS) // 10_000)
    return max(0, payout - tax), tax


# ---------------------------------------------------------------------------
# 7. Rock-Paper-Scissors (Kéo Búa Bao — Max Bet 1,000,000,000 MC)
# ---------------------------------------------------------------------------
RpsChoice = Literal["rock", "paper", "scissors"]
RPS_CHOICES: tuple[RpsChoice, ...] = ("rock", "paper", "scissors")
RPS_WIN_PAYOUT_CENTI: int = 195
_RPS_BEATS: dict[RpsChoice, RpsChoice] = {
    "rock": "scissors",
    "paper": "rock",
    "scissors": "paper",
}
_RPS_ALIASES: dict[str, RpsChoice] = {
    "rock": "rock",
    "r": "rock",
    "bua": "rock",
    "búa": "rock",
    "b": "rock",
    "da": "rock",
    "đá": "rock",
    "✊": "rock",
    "🪨": "rock",
    "paper": "paper",
    "p": "paper",
    "bao": "paper",
    "giay": "paper",
    "giấy": "paper",
    "✋": "paper",
    "📄": "paper",
    "scissors": "scissors",
    "scissor": "scissors",
    "s": "scissors",
    "keo": "scissors",
    "kéo": "scissors",
    "k": "scissors",
    "✌️": "scissors",
    "✌": "scissors",
    "✂️": "scissors",
    "✂": "scissors",
}


def parse_rps_choice(raw: str | None) -> RpsChoice | None:
    if raw is None:
        return None
    token = raw.strip().lower()
    if not token:
        return None
    return _RPS_ALIASES.get(token)


def rps_payout(bet: int, outcome: Literal["win", "tie", "loss"]) -> int:
    if outcome == "win":
        return (bet * RPS_WIN_PAYOUT_CENTI) // 100
    if outcome == "tie":
        return bet
    return 0


def resolve_rps(
    rng: random.Random,
    player_choice: RpsChoice,
    bet: int,
) -> tuple[RpsChoice, Literal["win", "tie", "loss"], int]:
    if player_choice not in _RPS_BEATS:
        raise ValueError("invalid rps choice")
    bot_choice: RpsChoice = rng.choice(RPS_CHOICES)
    if player_choice == bot_choice:
        outcome: Literal["win", "tie", "loss"] = "tie"
    elif _RPS_BEATS[player_choice] == bot_choice:
        outcome = "win"
    else:
        outcome = "loss"
    return bot_choice, outcome, rps_payout(bet, outcome)


def resolve_rps_pvp(
    move_a: RpsChoice,
    move_b: RpsChoice,
) -> Literal["a", "b", "tie"]:
    if move_a not in _RPS_BEATS or move_b not in _RPS_BEATS:
        raise ValueError("invalid rps choice")
    if move_a == move_b:
        return "tie"
    return "a" if _RPS_BEATS[move_a] == move_b else "b"


@dataclass
class PvpRound:
    guild: int
    player_a: int
    player_b: int
    wager: int
    token: str
    kind: str = "rps"


@dataclass
class Round:
    guild: int
    user: int
    wager: int
    token: str
    kind: str = "arcade"
    max_entry: int = ECON.MAX_ARCADE_ENTRY


class Games:
    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.active_game_users: set[int] = set()
        self.user_locks: WeakValueDictionary[int, asyncio.Lock] = (
            WeakValueDictionary()
        )

    def user_lock(self, user: int) -> asyncio.Lock:
        lock = self.user_locks.get(user)
        if lock is None:
            lock = self.user_locks[user] = asyncio.Lock()
        return lock

    async def resolve_guild_max_bet(
        self, guild: int, fallback: int = ECON.MAX_ARCADE_ENTRY
    ) -> int:
        cfg = await self.ledger.repo.config(guild)
        raw = getattr(cfg, "gambling_max_bet", fallback)
        return max(ECON.MIN_ARCADE_ENTRY, int(raw)) if raw else fallback

    async def begin(
        self,
        guild: int,
        user: int,
        raw: str | int,
        *,
        min_entry: int = ECON.MIN_ARCADE_ENTRY,
        max_entry: int | None = None,
        kind: str = "arcade",
    ) -> Round:
        async with self.user_lock(user):
            if user in self.active_game_users:
                raise Problem.from_key("owo.busy")
            self.active_game_users.add(user)
            token = uuid4().hex
            now = int(self.ledger.clock())

            async def debit(tx: Transaction) -> tuple[int, int]:
                cfg = await tx.get(GuildConfig, guild)
                effective_max = (
                    max_entry
                    if max_entry is not None
                    else max(min_entry, int(cfg.gambling_max_bet))
                )
                account = await tx.get(UserEconomy, guild, user)
                ensure_not_in_debt(account)
                if is_infinite_keyword(raw):
                    bet_key = (
                        "owo.coinflip_bet"
                        if kind == "coinflip"
                        else "owo.rps_bet"
                        if kind == "rps"
                        else "owo.bet"
                    )
                    raise Problem.from_key(bet_key)
                effective_wallet = (
                    effective_max if account.infinite_balance else account.wallet
                )
                try:
                    amount = parse_wager_amount(
                        raw,
                        effective_wallet,
                        min_entry=min_entry,
                        max_entry=effective_max,
                    )
                except ValueError as exc:
                    bet_key = (
                        "owo.coinflip_bet"
                        if kind == "coinflip"
                        else "owo.rps_bet"
                        if kind == "rps"
                        else "owo.bet"
                    )
                    raise Problem.from_key(bet_key) from exc
                if now < account.timers.get("next_game", 0):
                    raise Problem.from_key(
                        "owo.wait", ready=account.timers["next_game"]
                    )
                account.timers["next_game"] = now + ECON.GAMBLING_COOLDOWN_SECONDS
                account.game_token = token
                if not account.infinite_balance:
                    add_wallet_cash(account, -amount)
                    await tx.log_economy_ledger(
                        guild,
                        user,
                        delta=-amount,
                        account="wallet",
                        reason=f"arcade_entry:{kind}",
                        balance_after=account.wallet,
                        ts=now,
                    )
                await tx.put(account)
                return amount, effective_max

            try:
                bet, resolved_max = await self.ledger.repo.mutate(
                    guild, (0, user), debit
                )
            except BaseException:
                self.active_game_users.discard(user)
                raise
            return Round(
                guild, user, bet, token, kind=kind, max_entry=resolved_max
            )

    async def double(self, game: Round) -> None:
        async with self.user_lock(game.user):
            now = int(self.ledger.clock())

            async def debit(tx: Transaction) -> None:
                account = await tx.get(UserEconomy, game.guild, game.user)
                ensure_not_in_debt(account)
                if (
                    account.game_token != game.token
                    or (
                        not account.infinite_balance
                        and game.wager > account.wallet
                    )
                    or game.wager * 2 > game.max_entry
                ):
                    raise Problem.from_key("owo.bet")
                if not account.infinite_balance:
                    add_wallet_cash(account, -game.wager)
                    await tx.log_economy_ledger(
                        game.guild,
                        game.user,
                        delta=-game.wager,
                        account="wallet",
                        reason=f"arcade_double:{game.kind}",
                        balance_after=account.wallet,
                        ts=now,
                    )
                await tx.put(account)

            await self.ledger.repo.mutate(game.guild, (game.user,), debit)
            game.wager *= 2

    async def finish(self, game: Round, credit: int, *, played: bool = True) -> int:
        async with self.user_lock(game.user):
            now = self.ledger.clock()
            raw_payout = max(0, int(credit))
            final_payout, _tax = (
                apply_big_win_wealth_tax(game.wager, raw_payout)
                if played
                else (raw_payout, 0)
            )

            async def settle(tx: Transaction) -> bool:
                account = await tx.get(UserEconomy, game.guild, game.user)
                if account.game_token != game.token:
                    return False
                account.game_token = ""
                if final_payout > 0 and not account.infinite_balance:
                    add_wallet_cash(account, final_payout)
                    await tx.log_economy_ledger(
                        game.guild,
                        game.user,
                        delta=final_payout,
                        account="wallet",
                        reason=(
                            f"arcade_payout:{game.kind}"
                            if played
                            else f"arcade_refund:{game.kind}"
                        ),
                        balance_after=account.wallet,
                        ts=now,
                    )
                if played:
                    progress = await tx.get(DailyQuestProgress, game.guild, game.user)
                    await record_daily_action(
                        tx,
                        account,
                        progress,
                        "game",
                        now=now,
                        rng=self.ledger.random,
                    )
                    await tx.put(progress)
                await tx.put(account)
                return True

            if await self.ledger.repo.mutate(game.guild, (game.user,), settle):
                self.active_game_users.discard(game.user)
            return final_payout

    async def preview_wager(
        self,
        guild: int,
        user: int,
        raw: str | int,
        *,
        min_entry: int = ECON.MIN_ARCADE_ENTRY,
        max_entry: int = ECON.RPS_MAX_ENTRY,
        kind: str = "rps",
    ) -> int:
        if user in self.active_game_users:
            raise Problem.from_key("owo.busy")
        account = await self.ledger.repo.get(UserEconomy, guild, user)
        ensure_not_in_debt(account)
        bet_key = "owo.rps_bet" if kind == "rps" else "owo.bet"
        if is_infinite_keyword(raw):
            raise Problem.from_key(bet_key)
        effective_wallet = max_entry if account.infinite_balance else account.wallet
        try:
            return parse_wager_amount(
                raw,
                effective_wallet,
                min_entry=min_entry,
                max_entry=max_entry,
            )
        except ValueError as exc:
            raise Problem.from_key(bet_key) from exc

    async def begin_pvp(
        self,
        guild: int,
        player_a: int,
        player_b: int,
        wager: int,
        *,
        min_entry: int = ECON.MIN_ARCADE_ENTRY,
        max_entry: int = ECON.RPS_MAX_ENTRY,
        kind: str = "rps",
    ) -> PvpRound:
        if player_a == player_b:
            raise Problem.from_key("owo.rps_self")
        if not min_entry <= wager <= max_entry:
            raise Problem.from_key("owo.rps_bet" if kind == "rps" else "owo.bet")
        first, second = sorted((player_a, player_b))
        async with self.user_lock(first), self.user_lock(second):
            if player_a in self.active_game_users or player_b in self.active_game_users:
                raise Problem.from_key("owo.pvp_busy")
            self.active_game_users.add(player_a)
            self.active_game_users.add(player_b)
            token = uuid4().hex
            now = int(self.ledger.clock())

            async def debit_both(tx: Transaction) -> None:
                acc_a = await tx.get(UserEconomy, guild, player_a)
                acc_b = await tx.get(UserEconomy, guild, player_b)
                ensure_not_in_debt(acc_a)
                ensure_not_in_debt(acc_b)
                if not acc_a.infinite_balance and acc_a.wallet < wager:
                    raise Problem.from_key("owo.pvp_no_funds", user_id=player_a, wager=wager)
                if not acc_b.infinite_balance and acc_b.wallet < wager:
                    raise Problem.from_key("owo.pvp_no_funds", user_id=player_b, wager=wager)
                acc_a.game_token = token
                acc_b.game_token = token
                if not acc_a.infinite_balance:
                    add_wallet_cash(acc_a, -wager)
                    await tx.log_economy_ledger(
                        guild,
                        player_a,
                        delta=-wager,
                        account="wallet",
                        reason=f"pvp_entry:{kind}",
                        balance_after=acc_a.wallet,
                        ts=now,
                    )
                if not acc_b.infinite_balance:
                    add_wallet_cash(acc_b, -wager)
                    await tx.log_economy_ledger(
                        guild,
                        player_b,
                        delta=-wager,
                        account="wallet",
                        reason=f"pvp_entry:{kind}",
                        balance_after=acc_b.wallet,
                        ts=now,
                    )
                await tx.put(acc_a)
                await tx.put(acc_b)

            try:
                await self.ledger.repo.mutate(guild, (first, second), debit_both)
            except BaseException:
                self.active_game_users.discard(player_a)
                self.active_game_users.discard(player_b)
                raise
            return PvpRound(
                guild=guild,
                player_a=player_a,
                player_b=player_b,
                wager=wager,
                token=token,
                kind=kind,
            )

    async def finish_pvp(
        self,
        match: PvpRound,
        winner_id: int | None,
        *,
        played: bool = True,
    ) -> int:
        first, second = sorted((match.player_a, match.player_b))
        async with self.user_lock(first), self.user_lock(second):
            now = int(self.ledger.clock())
            if winner_id is None:
                payout_a = match.wager
                payout_b = match.wager
                reported_payout = match.wager
            else:
                gross = match.wager * 2
                final_win, _tax = (
                    apply_big_win_wealth_tax(match.wager, gross)
                    if played
                    else (gross, 0)
                )
                payout_a = final_win if winner_id == match.player_a else 0
                payout_b = final_win if winner_id == match.player_b else 0
                reported_payout = final_win

            async def settle_both(tx: Transaction) -> bool:
                acc_a = await tx.get(UserEconomy, match.guild, match.player_a)
                acc_b = await tx.get(UserEconomy, match.guild, match.player_b)
                if acc_a.game_token != match.token or acc_b.game_token != match.token:
                    return False
                acc_a.game_token = ""
                acc_b.game_token = ""
                reason = (
                    f"pvp_payout:{match.kind}"
                    if played and winner_id is not None
                    else f"pvp_refund:{match.kind}"
                )
                for uid, acc, credit in (
                    (match.player_a, acc_a, payout_a),
                    (match.player_b, acc_b, payout_b),
                ):
                    if credit > 0 and not acc.infinite_balance:
                        add_wallet_cash(acc, credit)
                        await tx.log_economy_ledger(
                            match.guild,
                            uid,
                            delta=credit,
                            account="wallet",
                            reason=reason,
                            balance_after=acc.wallet,
                            ts=now,
                        )
                    if played:
                        progress = await tx.get(DailyQuestProgress, match.guild, uid)
                        await record_daily_action(
                            tx,
                            acc,
                            progress,
                            "game",
                            now=now,
                            rng=self.ledger.random,
                        )
                        await tx.put(progress)
                    await tx.put(acc)
                return True

            if await self.ledger.repo.mutate(match.guild, (first, second), settle_both):
                self.active_game_users.discard(match.player_a)
                self.active_game_users.discard(match.player_b)
            return reported_payout


def draw_card(rng: random.Random) -> int:
    return rng.randint(1, 13)
