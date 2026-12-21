"""Centralized OwO-standard Economy constants, curves, and UTC+7 helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    VN_TZ: tzinfo = ZoneInfo("Asia/Ho_Chi_Minh")
except ZoneInfoNotFoundError:
    VN_TZ = timezone(timedelta(hours=7), name="Asia/Ho_Chi_Minh")


@dataclass(frozen=True)
class EconomyConstants:
    # Hard [SRC] / [WIKI] rules
    LEVEL_REWARD_PER_LEVEL: int = 5_000
    XP_MIN: int = 10
    XP_MAX: int = 15
    XP_COOLDOWN_SECONDS: int = 60
    DAILY_XP_CAP: int = 3_600
    FIRST_MESSAGE_XP: int = 500
    DAILY_XP: int = 100
    SAY_TRIGGER_COOLDOWN_SECONDS: int = 10
    SAY_TRIGGER_REWARD: int = 2
    BOOSTER_DAILY_MULTIPLIER: int = 2
    MANUAL_HUNT_COST: int = 5
    HUNT_COOLDOWN_SECONDS: int = 5
    BATTLE_COOLDOWN_SECONDS: int = 15
    PRAY_CURSE_COOLDOWN_SECONDS: int = 300
    LOOTBOX_DROP_CHANCE: float = 0.05
    LOOTBOX_DAILY_CAP: int = 3
    WEAPON_CRATE_DROP_CHANCE: float = 0.05
    WEAPON_CRATE_DAILY_CAP: int = 3
    CHECKLIST_REWARD_COINS: int = 1_000
    COINFLIP_MIN_ENTRY: int = 50
    COINFLIP_MAX_ENTRY: int = 100_000
    LOTTERY_MAX_ENTRY: int = 100_000
    LOTTERY_INTERVAL_HOURS: int = 6
    GAMBLING_COOLDOWN_SECONDS: int = 5
    BIG_WIN_TAX_THRESHOLD: int = 500_000
    BIG_WIN_TAX_BPS: int = 500
    HUNTBOT_COST_BASE: int = 10
    HUNTBOT_COST_MIN: int = 5
    HUNTBOT_EFFICIENCY_BASE_RATE: int = 25
    HUNTBOT_EFFICIENCY_MAX_LV: int = 215
    HUNTBOT_EFFICIENCY_MAX_RATE: int = 240
    HUNTBOT_DURATION_BASE_HOURS: float = 0.5
    HUNTBOT_DURATION_MAX_LV: int = 235
    HUNTBOT_DURATION_MAX_HOURS: int = 24
    HUNTBOT_COST_MAX_LV: int = 5
    HUNTBOT_GAIN_MAX_LV: int = 200
    HUNTBOT_GAIN_MAX_PER_HOUR: int = 5_000
    HUNTBOT_EXP_MAX_LV: int = 200
    HUNTBOT_RADAR_MAX_LV: int = 999

    # Centralized [CONFIG] defaults
    DAILY_BASE: int = 500
    DAILY_STREAK_STEP: int = 100
    DAILY_STREAK_CAP: int = 30
    MARRIAGE_DAILY_BONUS: int = 500
    GIVE_LIMIT_PER_LEVEL: int = 25_000
    GIVE_MIN_DAILY_LIMIT: int = 50_000
    MIN_ARCADE_ENTRY: int = 50
    MAX_ARCADE_ENTRY: int = 100_000
    RPS_MAX_ENTRY: int = 1_000_000_000


ECON = EconomyConstants()

HUNTBOT_TRAITS: tuple[str, ...] = (
    "efficiency",
    "duration",
    "cost",
    "gain",
    "experience",
    "radar",
)

HUNTBOT_MAX_LEVELS: dict[str, int] = {
    "efficiency": ECON.HUNTBOT_EFFICIENCY_MAX_LV,
    "duration": ECON.HUNTBOT_DURATION_MAX_LV,
    "cost": ECON.HUNTBOT_COST_MAX_LV,
    "gain": ECON.HUNTBOT_GAIN_MAX_LV,
    "experience": ECON.HUNTBOT_EXP_MAX_LV,
    "radar": ECON.HUNTBOT_RADAR_MAX_LV,
}


def xp_needed_for_level(level: int) -> int:
    lv = max(1, int(level))
    return 5 * (lv * lv) + 50 * lv + 100


def total_xp_for_level(level: int) -> int:
    """Cumulative XP required to reach *level* starting from level 1 (0 XP)."""
    lv = max(1, int(level))
    n = lv - 1
    if n <= 0:
        return 0
    return 5 * n * (n + 1) * (2 * n + 1) // 6 + 25 * n * (n + 1) + 100 * n


def level_up_reward(new_level: int) -> tuple[int, int, int]:
    """Return (mooncoins, lootboxes, weapon_crates) granted on reaching *new_level*."""
    lv = max(1, int(new_level))
    return ECON.LEVEL_REWARD_PER_LEVEL * lv, lv, lv


def daily_give_limit(level: int) -> int:
    lv = max(1, int(level))
    return max(ECON.GIVE_MIN_DAILY_LIMIT, lv * ECON.GIVE_LIMIT_PER_LEVEL)


def huntbot_upgrade_cost(trait: str, current_level: int) -> int:
    key = trait.strip().lower()
    max_lv = HUNTBOT_MAX_LEVELS.get(key)
    if max_lv is None or current_level < 0 or current_level >= max_lv:
        return 0
    x = current_level + 1
    if key == "efficiency":
        return math.floor(10 * (x ** 1.748))
    if key == "gain":
        return math.floor(10 * (x ** 1.800))
    if key == "duration":
        return math.floor(10 * (x ** 1.700))
    if key == "experience":
        return math.floor(10 * (x ** 1.800))
    if key == "cost":
        return math.floor(1000 * (x ** 3.4))
    if key == "radar":
        return math.floor(50 * (x ** 2.500))
    return 0


def huntbot_cost_per_animal(cost_level: int) -> int:
    clamped = min(max(int(cost_level), 0), ECON.HUNTBOT_COST_MAX_LV)
    ratio = clamped / ECON.HUNTBOT_COST_MAX_LV
    return round(
        ECON.HUNTBOT_COST_BASE
        - ratio * (ECON.HUNTBOT_COST_BASE - ECON.HUNTBOT_COST_MIN)
    )


def huntbot_rate_per_hour(efficiency_level: int) -> int:
    clamped = min(max(int(efficiency_level), 0), ECON.HUNTBOT_EFFICIENCY_MAX_LV)
    return ECON.HUNTBOT_EFFICIENCY_BASE_RATE + clamped


def huntbot_max_hours(duration_level: int) -> float:
    clamped = min(max(int(duration_level), 0), ECON.HUNTBOT_DURATION_MAX_LV)
    return round(ECON.HUNTBOT_DURATION_BASE_HOURS + 0.1 * clamped, 2)


def huntbot_max_animals(efficiency_level: int, duration_level: int) -> int:
    return round(
        huntbot_rate_per_hour(efficiency_level)
        * huntbot_max_hours(duration_level)
    )


def huntbot_gain_per_hour(gain_level: int) -> int:
    clamped = min(max(int(gain_level), 0), ECON.HUNTBOT_GAIN_MAX_LV)
    return 25 * clamped


def huntbot_xp_per_hour(exp_level: int) -> int:
    clamped = min(max(int(exp_level), 0), ECON.HUNTBOT_EXP_MAX_LV)
    return 35 * clamped


def vn_datetime(now: float) -> datetime:
    return datetime.fromtimestamp(float(now), VN_TZ)


def vn_date_str(now: float) -> str:
    return vn_datetime(now).date().isoformat()


def vn_yesterday_str(now: float) -> str:
    return (vn_datetime(now).date() - timedelta(days=1)).isoformat()


def vn_next_midnight_ts(now: float) -> int:
    local = vn_datetime(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=1
    )
    return int(midnight.timestamp())


def vn_day_bounds(now: float) -> tuple[str, int]:
    return vn_date_str(now), vn_next_midnight_ts(now)
