from __future__ import annotations

import time
from typing import TYPE_CHECKING, Literal

import discord

from bot.config import BUILTIN_STAFF_ROLE_IDS
from bot.database.adapter import Repository, Transaction
from bot.database.models import TicketConfig, TicketRecord
from bot.utils.checks import check_guild_owner

if TYPE_CHECKING:
    from bot.main import Moonys


async def ticket_staff(bot: Moonys, member: discord.Member, config: TicketConfig) -> bool:
    return (await check_guild_owner(bot, member.guild, member)
            or member.guild_permissions.manage_channels
            or member.guild_permissions.administrator
            or any(
                role.id in config.staff_role_ids or role.id in BUILTIN_STAFF_ROLE_IDS
                for role in member.roles
            ))


def validate_creation(config: TicketConfig, user_id: int, open_count: int) -> None:
    if not config.enabled:
        raise ValueError("disabled")
    if user_id in config.blacklisted_user_ids:
        raise ValueError("blacklisted")
    if open_count >= max(1, min(5, config.max_open_per_user)):
        raise ValueError("limit")


async def transition_ticket(
    repo: Repository, guild_id: int, ticket_id: int, actor_id: int,
    action: Literal["claim", "unclaim", "close", "reopen", "delete", "rate"], *,
    staff: bool, guild_owner: bool = False, reason: str = "", rating: int = 0,
    now: float | None = None,
) -> TicketRecord:
    timestamp = time.time() if now is None else now

    async def update(tx: Transaction) -> TicketRecord:
        ticket = await tx.find(TicketRecord, guild_id, ticket_id)
        if ticket is None:
            raise ValueError("not_found")
        if action == "rate":
            if ticket.opener_id != actor_id or ticket.status not in ("closed", "deleted") or ticket.rating is not None or not 1 <= rating <= 5:
                raise ValueError("rating_denied")
            ticket.rating = rating
        elif action == "claim":
            if not staff or ticket.status != "open" or ticket.claimed_by_id is not None:
                raise ValueError("claim_denied")
            ticket.claimed_by_id, ticket.claimed_at = actor_id, timestamp
        elif action == "unclaim":
            if not staff or ticket.status != "open" or ticket.claimed_by_id is None or (ticket.claimed_by_id != actor_id and not guild_owner):
                raise ValueError("unclaim_denied")
            ticket.claimed_by_id, ticket.claimed_at = None, None
        elif action == "close":
            if ticket.status != "open" or (not staff and ticket.opener_id != actor_id):
                raise ValueError("close_denied")
            ticket.status, ticket.closed_at, ticket.closed_by_id = "closed", timestamp, actor_id
            ticket.close_reason = (reason.strip() or "Đã hoàn tất hỗ trợ")[:1000]
        elif action == "reopen":
            if not staff or ticket.status != "closed":
                raise ValueError("reopen_denied")
            ticket.status, ticket.closed_at, ticket.closed_by_id, ticket.close_reason = "open", None, None, None
        elif action == "delete":
            if not staff or ticket.status != "closed" or not ticket.transcript_saved:
                raise ValueError("delete_denied")
            ticket.status = "deleted"
        await tx.put(ticket)
        return ticket

    return await repo.mutate(guild_id, (ticket_id,), update)
