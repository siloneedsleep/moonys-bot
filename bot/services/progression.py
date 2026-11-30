"""MoonCoin amounts, profile progression and UTC+7 activity helpers."""

from __future__ import annotations

import random

from bot.database.models import UserEconomy
from bot.economy.config import (
    ECON,
    vn_day_bounds,
    xp_needed_for_level,
)
from bot.economy.engine import (
    QUEST_POOL,
    add_wallet_cash,
    checked_amount,
    parse_amount,
    parse_wager_amount,
    refresh_give_quota,
    validate_and_apply_give,
)

__all__ = [
    "MAX_BET",
    "MAX_ENTRY",
    "MIN_BET",
    "MIN_ENTRY",
    "QUESTS",
    "checked_amount",
    "gain",
    "parse_amount",
    "parse_bet_amount",
    "period",
    "record_event",
    "refresh",
    "transfer",
]

MIN_BET = ECON.MIN_ARCADE_ENTRY
MAX_BET = ECON.MAX_ARCADE_ENTRY
MIN_ENTRY = MIN_BET
MAX_ENTRY = MAX_BET
QUESTS = {k: v.target for k, v in QUEST_POOL.items()} | {
    "work": 1,
    "luck": 1,
    "daily": 1,
}


def parse_bet_amount(
    raw: str | int,
    wallet: int,
    bank: int = 0,
    *,
    bank_bet: bool = False,
    min_entry: int = MIN_BET,
    max_entry: int = MAX_BET,
) -> int:
    return parse_wager_amount(
        raw,
        wallet,
        bank=bank,
        bank_bet=bank_bet,
        min_entry=min_entry,
        max_entry=max_entry,
    )


def period(now: float) -> tuple[str, int]:
    return vn_day_bounds(now)


def refresh(user: UserEconomy, now: float) -> None:
    day, _ = vn_day_bounds(now)
    refresh_give_quota(user, day)
    if user.quest_date != day or len(user.quests) != 3:
        user.quest_date = day
        seed = f"{user.guild_id}:{user.id}:{day}"
        user.quests = random.Random(seed).sample(
            ["hunt", "cookie", "open_box", "battle"], 3
        )
        user.activity = {}
        user.quest_claims = []


def gain(user: UserEconomy, xp: int) -> list[int]:
    """Pure in-memory XP progression helper along the quadratic curve."""
    gained_levels: list[int] = []
    user.xp = max(0, user.xp + max(0, int(xp)))
    while user.xp >= xp_needed_for_level(user.level):
        user.xp -= xp_needed_for_level(user.level)
        user.level += 1
        gained_levels.append(user.level)
    return gained_levels


def record_event(user: UserEconomy, action: str, now: float, xp: int = 0) -> None:
    refresh(user, now)
    user.activity[action] = user.activity.get(action, 0) + 1
    target = QUESTS.get(action)
    if (
        target is not None
        and action in user.quests
        and user.activity[action] >= target
        and action not in user.quest_claims
    ):
        user.quest_claims.append(action)
        spec = QUEST_POOL.get(action)
        if spec is not None:
            add_wallet_cash(user, spec.reward_coins)
            xp += spec.reward_xp
    if xp > 0:
        gain(user, xp)


def transfer(
    sender: UserEconomy,
    receiver: UserEconomy,
    raw: str | int,
    exempt: bool,
    now: float,
    receiver_exempt: bool | None = None,
) -> int:
    return validate_and_apply_give(
        sender,
        receiver,
        raw,
        sender_exempt=exempt,
        receiver_exempt=receiver_exempt,
        now=now,
    )
