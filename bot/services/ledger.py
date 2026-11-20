from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from bot.database.adapter import Repository, Transaction
from bot.database.models import CoupleData, UserEconomy
from bot.utils.discord_io import Problem


@dataclass(frozen=True, slots=True)
class Product:
    price: int
    description: str


CATALOG = {
    "ring": Product(500, "Consumed when your proposal is accepted."),
    "charm": Product(350, "Raises the chance of rare hunting loot."),
    "shield": Product(200, "Blocks one robbery attempt."),
    "color": Product(1500, "Unlocks a personal role. Use buy color HEX to recolor it."),
}
MAX_AMOUNT = 1_000_000_000
JOBS = ("Courier", "Navigator", "Astronomer", "Mission lead")


def amount_ok(amount: int) -> None:
    if not 1 <= amount <= MAX_AMOUNT:
        raise Problem(f"Enter an amount between 1 and {MAX_AMOUNT:,}.")


def charge(wallet: UserEconomy, amount: int) -> None:
    if wallet.balance < amount:
        raise Problem(
            f"You need {amount:,} MoonCoin. Your balance is {wallet.balance:,}."
        )
    wallet.balance -= amount


def consume(wallet: UserEconomy, item: str) -> None:
    if wallet.inventory.get(item, 0) < 1:
        raise Problem(f"Purchase a {item} from the shop first.")
    wallet.inventory[item] -= 1


def cooldown(wallet: UserEconomy, action: str, now: int, wait: int) -> None:
    ready = wallet.timers.get(action, 0) + wait
    if action in wallet.timers and now < ready:
        raise Problem(f"You can {action} again <t:{ready}:R>.")
    wallet.timers[action] = now


