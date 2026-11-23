from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

import discord

from bot.utils.discord_io import extract_retry_after

ROLE_LIMIT = 250
ICON_LIMIT = 256 * 1024
PACE_SECONDS = 0.45
RETRY_LIMIT_SECONDS = 25
log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PlannedRole:
    id: int
    name: str
    color: discord.Colour
    hoist: bool
    mentionable: bool
    permissions: int
    trimmed: bool
    icon: discord.Asset | str | None


@dataclass(frozen=True, slots=True)
class RoleCopyPlan:
    to_create: tuple[PlannedRole, ...]
    skipped_existing: tuple[str, ...]
    skipped_system: tuple[str, ...]
    skipped_capacity: tuple[str, ...]
    current_count: int

    @property
    def trimmed_count(self) -> int:
        return sum(role.trimmed for role in self.to_create)


def role_name(name: str) -> str:
    return name.strip().casefold()


def is_system_role(role: discord.Role) -> bool:
    return role.is_default() or role.managed or role.tags is not None


def build_role_copy_plan(
    source_roles: Sequence[discord.Role],
    target_roles: Sequence[discord.Role],
    bot_permissions: discord.Permissions,
    *,
    copy_permissions: bool = True,
) -> RoleCopyPlan:
    names = {role_name(role.name) for role in target_roles}
    create: list[PlannedRole] = []
    existing: list[str] = []
    system: list[str] = []
    capacity: list[str] = []
    slots = max(0, ROLE_LIMIT - len(target_roles))
    # Discord breaks equal positions by snowflake, with the older role higher.
    for role in sorted(source_roles, key=lambda role: (role.position, -role.id)):
        if is_system_role(role):
            system.append(role.name)
            continue
        name = role_name(role.name)
        if name in names:
            existing.append(role.name)
            continue
        names.add(name)
        if len(create) >= slots:
            capacity.append(role.name)
            continue
        original = role.permissions.value
        safe = (
            original
            if bot_permissions.administrator
            else original & bot_permissions.value
        )
        create.append(
            PlannedRole(
                role.id,
                role.name,
                role.color,
                role.hoist,
                role.mentionable,
                safe if copy_permissions else 0,
                copy_permissions and safe != original,
                role.unicode_emoji or role.icon,
            )
        )
    return RoleCopyPlan(
        tuple(create),
        tuple(existing),
        tuple(system),
        tuple(capacity),
        len(target_roles),
    )


def build_role_positions(
    created: Sequence[discord.Role],
    current_roles: Sequence[discord.Role],
    bot_top_position: int,
) -> dict[discord.abc.Snowflake, int]:
    created_ids = {role.id for role in created}
    # Reuse the slots already occupied by the new roles.
    slots = sorted(role.position for role in current_roles if role.id in created_ids)
    if (
        len(slots) != len(created)
        or len(set(slots)) != len(slots)
        or any(not 0 < slot < bot_top_position for slot in slots)
        or any(
            role.position in slots
            for role in current_roles
            if role.id not in created_ids
        )
    ):
        return {}
    return dict(zip(created, slots, strict=True))


@dataclass(frozen=True, slots=True)
class RoleCopyFailure:
    name: str
    key: str
    code: int = 0


@dataclass(slots=True)
class RoleCopyProgress:
    total: int
    started_at: float = field(default_factory=monotonic)
    created: list[discord.Role] = field(default_factory=list)
    failures: list[RoleCopyFailure] = field(default_factory=list)
    skipped_existing: int = 0
    skipped_system: int = 0
    current_name: str = ""
    status: Literal["done", "stopped", "rate_limit", "capacity", "permission"] = "done"
    hierarchy_warning: bool = False

    @property
    def processed(self) -> int:
        return (
            len(self.created)
            + len(self.failures)
            + self.skipped_existing
            + self.skipped_system
        )

    @property
    def elapsed(self) -> int:
        return int(monotonic() - self.started_at)


async def _read_icon(icon: discord.Asset | str | None) -> bytes | str | None:
    if icon is None or isinstance(icon, str):
        return icon
    try:
        data = await asyncio.wait_for(icon.read(), timeout=8)
    except (discord.DiscordException, OSError, TimeoutError):
        return None
    return data if len(data) <= ICON_LIMIT else None


