from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import discord

from bot.database.models import LockdownSnapshot
from bot.utils.discord_io import Problem, api, safe_guild_channels
from bot.utils.i18n import t
from bot.utils.security_helpers import LOCK_FLAGS

if TYPE_CHECKING:
    from bot.main import Moonys

Channel = (
    discord.TextChannel
    | discord.ForumChannel
    | discord.VoiceChannel
    | discord.StageChannel
)
State = dict[str, int | bool]
Overwrites = dict[
    discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
]
MASK = discord.Permissions(**dict.fromkeys(LOCK_FLAGS, True)).value


def capture(channel: Channel) -> State:
    state: State = {"synced": channel.permissions_synced}
    bot = channel.guild.me
    if bot and not bot.guild_permissions.administrator:
        messaging = discord.Permissions(
            send_messages=True, send_messages_in_threads=True
        )
        state["bot_send"] = channel.permissions_for(bot).value & messaging.value
    for target, overwrite in channel.overwrites.items():
        allow, deny = overwrite.pair()
        if target.id == channel.guild.id or allow.value & MASK or target == bot:
            state[f"a{target.id}"] = allow.value & MASK
            state[f"d{target.id}"] = deny.value & MASK
            state[f"r{target.id}"] = (
                isinstance(target, discord.Role)
                or getattr(target, "type", None) is discord.Role
            )
    return state


def changes(channel: Channel, original: State, locking: bool) -> Overwrites:
    result = {
        target: discord.PermissionOverwrite.from_pair(*value.pair())
        for target, value in channel.overwrites.items()
    }
    everyone = channel.guild.default_role
    if locking:
        for target, overwrite in list(result.items()):
            allow, deny = overwrite.pair()
            if allow.value & MASK:
                result[target] = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(allow.value & ~MASK),
                    deny,
                )
        result.setdefault(everyone, discord.PermissionOverwrite()).update(
            **dict.fromkeys(LOCK_FLAGS, False)
        )
        if original.get("bot_send") and channel.guild.me:
            overwrite = result.setdefault(
                channel.guild.me, discord.PermissionOverwrite()
            )
            allow, deny = overwrite.pair()
            result[channel.guild.me] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(allow.value | original["bot_send"]),
                discord.Permissions(deny.value & ~original["bot_send"]),
            )
        return result
    targets = {target.id: target for target in result}
    restore_ids = {int(k[1:]) for k in original if k.startswith("a")} | {everyone.id}
    if original.get("bot_send") and channel.guild.me:
        restore_ids.add(channel.guild.me.id)
    for key in restore_ids:
        recipient = targets.get(key)
        if recipient is None:
            if key == everyone.id or original.get(f"r{key}"):
                recipient = channel.guild.get_role(key)
            else:
                recipient = discord.Object(key, type=discord.User)
            if recipient is None:
                continue
        allow, deny = result.get(recipient, discord.PermissionOverwrite()).pair()
        restored = discord.PermissionOverwrite.from_pair(
            discord.Permissions((allow.value & ~MASK) | original.get(f"a{key}", 0)),
            discord.Permissions((deny.value & ~MASK) | original.get(f"d{key}", 0)),
        )
        if restored.is_empty() and f"a{key}" not in original:
            result.pop(recipient, None)
        else:
            result[recipient] = restored
    return result


