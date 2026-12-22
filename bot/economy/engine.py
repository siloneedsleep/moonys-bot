"""Pure, async-safe OwO-standard MoonCoin Economy engine."""

from __future__ import annotations

import random
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from bot.database.adapter import get_user_tet_buff
from bot.database.models import (
    CoupleData,
    DailyQuestProgress,
    HuntbotState,
    UserEconomy,
    UserZooData,
)
from bot.economy.config import (
    ECON,
    HUNTBOT_MAX_LEVELS,
    HUNTBOT_TRAITS,
    daily_give_limit,
    huntbot_cost_per_animal,
    huntbot_gain_per_hour,
    huntbot_max_animals,
    huntbot_max_hours,
    huntbot_rate_per_hour,
    huntbot_upgrade_cost,
    huntbot_xp_per_hour,
    level_up_reward,
    vn_date_str,
    vn_day_bounds,
    vn_yesterday_str,
    xp_needed_for_level,
)
from bot.utils.discord_io import Problem

if TYPE_CHECKING:
    from bot.database.adapter import Transaction

AMOUNT_RE = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]+))?([kmb]?)")
MENTION_RE = re.compile(r"^<@!?\d+>$")
SAY_TRIGGER_RE = re.compile(r"\b(?:moonys|owo|uwu)\b", re.IGNORECASE)

INFINITE_KEYWORDS: frozenset[str] = frozenset(
    {"inf", "infinity", "vocuc", "vo cuc", "vô cực", "∞"}
)
SETBAL_ACTION_ALIASES: dict[str, Literal["set", "add", "remove"]] = {
    "set": "set",
    "dat": "set",
    "đặt": "set",
    "=": "set",
    "add": "add",
    "cong": "add",
    "cộng": "add",
    "+": "add",
    "remove": "remove",
    "tru": "remove",
    "trừ": "remove",
    "sub": "remove",
    "-": "remove",
}


def is_infinite_keyword(raw: object) -> bool:
    cleaned = " ".join(str(raw or "").strip().lower().split())
    return cleaned in INFINITE_KEYWORDS


def format_mooncoin_balance(wallet: int, infinite: bool = False) -> str:
    if infinite:
        return "∞ MoonCoin (Vô Cực)"
    val = int(wallet)
    if val < 0:
        return f"{val:,} MoonCoin 🔴 (Đang nợ)"
    return f"{val:,} MoonCoin"


def ensure_not_in_debt(user: UserEconomy) -> None:
    if not user.infinite_balance and user.wallet < 0:
        raise Problem.from_key(
            "economy.err.in_debt",
            debt=format_mooncoin_balance(user.wallet, False),
        )


def ensure_receiver_not_in_debt(receiver: UserEconomy) -> None:
    if not receiver.infinite_balance and receiver.wallet < 0:
        raise Problem.from_key(
            "economy.err.receiver_in_debt",
            user_id=receiver.id,
            debt=format_mooncoin_balance(receiver.wallet, False),
        )

DEFAULT_KNOWN_COMMANDS: frozenset[str] = frozenset(
    {
        "bal",
        "b",
        "coin",
        "money",
        "cash",
        "tien",
        "balance",
        "dep",
        "with",
        "bank",
        "daily",
        "d",
        "diemdanh",
        "work",
        "w",
        "lamviec",
        "redeem",
        "giftcode",
        "nhapcode",
        "code",
        "hunt",
        "hu",
        "san",
        "huntbot",
        "hb",
        "autohunt",
        "ah",
        "zoo",
        "sell",
        "sacrifice",
        "sac",
        "dismantle",
        "dis",
        "lock",
        "unlock",
        "lootbox",
        "lb",
        "crate",
        "weapon",
        "wp",
        "equip",
        "team",
        "rename",
        "battle",
        "bt",
        "boss",
        "moondex",
        "dex",
        "owodex",
        "shop",
        "s",
        "cuahang",
        "buy",
        "mua",
        "inv",
        "inventory",
        "use",
        "give",
        "pay",
        "chuyentien",
        "drop",
        "rob",
        "cuop",
        "quest",
        "q",
        "checklist",
        "cl",
        "cookie",
        "pray",
        "curse",
        "top",
        "my",
        "leaderboard",
        "bxh",
        "coinflip",
        "cf",
        "tungxu",
        "slots",
        "sl",
        "lottery",
        "lot",
        "blackjack",
        "bj",
        "rps",
        "kbb",
        "keobuabao",
        "oan",
        "mines",
        "highlow",
        "hl",
        "snailgarden",
        "sg",
        "snail",
        "help",
        "h",
        "miniapp",
        "app",
        "activity",
        "web",
        "setbal",
        "confess",
        "cfs",
        "quests",
        "nhiemvu",
        "nv",
        "dailyquest",
        "play",
        "p",
        "nhac",
        "skip",
        "stop",
        "queue",
        "hangcho",
        "winter",
        "wintershop",
        "wshop",
        "shopmuadong",
        "secretsanta",
        "noelbimat",
        "santa",
        "wrapped",
        "wrapped2026",
        "tongket",
        "countdown",
        "giaothua",
        "newyear",
        "wish",
        "uocnguyen",
        "dieuuoc",
        "baucua",
        "bc",
        "lắc",
        "lixi",
        "baolixi",
        "redpacket",
        "gieoque",
        "xinxam",
        "fortune",
        "tettop",
        "ttop",
        "bxhtet",
        "tetconfig",
    }
)


@dataclass(frozen=True, slots=True)
class QuestSpec:
    key: str
    target: int
    reward_coins: int
    reward_xp: int
    reward_crates: int = 0


