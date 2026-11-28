"""MoonCoin amounts, profile progression and UTC+7 activity counters."""

from __future__ import annotations

import math
import random
import re
from datetime import datetime, timedelta, timezone

from bot.database.models import UserEconomy
from bot.utils.discord_io import Problem

MIN_BET = 50
MAX_BET = 250_000
MIN_ENTRY = MIN_BET
MAX_ENTRY = MAX_BET
LOCAL = timezone(timedelta(hours=7))
AMOUNT = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]+))?([km]?)")
QUESTS = {"hunt": 3, "work": 1, "game": 2, "cookie": 1, "luck": 1, "battle": 2, "daily": 1}


def parse_amount(raw: str, max_value: int | None = None) -> int:
    if max_value is not None and max_value < 0:
        raise ValueError("negative amount limit")
    token = str(raw).strip().lower()
    if token in {"all", "max", "half"} and max_value is not None:
        return max_value // 2 if token == "half" else max_value
    match = AMOUNT.fullmatch(token) if len(token) <= 32 else None
    if not match:
        raise ValueError("invalid amount")
    digits, fraction, suffix = match.groups()
    places = {"": 0, "k": 3, "m": 6}[suffix]
    fraction = (fraction or "").rstrip("0")
    if len(fraction) > places:
        raise ValueError("fractional MoonCoin")
    value = int(digits.replace(",", "") + fraction.ljust(places, "0"))
    if value > (2**63 - 1 if max_value is None else max_value):
        raise ValueError("exceeds available amount")
    return value


def parse_bet_amount(
    raw: str, wallet: int, bank: int = 0, *, bank_bet: bool = False
) -> int:
    token = str(raw).strip().lower()
    available = min(wallet, MAX_BET) if token in {"all", "max"} else wallet
    amount = parse_amount(token, available)
    if bank_bet or not MIN_BET <= amount <= MAX_BET:
        raise ValueError("invalid wallet wager")
    return amount


def checked_amount(raw: str, available: int, *, zero: bool = False) -> int:
    try:
        amount = parse_amount(raw, available)
    except ValueError as exc:
        raise Problem.from_key("owo.amount") from exc
    if amount == 0 and not zero:
        raise Problem.from_key("owo.amount")
    return amount


def period(now: float) -> tuple[str, int]:
    local = datetime.fromtimestamp(now, LOCAL)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=1
    )
    return local.date().isoformat(), int(midnight.timestamp())


def refresh(user: UserEconomy, now: float) -> None:
    day, _ = period(now)
    if user.daily_limit_date != day:
        user.daily_limit_date = day
        user.daily_given_amount = user.daily_received_amount = 0
    if user.quest_date != day:
        user.quest_date = day
        seed = f"{user.guild_id}/{user.id}/{day}"
        user.quests = random.Random(seed).sample(["cookie", "hunt", "luck", "work"], 3)
        user.activity = {}
        user.quest_claims = []


def gain(user: UserEconomy, xp: int) -> None:
    user.xp = max(0, user.xp + xp)
    user.level = max(1, math.isqrt(user.xp // 100))


def record_event(user: UserEconomy, action: str, now: float, xp: int = 5) -> None:
    refresh(user, now)
    user.activity[action] = user.activity.get(action, 0) + 1
    if (
        action in user.quests
        and user.activity[action] >= QUESTS[action]
        and action not in user.quest_claims
    ):
        user.quest_claims.append(action)
        user.balance += 120
        xp += 30
    gain(user, xp)


def transfer(
    sender: UserEconomy, receiver: UserEconomy, raw: str, exempt: bool, now: float,
    receiver_exempt: bool | None = None,
) -> int:
    if sender.id == receiver.id:
        raise Problem.from_key("economy.err.choose_other")
    amount = checked_amount(raw, sender.balance)
    for account in (sender, receiver):
        refresh(account, now)
    if receiver_exempt is None:
        receiver_exempt = exempt
    for account, used, is_exempt in (
            (sender, sender.daily_given_amount, exempt),
            (receiver, receiver.daily_received_amount, receiver_exempt),
        ):
        if not is_exempt:
            remaining = max(0, account.level * 25_000 - used)
            if amount > remaining:
                raise Problem.from_key(
                    "owo.quota", remaining=remaining, reset=period(now)[1]
                )
    if not exempt:
        sender.daily_given_amount += amount
    if not receiver_exempt:
        receiver.daily_received_amount += amount
    sender.balance -= amount
    receiver.balance += amount
    return amount
