from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import UserEconomy
from bot.economy.engine import format_mooncoin_balance
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import Handled, is_owner_equivalent
from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

OVERDUE_LOAN_ALLOWED_QUALIFIED_NAMES: frozenset[str] = frozenset(
    {
        "daily",
        "work",
        "redeem",
        "giftcode",
        "nhapcode",
        "code",
        "hunt",
        "sell",
        "sacrifice",
        "autohunt",
        "huntbot",
        "fun sell",
        "fun sacrifice",
        "fun huntbot",
        "quests",
        "quest",
        "checklist",
        "fun quest",
        "fun checklist",
        "giftbox",
        "snowball",
        "snowman",
        "winter giftbox",
        "winter snowball",
        "winter snowman",
        "profile",
        "pf",
        "p",
        "hoso",
        "fun profile",
        "setbal",
        "admin",
    }
)

DEBT_ALLOWED_QUALIFIED_NAMES: frozenset[str] = OVERDUE_LOAN_ALLOWED_QUALIFIED_NAMES | frozenset(
    {
        "bal",
        "balance",
        "level",
        "rank",
        "help",
        "miniapp",
        "app",
        "activity",
        "web",
    }
)

_ACTIVE_NOTIFICATION_CHANNEL: ContextVar[discord.abc.Messageable | None] = ContextVar(
    "moonys_debt_notify_channel", default=None
)


class DebtLockedError(Handled, app_commands.CheckFailure):
    """Raised when an indebted member invokes a locked command."""

    def __init__(self, wallet: int) -> None:
        self.wallet = int(wallet)
        super().__init__(f"Account locked due to debt ({self.wallet})")


def is_user_in_debt(wallet: UserEconomy) -> bool:
    return not wallet.infinite_balance and int(wallet.wallet) < 0


def is_command_allowed_in_debt(qualified_name: str | None) -> bool:
    norm = " ".join((qualified_name or "").strip().lower().split())
    if not norm:
        return False
    if norm in DEBT_ALLOWED_QUALIFIED_NAMES:
        return True
    return norm.startswith("admin ")


def is_command_allowed_in_overdue_loan(qualified_name: str | None) -> bool:
    norm = " ".join((qualified_name or "").strip().lower().split())
    if not norm:
        return False
    if norm in OVERDUE_LOAN_ALLOWED_QUALIFIED_NAMES:
        return True
    return norm.startswith("admin ")


def set_active_notification_channel(
    channel: discord.abc.Messageable | None,
) -> None:
    _ACTIVE_NOTIFICATION_CHANNEL.set(channel)


@contextmanager
def debt_notification_scope(
    channel: discord.abc.Messageable | None,
) -> Iterator[None]:
    token = _ACTIVE_NOTIFICATION_CHANNEL.set(channel)
    try:
        yield
    finally:
        _ACTIVE_NOTIFICATION_CHANNEL.reset(token)


def build_debt_locked_v2_view(
    wallet_amount: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys BOT",
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "debt.lock_title"),
        sections=[
            t(
                lang,
                "debt.lock_body",
                debt=format_mooncoin_balance(wallet_amount, False),
            )
        ],
        accent_color=V2Palette.DANGER,
        footer_text=t(lang, "debt.lock_footer"),
        brand=brand,
        lang=lang,
    )


def build_profile_debt_lockout_v2_view(
    wallet_amount: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys BOT",
) -> BaseV2LayoutView:
    debt_val = wallet_amount if wallet_amount < 0 else -abs(wallet_amount)
    return ComponentV2Factory.build_card(
        title=t(lang, "debt.profile_lock_title"),
        sections=[
            t(
                lang,
                "debt.profile_lock_body",
                debt=format_mooncoin_balance(debt_val, False),
            )
        ],
        accent_color=V2Palette.DANGER,
        footer_text=t(lang, "debt.lock_footer"),
        brand=brand,
        lang=lang,
    )


def build_debt_cleared_v2_view(
    user_id: int,
    new_wallet: int,
    *,
    infinite: bool = False,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys BOT",
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "debt.cleared_title"),
        sections=[
            t(
                lang,
                "debt.cleared_body",
                user_id=user_id,
                balance=format_mooncoin_balance(new_wallet, infinite),
            )
        ],
        accent_color=V2Palette.SUCCESS,
        footer_text=t(lang, "debt.cleared_footer"),
        brand=brand,
        lang=lang,
    )


async def send_debt_cleared_notice(
    bot: Moonys,
    guild_id: int,
    user_id: int,
    new_wallet: int,
    *,
    infinite: bool = False,
    channel: discord.abc.Messageable | None = None,
) -> bool:
    target = channel if channel is not None else _ACTIVE_NOTIFICATION_CHANNEL.get()
    if target is None or not callable(getattr(target, "send", None)):
        return False
    lang = await guild_lang(bot, guild_id)
    guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
    brand = guild.name if guild is not None else "Moonys BOT"
    view = build_debt_cleared_v2_view(
        user_id,
        new_wallet,
        infinite=infinite,
        lang=lang,
        brand=brand,
    )
    try:
        await ComponentV2Factory.send_v2(
            target,
            view,
            allowed_mentions=discord.AllowedMentions(
                users=True,
                roles=False,
                everyone=False,
                replied_user=False,
            ),
            action="Thông báo đã xóa nợ",
        )
        return True
    except (discord.HTTPException, Problem):
        log.warning("Không thể gửi thông báo xóa nợ cho user %s", user_id)
        return False


async def enforce_debt_command_lock(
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
    if await is_owner_equivalent(bot, guild, user):
        return

    open_loan = await bot.db.get_active_or_overdue_loan(guild.id, user.id)
    is_overdue = open_loan is not None and open_loan.status == "overdue"
    if is_overdue:
        if is_command_allowed_in_overdue_loan(qualified_name):
            return
        wallet = await bot.db.get(UserEconomy, guild.id, user.id)
        effective_debt = (
            wallet.wallet
            if wallet.wallet < 0
            else -max(1, int(open_loan.remaining) if open_loan else 1)
        )
    else:
        if is_command_allowed_in_debt(qualified_name):
            return
        wallet = await bot.db.get(UserEconomy, guild.id, user.id)
        if not is_user_in_debt(wallet):
            return
        effective_debt = wallet.wallet

    lang = await guild_lang(bot, guild.id)
    view = build_debt_locked_v2_view(effective_debt, lang=lang, brand=guild.name)
    if is_slash:
        await ComponentV2Factory.send_v2(
            target,
            view,
            private=True,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Thông báo khóa lệnh do nợ tiền",
        )
    else:
        await ComponentV2Factory.send_v2(
            target,
            view,
            delete_after=12.0,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Thông báo khóa lệnh do nợ tiền",
        )
    raise DebtLockedError(effective_debt)