QUEST_POOL: dict[str, QuestSpec] = {
    "hunt": QuestSpec("hunt", 5, 250, 50, 0),
    "cookie": QuestSpec("cookie", 1, 200, 40, 0),
    "open_box": QuestSpec("open_box", 1, 300, 50, 0),
    "battle": QuestSpec("battle", 3, 400, 60, 1),
    "game": QuestSpec("game", 2, 250, 40, 0),
}


@dataclass(slots=True)
class LevelUpOutcome:
    xp_added: int = 0
    old_level: int = 1
    new_level: int = 1
    levels_gained: list[int] = field(default_factory=list)
    coins_rewarded: int = 0
    lootboxes_rewarded: int = 0
    crates_rewarded: int = 0
    is_first_message_today: bool = False


@dataclass(slots=True)
class DailyClaimOutcome:
    streak: int
    base_coins: int
    booster_applied: bool
    house_bonus: int
    couple_daily_bonus: int
    total_coins: int
    xp_outcome: LevelUpOutcome
    box_kind: Literal["lootbox", "crate"]
    couple_lootbox_bonus: int
    checklist_bonus_coins: int
    next_reset_ts: int


@dataclass(slots=True)
class HuntOutcome:
    caught: list[str]
    cost_paid: int
    lootbox_dropped: bool
    charm_used: bool
    checklist_bonus_coins: int = 0


def set_wallet_cash(user: UserEconomy, amount: int) -> int:
    val = int(amount)
    user.wallet = user.balance = val
    return val


def add_wallet_cash(user: UserEconomy, delta: int) -> int:
    step = int(delta)
    if user.infinite_balance and step < 0:
        return user.wallet
    return set_wallet_cash(user, user.wallet + step)


def sync_zoo_wallet(user: UserEconomy, zoo: UserZooData) -> None:
    if user.essence == 0 and zoo.essence > 0:
        user.essence = zoo.essence
    else:
        zoo.essence = user.essence

    if user.lootboxes == 0 and zoo.lootboxes > 0:
        user.lootboxes = zoo.lootboxes
    else:
        zoo.lootboxes = user.lootboxes

    if user.weapon_crates == 0 and zoo.weapon_crates > 0:
        user.weapon_crates = zoo.weapon_crates
    else:
        zoo.weapon_crates = user.weapon_crates

    if user.weapon_shards == 0 and zoo.weapon_shards > 0:
        user.weapon_shards = zoo.weapon_shards
    else:
        zoo.weapon_shards = user.weapon_shards


def parse_amount(raw: str | int, max_value: int | None = None) -> int:
    if max_value is not None and max_value < 0:
        raise ValueError("negative amount limit")
    token = str(raw).strip().lower()
    if token in {"all", "max", "half"}:
        if max_value is None:
            raise ValueError("keyword amount requires max_value")
        return max_value // 2 if token == "half" else max_value
    match = AMOUNT_RE.fullmatch(token) if len(token) <= 32 else None
    if not match:
        raise ValueError("invalid amount")
    digits, fraction, suffix = match.groups()
    places = {"": 0, "k": 3, "m": 6, "b": 9}[suffix]
    fraction = (fraction or "").rstrip("0")
    if len(fraction) > places:
        raise ValueError("fractional MoonCoin")
    value = int(digits.replace(",", "") + fraction.ljust(places, "0"))
    if value > (2**63 - 1 if max_value is None else max_value):
        raise ValueError("exceeds available amount")
    return value


def parse_wager_amount(
    raw: str | int,
    wallet: int,
    bank: int = 0,
    *,
    bank_bet: bool = False,
    min_entry: int = ECON.MIN_ARCADE_ENTRY,
    max_entry: int = ECON.MAX_ARCADE_ENTRY,
) -> int:
    del bank
    token = str(raw).strip().lower()
    available = min(max(0, wallet), max_entry) if token in {"all", "max"} else max(0, wallet)
    amount = parse_amount(token, available)
    if bank_bet or not min_entry <= amount <= max_entry:
        raise ValueError("invalid wallet wager")
    return amount


def checked_amount(
    raw: str | int, available: int | None, *, zero: bool = False
) -> int:
    try:
        amount = parse_amount(raw, available)
    except ValueError as exc:
        raise Problem.from_key("owo.amount") from exc
    if amount <= 0 and not (zero and amount == 0):
        raise Problem.from_key("owo.amount")
    return amount


def parse_setbal_inputs(
    first: str | int,
    second: str | int | None = "set",
    *,
    max_amount: int = 100_000_000_000,
) -> tuple[Literal["set", "add", "remove"], bool, int]:
    a = " ".join(str(first).strip().split())
    b = " ".join(str(second).strip().split()) if second is not None else "set"
    combined = f"{a} {b}".strip().lower()
    if combined in INFINITE_KEYWORDS:
        raw_action = "set"
        raw_amount = combined
    elif a.lower() in SETBAL_ACTION_ALIASES and (
        not b or b.lower() not in SETBAL_ACTION_ALIASES
    ):
        raw_action = a.lower()
        raw_amount = b
    else:
        raw_amount = a
        raw_action = b.lower() if b else "set"

    norm_action = SETBAL_ACTION_ALIASES.get(raw_action)
    if norm_action is None:
        raise Problem.from_key("economy.err.setbal_action")

    if is_infinite_keyword(raw_amount):
        return norm_action, True, 0

    amt_token = raw_amount.strip()
    if not amt_token:
        raise Problem.from_key("owo.amount")
    sign = -1 if amt_token.startswith("-") else 1
    unsigned = amt_token[1:].strip() if amt_token[:1] in "+-" else amt_token
    if not unsigned or unsigned.lower() in {"all", "max", "half"}:
        raise Problem.from_key("owo.amount")
    try:
        unbounded = parse_amount(unsigned, None)
    except ValueError as exc:
        raise Problem.from_key("owo.amount") from exc
    if unbounded > max_amount:
        raise Problem.from_key(
            "economy.err.admin_amount_range", max_amount=max_amount
        )
    return norm_action, False, sign * unbounded


