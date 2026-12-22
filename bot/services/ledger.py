from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from bot.database.adapter import Repository, Transaction, get_user_tet_buff
from bot.database.models import CoupleData, UserEconomy, UserZooData
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    checked_amount,
    claim_daily,
    ensure_not_in_debt,
    format_mooncoin_balance,
    is_infinite_keyword,
    manual_hunt,
    set_wallet_cash,
    sync_zoo_wallet,
)
from bot.services.games import Games, resolve_coinflip
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t


@dataclass(frozen=True, slots=True)
class Product:
    price: int
    description_key: str


CATALOG: dict[str, Product] = {
    "ring": Product(500, "economy.item.ring"),
    "silver_ring": Product(2_500, "economy.item.silver_ring"),
    "gold_ring": Product(10_000, "economy.item.gold_ring"),
    "diamond_ring": Product(50_000, "economy.item.diamond_ring"),
    "charm": Product(350, "economy.item.charm"),
    "shield": Product(200, "economy.item.shield"),
    "xp_booster": Product(300, "economy.item.xp_booster"),
    "mystery_box": Product(400, "economy.item.mystery_box"),
    "lootbox": Product(1_500, "economy.item.lootbox"),
    "weapon_crate": Product(2_500, "economy.item.weapon_crate"),
    "color": Product(1_500, "economy.item.color"),
}

ITEM_ALIASES: dict[str, str] = {
    "luck_charm": "charm",
    "anti_rob_shield": "shield",
    "crate": "weapon_crate",
}

RING_TIERS: tuple[tuple[str, int], ...] = (
    ("ring", 0),
    ("silver_ring", 25),
    ("gold_ring", 100),
    ("diamond_ring", 500),
)

OWNER_RING_ID = "owner_bot"
OWNER_RING_NAME = "👑 Nhẫn Owner BOT"
OWNER_MIN_LOVE_POINTS = 999_999
OWNER_MIN_LOVE_STREAK = 365
MAX_HOUSE_TIER = 5
HOUSE_TIER_KEYS: tuple[str, ...] = (
    "marriage.house_tier.0",
    "marriage.house_tier.1",
    "marriage.house_tier.2",
    "marriage.house_tier.3",
    "marriage.house_tier.4",
    "marriage.house_tier.5",
)
RING_PRESTIGE_RANK: dict[str, int] = {
    "ring": 1,
    "silver_ring": 2,
    "gold_ring": 3,
    "diamond_ring": 4,
    OWNER_RING_ID: 99,
}
SHOP_RING_BONUS_MAP: dict[str, int] = dict(RING_TIERS)
LOVE_COMMAND_COOLDOWN_SECONDS = 1800
SWEET_LOVE_LINES: tuple[str, ...] = (
    "1 nụ hôn thật nồng thắm 💕",
    "1 cái ôm thật chặt từ phía sau 🫂",
    "1 cái xoa đầu đầy dịu dàng 🫶",
    "1 cái nắm tay thật chặt không muốn rời 🤝💖",
    "1 ánh nhìn chứa chan tình cảm ✨",
    "1 ly trà sữa full topping để dỗ dành 🧋💗",
    "1 lời chúc một ngày thật bình yên và vui vẻ 🌸",
    "1 chiếc hôn nhẹ lên trán siêu ngọt ngào 😘",
    "1 cái bẹo má đáng yêu hết nấc 🎀",
    "1 bó hoa tươi thắm gửi tặng người thương 💐",
    "1 cái tựa vai êm ái sau ngày dài mệt mỏi 🌙",
    "1 chiếc chăn ấm cho những đêm trở gió ❄️💞",
    "1 nụ cười tỏa nắng chỉ dành riêng cho cậu ☀️",
    "1 lời nhắn nhủ nhớ ăn uống đầy đủ nhé 🍜💕",
    "1 cái nháy mắt đầy ẩn ý 😉💘",
    "1 chiếc tim bay thẳng tới góc trái màn hình 💓",
    "1 bài hát ngọt lịm gửi qua làn gió đêm 🎵",
    "1 cuộc hẹn đi dạo dưới ánh trăng 🌌💞",
    "1 miếng bánh ngọt chia đôi cho cả hai 🍰",
    "1 lời hứa sẽ luôn ở bên lắng nghe cậu 🤍",
    "1 chiếc ôm sạc đầy 100% pin năng lượng ⚡💖",
    "1 cái cụng đầu siêu dễ thương 🐱💕",
    "1 lời khen hôm nay cậu đáng yêu quá trời luôn 🌟",
    "1 hộp kẹo ngọt tan chảy như tình cảm này 🍬",
    "1 mảnh ghép hoàn hảo cho ngày hôm nay 🧩❤️",
    "1 chiếc gối êm cùng lời chúc ngủ thật ngon 🌙💗",
    "1 cái ngoắc tay hứa bên nhau thật lâu nhé 🤙💞",
    "1 làn gió mát mang theo ngàn nỗi nhớ nhung 🍃💖",
)