class Ledger:
    def __init__(
        self, repo: Repository, clock: Callable[[], float] = time.time
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.random = random.SystemRandom()

    async def earn(
        self, guild: int, user: int, action: Literal["daily", "work", "hunt"]
    ) -> str:
        now = int(self.clock())

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = (
                await tx.find(CoupleData, guild, wallet.couple)
                if wallet.couple
                else None
            )
            day = now // 86400
            if action == "daily":
                last = wallet.timers.get(action, -172800) // 86400
                if last == day:
                    raise Problem(
                        f"Your next daily reward opens <t:{(day + 1) * 86400}:R>."
                    )
                wallet.streak = wallet.streak + 1 if last == day - 1 else 1
                wallet.timers[action] = now
                payout = 100 + min(10, wallet.streak - 1) * 10
                detail = f"Daily streak • {wallet.streak}"
            elif action == "work":
                cooldown(wallet, action, now, 1800)
                tier = min(len(JOBS) - 1, wallet.jobs // 5)
                payout = self.random.randint(55, 85) + 35 * tier
                wallet.jobs += 1
                detail = f"{JOBS[tier]} • shift {wallet.jobs}"
            else:
                cooldown(wallet, action, now, 900)
                rare = self.random.randrange(100) < (
                    35 if wallet.inventory.get("charm") else 10
                )
                detail, payout = self.random.choice(
                    [("Moonstone", 150), ("Silver meteor", 210)]
                    if rare
                    else [("Lunar dust", 25), ("Star fragment", 45), ("Comet ice", 65)]
                )
            bonus = (
                payout * 5 * couple.tier // 100 if couple and action != "hunt" else 0
            )
            wallet.balance += payout + bonus
            await tx.put(wallet)
            return f"{detail}\n+**{payout + bonus:,} MoonCoin** (home bonus {bonus}). Balance **{wallet.balance:,}**."

        return await self.repo.run(update)

    async def buy(self, guild: int, user: int, item: str) -> str:
        if item not in CATALOG:
            raise Problem("Choose an item from the shop.")

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            if item in ("color", "charm") and wallet.inventory.get(item):
                if item == "color":
                    return "Your personal color is unlocked."
                raise Problem("You already own a permanent luck charm.")
            charge(wallet, CATALOG[item].price)
            wallet.inventory[item] = wallet.inventory.get(item, 0) + 1
            await tx.put(wallet)
            return f"Purchased **{item}** for {CATALOG[item].price:,} MoonCoin. Balance **{wallet.balance:,}**."

        return await self.repo.run(update)

    async def rob(self, guild: int, user: int, victim: int) -> str:
        if user == victim:
            raise Problem("Choose another member.")

        async def update(tx: Transaction) -> str:
            thief = await tx.get(UserEconomy, guild, user)
            target = await tx.get(UserEconomy, guild, victim)
            if min(thief.balance, target.balance) < 50:
                raise Problem("Both members need at least 50 MoonCoin.")
            cooldown(thief, "rob", int(self.clock()), 3600)
            if target.inventory.get("shield", 0):
                consume(target, "shield")
                detail = "A shield blocked the robbery and broke."
            elif self.random.random() < 0.45:
                take = min(300, target.balance // 5)
                target.balance -= take
                thief.balance += take
                detail = f"You stole **{take:,} MoonCoin**."
            else:
                fine = min(100, thief.balance // 4)
                thief.balance -= fine
                target.balance += fine
                detail = f"Caught! You paid <@{victim}> **{fine:,} MoonCoin**."
            await tx.put(thief)
            await tx.put(target)
            return detail

        return await self.repo.run(update)

    async def flip(self, guild: int, user: int, bet: int, side: str) -> str:
        amount_ok(bet)

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            cooldown(wallet, "flip", int(self.clock()), 5)
            charge(wallet, bet)
            landed = self.random.choice(("heads", "tails"))
            if side == landed:
                wallet.balance += bet * 2
            await tx.put(wallet)
            outcome = "won" if side == landed else "lost"
            return f"**{landed.title()}** • You {outcome} {bet:,} MoonCoin. Balance **{wallet.balance:,}**."

        return await self.repo.run(update)

    async def marry(
        self, guild: int, first: int, second: int, certificate: int
    ) -> CoupleData:
        if first == second:
            raise Problem("Choose a different partner.")

        async def update(tx: Transaction) -> CoupleData:
            wallets = [
                await tx.get(UserEconomy, guild, user) for user in (first, second)
            ]
            if any(w.couple for w in wallets):
                raise Problem("A partner is already married.")
            consume(wallets[0], "ring")
            couple = CoupleData(
                guild,
                certificate,
                partners=[first, second],
                married_at=int(self.clock()),
            )
            for wallet in wallets:
                wallet.couple = certificate
                await tx.put(wallet)
            await tx.put(couple)
            return couple

        return await self.repo.run(update)

    async def household(
        self,
        guild: int,
        user: int,
        action: str,
        amount: int = 0,
        *,
        expected: int = 0,
    ) -> str:
        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = await tx.find(CoupleData, guild, wallet.couple)
            if (
                not couple
                or user not in couple.partners
                or (expected and expected != couple.id)
            ):
                raise Problem("This marriage is no longer active.")
            if action == "view":
                return (
                    f"Partners {' & '.join(f'<@{p}>' for p in couple.partners)}\n"
                    f"Home tier **{couple.tier}/5** • bonus **{couple.tier * 5}%**\n"
                    f"Bank **{couple.bank:,} MoonCoin** • Love **{couple.love_points:,}**"
                )
            if action == "love":
                day = int(self.clock()) // 86400
                if couple.last_love == day:
                    raise Problem("Your couple has already celebrated today.")
                couple.streak = couple.streak + 1 if couple.last_love == day - 1 else 1
                couple.last_love = day
                couple.love_points += 10 + min(10, couple.streak - 1)
                result = f"**{couple.love_points} love points** • {couple.streak}-day streak."
            elif action in ("deposit", "withdraw"):
                amount_ok(amount)
                if action == "deposit":
                    charge(wallet, amount)
                    couple.bank += amount
                else:
                    if amount > couple.bank:
                        raise Problem("The shared bank has insufficient funds.")
                    couple.bank -= amount
                    wallet.balance += amount
                await tx.put(wallet)
                result = f"Shared bank **{couple.bank:,}** • Your wallet **{wallet.balance:,} MoonCoin**."
            elif action == "upgrade":
                cost = (couple.tier + 1) * 500
                if couple.tier >= 5 or couple.bank < cost:
                    raise Problem(
                        "Home is at maximum tier."
                        if couple.tier >= 5
                        else f"The bank needs {cost:,} MoonCoin."
                    )
                couple.bank -= cost
                couple.tier += 1
                result = f"Home tier **{couple.tier}** • Both partners earn **+{couple.tier * 5}%** from daily and work."
            elif action == "divorce" and expected:
                fee = (couple.bank + 4) // 5
                share, extra = divmod(couple.bank - fee, 2)
                for index, partner in enumerate(sorted(couple.partners)):
                    account = await tx.get(UserEconomy, guild, partner)
                    account.balance += share + (extra if index == 0 else 0)
                    account.couple = 0
                    await tx.put(account)
                await tx.delete(couple)
                return f"Marriage dissolved. Court fee **{fee:,}**. Partners split **{couple.bank - fee:,} MoonCoin**."
            else:
                raise Problem("Unknown household operation.")
            await tx.put(couple)
            return result

        return await self.repo.run(update)

    async def ranking(self, guild: int, couples: bool) -> str:
        model = CoupleData if couples else UserEconomy
        rows = await self.repo.ranked(model, guild, 10)
        lines = []
        for index, row in enumerate(rows, 1):
            who = (
                " & ".join(f"<@{p}>" for p in row["partners"])
                if couples
                else f"<@{row['id']}>"
            )
            value = row["love_points"] if couples else row["balance"]
            unit = "love" if couples else "MoonCoin"
            lines.append(f"**{index}.** {who} • {value:,} {unit}")
        return "\n".join(lines) or "No entries yet."
