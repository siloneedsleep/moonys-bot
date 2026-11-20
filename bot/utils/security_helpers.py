from __future__ import annotations

import asyncio
import re
from collections import Counter, deque
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from time import monotonic
from weakref import WeakValueDictionary

import discord

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, api

PREFIX_TRIM = re.compile(r"[\d_.-]+$")
BATCH_CREATION_WINDOW = 600.0
BATCH_MIN_CLUSTER = 3


@dataclass(frozen=True, slots=True)
class JoinRecord:
    joined_at: float
    member_id: int
    username: str
    created_ts: float
    default_avatar: bool


@dataclass(frozen=True, slots=True)
class BatchSignals:
    prefix_cluster: int = 0
    prefix_stem: str = ""
    creation_cluster: int = 0
    default_avatar_wave: bool = False
    member_prefix_match: bool = False
    member_creation_match: bool = False
    signals: tuple[str, ...] = ()

    @property
    def coordinated(self) -> bool:
        return len(self.signals) >= 2


@dataclass(frozen=True, slots=True)
class ThreatAssessment:
    score: int
    factors: tuple[str, ...]


def username_stem(username: str) -> str:
    stem = PREFIX_TRIM.sub("", username.lower()).strip()
    if len(stem) >= 3:
        return stem
    clean = re.sub(r"[^a-z0-9]", "", username.lower())
    return clean[:5] if len(clean) >= 5 else ""


def detect_batch_signatures(
    records: Sequence[JoinRecord],
    current: JoinRecord,
    *,
    min_cluster: int = BATCH_MIN_CLUSTER,
) -> BatchSignals:
    unique: dict[int, JoinRecord] = {}
    for rec in records:
        unique[rec.member_id] = rec
    members_seen = list(unique.values())
    if len(members_seen) < min_cluster:
        return BatchSignals()

    stem_counts: Counter[str] = Counter()
    prefix5_counts: Counter[str] = Counter()
    for rec in members_seen:
        stem = username_stem(rec.username)
        if stem:
            stem_counts[stem] += 1
        if len(rec.username) >= 5:
            prefix5_counts[rec.username[:5]] += 1

    best_stem, best_stem_count = (
        stem_counts.most_common(1)[0] if stem_counts else ("", 0)
    )
    best_p5, best_p5_count = (
        prefix5_counts.most_common(1)[0] if prefix5_counts else ("", 0)
    )
    if best_p5_count > best_stem_count:
        prefix_stem, prefix_cluster = best_p5, best_p5_count
    else:
        prefix_stem, prefix_cluster = best_stem, best_stem_count

    current_stem = username_stem(current.username)
    member_prefix_match = prefix_cluster >= min_cluster and (
        (bool(current_stem) and stem_counts[current_stem] >= min_cluster)
        or (
            len(current.username) >= 5
            and prefix5_counts[current.username[:5]] >= min_cluster
        )
    )

    sorted_created = sorted(rec.created_ts for rec in members_seen)
    creation_cluster = 0
    left = 0
    for right, ts in enumerate(sorted_created):
        while ts - sorted_created[left] > BATCH_CREATION_WINDOW:
            left += 1
        creation_cluster = max(creation_cluster, right - left + 1)

    member_creation_count = sum(
        1
        for rec in members_seen
        if abs(rec.created_ts - current.created_ts) <= BATCH_CREATION_WINDOW
    )
    member_creation_match = member_creation_count >= min_cluster

    default_count = sum(1 for rec in members_seen if rec.default_avatar)
    default_avatar_wave = (
        default_count >= max(min_cluster, 4)
        and default_count / len(members_seen) >= 0.75
    )

    signals: list[str] = []
    if prefix_cluster >= min_cluster:
        signals.append(f"username prefix cluster '{prefix_stem}' ({prefix_cluster})")
    if creation_cluster >= min_cluster:
        signals.append(f"batch creation timestamps ({creation_cluster})")
    if default_avatar_wave:
        signals.append(f"default avatar wave ({default_count}/{len(members_seen)})")

    return BatchSignals(
        prefix_cluster=prefix_cluster if prefix_cluster >= min_cluster else 0,
        prefix_stem=prefix_stem if prefix_cluster >= min_cluster else "",
        creation_cluster=creation_cluster if creation_cluster >= min_cluster else 0,
        default_avatar_wave=default_avatar_wave,
        member_prefix_match=member_prefix_match,
        member_creation_match=member_creation_match,
        signals=tuple(signals),
    )


class JoinTracker:
    def __init__(self, *, max_entries: int = 500) -> None:
        self._records: dict[int, deque[JoinRecord]] = {}
        self._max_entries = max_entries
        self._cleanup_at = 0.0

    def record(
        self,
        guild_id: int,
        member: discord.Member,
        *,
        burst_window: int,
        slow_window: int,
        now: float | None = None,
    ) -> tuple[int, int, BatchSignals]:
        ts = monotonic() if now is None else now
        if ts >= self._cleanup_at:
            self._records = {
                gid: dq
                for gid, dq in self._records.items()
                if dq and dq[-1].joined_at >= ts - 3600
            }
            self._cleanup_at = ts + 300
        retention = max(slow_window, 180)
        dq = self._records.setdefault(guild_id, deque(maxlen=self._max_entries))
        while dq and dq[0].joined_at < ts - retention:
            dq.popleft()
        entry = JoinRecord(
            joined_at=ts,
            member_id=member.id,
            username=member.name.lower(),
            created_ts=member.created_at.timestamp(),
            default_avatar=member.avatar is None,
        )
        dq.append(entry)
        burst_cutoff = ts - burst_window
        slow_cutoff = ts - slow_window
        batch_cutoff = ts - min(slow_window, 180)
        burst_count = 0
        slow_count = 0
        recent_batch: list[JoinRecord] = []
        for rec in dq:
            if rec.joined_at >= slow_cutoff:
                slow_count += 1
            if rec.joined_at >= burst_cutoff:
                burst_count += 1
            if rec.joined_at >= batch_cutoff:
                recent_batch.append(rec)
        return burst_count, slow_count, detect_batch_signatures(recent_batch, entry)


