"""Rounds spend virtual MoonCoin from the wallet only with atomic ledger tracking."""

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

from bot.database.adapter import Transaction
from bot.database.models import DailyQuestProgress, UserEconomy
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    ensure_not_in_debt,
    is_infinite_keyword,
    parse_wager_amount,
    record_daily_action,
)
from bot.utils.discord_io import Problem

SYMBOLS = ("🍒", "🍋", "🍇", "🔔", "💎", "🌙")
WEIGHTS = (35, 25, 18, 12, 7, 3)
SLOTS_MULTIPLIERS = (1, 2, 3, 4, 4, 10)


def slots_payout(reels: list[str], bet: int) -> int:
    if len(reels) != 3 or any(symbol not in SYMBOLS for symbol in reels):
        raise ValueError("invalid slots reels")
    count = len(set(reels))
    if count == 1:
        return bet * SLOTS_MULTIPLIERS[SYMBOLS.index(reels[0])]
    return bet if count == 2 else 0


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
    kind: str = "arcade"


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

    async def begin(
        self,
        guild: int,
        user: int,
        raw: str | int,
        *,
        min_entry: int = ECON.MIN_ARCADE_ENTRY,
        max_entry: int = ECON.MAX_ARCADE_ENTRY,
        kind: str = "arcade",
    ) -> Round:
        async with self.user_lock(user):
            if user in self.active_game_users:
                raise Problem.from_key("owo.busy")
            self.active_game_users.add(user)
            token = uuid4().hex
            now = int(self.ledger.clock())

            async def debit(tx: Transaction) -> int:
                account = await tx.get(UserEconomy, guild, user)
                ensure_not_in_debt(account)
                if is_infinite_keyword(raw):
                    bet_key = (
                        "owo.coinflip_bet"
                        if min_entry == ECON.COINFLIP_MIN_ENTRY
                        else "owo.bet"
                    )
                    raise Problem.from_key(bet_key)
                effective_wallet = (
                    max_entry if account.infinite_balance else account.wallet
                )
                try:
                    amount = parse_wager_amount(
                        raw,
                        effective_wallet,
                        min_entry=min_entry,
                        max_entry=max_entry,
                    )
                except ValueError as exc:
                    bet_key = (
                        "owo.coinflip_bet"
                        if min_entry == ECON.COINFLIP_MIN_ENTRY
                        else "owo.bet"
                    )
                    raise Problem.from_key(bet_key) from exc
                if now < account.timers.get("next_game", 0):
                    raise Problem.from_key(
                        "owo.wait", ready=account.timers["next_game"]
                    )
                account.timers["next_game"] = now + 5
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
                return amount

            try:
                bet = await self.ledger.repo.mutate(guild, (user,), debit)
            except BaseException:
                self.active_game_users.discard(user)
                raise
            return Round(guild, user, bet, token, kind=kind)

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
                    or game.wager * 2 > ECON.MAX_ARCADE_ENTRY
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

    async def finish(self, game: Round, credit: int, *, played: bool = True) -> None:
        async with self.user_lock(game.user):
            now = self.ledger.clock()

            async def settle(tx: Transaction) -> bool:
                account = await tx.get(UserEconomy, game.guild, game.user)
                if account.game_token != game.token:
                    return False
                account.game_token = ""
                payout = max(0, int(credit))
                if payout > 0 and not account.infinite_balance:
                    add_wallet_cash(account, payout)
                    await tx.log_economy_ledger(
                        game.guild,
                        game.user,
                        delta=payout,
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


def draw_card(rng: random.Random) -> int:
    return rng.randint(1, 13)
