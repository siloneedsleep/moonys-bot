from __future__ import annotations

import asyncio
import re
from collections import Counter, deque
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import Any
from weakref import WeakValueDictionary

import discord

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, api
from bot.utils.i18n import DEFAULT_LANGUAGE, t

PREFIX_TRIM = re.compile(r"[\d_.-]+$")
BATCH_CREATION_WINDOW = 600.0
BATCH_MIN_CLUSTER = 3
DANGEROUS_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_channels",
    "manage_roles",
    "manage_webhooks",
    "ban_members",
    "kick_members",
)
RESTORE_JOIN_WINDOW = 45.0
DEFAULT_BOT_OWNER_ID = 914831312295165982


def system_bot_ids(bot: Any, guild: discord.Guild | None = None) -> set[int]:
    ids: set[int] = set()
    if guild is not None and guild.me is not None:
        ids.add(guild.me.id)
    bot_user = getattr(bot, "user", None)
    if bot_user is not None and isinstance(getattr(bot_user, "id", None), int):
        ids.add(bot_user.id)
    app_id = getattr(bot, "application_id", None)
    if isinstance(app_id, int) and app_id > 0:
        ids.add(app_id)
    settings = getattr(bot, "settings", None)
    raw_sec_id = getattr(settings, "security_client_id", None)
    if isinstance(raw_sec_id, int) and raw_sec_id > 0:
        ids.add(raw_sec_id)
    elif isinstance(raw_sec_id, str):
        stripped_id = raw_sec_id.strip()
        if stripped_id.isascii() and stripped_id.isdecimal():
            ids.add(int(stripped_id))
    locks = getattr(bot, "locks", None)
    reg = getattr(locks, "registered_bot_ids", None)
    if isinstance(reg, set):
        ids.update(reg)
    return ids


def trusted_owner_ids(bot: Any, guild: discord.Guild | None = None) -> set[int]:
    ids: set[int] = {DEFAULT_BOT_OWNER_ID}
    if guild is not None and guild.owner_id is not None:
        ids.add(guild.owner_id)
    settings = getattr(bot, "settings", None)
    owner_id = getattr(settings, "owner_id", None)
    if isinstance(owner_id, int) and owner_id > 0:
        ids.add(owner_id)
    return ids


def is_trusted_system_actor(
    bot: Any,
    guild: discord.Guild | None,
    target: discord.abc.Snowflake | int | None,
    config: GuildConfig | None = None,
) -> bool:
    if target is None:
        return False
    uid = target if isinstance(target, int) else getattr(target, "id", None)
    if not isinstance(uid, int):
        return False
    if uid in system_bot_ids(bot, guild) or uid in trusted_owner_ids(bot, guild):
        return True
    if config is not None:
        if uid in config.whitelisted_user_ids or uid in config.trusted_bot_ids:
            return True
        member = (
            target
            if not isinstance(target, int) and hasattr(target, "roles")
            else (guild.get_member(uid) if guild is not None else None)
        )
        roles = getattr(member, "roles", ()) or ()
        if any(getattr(r, "id", None) in config.trusted_roles for r in roles):
            return True
    return False


def can_assign_security_member_role(role: discord.Role, config: GuildConfig) -> bool:
    privileged_roles = (
        *config.staff_roles,
        *config.trusted_roles,
        config.quarantine_role,
    )
    privileged_flags = (*DANGEROUS_PERMISSIONS, "manage_messages", "moderate_members")
    return (
        role.id not in privileged_roles
        and role.is_assignable()
        and not any(getattr(role.permissions, flag) for flag in privileged_flags)
    )