def is_amount_token(token: str) -> bool:
    cleaned = token.strip().lower()
    if not cleaned or MENTION_RE.fullmatch(cleaned):
        return False
    if cleaned in {"all", "max", "half"}:
        return True
    # Raw 15..20 digit Discord snowflakes should be treated as user IDs when paired with an amount.
    if cleaned.isdigit() and 15 <= len(cleaned) <= 20:
        return False
    try:
        return parse_amount(cleaned, 10**15) > 0
    except ValueError:
        return False


def parse_give_arguments(first: str, second: str) -> tuple[str, str]:
    """Normalize `(arg1, arg2)` into `(target_token, amount_token)` for `mgive`."""
    a = first.strip()
    b = second.strip()
    if MENTION_RE.fullmatch(a):
        return a, b
    if MENTION_RE.fullmatch(b):
        return b, a
    a_amt = is_amount_token(a)
    b_amt = is_amount_token(b)
    if a_amt and not b_amt:
        return b, a
    return a, b


def is_bot_command_text(
    content: str,
    *,
    prefix: str = "m!",
    known_commands: set[str] | frozenset[str] = DEFAULT_KNOWN_COMMANDS,
) -> bool:
    stripped = content.strip()
    if not stripped:
        return True
    lower = stripped.lower()
    norm_prefix = (prefix or "m!").lower()
    if lower.startswith(("/", norm_prefix)):
        return True
    first_word = lower.split(maxsplit=1)[0]
    if first_word.startswith("m") and len(first_word) > 1:
        candidate = first_word[1:]
        if candidate in known_commands:
            return True
    return False


async def apply_xp_gain(
    tx: Transaction,
    user: UserEconomy,
    raw_xp: int,
    *,
    now: float,
    clamp_daily: bool = True,
    preserve_first_chat: bool = False,
) -> LevelUpOutcome:
    today_vn = vn_date_str(now)
    if user.xp_day_vn != today_vn:
        user.xp_day_vn = today_vn
        user.xp_today = 0
        if preserve_first_chat and user.chat_first_day_vn != today_vn:
            user.chat_first_day_vn = f"pending:{today_vn}"

    base_xp = max(0, int(raw_xp))
    if base_xp > 0:
        tet_pct = await get_user_tet_buff(
            tx, user.guild_id, user.id, "xp_boost", now
        )
        if tet_pct > 0:
            base_xp = round(base_xp * (1.0 + tet_pct / 100.0))

    if clamp_daily:
        remaining = max(0, ECON.DAILY_XP_CAP - user.xp_today)
        xp_added = min(base_xp, remaining)
        user.xp_today += xp_added
    else:
        xp_added = base_xp

    old_level = user.level
    levels_gained: list[int] = []
    coins_rewarded = 0
    boxes_rewarded = 0
    crates_rewarded = 0

    user.xp += xp_added
    while user.xp >= xp_needed_for_level(user.level):
        user.xp -= xp_needed_for_level(user.level)
        user.level += 1
        coins, boxes, crates = level_up_reward(user.level)
        levels_gained.append(user.level)
        coins_rewarded += coins
        boxes_rewarded += boxes
        crates_rewarded += crates
        add_wallet_cash(user, coins)
        user.lootboxes += boxes
        user.weapon_crates += crates
        await tx.log_economy_ledger(
            user.guild_id,
            user.id,
            delta=coins,
            account="wallet",
            reason="level_up",
            balance_after=user.wallet,
            ts=now,
        )

    if boxes_rewarded or crates_rewarded:
        zoo = await tx.find(UserZooData, user.guild_id, user.id)
        if zoo is not None:
            zoo.lootboxes = user.lootboxes
            zoo.weapon_crates = user.weapon_crates
            await tx.put(zoo)

    return LevelUpOutcome(
        xp_added=xp_added,
        old_level=old_level,
        new_level=user.level,
        levels_gained=levels_gained,
        coins_rewarded=coins_rewarded,
        lootboxes_rewarded=boxes_rewarded,
        crates_rewarded=crates_rewarded,
    )


async def gain_chat_xp(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    content: str,
    *,
    now: float,
    rng: random.Random,
    prefix: str = "m!",
    is_bot: bool = False,
    is_dm: bool = False,
    channel_banned: bool = False,
    known_commands: set[str] | frozenset[str] = DEFAULT_KNOWN_COMMANDS,
) -> LevelUpOutcome | None:
    if is_bot or is_dm or channel_banned:
        return None
    if is_bot_command_text(content, prefix=prefix, known_commands=known_commands):
        return None

    user = await tx.get(UserEconomy, guild_id, user_id)
    if user.xp_banned_until and now < user.xp_banned_until:
        return None

    last_xp = user.last_xp_at or float(user.timers.get("chat", 0))
    if last_xp > 0 and (now - last_xp) < ECON.XP_COOLDOWN_SECONDS:
        return None

    today_vn = vn_date_str(now)
    is_first_today = False
    if user.xp_day_vn != today_vn:
        user.xp_day_vn = today_vn
        user.xp_today = 0
        is_first_today = True
    elif user.chat_first_day_vn == f"pending:{today_vn}":
        is_first_today = True

    remaining = max(0, ECON.DAILY_XP_CAP - user.xp_today)
    if remaining == 0:
        return None

    raw_gain = rng.randint(ECON.XP_MIN, ECON.XP_MAX) + (
        ECON.FIRST_MESSAGE_XP if is_first_today else 0
    )
    clamped_gain = min(raw_gain, remaining)

    user.chat_first_day_vn = today_vn
    user.last_xp_at = float(now)
    user.timers["chat"] = int(now)

    outcome = await apply_xp_gain(tx, user, clamped_gain, now=now, clamp_daily=True)
    outcome.is_first_message_today = is_first_today
    await tx.put(user)
    return outcome