async def _create_role(
    target: discord.Guild,
    role: PlannedRole,
    permissions: discord.Permissions,
    icon: bytes | str | None,
    reason: str,
) -> discord.Role:
    if icon is not None:
        try:
            return await target.create_role(
                name=role.name,
                color=role.color,
                hoist=role.hoist,
                mentionable=role.mentionable,
                permissions=permissions,
                reason=reason,
                display_icon=icon,
            )
        except (ValueError, TypeError):
            pass  # discord.py rejected the image data before submitting it.
        except discord.HTTPException as exc:
            # An invalid icon or a lost role-icon feature can be retried without the icon.
            if exc.status != 400 or exc.code not in {50035, 50101}:
                raise
    return await target.create_role(
        name=role.name,
        color=role.color,
        hoist=role.hoist,
        mentionable=role.mentionable,
        permissions=permissions,
        reason=reason,
    )


async def _sync_hierarchy(
    target: discord.Guild, created: list[discord.Role], reason: str
) -> bool:
    try:
        current = await target.fetch_roles()
        me = target.me
        top = next((role for role in current if me and role.id == me.top_role.id), None)
        if top is None:
            return False
        positions = build_role_positions(created, current, top.position)
        if not positions:
            return False
        await target.edit_role_positions(positions=positions, reason=reason)
    except (discord.HTTPException, discord.RateLimited) as exc:
        log.warning("Không thể đồng bộ thứ bậc role tại %s: %s", target.id, exc)
        return False
    return True


async def execute_role_copy(
    source: discord.Guild,
    target: discord.Guild,
    plan: RoleCopyPlan,
    initial_roles: Sequence[discord.Role],
    progress: RoleCopyProgress,
    abort_event: asyncio.Event,
    report: Callable[[], Awaitable[None]],
    *,
    invoker_id: int,
    copy_icons: bool,
    sync_hierarchy: bool,
) -> None:
    known_roles = {role.id: role for role in initial_roles}
    reason = f"Copy role từ {source.id} bởi {invoker_id}"
    for item in plan.to_create:
        if abort_event.is_set():
            progress.status = "stopped"
            break
        progress.current_name = item.name
        await report()
        if abort_event.is_set():
            progress.status = "stopped"
            break
        current_source = source.get_role(item.id)
        if current_source is None or is_system_role(current_source):
            progress.skipped_system += 1
            continue
        known_roles.update((role.id, role) for role in target.roles)
        if any(
            role_name(role.name) == role_name(item.name)
            for role in known_roles.values()
        ):
            progress.skipped_existing += 1
            continue
        if len(known_roles) >= ROLE_LIMIT:
            progress.status = "capacity"
            break
        me = target.me
        if me is None or not me.guild_permissions.manage_roles:
            progress.status = "permission"
            break
        permissions = me.guild_permissions
        safe = (
            item.permissions
            if permissions.administrator
            else item.permissions & permissions.value
        )
        icon = (
            await _read_icon(item.icon)
            if copy_icons and "ROLE_ICONS" in target.features
            else None
        )
        for attempt in range(2):
            try:
                created = await _create_role(
                    target, item, discord.Permissions(safe), icon, reason
                )
            except (discord.HTTPException, discord.RateLimited) as exc:
                if isinstance(exc, discord.HTTPException) and exc.code == 30005:
                    progress.status = "capacity"
                    break
                if isinstance(exc, discord.RateLimited) or exc.status == 429:
                    retry_after = extract_retry_after(exc)
                    if (
                        attempt
                        or retry_after is None
                        or not math.isfinite(retry_after)
                        or not 0 <= retry_after <= RETRY_LIMIT_SECONDS
                    ):
                        progress.status = "rate_limit"
                        break
                    # A rejected 429 attempt can be interrupted before the retry.
                    try:
                        await asyncio.wait_for(
                            abort_event.wait(), timeout=retry_after + 0.5
                        )
                    except TimeoutError:
                        continue
                    progress.status = "stopped"
                    break
                key = "forbidden" if isinstance(exc, discord.Forbidden) else "http"
                progress.failures.append(RoleCopyFailure(item.name, key, exc.code))
            else:
                known_roles[created.id] = created
                progress.created.append(created)
            break
        if progress.status != "done":
            break
        if progress.processed < progress.total and not abort_event.is_set():
            await asyncio.sleep(PACE_SECONDS)
    if (
        abort_event.is_set()
        and progress.processed < progress.total
        and progress.status == "done"
    ):
        progress.status = "stopped"
    if sync_hierarchy and len(progress.created) > 1:
        progress.current_name = ""
        progress.hierarchy_warning = (
            progress.status == "rate_limit"
            or not await _sync_hierarchy(target, progress.created, reason)
        )
