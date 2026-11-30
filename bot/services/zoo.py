from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from bot.database.models import UserZooData
from bot.economy.engine import checked_amount
from bot.utils.discord_io import Problem


@dataclass(frozen=True)
class Species:
    tier: str
    emoji: str
    name: str
    hp: int
    atk: int
    price: int
    essence: int
    weight: int


SPECIES: dict[str, Species] = {
    "sheep": Species("common", "🐑", "Cừu mây", 50, 10, 10, 20, 320),
    "rabbit": Species("common", "🐇", "Thỏ trắng", 55, 12, 20, 20, 300),
    "fox": Species("uncommon", "🦊", "Cáo đỏ", 65, 15, 50, 45, 220),
    "wolf": Species("rare", "🐺", "Sói bạc", 82, 20, 150, 120, 110),
    "tiger": Species("epic", "🐅", "Hổ sao", 100, 26, 600, 500, 38),
    "dragon": Species("mythical", "🐉", "Long nguyệt", 125, 34, 3_000, 2_500, 7),
    "owl": Species("mythical", "🦉", "Cú tinh tú", 130, 36, 15_000, 10_000, 3),
    "phoenix": Species("special", "🐦‍🔥", "Phượng hoàng", 150, 42, 6_000, 5_000, 2),
}

_RARE_TIERS = frozenset({"rare", "epic", "mythical", "special"})


def resolve_species_keys(selector: str) -> list[str]:
    norm = selector.strip().casefold()
    if not norm:
        return []
    return [
        key
        for key, pet in SPECIES.items()
        if norm in ("all", key, pet.tier.casefold(), pet.name.casefold(), pet.emoji)
    ]


def catch_animals(
    zoo: UserZooData,
    rng: random.Random,
    count: int,
    luck: int = 0,
    *,
    radar_level: int = 0,
) -> list[str]:
    if count <= 0:
        return []
    radar_mult = 1.0 + 0.004 * min(max(0, int(radar_level)), 999)
    weights: list[float] = []
    for idx, pet in enumerate(SPECIES.values()):
        base = float(pet.weight) * (100 + idx * min(25, max(0, luck)))
        if pet.tier in _RARE_TIERS:
            base *= radar_mult
        weights.append(base)
    caught = rng.choices(list(SPECIES), weights=weights, k=count)
    for key in caught:
        zoo.animals[key] = zoo.animals.get(key, 0) + 1
        zoo.caught_history[key] = zoo.caught_history.get(key, 0) + 1
        zoo.zoo_points += SPECIES[key].essence
    return caught


def catch(zoo: UserZooData, rng: random.Random, count: int, luck: int) -> list[str]:
    """Compatibility wrapper for pure zoo catches without automatic box inflation."""
    return catch_animals(zoo, rng, count, luck=luck)


def convert_animals(
    zoo: UserZooData, selector: str, raw: str, *, sacrifice: bool
) -> tuple[int, int]:
    keys = resolve_species_keys(selector)
    if not keys:
        raise Problem.from_key("owo.slot")
    locked_set = set(zoo.locked_animals)
    if len(keys) == 1 and keys[0] in locked_set:
        raise Problem.from_key("owo.animal_locked")

    owned_any = any(zoo.animals.get(k, 0) > 0 for k in keys)
    available = {
        key: (
            0
            if key in locked_set
            else max(0, zoo.animals.get(key, 0) - (1 if key in zoo.team else 0))
        )
        for key in keys
    }
    total_avail = sum(available.values())
    if total_avail == 0 and owned_any and any(k in locked_set for k in keys):
        raise Problem.from_key("owo.animal_locked")

    left = checked_amount(raw, total_avail)
    reward = 0
    used = 0
    for key, owned in available.items():
        taken = min(left, owned)
        if taken > 0:
            zoo.animals[key] -= taken
            reward += taken * (
                SPECIES[key].essence if sacrifice else SPECIES[key].price
            )
            used += taken
            left -= taken
    return reward, used


def convert(zoo: UserZooData, selector: str, raw: str, sacrifice: bool) -> int:
    reward, _ = convert_animals(zoo, selector, raw, sacrifice=sacrifice)
    return reward


def fighters(zoo: UserZooData, *, allow_fallback: bool = False) -> list[tuple[str, int, int]]:
    team_keys = list(zoo.team)
    if not team_keys and allow_fallback:
        team_keys = [k for k, v in zoo.animals.items() if v > 0 and k in SPECIES][:3]
    result: list[tuple[str, int, int]] = []
    for key in team_keys:
        if key not in SPECIES:
            continue
        species = SPECIES[key]
        bonus = min(50, zoo.pet_xp.get(key, 0) // 50)
        weapon = zoo.weapons.get(zoo.equipped.get(key, ""), 0)
        result.append((key, species.hp + bonus, species.atk + bonus + weapon))
    if not result:
        if allow_fallback:
            starter = SPECIES["sheep"]
            return [("sheep", starter.hp, starter.atk)]
        raise Problem.from_key("owo.team_needed")
    return result


def fight(
    team: list[tuple[str, int, int]],
    opponents: list[tuple[str, int, int]],
    rng: random.Random,
) -> tuple[bool, list[str]]:
    left: list[list[Any]] = [[pet[0], pet[1], pet[2]] for pet in team]
    right: list[list[Any]] = [[pet[0], pet[1], pet[2]] for pet in opponents]
    log: list[str] = []
    while left and right:
        for attackers, defenders in ((left, right), (right, left)):
            if not attackers or not defenders:
                break
            dmg = attackers[0][2] + rng.randint(0, 6)
            target = defenders[0]
            target[1] -= dmg
            a_emoji = SPECIES[attackers[0][0]].emoji if attackers[0][0] in SPECIES else "🐾"
            d_emoji = SPECIES[target[0]].emoji if target[0] in SPECIES else "👾"
            log.append(f"{a_emoji} → {d_emoji} −{dmg}")
            if target[1] <= 0:
                defenders.pop(0)
    return bool(left), log