def ensure_daily_quests(
    user: UserEconomy, progress: DailyQuestProgress, now: float
) -> str:
    today_vn = vn_date_str(now)
    if progress.day_vn != today_vn or len(progress.tasks) != 3:
        progress.day_vn = today_vn
        seed = f"{progress.guild_id}:{progress.id}:{today_vn}"
        chosen_keys = random.Random(seed).sample(
            ["hunt", "cookie", "open_box", "battle"], 3
        )
        progress.tasks = [
            {
                "key": key,
                "target": QUEST_POOL[key].target,
                "progress": 0,
                "claimed": False,
                "reward_coins": QUEST_POOL[key].reward_coins,
                "reward_xp": QUEST_POOL[key].reward_xp,
                "reward_crates": QUEST_POOL[key].reward_crates,
            }
            for key in chosen_keys
        ]
        progress.checklist_flags = {
            "daily": user.daily_day_vn == today_vn,
            "say": False,
            "hunt": False,
            "cookie": user.cookie_sent_day_vn == today_vn,
            "quest": False,
        }
        progress.checklist_claimed = False
        user.quest_date = today_vn
        user.quests = chosen_keys
        user.activity = {}
        user.quest_claims = []
    return today_vn


async def maybe_claim_checklist(
    tx: Transaction,
    user: UserEconomy,
    progress: DailyQuestProgress,
    *,
    now: float,
    rng: random.Random,
) -> int:
    ensure_daily_quests(user, progress, now)
    if progress.checklist_claimed:
        return 0
    if not all(
        progress.checklist_flags.get(flag, False)
        for flag in ("daily", "say", "hunt", "cookie", "quest")
    ):
        return 0

    progress.checklist_claimed = True
    coins = ECON.CHECKLIST_REWARD_COINS
    add_wallet_cash(user, coins)
    await tx.log_economy_ledger(
        user.guild_id,
        user.id,
        delta=coins,
        account="wallet",
        reason="checklist_bonus",
        balance_after=user.wallet,
        ts=now,
    )
    if rng.choice(("lootbox", "crate")) == "lootbox":
        user.lootboxes += 1
    else:
        user.weapon_crates += 1
    zoo = await tx.find(UserZooData, user.guild_id, user.id)
    if zoo is not None:
        zoo.lootboxes = user.lootboxes
        zoo.weapon_crates = user.weapon_crates
        await tx.put(zoo)
    return coins


async def record_daily_action(
    tx: Transaction,
    user: UserEconomy,
    progress: DailyQuestProgress,
    action: str,
    *,
    amount: int = 1,
    now: float,
    rng: random.Random,
) -> int:
    ensure_daily_quests(user, progress, now)
    step = max(1, int(amount))
    user.activity[action] = user.activity.get(action, 0) + step

    if action in ("daily", "say", "hunt", "cookie"):
        progress.checklist_flags[action] = True

    for task in progress.tasks:
        if task.get("key") == action and not task.get("claimed", False):
            target = int(task.get("target", 1))
            task["progress"] = min(target, int(task.get("progress", 0)) + step)
            if task["progress"] >= target:
                task["claimed"] = True
                if action not in user.quest_claims:
                    user.quest_claims.append(action)
                q_coins = int(task.get("reward_coins", 0))
                q_xp = int(task.get("reward_xp", 0))
                q_crates = int(task.get("reward_crates", 0))
                if q_coins > 0:
                    add_wallet_cash(user, q_coins)
                    await tx.log_economy_ledger(
                        user.guild_id,
                        user.id,
                        delta=q_coins,
                        account="wallet",
                        reason=f"quest:{action}",
                        balance_after=user.wallet,
                        ts=now,
                    )
                if q_crates > 0:
                    user.weapon_crates += q_crates
                    zoo = await tx.find(UserZooData, user.guild_id, user.id)
                    if zoo is not None:
                        zoo.weapon_crates = user.weapon_crates
                        await tx.put(zoo)
                if q_xp > 0:
                    await apply_xp_gain(
                        tx, user, q_xp, now=now, clamp_daily=True, preserve_first_chat=True
                    )

    if progress.tasks and all(bool(t_item.get("claimed")) for t_item in progress.tasks):
        progress.checklist_flags["quest"] = True

    return await maybe_claim_checklist(tx, user, progress, now=now, rng=rng)


async def process_say_trigger(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    content: str,
    *,
    now: float,
    rng: random.Random,
    prefix: str = "m!",
    is_bot: bool = False,
    is_dm: bool = False,
    channel_banned: bool = False,
    known_commands: set[str] | frozenset[str] = DEFAULT_KNOWN_COMMANDS,
) -> int | None:
    if is_bot or is_dm or channel_banned:
        return None
    if is_bot_command_text(content, prefix=prefix, known_commands=known_commands):
        return None
    if not SAY_TRIGGER_RE.search(content):
        return None

    user = await tx.get(UserEconomy, guild_id, user_id)
    if user.last_say_at > 0 and (now - user.last_say_at) < ECON.SAY_TRIGGER_COOLDOWN_SECONDS:
        return None

    user.last_say_at = float(now)
    reward = ECON.SAY_TRIGGER_REWARD
    add_wallet_cash(user, reward)
    await tx.log_economy_ledger(
        guild_id,
        user_id,
        delta=reward,
        account="wallet",
        reason="say_trigger",
        balance_after=user.wallet,
        ts=now,
    )
    progress = await tx.get(DailyQuestProgress, guild_id, user_id)
    bonus = await record_daily_action(tx, user, progress, "say", now=now, rng=rng)
    await tx.put(progress)
    await tx.put(user)
    return reward + bonus


