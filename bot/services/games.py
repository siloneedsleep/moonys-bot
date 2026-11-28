"""Rounds spend fictional MoonCoin from the wallet only."""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from bot.services.ledger import Ledger

from bot.database.models import UserEconomy
from bot.services.accounts import accounts
from bot.services.progression import MAX_ENTRY, parse_bet_amount, record_event
from bot.utils.discord_io import Problem

SYMBOLS = ("🍒", "🍋", "🍇", "🔔", "💎", "🌙")
WEIGHTS = (35, 25, 18, 12, 7, 3)
SLOTS_MULTIPLIERS = (3, 4, 5, 6, 8, 10)


def slots_payout(reels: list[str], bet: int) -> int:
    if len(reels) != 3 or any(symbol not in SYMBOLS for symbol in reels):
        raise ValueError("invalid slots reels")
    count = len(set(reels))
    if count == 1:
        return bet * SLOTS_MULTIPLIERS[SYMBOLS.index(reels[0])]
    return bet * 3 // 2 if count == 2 else 0


def create_deck(rng: random.Random) -> list[tuple[int, int]]:
    """Build and shuffle a standard 52-card (rank, suit) deck."""
    deck = [(rank, suit) for suit in range(4) for rank in range(1, 14)]
    rng.shuffle(deck)
    return deck


def hand_value(hand: list[int]) -> int:
    total = sum(min(card, 10) for card in hand)
    return total + 10 if 1 in hand and total <= 11 else total


def mines_payout(bet: int, mines: int, safe: int) -> int:
    if safe <= 0:
        return 0
    if not 1 <= mines <= 15 or safe > 16 - mines:
        raise ValueError("invalid mines parameters")
    return bet * math.comb(16, safe) * 95 // (100 * math.comb(16 - mines, safe))


def highlow_payout(bet: int, hint: int, hidden: int, choice: str) -> int:
    answer = "up" if hidden > hint else "down" if hidden < hint else "equal"
    return (5 * bet if answer == "equal" else 18 * bet // 10) if choice == answer else 0


@dataclass
class Round:
    guild: int
    user: int
    wager: int
    token: str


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

    async def begin(self, guild: int, user: int, raw: str) -> Round:
        async with self.user_lock(user):
            if user in self.active_game_users:
                raise Problem.from_key("owo.busy")
            self.active_game_users.add(user)
            token = uuid4().hex

            def debit(account: UserEconomy) -> int:
                try:
                    amount = parse_bet_amount(raw, account.balance)
                except ValueError as exc:
                    raise Problem.from_key("owo.bet") from exc
                now = int(self.ledger.clock())
                if now < account.timers.get("next_game", 0):
                    raise Problem.from_key("owo.wait", ready=account.timers["next_game"])
                account.timers["next_game"] = now + 5
                account.balance -= amount
                account.game_token = token
                return amount

            try:
                bet = await accounts(self.ledger.repo, guild, (user,), debit)
            except BaseException:
                self.active_game_users.discard(user)
                raise
            return Round(guild, user, bet, token)

    async def double(self, game: Round) -> None:
        async with self.user_lock(game.user):

            def debit(account: UserEconomy) -> None:
                if (
                    account.game_token != game.token
                    or game.wager > account.balance
                    or game.wager * 2 > MAX_ENTRY
                ):
                    raise Problem.from_key("owo.bet")
                account.balance -= game.wager

            await accounts(self.ledger.repo, game.guild, (game.user,), debit)
            game.wager *= 2

    async def finish(self, game: Round, credit: int, *, played: bool = True) -> None:
        async with self.user_lock(game.user):

            def settle(account: UserEconomy) -> bool:
                if account.game_token != game.token:
                    return False
                account.game_token = ""
                account.balance += credit
                if played:
                    record_event(account, "game", self.ledger.clock())
                return True

            if await accounts(self.ledger.repo, game.guild, (game.user,), settle):
                self.active_game_users.discard(game.user)


def draw_card(rng: random.Random) -> int:
    return rng.randint(1, 13)
