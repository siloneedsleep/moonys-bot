from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from bot.database.adapter import Repository, Transaction
from bot.database.models import CoupleData, UserEconomy
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t


@dataclass(frozen=True, slots=True)
class Product:
    price: int
    description_key: str


CATALOG = {
    "ring": Product(500, "economy.item.ring"),
    "charm": Product(350, "economy.item.charm"),
    "shield": Product(200, "economy.item.shield"),
    "color": Product(1500, "economy.item.color"),
}
MAX_AMOUNT = 1_000_000_000
MAX_ADMIN_AMOUNT = 100_000_000_000
JOB_KEYS = ("economy.job.0", "economy.job.1", "economy.job.2", "economy.job.3")


def amount_ok(amount: int) -> None:
    if not 1 <= amount <= MAX_AMOUNT:
        raise Problem.from_key("economy.err.amount_range", max_amount=MAX_AMOUNT)


def charge(wallet: UserEconomy, amount: int) -> None:
    if wallet.balance < amount:
        raise Problem.from_key(
            "economy.err.insufficient", amount=amount, balance=wallet.balance
        )
    wallet.balance -= amount


def consume(wallet: UserEconomy, item: str) -> None:
    if wallet.inventory.get(item, 0) < 1:
        raise Problem.from_key("economy.err.need_item", item=item)
    wallet.inventory[item] -= 1


def cooldown(
    wallet: UserEconomy,
    action: str,
    now: int,
    wait: int,
    lang: str = DEFAULT_LANGUAGE,
) -> None:
    ready = wallet.timers.get(action, 0) + wait
    if action in wallet.timers and now < ready:
        raise Problem.from_key(
            "economy.err.cooldown",
            action=t(lang, f"economy.action.{action}"),
            ready=ready,
        )
    wallet.timers[action] = now