MAX_AMOUNT = 1_000_000_000
MAX_ADMIN_AMOUNT = 100_000_000_000
JOB_KEYS = ("economy.job.0", "economy.job.1", "economy.job.2", "economy.job.3")


def normalize_item_key(raw: str) -> str:
    cleaned = raw.strip().lower()
    return ITEM_ALIASES.get(cleaned, cleaned)


def r_bal(row: dict[str, Any]) -> int:
    return int(row.get("balance") or 0)


def has_any_wedding_ring(wallet: UserEconomy) -> bool:
    return any(wallet.inventory.get(key, 0) > 0 for key, _ in RING_TIERS)


def ring_display_name(ring: str | None, lang: str = DEFAULT_LANGUAGE) -> str:
    raw = str(ring or "").strip()
    if raw in (OWNER_RING_ID, OWNER_RING_NAME):
        return OWNER_RING_NAME
    if raw in CATALOG:
        return t(lang, f"economy.item_name.{raw}")
    if raw:
        return raw
    return t(lang, "economy.item_name.ring")


def house_tier_name(tier: int, lang: str = DEFAULT_LANGUAGE) -> str:
    clamped = max(0, min(MAX_HOUSE_TIER, int(tier)))
    return t(lang, HOUSE_TIER_KEYS[clamped])


def apply_owner_couple_defaults(couple: CoupleData) -> bool:
    changed = False
    if not couple.ring_customized and couple.ring != OWNER_RING_ID:
        couple.ring = OWNER_RING_ID
        changed = True
    if couple.tier < MAX_HOUSE_TIER:
        couple.tier = MAX_HOUSE_TIER
        changed = True
    if couple.love_points < OWNER_MIN_LOVE_POINTS:
        couple.love_points = OWNER_MIN_LOVE_POINTS
        changed = True
    if couple.streak < OWNER_MIN_LOVE_STREAK:
        couple.streak = OWNER_MIN_LOVE_STREAK
        changed = True
    return changed


def amount_ok(amount: int) -> None:
    if not 1 <= amount <= MAX_AMOUNT:
        raise Problem.from_key("economy.err.amount_range", max_amount=MAX_AMOUNT)


def charge(wallet: UserEconomy, amount: int) -> None:
    if wallet.infinite_balance:
        return
    ensure_not_in_debt(wallet)
    if wallet.wallet < amount:
        raise Problem.from_key(
            "economy.err.insufficient", amount=amount, balance=wallet.wallet
        )
    add_wallet_cash(wallet, -amount)


