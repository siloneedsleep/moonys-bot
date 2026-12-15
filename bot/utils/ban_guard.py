from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import BotBanScope, UserBotBan
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import Handled, check_bot_admin, is_owner_equivalent
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.time_parser import parse_duration

if TYPE_CHECKING:
    from bot.main import Moonys

PERMANENT_DURATION_TOKENS: frozenset[str] = frozenset(
    {
        "perm",
        "permanent",
        "forever",
        "inf",
        "infinite",
        "none",
        "0",
        "vinhvien",
        "vĩnh viễn",
        "vinh vien",
        "vv",
    }
)

ADMIN_RECOVERY_COMMANDS: frozenset[str] = frozenset(
    {
        "unbanbot",
        "unbotban",
        "ubb",
        "banbot",
        "botban",
        "bban",
    }
)

ECONOMY_ALLOWED_UTILITY_COMMANDS: frozenset[str] = frozenset(
    {
        "help",
        "ping",
        "avatar",
        "fun avatar",
        "serverinfo",
        "userinfo",
        "staffinfo",
        "ownerinfo",
        "ask",
        "profile",
        "pf",
        "p",
        "hoso",
        "fun profile",
        "miniapp",
        "app",
        "activity",
        "web",
    }
)

ECONOMY_BANNED_COGS: frozenset[str] = frozenset(
    {
        "Economy",
        "Gacha",
        "Loan",
        "Gambling",
        "Marriage",
        "Animals",
        "Quests",
        "Progression",
        "Winter",
        "TetKitchen",
        "TetEvents",
    }
)

ECONOMY_BANNED_COMMANDS: frozenset[str] = frozenset(
    {
        "bal",
        "balance",
        "cash",
        "money",
        "daily",
        "work",
        "give",
        "pay",
        "drop",
        "shop",
        "cuahang",
        "buy",
        "mua",
        "inv",
        "inventory",
        "bag",
        "tui",
        "use",
        "xai",
        "dung",
        "gacha",
        "quay",
        "roll",
        "bank",
        "dep",
        "deposit",
        "with",
        "withdraw",
        "rob",
        "steal",
        "cuop",
        "setbal",
        "voan",
        "vay",
        "loan",
        "redeem",
        "giftcode",
        "nhapcode",
        "code",
        "slots",
        "slot",
        "coinflip",
        "cf",
        "flip",
        "blackjack",
        "bj",
        "mines",
        "highlow",
        "hl",
        "snailgarden",
        "snail",
        "lottery",
        "veso",
        "baucua",
        "lixi",
        "tettop",
        "nguyenlieu",
        "nl",
        "tuitet",
        "tui-tet",
        "goibanh",
        "gb",
        "beplua",
        "bep-lua",
        "traodoi",
        "td",
        "doinguyenlieu",
        "bepbanh",
        "bep",
        "tetchef",
        "marry",
        "love",
        "couple-bank",
        "couplebank",
        "home",
        "divorce",
        "hunt",
        "sell",
        "sacrifice",
        "autohunt",
        "huntbot",
        "zoo",
        "zoolock",
        "zoounlock",
        "moondex",
        "lootbox",
        "crate",
        "weapon",
        "equip",
        "dismantle",
        "team",
        "rename",
        "battle",
        "boss",
        "quests",
        "quest",
        "checklist",
        "top",
        "my",
        "cookie",
        "pray",
        "curse",
        "giftbox",
        "snowball",
        "snowman",
        "wintershop",
        "secretsanta",
        "wintertop",
        "winter",
        "winter snowball",
        "winter shop",
        "winter giftbox",
        "winter snowman",
        "winter santa",
        "winter hub",
        "winter top",
        "leaderboard",
        "lb",
        "bxh",
        "fun sell",
        "fun sacrifice",
        "fun huntbot",
        "fun quest",
        "fun checklist",
        "fun cookie",
        "fun pray",
        "fun curse",
        "fun top",
        "fun my",
    }
)


class BotBannedError(Handled, app_commands.CheckFailure):
    """Raised when an active UserBotBan blocks a command invocation."""

    def __init__(self, ban: UserBotBan) -> None:
        self.ban = ban
        super().__init__(f"Account banned ({ban.scope}): {ban.reason}")


def parse_ban_duration_seconds(raw: str) -> int | None:
    cleaned = " ".join(str(raw or "").strip().lower().split())
    if not cleaned or cleaned in PERMANENT_DURATION_TOKENS:
        return None
    return parse_duration(
        cleaned,
        min_seconds=60,
        max_seconds=3650 * 86400,
        range_error_key="botban.err.duration",
    )


def format_ban_expiry(expires_at: float | None, *, lang: str = DEFAULT_LANGUAGE) -> str:
    if expires_at is None or expires_at <= 0:
        return t(lang, "botban.permanent")
    ts = int(expires_at)
    return f"<t:{ts}:F> (<t:{ts}:R>)"


def format_ban_scope_label(scope: BotBanScope, *, lang: str = DEFAULT_LANGUAGE) -> str:
    if scope == "economy":
        return t(lang, "botban.scope_economy")
    return t(lang, "botban.scope_full")