class Lockdown:
    def __init__(self, bot: Moonys) -> None:
        self.bot = bot

    @staticmethod
    def is_public(channel: Channel) -> bool:
        return channel.permissions_for(channel.guild.default_role).view_channel

    async def apply(
        self,
        guild: discord.Guild,
        enable: bool,
        reason: str,
        incident: int,
        *,
        expected: int = 0,
        automatic: bool = False,
        ends_at: int = 0,
        expected_ends_at: int | None = None,
    ) -> tuple[LockdownSnapshot | None, str]:
        async with self.bot.locks.for_key(("panic", guild.id)):
            lang = (await self.bot.db.config(guild.id)).language
            snapshot = await self.bot.db.find(LockdownSnapshot, guild.id)
            if expected and (
                not snapshot
                or snapshot.incident != expected
                or (
                    expected_ends_at is not None
                    and snapshot.ends_at != expected_ends_at
                )
            ):
                raise Problem.from_key("lockdown.stale_incident")
            if not enable and not snapshot:
                return None, t(lang, "lockdown.already_unlocked")
            if enable and snapshot and automatic:
                return snapshot, t(
                    lang, "lockdown.existing_incident", phase=snapshot.phase
                )
            if enable and snapshot and snapshot.phase == "restoring":
                raise Problem.from_key("lockdown.finish_restore_first")
            channels = await safe_guild_channels(guild, self.bot)
            surfaces = [
                c
                for c in channels
                if isinstance(c, Channel)
                and (
                    (snapshot is not None and str(c.id) in snapshot.channels)
                    or (enable and self.is_public(c))
                )
            ]
            if snapshot is None:
                live = await api(
                    "Đọc mức xác minh server", self.bot.fetch_guild(guild.id)
                )
                snapshot = LockdownSnapshot(
                    guild.id,
                    incident=incident,
                    permissions=guild.default_role.permissions.value,
                    global_role_changed=False,
                    verification=live.verification_level.value,
                    invites_disabled="INVITES_DISABLED"
                    in getattr(live, "features", ()),
                    reason=reason,
                    channels={str(c.id): capture(c) for c in surfaces},
                )
            if enable:
                snapshot.ends_at = ends_at
            snapshot.phase = "locking" if enable else "restoring"
            await self.bot.db.save(snapshot)
            errors = []
            if not enable and snapshot.global_role_changed:
                try:
                    await api(
                        "Khôi phục quyền @everyone của bản khóa cũ",
                        guild.default_role.edit(
                            permissions=discord.Permissions(snapshot.permissions),
                            reason=reason,
                        ),
                    )
                except Problem as exc:
                    errors.append(str(exc))
            target_verification = (
                discord.VerificationLevel.highest
                if enable
                else discord.VerificationLevel(snapshot.verification)
            )
            target_invites = True if enable else snapshot.invites_disabled
            try:
                await api(
                    "Cập nhật mức bảo mật server",
                    guild.edit(
                        verification_level=target_verification,
                        invites_disabled=target_invites,
                        reason=reason,
                    ),
                )
            except Problem as exc:
                if (
                    isinstance(exc.__cause__, discord.HTTPException)
                    and exc.__cause__.status == 400
                ):
                    # Non-Community servers reject INVITES_DISABLED; still apply verification level.
                    try:
                        await api(
                            "Cập nhật mức xác minh server",
                            guild.edit(
                                verification_level=target_verification,
                                reason=reason,
                            ),
                        )
                    except Problem as inner:
                        errors.append(str(inner))
                else:
                    errors.append(str(exc))
            for channel in surfaces:
                try:
                    await self.channel(channel, snapshot, enable)
                except Problem as exc:
                    errors.append(f"<#{channel.id}> {exc}")
            if errors:
                return snapshot, t(
                    lang,
                    "lockdown.pending_updates",
                    count=len(errors),
                    mode="on" if enable else "off",
                    details="\n".join(errors[:5]),
                )
            if enable:
                snapshot.phase = "active"
                await self.bot.db.save(snapshot)
            else:
                await self.bot.db.delete(snapshot)
            return (
                snapshot,
                t(lang, "lockdown.active") if enable else t(lang, "lockdown.restored"),
            )

    async def channel(
        self, channel: Channel, snapshot: LockdownSnapshot, enable: bool
    ) -> None:
        key = str(channel.id)
        if key not in snapshot.channels:
            if not enable:
                return
            snapshot.channels[key] = capture(channel)
            await self.bot.db.save(snapshot)
        state = snapshot.channels[key]
        if state.get("skipped"):
            return
        before = channel.overwrites
        after = changes(channel, state, enable)
        if before == after:
            return
        try:
            await api(
                "Cập nhật khóa kênh",
                channel.edit(overwrites=after, reason="Moonys Panic"),
            )
        except Problem as exc:
            cause = exc.__cause__
            if (
                enable
                and isinstance(cause, discord.HTTPException)
                and cause.code == 350003
            ):
                state["skipped"] = True
                await self.bot.db.save(snapshot)
                return
            raise
        await asyncio.sleep(0.2)