def consume(wallet: UserEconomy, item: str) -> None:
    norm = normalize_item_key(item)
    if wallet.inventory.get(norm, 0) < 1:
        raise Problem.from_key("economy.err.need_item", item=norm)
    wallet.inventory[norm] -= 1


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
        self.games = Games(self)
        self.random = secrets.SystemRandom()

    async def _lang(self, guild: int) -> str:
        return (await self.repo.config(guild)).language

    async def earn(
        self,
        guild: int,
        user: int,
        action: Literal["daily", "work", "hunt"],
        *,
        is_booster: bool = False,
    ) -> str:
        lang = await self._lang(guild)
        now = float(self.clock())

        if action == "daily":
            async def run_daily(tx: Transaction) -> str:
                outcome = await claim_daily(
                    tx,
                    guild,
                    user,
                    now=now,
                    rng=self.random,
                    is_booster=is_booster,
                )
                wallet = await tx.get(UserEconomy, guild, user)
                box_label = t(
                    lang,
                    "economy.item_name.lootbox"
                    if outcome.box_kind == "lootbox"
                    else "economy.item_name.weapon_crate",
                )
                lines = [
                    t(lang, "economy.earn_daily_detail", streak=outcome.streak),
                    t(
                        lang,
                        "economy.daily_owo_rewards",
                        xp=outcome.xp_outcome.xp_added,
                        box=box_label,
                    ),
                ]
                if outcome.booster_applied:
                    lines.append(t(lang, "economy.daily_booster_bonus"))
                if outcome.couple_daily_bonus > 0:
                    lines.append(
                        t(
                            lang,
                            "economy.daily_couple_bonus",
                            bonus=outcome.couple_daily_bonus,
                        )
                    )
                if outcome.xp_outcome.levels_gained:
                    lines.append(
                        t(
                            lang,
                            "economy.level_up_inline",
                            level=outcome.xp_outcome.new_level,
                            coins=outcome.xp_outcome.coins_rewarded,
                        )
                    )
                lines.append(t(lang, "economy.daily_next", ready=outcome.next_reset_ts))
                detail = "\n".join(lines)
                return t(
                    lang,
                    "economy.earn_result",
                    detail=detail,
                    total=outcome.total_coins,
                    bonus=outcome.house_bonus + outcome.couple_daily_bonus,
                    balance=format_mooncoin_balance(
                        wallet.wallet, wallet.infinite_balance
                    ),
                )

            return await self.repo.mutate(guild, (user,), run_daily)

        if action == "hunt":
            async def run_hunt(tx: Transaction) -> str:
                from bot.services.zoo import SPECIES

                outcome = await manual_hunt(
                    tx, guild, user, now=now, rng=self.random
                )
                pet_key = outcome.caught[0]
                pet = SPECIES[pet_key]
                lines = [
                    f"{pet.emoji} **{pet.name if lang == 'vi' else pet_key.title()}** (`{pet.tier}`) · −{outcome.cost_paid} MC"
                ]
                if outcome.lootbox_dropped:
                    lines.append(f"🎁 +1 {t(lang, 'economy.item_name.lootbox')}")
                if outcome.charm_used:
                    lines.append(t(lang, "economy.item_name.charm"))
                return "\n".join(lines)

            return await self.repo.mutate(guild, (user,), run_hunt)

        async def run_work(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = (
                await tx.find(CoupleData, guild, wallet.couple)
                if wallet.couple
                else None
            )
            cooldown(wallet, "work", int(now), 1800, lang)
            tier = min(len(JOB_KEYS) - 1, wallet.jobs // 5)
            payout = self.random.randint(55, 85) + 35 * tier
            wallet.jobs += 1
            couple_bonus = payout * 5 * couple.tier // 100 if couple else 0
            tet_pct = await get_user_tet_buff(tx, guild, user, "work_boost", now)
            tet_bonus = payout * tet_pct // 100 if tet_pct > 0 else 0
            bonus = couple_bonus + tet_bonus
            total = payout + bonus
            add_wallet_cash(wallet, total)
            await tx.log_economy_ledger(
                guild,
                user,
                delta=total,
                account="wallet",
                reason="work",
                balance_after=wallet.wallet,
                ts=now,
            )
            await tx.put(wallet)
            detail = t(
                lang,
                "economy.earn_work_detail",
                job=t(lang, JOB_KEYS[tier]),
                jobs=wallet.jobs,
            )
            return t(
                lang,
                "economy.earn_result",
                detail=detail,
                total=total,
                bonus=bonus,
                balance=format_mooncoin_balance(
                    wallet.wallet, wallet.infinite_balance
                ),
            )

        return await self.repo.mutate(guild, (user,), run_work)

    async def buy(
        self, guild: int, user: int, item: str, *, free_owner: bool = False
    ) -> str:
        norm = normalize_item_key(item)
        if norm not in CATALOG:
            raise Problem.from_key("economy.err.choose_item")
        lang = await self._lang(guild)
        now = self.clock()

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            if norm in ("color", "charm") and wallet.inventory.get(norm):
                if norm == "color":
                    return t(lang, "economy.buy_color_unlocked")
                raise Problem.from_key("economy.err.already_charm")
            price = CATALOG[norm].price
            is_inf = bool(wallet.infinite_balance or free_owner)
            if not is_inf:
                charge(wallet, price)
                await tx.log_economy_ledger(
                    guild,
                    user,
                    delta=-price,
                    account="wallet",
                    reason=f"shop_buy:{norm}",
                    balance_after=wallet.wallet,
                    ts=now,
                )
            if norm == "lootbox":
                wallet.lootboxes += 1
                zoo = await tx.get(UserZooData, guild, user)
                sync_zoo_wallet(wallet, zoo)
                zoo.lootboxes = wallet.lootboxes
                await tx.put(zoo)
            elif norm == "weapon_crate":
                wallet.weapon_crates += 1
                zoo = await tx.get(UserZooData, guild, user)
                sync_zoo_wallet(wallet, zoo)
                zoo.weapon_crates = wallet.weapon_crates
                await tx.put(zoo)
            else:
                wallet.inventory[norm] = wallet.inventory.get(norm, 0) + 1
            await tx.put(wallet)
            return t(
                lang,
                "economy.buy_receipt",
                item=t(lang, f"economy.item_name.{norm}"),
                price=price,
                balance=format_mooncoin_balance(
                    wallet.wallet, wallet.infinite_balance
                ),
            )

        return await self.repo.mutate(guild, (user,), update)

    async def rob(self, guild: int, user: int, victim: int) -> str:
        if user == victim:
            raise Problem.from_key("economy.err.choose_other")
        lang = await self._lang(guild)
        now = int(self.clock())

        async def update(tx: Transaction) -> str:
            thief = await tx.get(UserEconomy, guild, user)
            target = await tx.get(UserEconomy, guild, victim)
            ensure_not_in_debt(thief)
            if (not thief.infinite_balance and thief.wallet < 50) or (
                not target.infinite_balance and target.wallet < 50
            ):
                raise Problem.from_key("economy.err.rob_min")
            cooldown(thief, "rob", now, 3600, lang)
            if target.inventory.get("shield", 0):
                consume(target, "shield")
                detail = t(lang, "economy.rob_blocked")
            elif self.random.random() < 0.45:
                take = 300 if target.infinite_balance else min(300, target.wallet // 5)
                if not target.infinite_balance:
                    add_wallet_cash(target, -take)
                    await tx.log_economy_ledger(
                        guild,
                        victim,
                        delta=-take,
                        account="wallet",
                        reason=f"robbed_by:{user}",
                        balance_after=target.wallet,
                        ts=now,
                    )
                if not thief.infinite_balance:
                    add_wallet_cash(thief, take)
                    await tx.log_economy_ledger(
                        guild,
                        user,
                        delta=take,
                        account="wallet",
                        reason=f"rob:{victim}",
                        balance_after=thief.wallet,
                        ts=now,
                    )
                detail = t(lang, "economy.rob_success", amount=take)
            else:
                fine = 250 if thief.infinite_balance else thief.wallet // 10
                if not thief.infinite_balance:
                    add_wallet_cash(thief, -fine)
                    await tx.log_economy_ledger(
                        guild,
                        user,
                        delta=-fine,
                        account="wallet",
                        reason=f"rob_fine:{victim}",
                        balance_after=thief.wallet,
                        ts=now,
                    )
                if not target.infinite_balance:
                    add_wallet_cash(target, fine)
                    await tx.log_economy_ledger(
                        guild,
                        victim,
                        delta=fine,
                        account="wallet",
                        reason=f"rob_compensation:{user}",
                        balance_after=target.wallet,
                        ts=now,
                    )
                detail = t(lang, "economy.rob_caught", victim=victim, fine=fine)
            await tx.put(thief)
            await tx.put(target)
            return detail

        return await self.repo.mutate(guild, (user, victim), update)

    async def flip(self, guild: int, user: int, bet: int, side: str = "heads") -> str:
        lang = await self._lang(guild)
        chosen: Literal["heads", "tails"] = (
            "tails" if side == "tails" else "heads"
        )
        game = await self.games.begin(
            guild,
            user,
            str(bet),
            min_entry=ECON.COINFLIP_MIN_ENTRY,
            kind="coinflip",
        )
        landed, raw_credit = resolve_coinflip(
            cast("Any", self.random), chosen, game.wager
        )
        won = landed == chosen
        credited = await self.games.finish(game, raw_credit)
        user_wallet = await self.repo.get(UserEconomy, guild, user)
        return t(
            lang,
            "economy.coinflip_won" if won else "economy.coinflip_lost",
            landed=t(lang, f"economy.coinflip_side.{landed}"),
            bet=credited - game.wager if won else game.wager,
            balance=format_mooncoin_balance(
                user_wallet.wallet, user_wallet.infinite_balance
            ),
        )

    async def bank_move(
        self, guild: int, user: int, action: str, amount: str
    ) -> tuple[int, str]:
        if is_infinite_keyword(amount):
            raise Problem.from_key("owo.amount")
        lang = await self._lang(guild)
        now = self.clock()

        async def update(tx: Transaction) -> tuple[int, str]:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = await tx.find(CoupleData, guild, wallet.couple)
            if not couple or user not in couple.partners:
                raise Problem.from_key("marriage.err.not_active")
            deposit = action == "deposit"
            if deposit:
                ensure_not_in_debt(wallet)
                if wallet.infinite_balance:
                    if str(amount).strip().lower() in {"all", "max", "half"}:
                        raise Problem.from_key(
                            "economy.err.give_inf_specify_amount"
                        )
                    moved = checked_amount(amount, MAX_AMOUNT)
                else:
                    moved = checked_amount(amount, wallet.wallet)
            else:
                moved = checked_amount(amount, couple.bank)
            amount_ok(moved)
            delta = moved if deposit else -moved
            couple.bank += delta
            if not wallet.infinite_balance:
                add_wallet_cash(wallet, -delta)
                await tx.log_economy_ledger(
                    guild,
                    user,
                    delta=-delta,
                    account="wallet",
                    reason="couple_deposit" if deposit else "couple_withdraw",
                    balance_after=wallet.wallet,
                    ts=now,
                )
            await tx.put(wallet)
            await tx.put(couple)
            return moved, t(
                lang,
                "marriage.bank_result",
                bank=couple.bank,
                balance=format_mooncoin_balance(
                    wallet.wallet, wallet.infinite_balance
                ),
            )

        return await self.repo.mutate(guild, (user,), update)

    async def marry(
        self,
        guild: int,
        first: int,
        second: int,
        certificate: int,
        *,
        owner_privilege: bool = False,
    ) -> CoupleData:
        if first == second:
            raise Problem.from_key("marriage.err.different_partner")

        async def update(tx: Transaction) -> CoupleData:
            wallets = [
                await tx.get(UserEconomy, guild, user) for user in (first, second)
            ]
            if any(w.couple for w in wallets):
                raise Problem.from_key("marriage.err.already_married")
            if owner_privilege:
                couple = CoupleData(
                    guild,
                    certificate,
                    partners=[first, second],
                    married_at=int(self.clock()),
                    love_points=OWNER_MIN_LOVE_POINTS,
                    streak=OWNER_MIN_LOVE_STREAK,
                    tier=MAX_HOUSE_TIER,
                    ring=OWNER_RING_ID,
                )
            else:
                chosen_ring = next(
                    (
                        (r_key, r_love)
                        for r_key, r_love in reversed(RING_TIERS)
                        if wallets[0].inventory.get(r_key, 0) > 0
                    ),
                    None,
                )
                if chosen_ring is None:
                    raise Problem.from_key("economy.err.need_item", item="ring")
                consume(wallets[0], chosen_ring[0])
                couple = CoupleData(
                    guild,
                    certificate,
                    partners=[first, second],
                    married_at=int(self.clock()),
                    love_points=chosen_ring[1],
                    ring=chosen_ring[0],
                )
            for wallet in wallets:
                wallet.couple = certificate
                await tx.put(wallet)
            await tx.put(couple)
            return couple

        return await self.repo.mutate(guild, (first, second), update)

    async def sync_owner_couple(
        self, guild: int, couple_id: int
    ) -> CoupleData | None:
        async def update(tx: Transaction) -> CoupleData | None:
            couple = await tx.find(CoupleData, guild, couple_id)
            if couple is None:
                return None
            if apply_owner_couple_defaults(couple):
                await tx.put(couple)
            return couple

        return await self.repo.run(update)

    async def household(
        self,
        guild: int,
        user: int,
        action: str,
        amount: int | str = 0,
        *,
        expected: int = 0,
        owner_privilege: bool = False,
    ) -> str:
        if action in ("deposit", "withdraw"):
            return (await self.bank_move(guild, user, action, str(amount)))[1]
        lang = await self._lang(guild)
        now = self.clock()

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = await tx.find(CoupleData, guild, wallet.couple)
            if (
                not couple
                or user not in couple.partners
                or (expected and expected != couple.id)
            ):
                raise Problem.from_key("marriage.err.not_active")
            is_owner = owner_privilege or couple.ring == OWNER_RING_ID
            owner_synced = (
                apply_owner_couple_defaults(couple)
                if is_owner and action != "divorce"
                else False
            )
            if action == "view":
                if owner_synced:
                    await tx.put(couple)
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
                day = int(now) // 86400
                if couple.last_love == day:
                    raise Problem.from_key("marriage.err.love_today")
                if is_owner:
                    next_streak = (
                        couple.streak + 1
                        if couple.last_love == day - 1
                        else couple.streak
                    )
                    couple.streak = max(OWNER_MIN_LOVE_STREAK, next_streak)
                    couple.last_love = day
                    couple.love_points = max(
                        OWNER_MIN_LOVE_POINTS,
                        couple.love_points + 10 + min(10, couple.streak - 1),
                    )
                    apply_owner_couple_defaults(couple)
                else:
                    couple.streak = (
                        couple.streak + 1 if couple.last_love == day - 1 else 1
                    )
                    couple.last_love = day
                    couple.love_points += 10 + min(10, couple.streak - 1)
                result = t(
                    lang,
                    "marriage.love_result",
                    points=couple.love_points,
                    streak=couple.streak,
                )
            elif action == "upgrade":
                cost = (couple.tier + 1) * 500
                if couple.tier >= MAX_HOUSE_TIER:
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
                fee = 0 if is_owner else (couple.bank + 4) // 5
                share, extra = divmod(couple.bank - fee, 2)
                for index, partner in enumerate(sorted(couple.partners)):
                    account = await tx.get(UserEconomy, guild, partner)
                    payout = share + (extra if index == 0 else 0)
                    if payout > 0:
                        add_wallet_cash(account, payout)
                        await tx.log_economy_ledger(
                            guild,
                            partner,
                            delta=payout,
                            account="wallet",
                            reason="divorce_split",
                            balance_after=account.wallet,
                            ts=now,
                        )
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

        account = await self.repo.get(UserEconomy, guild, user)
        household = await self.repo.find(CoupleData, guild, account.couple)
        partners = tuple(household.partners) if household else (user,)
        return await self.repo.mutate(guild, (user, *partners), update)

    async def send_love_point(
        self,
        guild: int,
        user: int,
        *,
        owner_privilege: bool = False,
    ) -> tuple[Literal["single", "cooldown", "ok"], CoupleData | None, int, str]:
        now = float(self.clock())
        now_int = int(now)

        async def update(
            tx: Transaction,
        ) -> tuple[Literal["single", "cooldown", "ok"], CoupleData | None, int, str]:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = (
                await tx.find(CoupleData, guild, wallet.couple)
                if wallet.couple
                else None
            )
            if not couple or user not in couple.partners:
                return "single", None, 0, ""

            last_cmd = int(wallet.timers.get("love_cmd", 0) or 0)
            ready_ts = last_cmd + LOVE_COMMAND_COOLDOWN_SECONDS
            if last_cmd > 0 and now_int < ready_ts:
                return "cooldown", couple, ready_ts, ""

            is_owner = owner_privilege or couple.ring == OWNER_RING_ID
            vn_day = (now_int + 7 * 3600) // 86400
            prev_vn_day = (
                (int(couple.last_love_at) + 7 * 3600) // 86400
                if couple.last_love_at > 0
                else -1
            )

            if prev_vn_day < 0:
                if couple.streak <= 0:
                    couple.streak = OWNER_MIN_LOVE_STREAK if is_owner else 1
            elif vn_day > prev_vn_day:
                if vn_day == prev_vn_day + 1:
                    couple.streak += 1
                else:
                    couple.streak = OWNER_MIN_LOVE_STREAK if is_owner else 1

            if is_owner:
                couple.streak = max(OWNER_MIN_LOVE_STREAK, couple.streak)
                couple.love_points = max(OWNER_MIN_LOVE_POINTS, couple.love_points) + 1
                apply_owner_couple_defaults(couple)
            else:
                couple.love_points += 1

            couple.last_love_at = now
            wallet.timers["love_cmd"] = now_int
            await tx.put(wallet)
            await tx.put(couple)

            partner_id = next(
                (pid for pid in couple.partners if pid != user),
                couple.partners[0],
            )
            sweet_line = self.random.choice(SWEET_LOVE_LINES)
            return "ok", couple, partner_id, sweet_line

        account = await self.repo.get(UserEconomy, guild, user)
        household = (
            await self.repo.find(CoupleData, guild, account.couple)
            if account.couple
            else None
        )
        partners = tuple(household.partners) if household else (user,)
        return await self.repo.mutate(guild, (user, *partners), update)

    async def swap_couple_ring(
        self,
        guild: int,
        user: int,
        new_ring_id: str,
        *,
        owner_privilege: bool = False,
    ) -> CoupleData:
        norm_new = str(new_ring_id or "").strip()

        async def update(tx: Transaction) -> CoupleData:
            wallet = await tx.get(UserEconomy, guild, user)
            couple = (
                await tx.find(CoupleData, guild, wallet.couple)
                if wallet.couple
                else None
            )
            if not couple or user not in couple.partners:
                raise Problem.from_key("marriage.err.not_active")
            is_owner = owner_privilege or couple.ring == OWNER_RING_ID
            old_ring = str(couple.ring or "").strip()
            if norm_new == old_ring:
                raise Problem.from_key("marriage.err.ring_already_equipped")

            if norm_new == OWNER_RING_ID:
                if not is_owner:
                    raise Problem.from_key("marriage.err.ring_not_owned")
            elif norm_new in SHOP_RING_BONUS_MAP:
                if wallet.inventory.get(norm_new, 0) < 1:
                    raise Problem.from_key("marriage.err.ring_not_owned")
                wallet.inventory[norm_new] -= 1
                if wallet.inventory[norm_new] <= 0:
                    wallet.inventory.pop(norm_new, None)
            else:
                raise Problem.from_key("marriage.err.ring_not_owned")

            if old_ring in SHOP_RING_BONUS_MAP:
                wallet.inventory[old_ring] = wallet.inventory.get(old_ring, 0) + 1

            couple.ring = norm_new
            couple.ring_customized = True
            if is_owner:
                apply_owner_couple_defaults(couple)
            await tx.put(wallet)
            await tx.put(couple)
            return couple

        account = await self.repo.get(UserEconomy, guild, user)
        household = (
            await self.repo.find(CoupleData, guild, account.couple)
            if account.couple
            else None
        )
        partners = tuple(household.partners) if household else (user,)
        return await self.repo.mutate(guild, (user, *partners), update)

    async def ranking(self, guild: int, couples: bool) -> str:
        lang = await self._lang(guild)
        model = CoupleData if couples else UserEconomy
        rows = await self.repo.ranked(model, guild, None)
        if not couples:
            rows = sorted(
                rows,
                key=lambda r: (
                    0 if bool(r.get("infinite_balance")) else 1,
                    -(
                        int(r.get("wallet", r.get("balance", 0)) or 0)
                        + int(r.get("bank", 0) or 0)
                    ),
                    int(r.get("id") or 0),
                ),
            )
        rows = rows[:10]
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
            if not couples and bool(row.get("infinite_balance")):
                lines.append(f"**{index}.** {who} • {format_mooncoin_balance(0, True)}")
                continue
            value = (
                row["love_points"]
                if couples
                else (
                    int(row.get("wallet", row.get("balance", 0)) or 0)
                    + int(row.get("bank", 0) or 0)
                )
            )
            if couples and row.get("ring"):
                ring_label = ring_display_name(row.get("ring"), lang)
                lines.append(f"**{index}.** {who} • {value:,} {unit} • {ring_label}")
            else:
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
        if not couples:
            rows = sorted(
                rows,
                key=lambda r: (
                    0 if bool(r.get("infinite_balance")) else 1,
                    -(
                        int(r.get("wallet", r.get("balance", 0)) or 0)
                        + int(r.get("bank", 0) or 0)
                    ),
                    int(r.get("id") or 0),
                ),
            )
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
                    caller_value = (
                        int(row.get("love_points") or 0)
                        if couples
                        else int(row.get("wallet", r_bal(row)) or 0)
                        + int(row.get("bank") or 0)
                    )
                    break
        return rows[: max(1, limit)], caller_rank, caller_value

    async def adjust_balance_state(
        self,
        guild: int,
        user: int,
        action: Literal["set", "add", "remove"],
        *,
        is_inf: bool = False,
        amount: int = 0,
    ) -> tuple[int, bool, int, bool]:
        if not is_inf and abs(int(amount)) > MAX_ADMIN_AMOUNT:
            raise Problem.from_key(
                "economy.err.admin_amount_range", max_amount=MAX_ADMIN_AMOUNT
            )
        now = self.clock()

        async def update(tx: Transaction) -> tuple[int, bool, int, bool]:
            wallet = await tx.get(UserEconomy, guild, user)
            prev_wallet = wallet.wallet
            prev_inf = bool(wallet.infinite_balance)

            if is_inf:
                if action in ("set", "add"):
                    wallet.infinite_balance = True
                    set_wallet_cash(wallet, max(0, prev_wallet))
                else:
                    raise Problem.from_key(
                        "economy.err.setbal_remove_inf", user=f"<@{user}>"
                    )
            elif action == "set":
                wallet.infinite_balance = False
                set_wallet_cash(wallet, int(amount))
            elif action == "add":
                if wallet.infinite_balance:
                    wallet.infinite_balance = True
                    set_wallet_cash(wallet, max(0, prev_wallet))
                else:
                    capped = max(
                        -MAX_ADMIN_AMOUNT,
                        min(MAX_ADMIN_AMOUNT, prev_wallet + int(amount)),
                    )
                    set_wallet_cash(wallet, capped)
            elif action == "remove":
                wallet.infinite_balance = False
                base = 0 if prev_inf else prev_wallet
                new_val = max(-MAX_ADMIN_AMOUNT, base - abs(int(amount)))
                set_wallet_cash(wallet, new_val)
            else:
                raise Problem.from_key("economy.err.setbal_action")

            delta = wallet.wallet - prev_wallet
            if delta != 0:
                await tx.log_economy_ledger(
                    guild,
                    user,
                    delta=delta,
                    account="wallet",
                    reason=f"setbal:{action}",
                    balance_after=wallet.wallet,
                    ts=now,
                )
            await tx.put(wallet)
            return prev_wallet, prev_inf, wallet.wallet, wallet.infinite_balance

        return await self.repo.mutate(guild, (user,), update)

    async def adjust_balance(
        self,
        guild: int,
        user: int,
        action: Literal["set", "add", "remove"],
        amount: int,
    ) -> tuple[int, int, int]:
        prev_w, _prev_inf, new_w, _new_inf = await self.adjust_balance_state(
            guild,
            user,
            action,
            is_inf=False,
            amount=int(amount),
        )
        return prev_w, new_w - prev_w, new_w