@dataclass(frozen=True, slots=True)
class JoinRecord:
    joined_at: float
    member_id: int
    username: str
    created_ts: float
    default_avatar: bool
    account_age_days: int = 0

    @property
    def has_avatar(self) -> bool:
        return not self.default_avatar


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
    lang: str = DEFAULT_LANGUAGE,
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
        signals.append(
            t(lang, "security.batch.prefix", stem=prefix_stem, count=prefix_cluster)
        )
    if creation_cluster >= min_cluster:
        signals.append(t(lang, "security.batch.creation", count=creation_cluster))
    if default_avatar_wave:
        signals.append(
            t(
                lang,
                "security.batch.avatar_wave",
                count=default_count,
                total=len(members_seen),
            )
        )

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
        lang: str = DEFAULT_LANGUAGE,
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
        age_days = max(
            0,
            int((discord.utils.utcnow() - member.created_at).total_seconds() // 86400),
        )
        entry = JoinRecord(
            joined_at=ts,
            member_id=member.id,
            username=member.name.lower(),
            created_ts=member.created_at.timestamp(),
            default_avatar=member.avatar is None,
            account_age_days=age_days,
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
        return (
            burst_count,
            slow_count,
            detect_batch_signatures(recent_batch, entry, lang=lang),
        )

    def recent_joins(
        self,
        guild_id: int,
        window_seconds: float = 120.0,
        *,
        now: float | None = None,
    ) -> list[JoinRecord]:
        dq = self._records.get(guild_id)
        if not dq:
            return []
        ts = monotonic() if now is None else now
        cutoff = ts - window_seconds
        unique: dict[int, JoinRecord] = {}
        for rec in dq:
            if rec.joined_at >= cutoff:
                unique[rec.member_id] = rec
        return list(unique.values())


def assess_member_threat(
    member: discord.Member,
    config: GuildConfig,
    *,
    burst_count: int = 1,
    slow_count: int = 1,
    batch: BatchSignals | None = None,
) -> ThreatAssessment:
    lang = config.language
    score = 0
    factors: list[str] = []

    age_seconds = max(0.0, (discord.utils.utcnow() - member.created_at).total_seconds())
    age_days = int(age_seconds // 86400)
    if config.age_days > 0:
        if age_seconds < 86400:
            score += 45
            factors.append(t(lang, "security.factor.age_lt_1d"))
        elif age_days < config.age_days:
            score += 35
            factors.append(t(lang, "security.factor.age_days", days=age_days))

    if member.avatar is None:
        score += 25
        factors.append(t(lang, "security.factor.default_avatar"))

    flags = member.public_flags
    if flags.spammer:
        score += 45
        factors.append(t(lang, "security.factor.spammer"))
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
        factors.append(t(lang, "security.factor.no_badges"))

    burst_trigger = config.join_limit + 1
    slow_trigger = 3 * (config.join_limit + 1)
    if burst_count >= burst_trigger:
        score += 25
        factors.append(
            t(
                lang,
                "security.factor.burst",
                count=burst_count,
                window=config.join_window,
            )
        )
    elif slow_count >= slow_trigger:
        score += 25
        factors.append(
            t(
                lang,
                "security.factor.slow_drip",
                count=slow_count,
                window=config.join_window * 10,
            )
        )
    elif config.join_limit >= 2 and burst_count >= max(2, burst_trigger // 2):
        score += 10
        factors.append(
            t(
                lang,
                "security.factor.elevated",
                count=burst_count,
                window=config.join_window,
            )
        )

    if batch is not None:
        if batch.member_prefix_match:
            score += 15
            factors.append(
                t(
                    lang,
                    "security.factor.prefix_batch",
                    stem=batch.prefix_stem,
                    count=batch.prefix_cluster,
                )
            )
        if batch.member_creation_match:
            score += 15
            factors.append(
                t(lang, "security.factor.creation_batch", count=batch.creation_cluster)
            )
        if batch.default_avatar_wave and member.avatar is None:
            score += 10
            factors.append(t(lang, "security.factor.avatar_wave"))

    return ThreatAssessment(score=max(0, min(100, score)), factors=tuple(factors))


class Locks:
    def __init__(self) -> None:
        self._locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()
        self._restored_members: dict[tuple[int, int], float] = {}
        self._restore_cleanup_at = 0.0
        self.registered_bot_ids: set[int] = set()

    def register_bot_id(self, bot_id: int | str | None) -> None:
        if isinstance(bot_id, int) and bot_id > 0:
            self.registered_bot_ids.add(bot_id)
        elif isinstance(bot_id, str):
            cleaned = bot_id.strip()
            if cleaned.isascii() and cleaned.isdecimal():
                self.registered_bot_ids.add(int(cleaned))

    def mark_member_restore(self, guild_id: int, user_id: int) -> None:
        now = monotonic()
        if now >= self._restore_cleanup_at:
            self._restored_members = {
                key: expiry
                for key, expiry in self._restored_members.items()
                if expiry > now
            }
            self._restore_cleanup_at = now + RESTORE_JOIN_WINDOW
        self._restored_members[guild_id, user_id] = now + RESTORE_JOIN_WINDOW

    def clear_member_restore(self, guild_id: int, user_id: int) -> None:
        self._restored_members.pop((guild_id, user_id), None)

    def was_member_restored(self, guild_id: int, user_id: int) -> bool:
        return self._restored_members.pop((guild_id, user_id), 0.0) > monotonic()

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
        factors.append(t(config.language, "security.factor.age_days", days=age))
    if member.avatar is None:
        factors.append(t(config.language, "security.factor.default_avatar"))
    return factors


def check_target(member: discord.Member, actor: discord.Member | None = None) -> None:
    guild = member.guild
    if (
        member.id in (guild.owner_id, guild.me.id)
        or member.top_role >= guild.me.top_role
    ):
        raise Problem.from_key("security.outside_hierarchy")
    if actor and (
        member == actor
        or (actor.id != guild.owner_id and member.top_role >= actor.top_role)
    ):
        raise Problem.from_key("security.below_your_role")


def assignable(member: discord.Member) -> list[discord.Role]:
    return [r for r in member.roles if r.is_assignable()]


async def replace_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
) -> None:
    kept = [r for r in member.roles if r.managed and not r.is_default()]
    await api(
        "Cập nhật vai trò thành viên",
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
        return await api("Tải danh sách thành viên server", guild.chunk(cache=True))
    return list(guild.members)


async def resolve_member(guild: discord.Guild, key: int | None) -> discord.Member:
    if key is None:
        raise Problem.from_key("security.member_unidentified")
    member = guild.get_member(key)
    if member is not None:
        return member
    return await api("Tải thông tin thành viên", guild.fetch_member(key))