def is_economy_banned_command(
    command_name: str | None,
    *,
    cmd: Any = None,
) -> bool:
    norm = " ".join((command_name or "").strip().lower().split())
    if not norm:
        return False
    if norm in ECONOMY_ALLOWED_UTILITY_COMMANDS:
        return False

    extras = getattr(cmd, "extras", None)
    if isinstance(extras, dict):
        cat = str(extras.get("category") or "").strip().upper()
        if cat in {"ECONOMY", "MARRIAGE"}:
            return True

    cog_name = getattr(cmd, "cog_name", None)
    if not cog_name:
        binding = getattr(cmd, "binding", None)
        if binding is not None:
            cog_name = getattr(binding, "__cog_name__", type(binding).__name__)
    if isinstance(cog_name, str) and cog_name in ECONOMY_BANNED_COGS:
        return True

    if norm in ECONOMY_BANNED_COMMANDS:
        return True
    root = norm.split()[0]
    return root in ECONOMY_BANNED_COMMANDS


def build_bot_banned_v2_view(
    ban: UserBotBan,
    *,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys BOT",
) -> BaseV2LayoutView:
    expiry_text = format_ban_expiry(ban.expires_at, lang=lang)
    safe_reason = discord.utils.escape_mentions(ban.reason)
    if ban.scope == "economy":
        return ComponentV2Factory.build_card(
            title=t(lang, "botban.blocked_economy_title"),
            sections=[
                t(
                    lang,
                    "botban.blocked_economy_body",
                    scope=format_ban_scope_label("economy", lang=lang),
                    reason=safe_reason,
                    expiry=expiry_text,
                )
            ],
            accent_color=V2Palette.DANGER,
            footer_text=t(lang, "botban.blocked_footer"),
            brand=brand,
            lang=lang,
        )
    return ComponentV2Factory.build_card(
        title=t(lang, "botban.blocked_full_title"),
        sections=[
            t(
                lang,
                "botban.blocked_full_body",
                scope=format_ban_scope_label("full", lang=lang),
                reason=safe_reason,
                expiry=expiry_text,
            )
        ],
        accent_color=V2Palette.DANGER,
        footer_text=t(lang, "botban.blocked_footer"),
        brand=brand,
        lang=lang,
    )


async def check_bot_ban(
    bot: Moonys,
    guild: discord.Guild | None,
    user: discord.abc.User | None,
    command_name: str | None,
    *,
    cmd: Any = None,
    now: float | None = None,
) -> UserBotBan | None:
    if guild is None or user is None or not hasattr(bot, "db"):
        return None
    norm = " ".join((command_name or "").strip().lower().split())
    if not norm:
        return None
    if await is_owner_equivalent(bot, guild, user):
        return None
    root = norm.split()[0]
    if root in ADMIN_RECOVERY_COMMANDS and await check_bot_admin(bot, user, guild):
        return None

    stamp = (
        float(now)
        if now is not None
        else float(bot.ledger.clock() if hasattr(bot, "ledger") else time.time())
    )
    ban = await bot.db.get_active_bot_ban(guild.id, user.id, now=stamp)
    if ban is None:
        return None
    if ban.scope == "full":
        return ban
    if is_economy_banned_command(norm, cmd=cmd):
        return ban
    return None


async def enforce_bot_ban(
    target: commands.Context[Any] | discord.Interaction,
) -> None:
    if isinstance(target, discord.Interaction):
        bot = cast("Moonys | None", getattr(target, "client", None))
        guild = getattr(target, "guild", None)
        user = getattr(target, "user", None)
        cmd = getattr(target, "command", None)
        qualified_name = getattr(cmd, "qualified_name", "") or ""
        is_slash = True
    else:
        if getattr(target, "_moonys_ban_checked", False):
            return
        bot = cast("Moonys | None", getattr(target, "bot", None))
        guild = getattr(target, "guild", None)
        user = getattr(target, "author", None)
        cmd = getattr(target, "command", None)
        qualified_name = getattr(cmd, "qualified_name", "") or ""
        is_slash = getattr(target, "interaction", None) is not None

    if guild is None or bot is None or user is None or not hasattr(bot, "db"):
        return
    if not qualified_name:
        return

    ban = await check_bot_ban(
        bot,
        guild,
        user,
        qualified_name,
        cmd=cmd,
    )
    if not isinstance(target, discord.Interaction):
        with_attr = cast(Any, target)
        try:
            with_attr._moonys_ban_checked = True
        except AttributeError:
            pass
    if ban is None:
        return

    lang = await guild_lang(bot, guild.id)
    view = build_bot_banned_v2_view(ban, lang=lang, brand=guild.name)
    if is_slash:
        await ComponentV2Factory.send_v2(
            target,
            view,
            private=True,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Thông báo tài khoản bị cấm sử dụng bot",
        )
    else:
        await ComponentV2Factory.send_v2(
            target,
            view,
            delete_after=12.0,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Thông báo tài khoản bị cấm sử dụng bot",
        )
    raise BotBannedError(ban)