class Ledger:
    def __init__(
        self, repo: Repository, clock: Callable[[], float] = time.time
    ) -> None:
        self.repo = repo
        self.clock = clock
        self.random = random.SystemRandom()

    async def _lang(self, guild: int) -> str:
        return (await self.repo.config(guild)).language

    async def earn(
        self, guild: int, user: int, action: Literal["daily", "work", "hunt"]
    ) -> str:
        lang = await self._lang(guild)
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
                    raise Problem.from_key(
                        "economy.err.daily_cooldown", ready=(day + 1) * 86400
                    )
                wallet.streak = wallet.streak + 1 if last == day - 1 else 1
                wallet.timers[action] = now
                payout = 100 + min(10, wallet.streak - 1) * 10
                detail = t(lang, "economy.earn_daily_detail", streak=wallet.streak)
            elif action == "work":
                cooldown(wallet, action, now, 1800, lang)
                tier = min(len(JOB_KEYS) - 1, wallet.jobs // 5)
                payout = self.random.randint(55, 85) + 35 * tier
                wallet.jobs += 1
                detail = t(
                    lang,
                    "economy.earn_work_detail",
                    job=t(lang, JOB_KEYS[tier]),
                    jobs=wallet.jobs,
                )
            else:
                cooldown(wallet, action, now, 900, lang)
                rare = self.random.randrange(100) < (
                    35 if wallet.inventory.get("charm") else 10
                )
                loot_key, payout = self.random.choice(
                    [("economy.loot.moonstone", 150), ("economy.loot.meteor", 210)]
                    if rare
                    else [
                        ("economy.loot.dust", 25),
                        ("economy.loot.fragment", 45),
                        ("economy.loot.ice", 65),
                    ]
                )
                detail = t(lang, loot_key)
            bonus = (
                payout * 5 * couple.tier // 100 if couple and action != "hunt" else 0
            )
            wallet.balance += payout + bonus
            await tx.put(wallet)
            return t(
                lang,
                "economy.earn_result",
                detail=detail,
                total=payout + bonus,
                bonus=bonus,
                balance=wallet.balance,
            )

        return await self.repo.run(update)

    async def buy(self, guild: int, user: int, item: str) -> str:
        if item not in CATALOG:
            raise Problem.from_key("economy.err.choose_item")
        lang = await self._lang(guild)

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            if item in ("color", "charm") and wallet.inventory.get(item):
                if item == "color":
                    return t(lang, "economy.buy_color_unlocked")
                raise Problem.from_key("economy.err.already_charm")
            charge(wallet, CATALOG[item].price)
            wallet.inventory[item] = wallet.inventory.get(item, 0) + 1
            await tx.put(wallet)
            return t(
                lang,
                "economy.buy_receipt",
                item=item,
                price=CATALOG[item].price,
                balance=wallet.balance,
            )

        return await self.repo.run(update)

    async def rob(self, guild: int, user: int, victim: int) -> str:
        if user == victim:
            raise Problem.from_key("economy.err.choose_other")
        lang = await self._lang(guild)

        async def update(tx: Transaction) -> str:
            thief = await tx.get(UserEconomy, guild, user)
            target = await tx.get(UserEconomy, guild, victim)
            if min(thief.balance, target.balance) < 50:
                raise Problem.from_key("economy.err.rob_min")
            cooldown(thief, "rob", int(self.clock()), 3600, lang)
            if target.inventory.get("shield", 0):
                consume(target, "shield")
                detail = t(lang, "economy.rob_blocked")
            elif self.random.random() < 0.45:
                take = min(300, target.balance // 5)
                target.balance -= take
                thief.balance += take
                detail = t(lang, "economy.rob_success", amount=take)
            else:
                fine = min(100, thief.balance // 4)
                thief.balance -= fine
                target.balance += fine
                detail = t(lang, "economy.rob_caught", victim=victim, fine=fine)
            await tx.put(thief)
            await tx.put(target)
            return detail

        return await self.repo.run(update)

    async def flip(self, guild: int, user: int, bet: int, side: str) -> str:
        amount_ok(bet)
        lang = await self._lang(guild)

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            cooldown(wallet, "flip", int(self.clock()), 5, lang)
            charge(wallet, bet)
            landed = self.random.choice(("heads", "tails"))
            if side == landed:
                wallet.balance += bet * 2
            await tx.put(wallet)
            key = "economy.coinflip_won" if side == landed else "economy.coinflip_lost"
            return t(
                lang,
                key,
                landed=t(lang, f"economy.coinflip_side.{landed}"),
                bet=bet,
                balance=wallet.balance,
            )

        return await self.repo.run(update)

    async def marry(
        self, guild: int, first: int, second: int, certificate: int
    ) -> CoupleData:
        if first == second:
            raise Problem.from_key("marriage.err.different_partner")

        async def update(tx: Transaction) -> CoupleData:
            wallets = [
                await tx.get(UserEconomy, guild, user) for user in (first, second)
            ]
            if any(w.couple for w in wallets):
                raise Problem.from_key("marriage.err.already_married")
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
        lang = await self._lang(guild)

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = await tx.find(CoupleData, guild, wallet.couple)
            if (
                not couple
                or user not in couple.partners
                or (expected and expected != couple.id)
            ):
                raise Problem.from_key("marriage.err.not_active")
            if action == "view":
                return t(
                    lang,
                    "marriage.home_view",
                    partners=" & ".join(f"<@{p}>" for p in couple.partners),
                    tier=couple.tier,
                    bonus=couple.tier * 5,
                    bank=couple.bank,
                    love=couple.love_points,
                )
            if action == "love":
                day = int(self.clock()) // 86400
                if couple.last_love == day:
                    raise Problem.from_key("marriage.err.love_today")
                couple.streak = couple.streak + 1 if couple.last_love == day - 1 else 1
                couple.last_love = day
                couple.love_points += 10 + min(10, couple.streak - 1)
                result = t(
                    lang,
                    "marriage.love_result",
                    points=couple.love_points,
                    streak=couple.streak,
                )
            elif action in ("deposit", "withdraw"):
                amount_ok(amount)
                if action == "deposit":
                    charge(wallet, amount)
                    couple.bank += amount
                else:
                    if amount > couple.bank:
                        raise Problem.from_key("marriage.err.bank_insufficient")
                    couple.bank -= amount
                    wallet.balance += amount
                await tx.put(wallet)
                result = t(
                    lang,
                    "marriage.bank_result",
                    bank=couple.bank,
                    balance=wallet.balance,
                )
            elif action == "upgrade":
                cost = (couple.tier + 1) * 500
                if couple.tier >= 5:
                    raise Problem.from_key("marriage.err.home_max")
                if couple.bank < cost:
                    raise Problem.from_key("marriage.err.home_cost", cost=cost)
                couple.bank -= cost
                couple.tier += 1
                result = t(
                    lang,
                    "marriage.upgrade_result",
                    tier=couple.tier,
                    bonus=couple.tier * 5,
                )
            elif action == "divorce" and expected:
                fee = (couple.bank + 4) // 5
                share, extra = divmod(couple.bank - fee, 2)
                for index, partner in enumerate(sorted(couple.partners)):
                    account = await tx.get(UserEconomy, guild, partner)
                    account.balance += share + (extra if index == 0 else 0)
                    account.couple = 0
                    await tx.put(account)
                await tx.delete(couple)
                return t(
                    lang,
                    "marriage.divorce_settled_body",
                    fee=fee,
                    split=couple.bank - fee,
                )
            else:
                raise Problem.from_key("marriage.err.unknown_op")
            await tx.put(couple)
            return result

        return await self.repo.run(update)

    async def ranking(self, guild: int, couples: bool) -> str:
        lang = await self._lang(guild)
        model = CoupleData if couples else UserEconomy
        rows = await self.repo.ranked(model, guild, 10)
        unit = t(
            lang,
            "economy.leaderboard_unit_love"
            if couples
            else "economy.leaderboard_unit_coin",
        )
        lines = []
        for index, row in enumerate(rows, 1):
            who = (
                " & ".join(f"<@{p}>" for p in row["partners"])
                if couples
                else f"<@{row['id']}>"
            )
            value = row["love_points"] if couples else row["balance"]
            lines.append(f"**{index}.** {who} • {value:,} {unit}")
        return "\n".join(lines) or t(lang, "economy.leaderboard_empty")

    async def ranking_data(
        self,
        guild: int,
        couples: bool,
        *,
        caller_id: int = 0,
        limit: int = 10,
    ) -> tuple[list[dict[str, Any]], int | None, int]:
        model: type[CoupleData | UserEconomy] = (
            CoupleData if couples else UserEconomy
        )
        rows = await self.repo.ranked(model, guild, None)
        caller_rank: int | None = None
        caller_value = 0
        if caller_id:
            for idx, row in enumerate(rows, 1):
                matched = (
                    caller_id in row.get("partners", ())
                    if couples
                    else row.get("id") == caller_id
                )
                if matched:
                    caller_rank = idx
                    caller_value = int(
                        row.get("love_points" if couples else "balance", 0)
                    )
                    break
        return rows[: max(1, limit)], caller_rank, caller_value

    async def adjust_balance(
        self,
        guild: int,
        user: int,
        action: Literal["set", "add", "remove"],
        amount: int,
    ) -> tuple[int, int, int]:
        if not 0 <= amount <= MAX_ADMIN_AMOUNT:
            raise Problem.from_key(
                "economy.err.admin_amount_range", max_amount=MAX_ADMIN_AMOUNT
            )

        async def update(tx: Transaction) -> tuple[int, int, int]:
            wallet = await tx.get(UserEconomy, guild, user)
            previous = wallet.balance
            if action == "set":
                new_balance = amount
            elif action == "add":
                new_balance = min(MAX_ADMIN_AMOUNT, previous + amount)
            elif action == "remove":
                new_balance = max(0, previous - amount)
            else:
                raise Problem.from_key("economy.err.setbal_action")
            wallet.balance = new_balance
            wallet.wallet = new_balance
            await tx.put(wallet)
            return previous, new_balance - previous, new_balance

        return await self.repo.run(update)
