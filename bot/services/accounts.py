from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

import discord
from discord.ext import commands

from bot.database.adapter import Repository, Transaction
from bot.database.models import UserEconomy
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import check_bot_admin, guild_of, is_owner_equivalent
from bot.utils.i18n import guild_lang, t

T = TypeVar("T")


async def accounts(
    repo: Repository, guild: int, ids: tuple[int, ...], change: Callable[..., T]
) -> T:
    async def update(tx: Transaction) -> T:
        rows = {
            uid: await tx.get(UserEconomy, guild, uid) for uid in dict.fromkeys(ids)
        }
        result = change(*(rows[uid] for uid in ids))
        for row in rows.values():
            await tx.put(row)
        return result

    return await repo.mutate(guild, ids, update)


async def is_give_unlimited_owner(
    bot: Any, guild: discord.Guild | None, user_id: int
) -> bool:
    return await is_owner_equivalent(bot, guild, int(user_id))


async def is_give_limit_exempt(bot, member: discord.Member) -> bool:
    return (
        await is_give_unlimited_owner(bot, member.guild, member.id)
        or member.guild_permissions.administrator
        or await check_bot_admin(bot, member, member.guild)
    )


async def card(ctx: commands.Context, title: str, body: str, **kwargs):
    lang = await guild_lang(ctx.bot, guild_of(ctx).id)
    view = ComponentV2Factory.build_card(
        title=t(lang, title), sections=[body], lang=lang, **kwargs
    )
    return await ComponentV2Factory.send_v2(
        ctx, view, allowed_mentions=discord.AllowedMentions.none()
    )