def assess_member_threat(
    member: discord.Member,
    config: GuildConfig,
    *,
    burst_count: int = 1,
    slow_count: int = 1,
    batch: BatchSignals | None = None,
) -> ThreatAssessment:
    score = 0
    factors: list[str] = []

    age_seconds = max(0.0, (discord.utils.utcnow() - member.created_at).total_seconds())
    age_days = int(age_seconds // 86400)
    if config.age_days > 0:
        if age_seconds < 86400:
            score += 45
            factors.append("account age <1d")
        elif age_days < config.age_days:
            score += 35
            factors.append(f"account age {age_days}d")

    if member.avatar is None:
        score += 25
        factors.append("default avatar")

    flags = member.public_flags
    if flags.spammer:
        score += 45
        factors.append("Discord spammer flag")
    trusted_badge = any(
        (
            flags.staff,
            flags.partner,
            flags.early_supporter,
            flags.bug_hunter,
            flags.bug_hunter_level_2,
            flags.discord_certified_moderator,
            flags.early_verified_bot_developer,
            flags.verified_bot_developer,
        )
    )
    standard_badge = any(
        (
            flags.hypesquad,
            flags.hypesquad_balance,
            flags.hypesquad_bravery,
            flags.hypesquad_brilliance,
            flags.active_developer,
        )
    )
    if trusted_badge:
        score -= 20
    elif standard_badge:
        score -= 15
    elif flags.value == 0:
        score += 5
        factors.append("no public badges")

    burst_trigger = config.join_limit + 1
    slow_trigger = 3 * (config.join_limit + 1)
    if burst_count >= burst_trigger:
        score += 25
        factors.append(f"raid burst ({burst_count}/{config.join_window}s)")
    elif slow_count >= slow_trigger:
        score += 25
        factors.append(f"slow-drip raid ({slow_count}/{config.join_window * 10}s)")
    elif config.join_limit >= 2 and burst_count >= max(2, burst_trigger // 2):
        score += 10
        factors.append(f"elevated velocity ({burst_count}/{config.join_window}s)")

    if batch is not None:
        if batch.member_prefix_match:
            score += 15
            factors.append(
                f"prefix batch '{batch.prefix_stem}' ({batch.prefix_cluster})"
            )
        if batch.member_creation_match:
            score += 15
            factors.append(f"creation batch ({batch.creation_cluster})")
        if batch.default_avatar_wave and member.avatar is None:
            score += 10
            factors.append("default avatar wave")

    return ThreatAssessment(score=max(0, min(100, score)), factors=tuple(factors))


class Locks:
    def __init__(self) -> None:
        self._locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()

    def for_key(self, key: Hashable) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock


class Velocity:
    def __init__(self) -> None:
        self.events: dict[Hashable, deque[float]] = {}
        self.cleanup_at = 0.0

    def add(self, key: Hashable, seconds: int) -> int:
        now = monotonic()
        if now >= self.cleanup_at:
            self.events = {
                k: v for k, v in self.events.items() if v and v[-1] >= now - 3600
            }
            self.cleanup_at = now + 300
        events = self.events.setdefault(key, deque())
        while events and events[0] < now - seconds:
            events.popleft()
        events.append(now)
        return len(events)


def risk_factors(member: discord.Member, config: GuildConfig) -> list[str]:
    age = (discord.utils.utcnow() - member.created_at).days
    factors = []
    if age < config.age_days:
        factors.append(f"account age {age}d")
    if member.avatar is None:
        factors.append("no avatar")
    return factors


def check_target(member: discord.Member, actor: discord.Member | None = None) -> None:
    guild = member.guild
    if (
        member.id in (guild.owner_id, guild.me.id)
        or member.top_role >= guild.me.top_role
    ):
        raise Problem("That member is outside my role hierarchy.")
    if actor and (
        member == actor
        or (actor.id != guild.owner_id and member.top_role >= actor.top_role)
    ):
        raise Problem("Choose a member below your highest role.")


def assignable(member: discord.Member) -> list[discord.Role]:
    return [r for r in member.roles if r.is_assignable()]


async def replace_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
) -> None:
    kept = [r for r in member.roles if r.managed and not r.is_default()]
    await api(
        "Update member roles",
        member.edit(roles=list(set(kept + roles)), reason=reason[:512]),
    )


LOCK_FLAGS = (
    "send_messages",
    "send_messages_in_threads",
    "add_reactions",
    "connect",
    "create_instant_invite",
)


def stripped(permissions: discord.Permissions) -> discord.Permissions:
    result = discord.Permissions(permissions.value)
    result.update(**dict.fromkeys(LOCK_FLAGS, False))
    return result


async def members(guild: discord.Guild) -> list[discord.Member]:
    if not guild.chunked:
        return await api("Fetch server members", guild.chunk(cache=True))
    return list(guild.members)


async def resolve_member(guild: discord.Guild, key: int | None) -> discord.Member:
    if key is None:
        raise Problem("Discord did not identify this member.")
    member = guild.get_member(key)
    if member is not None:
        return member
    return await api("Fetch server member", guild.fetch_member(key))