async def claim_daily(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    *,
    now: float,
    rng: random.Random,
    is_booster: bool = False,
) -> DailyClaimOutcome:
    today_vn, next_midnight = vn_day_bounds(now)
    yesterday_vn = vn_yesterday_str(now)

    user = await tx.get(UserEconomy, guild_id, user_id)
    last_day = user.daily_day_vn
    if not last_day and "daily" in user.timers:
        last_day = vn_date_str(user.timers["daily"])

    if last_day == today_vn:
        raise Problem.from_key("economy.err.daily_cooldown", ready=next_midnight)

    streak = (user.daily_streak + 1) if last_day == yesterday_vn else 1
    user.daily_day_vn = today_vn
    user.daily_streak = user.streak = streak
    user.timers["daily"] = int(now)

    base_coins = (
        ECON.DAILY_BASE
        + min(streak - 1, ECON.DAILY_STREAK_CAP) * ECON.DAILY_STREAK_STEP
    )
    credited_base = base_coins * (ECON.BOOSTER_DAILY_MULTIPLIER if is_booster else 1)

    couple = (
        await tx.find(CoupleData, guild_id, user.couple) if user.couple else None
    )
    house_bonus = (
        credited_base * 5 * couple.tier // 100
        if couple is not None and couple.tier > 0
        else 0
    )

    couple_daily_bonus = 0
    couple_lootbox_bonus = 0
    if couple is not None and user_id in couple.partners:
        partner_ids = [pid for pid in couple.partners if pid != user_id]
        if partner_ids:
            partner = await tx.find(UserEconomy, guild_id, partner_ids[0])
            if partner is not None:
                p_day = partner.daily_day_vn or (
                    vn_date_str(partner.timers["daily"])
                    if "daily" in partner.timers
                    else ""
                )
                if p_day == today_vn:
                    couple_daily_bonus = ECON.MARRIAGE_DAILY_BONUS
                    couple_lootbox_bonus = 1

    primary_coins = credited_base + house_bonus
    add_wallet_cash(user, primary_coins)
    await tx.log_economy_ledger(
        guild_id,
        user_id,
        delta=primary_coins,
        account="wallet",
        reason="daily",
        balance_after=user.wallet,
        ts=now,
    )
    if couple_daily_bonus > 0:
        add_wallet_cash(user, couple_daily_bonus)
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=couple_daily_bonus,
            account="wallet",
            reason="daily_couple_bonus",
            balance_after=user.wallet,
            ts=now,
        )

    box_kind: Literal["lootbox", "crate"] = rng.choice(("lootbox", "crate"))
    if box_kind == "lootbox":
        user.lootboxes += 1 + couple_lootbox_bonus
    else:
        user.weapon_crates += 1
        user.lootboxes += couple_lootbox_bonus

    zoo = await tx.find(UserZooData, guild_id, user_id)
    if zoo is not None:
        zoo.lootboxes = user.lootboxes
        zoo.weapon_crates = user.weapon_crates
        await tx.put(zoo)

    xp_outcome = await apply_xp_gain(
        tx,
        user,
        ECON.DAILY_XP,
        now=now,
        clamp_daily=True,
        preserve_first_chat=True,
    )

    progress = await tx.get(DailyQuestProgress, guild_id, user_id)
    checklist_bonus = await record_daily_action(
        tx, user, progress, "daily", now=now, rng=rng
    )
    await tx.put(progress)
    await tx.put(user)

    return DailyClaimOutcome(
        streak=streak,
        base_coins=credited_base,
        booster_applied=is_booster,
        house_bonus=house_bonus,
        couple_daily_bonus=couple_daily_bonus,
        total_coins=primary_coins + couple_daily_bonus,
        xp_outcome=xp_outcome,
        box_kind=box_kind,
        couple_lootbox_bonus=couple_lootbox_bonus,
        checklist_bonus_coins=checklist_bonus,
        next_reset_ts=next_midnight,
    )


def refresh_give_quota(user: UserEconomy, today_vn: str) -> None:
    day = user.give_day_vn or user.daily_limit_date
    if day != today_vn:
        user.give_day_vn = user.daily_limit_date = today_vn
        user.give_sent_today = user.daily_given_amount = 0
        user.give_recv_today = user.daily_received_amount = 0
    else:
        user.give_day_vn = user.daily_limit_date = today_vn
        sent = max(user.give_sent_today, user.daily_given_amount)
        recv = max(user.give_recv_today, user.daily_received_amount)
        user.give_sent_today = user.daily_given_amount = sent
        user.give_recv_today = user.daily_received_amount = recv


