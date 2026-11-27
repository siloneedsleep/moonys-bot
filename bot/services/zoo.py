from __future__ import annotations

import random
from dataclasses import dataclass

from bot.database.models import UserZooData
from bot.services.progression import checked_amount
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


SPECIES = {
    "rabbit": Species("common", "🐇", "Thỏ trắng", 55, 12, 20, 1, 520),
    "fox": Species("uncommon", "🦊", "Cáo đỏ", 65, 15, 40, 2, 260),
    "wolf": Species("rare", "🐺", "Sói bạc", 82, 20, 80, 4, 140),
    "tiger": Species("epic", "🐅", "Hổ sao", 100, 26, 160, 8, 60),
    "dragon": Species("mythical", "🐉", "Long nguyệt", 125, 34, 400, 20, 17),
    "phoenix": Species("fabled", "🐦‍🔥", "Phượng hoàng", 150, 42, 1000, 50, 3),
}


def catch(zoo: UserZooData, rng: random.Random, count: int, luck: int) -> list[str]:
    weights = [
        pet.weight * (100 + tier * min(25, max(0, luck)))
        for tier, pet in enumerate(SPECIES.values())
    ]
    caught = rng.choices(list(SPECIES), weights=weights, k=count)
    for key in caught:
        zoo.animals[key] = zoo.animals.get(key, 0) + 1
        zoo.caught_history[key] = zoo.caught_history.get(key, 0) + 1
        zoo.zoo_points += SPECIES[key].essence
    if rng.randrange(8) == 0:
        zoo.lootboxes += 1
    if rng.randrange(12) == 0:
        zoo.weapon_crates += 1
    return caught


def convert(zoo: UserZooData, selector: str, raw: str, sacrifice: bool) -> int:
    selector = selector.casefold()
    keys = [
        k
        for k, pet in SPECIES.items()
        if selector in ("all", k, pet.tier, pet.name.casefold(), pet.emoji)
    ]
    available = {
        key: max(0, zoo.animals.get(key, 0) - (key in zoo.team)) for key in keys
    }
    left = checked_amount(raw, sum(available.values()))
    reward = 0
    for key, owned in available.items():
        taken = min(left, owned)
        if taken:
            zoo.animals[key] -= taken
            reward += taken * (
                SPECIES[key].essence if sacrifice else SPECIES[key].price
            )
            left -= taken
    return reward


def fighters(zoo: UserZooData) -> list[tuple[str, int, int]]:
    result = []
    for key in zoo.team:
        species = SPECIES[key]
        bonus = min(50, zoo.pet_xp.get(key, 0) // 50)
        weapon = zoo.weapons.get(zoo.equipped.get(key, ""), 0)
        result.append((key, species.hp + bonus, species.atk + bonus + weapon))
    if not result:
        raise Problem.from_key("owo.team_needed")
    return result


def fight(team, opponents, rng: random.Random) -> tuple[bool, list[str]]:
    left = [[*pet] for pet in team]
    right = [[*pet] for pet in opponents]
    log = []
    while left and right:
        for attackers, defenders in ((left, right), (right, left)):
            if not attackers or not defenders:
                break
            dmg = attackers[0][2] + rng.randint(0, 6)
            target = defenders[0]
            target[1] -= dmg
            log.append(
                f"{SPECIES[attackers[0][0]].emoji} → {SPECIES[target[0]].emoji} −{dmg}"
            )
            if target[1] <= 0:
                defenders.pop(0)
    return bool(left), log