def validate_and_apply_give(
    sender: UserEconomy,
    receiver: UserEconomy,
    raw_amount: str | int,
    *,
    sender_exempt: bool,
    receiver_exempt: bool | None = None,
    owner_unlimited: bool = False,
    sender_is_owner: bool = False,
    now: float,
) -> int:
    if sender.id == receiver.id:
        raise Problem.from_key("economy.err.choose_other")
    if is_infinite_keyword(raw_amount):
        raise Problem.from_key("economy.err.give_no_inf")
    if not sender_is_owner:
        ensure_not_in_debt(sender)
    ensure_receiver_not_in_debt(receiver)

    sender_inf = bool(sender.infinite_balance or sender_is_owner)
    if sender_inf:
        token_norm = str(raw_amount).strip().lower()
        if token_norm in {"all", "max", "half"}:
            raise Problem.from_key("economy.err.give_inf_specify_amount")
        max_cap = None if (owner_unlimited or sender_is_owner) else 1_000_000_000
        amount = checked_amount(raw_amount, max_cap)
    else:
        max_cap = (
            sender.wallet
            if owner_unlimited
            else min(sender.wallet, 1_000_000_000)
        )
        amount = checked_amount(raw_amount, max_cap)

    today_vn, next_midnight = vn_day_bounds(now)
    refresh_give_quota(sender, today_vn)
    refresh_give_quota(receiver, today_vn)
    if receiver_exempt is None:
        receiver_exempt = sender_exempt
    sender_exempt = bool(sender_exempt or sender.infinite_exp or sender_is_owner)
    receiver_exempt = bool(receiver_exempt or receiver.infinite_exp)

    if not owner_unlimited:
        if not sender_exempt:
            sender_limit = daily_give_limit(sender.level)
            remaining_send = max(0, sender_limit - sender.give_sent_today)
            if amount > remaining_send:
                raise Problem.from_key(
                    "owo.quota", remaining=remaining_send, reset=next_midnight
                )

        if not receiver_exempt:
            receiver_limit = daily_give_limit(receiver.level)
            remaining_recv = max(0, receiver_limit - receiver.give_recv_today)
            if amount > remaining_recv:
                raise Problem.from_key(
                    "owo.quota", remaining=remaining_recv, reset=next_midnight
                )

        if not sender_exempt:
            sender.give_sent_today += amount
            sender.daily_given_amount = sender.give_sent_today
        if not receiver_exempt:
            receiver.give_recv_today += amount
            receiver.daily_received_amount = receiver.give_recv_today

    if not sender_inf:
        add_wallet_cash(sender, -amount)
    if not receiver.infinite_balance:
        add_wallet_cash(receiver, amount)
    return amount


async def transfer_give(
    tx: Transaction,
    guild_id: int,
    sender_id: int,
    receiver_id: int,
    raw_amount: str | int,
    *,
    sender_exempt: bool,
    receiver_exempt: bool | None = None,
    owner_unlimited: bool = False,
    sender_is_owner: bool = False,
    receiver_is_bot: bool = False,
    now: float,
) -> int:
    if receiver_is_bot:
        raise Problem.from_key("economy.err.human_member")
    if sender_id == receiver_id:
        raise Problem.from_key("economy.err.choose_other")

    sender = await tx.get(UserEconomy, guild_id, sender_id)
    receiver = await tx.get(UserEconomy, guild_id, receiver_id)
    amount = validate_and_apply_give(
        sender,
        receiver,
        raw_amount,
        sender_exempt=sender_exempt,
        receiver_exempt=receiver_exempt,
        owner_unlimited=owner_unlimited,
        sender_is_owner=sender_is_owner,
        now=now,
    )
    if not sender.infinite_balance:
        await tx.log_economy_ledger(
            guild_id,
            sender_id,
            delta=-amount,
            account="wallet",
            reason=f"give:{receiver_id}",
            balance_after=sender.wallet,
            ts=now,
        )
    if not receiver.infinite_balance:
        await tx.log_economy_ledger(
            guild_id,
            receiver_id,
            delta=amount,
            account="wallet",
            reason=f"recv:{sender_id}",
            balance_after=receiver.wallet,
            ts=now,
        )
    await tx.put(sender)
    await tx.put(receiver)
    return amount


async def move_personal_bank(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    action: Literal["deposit", "withdraw"],
    raw_amount: str | int,
    *,
    now: float,
) -> tuple[int, UserEconomy]:
    if is_infinite_keyword(raw_amount):
        raise Problem.from_key("owo.amount")
    user = await tx.get(UserEconomy, guild_id, user_id)
    if action == "deposit":
        ensure_not_in_debt(user)
        if user.infinite_balance:
            if str(raw_amount).strip().lower() in {"all", "max", "half"}:
                raise Problem.from_key("economy.err.give_inf_specify_amount")
            moved = checked_amount(raw_amount, 1_000_000_000)
        else:
            moved = checked_amount(raw_amount, user.wallet)
        if not user.infinite_balance:
            add_wallet_cash(user, -moved)
            await tx.log_economy_ledger(
                guild_id,
                user_id,
                delta=-moved,
                account="wallet",
                reason="bank_deposit",
                balance_after=user.wallet,
                ts=now,
            )
        user.bank += moved
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=moved,
            account="bank",
            reason="bank_deposit",
            balance_after=user.bank,
            ts=now,
        )
    else:
        moved = checked_amount(raw_amount, user.bank)
        user.bank -= moved
        if not user.infinite_balance:
            add_wallet_cash(user, moved)
            await tx.log_economy_ledger(
                guild_id,
                user_id,
                delta=moved,
                account="wallet",
                reason="bank_withdraw",
                balance_after=user.wallet,
                ts=now,
            )
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=-moved,
            account="bank",
            reason="bank_withdraw",
            balance_after=user.bank,
            ts=now,
        )
    await tx.put(user)
    return moved, user


async def manual_hunt(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    *,
    now: float,
    rng: random.Random,
) -> HuntOutcome:
    from bot.services.zoo import catch_animals

    user = await tx.get(UserEconomy, guild_id, user_id)
    zoo = await tx.get(UserZooData, guild_id, user_id)
    sync_zoo_wallet(user, zoo)

    ready = user.timers.get("hunt", -ECON.HUNT_COOLDOWN_SECONDS) + ECON.HUNT_COOLDOWN_SECONDS
    if int(now) < ready:
        raise Problem.from_key("owo.wait", ready=ready)

    in_debt = not user.infinite_balance and user.wallet < 0
    if not in_debt and not user.infinite_balance and user.wallet < ECON.MANUAL_HUNT_COST:
        raise Problem.from_key(
            "economy.err.insufficient",
            amount=ECON.MANUAL_HUNT_COST,
            balance=user.wallet,
        )

    user.timers["hunt"] = int(now)
    cost_paid = 0 if (user.infinite_balance or in_debt) else ECON.MANUAL_HUNT_COST
    if cost_paid > 0:
        add_wallet_cash(user, -cost_paid)
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=-cost_paid,
            account="wallet",
            reason="hunt_cost",
            balance_after=user.wallet,
            ts=now,
        )

    charm_active = user.inventory.get("charm", 0) > 0 or user.inventory.get("luck_charm", 0) > 0
    caught = catch_animals(
        zoo,
        rng,
        1,
        luck=user.luck_points + (5 if charm_active else 0),
    )

    today_vn = vn_date_str(now)
    if user.hunt_boxes_day_vn != today_vn:
        user.hunt_boxes_day_vn = today_vn
        user.hunt_boxes_today = 0

    lootbox_dropped = False
    if (
        user.hunt_boxes_today < ECON.LOOTBOX_DAILY_CAP
        and rng.random() < ECON.LOOTBOX_DROP_CHANCE
    ):
        user.hunt_boxes_today += 1
        user.lootboxes += 1
        zoo.lootboxes = user.lootboxes
        lootbox_dropped = True

    progress = await tx.get(DailyQuestProgress, guild_id, user_id)
    checklist_bonus = await record_daily_action(
        tx, user, progress, "hunt", amount=1, now=now, rng=rng
    )
    zoo.lootboxes = user.lootboxes
    zoo.weapon_crates = user.weapon_crates
    await tx.put(progress)
    await tx.put(zoo)
    await tx.put(user)
    return HuntOutcome(
        caught=caught,
        cost_paid=cost_paid,
        lootbox_dropped=lootbox_dropped,
        charm_used=charm_active,
        checklist_bonus_coins=checklist_bonus,
    )


def set_animal_lock(zoo: UserZooData, selector: str, *, locked: bool) -> list[str]:
    from bot.services.zoo import resolve_species_keys

    keys = resolve_species_keys(selector)
    if not keys:
        raise Problem.from_key("owo.slot")
    locked_set = set(zoo.locked_animals)
    changed: list[str] = []
    for key in keys:
        if locked:
            if key not in locked_set:
                locked_set.add(key)
            changed.append(key)
        else:
            locked_set.discard(key)
            changed.append(key)
    zoo.locked_animals = sorted(locked_set)
    return changed


async def sell_or_sacrifice_animals(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    selector: str,
    raw_qty: str = "all",
    *,
    sacrifice: bool,
    now: float,
) -> tuple[int, int]:
    from bot.services.zoo import convert_animals

    user = await tx.get(UserEconomy, guild_id, user_id)
    zoo = await tx.get(UserZooData, guild_id, user_id)
    sync_zoo_wallet(user, zoo)

    reward, count_used = convert_animals(zoo, selector, raw_qty, sacrifice=sacrifice)
    if sacrifice:
        user.essence += reward
        zoo.essence = user.essence
    else:
        add_wallet_cash(user, reward)
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=reward,
            account="wallet",
            reason="sell_animal",
            balance_after=user.wallet,
            ts=now,
        )
    await tx.put(zoo)
    await tx.put(user)
    return reward, count_used


async def dismantle_weapon(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    weapon_id: str,
) -> int:
    user = await tx.get(UserEconomy, guild_id, user_id)
    zoo = await tx.get(UserZooData, guild_id, user_id)
    sync_zoo_wallet(user, zoo)

    wid = str(weapon_id).strip().lstrip("#")
    if wid not in zoo.weapons:
        raise Problem.from_key("owo.slot")
    if wid in zoo.equipped.values():
        raise Problem.from_key("owo.weapon_equipped")

    power = int(zoo.weapons.pop(wid))
    shards = max(1, (power + 2) // 3)
    user.weapon_shards += shards
    zoo.weapon_shards = user.weapon_shards
    await tx.put(zoo)
    await tx.put(user)
    return shards


async def upgrade_huntbot_trait(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    trait: str,
    levels: int = 1,
    *,
    infinite_resources: bool = False,
) -> tuple[str, int, int, int]:
    norm_trait = trait.strip().lower()
    aliases = {
        "eff": "efficiency",
        "dur": "duration",
        "exp": "experience",
        "xp": "experience",
        "rad": "radar",
    }
    norm_trait = aliases.get(norm_trait, norm_trait)
    if norm_trait not in HUNTBOT_TRAITS:
        raise Problem.from_key("owo.huntbot_trait")
    if levels < 1:
        raise Problem.from_key("owo.amount")

    user = await tx.get(UserEconomy, guild_id, user_id)
    zoo = await tx.get(UserZooData, guild_id, user_id)
    state = await tx.get(HuntbotState, guild_id, user_id)
    sync_zoo_wallet(user, zoo)

    max_lv = HUNTBOT_MAX_LEVELS[norm_trait]
    before_lv = int(getattr(state, norm_trait))
    if before_lv >= max_lv:
        raise Problem.from_key("owo.huntbot_max", trait=norm_trait)

    spent = 0
    current_lv = before_lv
    for _ in range(min(levels, max_lv - before_lv)):
        step_cost = huntbot_upgrade_cost(norm_trait, current_lv)
        if not infinite_resources and (
            step_cost <= 0 or user.essence < spent + step_cost
        ):
            if current_lv == before_lv:
                raise Problem.from_key(
                    "owo.need_essence", needed=step_cost, essence=user.essence
                )
            break
        if not infinite_resources:
            spent += step_cost
        current_lv += 1

    if not infinite_resources:
        user.essence -= spent
        zoo.essence = user.essence
    setattr(state, norm_trait, current_lv)
    await tx.put(state)
    await tx.put(zoo)
    await tx.put(user)
    return norm_trait, before_lv, current_lv, spent


async def start_or_claim_huntbot(
    tx: Transaction,
    guild_id: int,
    user_id: int,
    budget_raw: str | None = None,
    *,
    now: float,
    rng: random.Random,
) -> dict[str, Any]:
    from bot.services.zoo import catch_animals

    user = await tx.get(UserEconomy, guild_id, user_id)
    zoo = await tx.get(UserZooData, guild_id, user_id)
    state = await tx.get(HuntbotState, guild_id, user_id)
    sync_zoo_wallet(user, zoo)

    # Legacy autohunt migration if active
    if state.run_ends_at == 0 and zoo.autohunt_ready > 0:
        state.run_ends_at = zoo.autohunt_ready
        state.run_started_at = max(0, zoo.autohunt_ready - zoo.autohunt_minutes * 60)
        state.run_animals = max(1, zoo.autohunt_minutes)
        state.run_seed = zoo.autohunt_seed
        zoo.autohunt_ready = zoo.autohunt_minutes = 0

    if state.run_ends_at > 0:
        if int(now) < state.run_ends_at:
            return {
                "status": "running",
                "state": state,
                "user": user,
                "ends_at": state.run_ends_at,
                "animals": state.run_animals,
            }
        elapsed_hours = max(
            0.05, (state.run_ends_at - state.run_started_at) / 3600.0
        )
        seeded_rng = random.Random(state.run_seed or int(now))
        caught = catch_animals(
            zoo,
            seeded_rng,
            state.run_animals,
            luck=user.luck_points,
            radar_level=state.radar,
        )
        essence_bonus = round(huntbot_gain_per_hour(state.gain) * elapsed_hours)
        xp_bonus = round(huntbot_xp_per_hour(state.experience) * elapsed_hours)
        user.essence += essence_bonus
        zoo.essence = user.essence
        xp_outcome = (
            await apply_xp_gain(
                tx, user, xp_bonus, now=now, clamp_daily=True, preserve_first_chat=True
            )
            if xp_bonus > 0
            else LevelUpOutcome(old_level=user.level, new_level=user.level)
        )
        state.run_started_at = 0
        state.run_ends_at = 0
        state.run_animals = 0
        state.run_cost_paid = 0
        state.run_seed = 0

        progress = await tx.get(DailyQuestProgress, guild_id, user_id)
        await record_daily_action(
            tx, user, progress, "hunt", amount=len(caught), now=now, rng=rng
        )
        await tx.put(progress)
        await tx.put(state)
        await tx.put(zoo)
        await tx.put(user)
        return {
            "status": "claimed",
            "state": state,
            "user": user,
            "caught": Counter(caught),
            "essence_bonus": essence_bonus,
            "xp_outcome": xp_outcome,
        }

    if budget_raw is None or not str(budget_raw).strip():
        return {"status": "idle", "state": state, "user": user}

    cost_per = huntbot_cost_per_animal(state.cost)
    max_animals = huntbot_max_animals(state.efficiency, state.duration)
    max_cost = max_animals * cost_per
    ensure_not_in_debt(user)
    if not user.infinite_balance and user.wallet < cost_per:
        raise Problem.from_key(
            "economy.err.insufficient", amount=cost_per, balance=user.wallet
        )

    token = str(budget_raw).strip().lower()
    if is_infinite_keyword(token):
        raise Problem.from_key("owo.amount")
    spend_cap = max_cost if user.infinite_balance else min(user.wallet, max_cost)
    coins_requested = checked_amount(token, spend_cap)
    animals = min(max_animals, coins_requested // cost_per)
    if animals < 1:
        raise Problem.from_key(
            "economy.err.insufficient", amount=cost_per, balance=user.wallet
        )
    actual_cost = animals * cost_per
    rate = huntbot_rate_per_hour(state.efficiency)
    max_secs = round(huntbot_max_hours(state.duration) * 3600)
    duration_secs = min(max_secs, max(60, round((animals / rate) * 3600)))

    if not user.infinite_balance:
        add_wallet_cash(user, -actual_cost)
        await tx.log_economy_ledger(
            guild_id,
            user_id,
            delta=-actual_cost,
            account="wallet",
            reason="huntbot_prepay",
            balance_after=user.wallet,
            ts=now,
        )
    state.run_started_at = int(now)
    state.run_ends_at = int(now) + duration_secs
    state.run_animals = animals
    state.run_cost_paid = actual_cost
    state.run_seed = rng.getrandbits(32)
    await tx.put(state)
    await tx.put(zoo)
    await tx.put(user)
    return {
        "status": "started",
        "state": state,
        "user": user,
        "animals": animals,
        "cost_paid": actual_cost,
        "ends_at": state.run_ends_at,
    }
