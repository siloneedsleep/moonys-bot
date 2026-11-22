from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.security_verify import (
    PULL_PACE_SECONDS,
    SecurityVerify,
    find_existing_verify_channel,
)
from bot.database.models import (
    GuildConfig,
    ServerBackupSnapshot,
)
from bot.services.backup import (
    BackupChannel,
    RestoreSummary,
    capture_server_backup,
    restore_server_backup,
)
from bot.ui.security_verify import VerifyView
from bot.utils.discord_io import Problem, api, attempt
from bot.utils.embed_factory import EmbedFactory
from bot.utils.security_helpers import members
from bot.web.oauth_server import OAuthError

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

VERIFY_PANEL_CUSTOM_ID = "moonys_sec:verify_btn"
VERIFY_EMBED_TITLE = "🛡️ Xác minh với Moonys Security"
VERIFY_EMBED_DESCRIPTION = (
    "Xác minh giúp bảo vệ máy chủ trước các đợt raid và giúp khôi phục "
    "thành viên đã cấp phép nếu cộng đồng cần chuyển máy chủ.\n\n"
    "Bấm **Xác minh ngay** để xem các quyền Discord sẽ yêu cầu và nhận vai trò Member."
)
AIO_VERIFY_REASON = "Moonys /aio: sao chép và tự kích hoạt hệ thống xác minh"


class VerifyPanelFallbackView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                label="Xác minh ngay",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=VERIFY_PANEL_CUSTOM_ID,
            )
        )


@dataclass(frozen=True, slots=True)
class VerifyActivationResult:
    attempted: bool
    activated: bool
    verify_channel_id: int | None = None
    member_role_id: int | None = None
    log_channel_id: int | None = None
    exempt_count: int = 0
    pinned: bool = False
    posted_by_security_bot: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class PullMigrationResult:
    attempted: bool
    pulled: int = 0
    already_in: int = 0
    failed: int = 0
    role_id: int | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class AioMigrationResult:
    source_guild_id: int
    target_guild_id: int
    structure: RestoreSummary | None
    role_id_map: dict[int, int]
    channel_id_map: dict[int, int]
    configs_cloned: bool
    autores_cloned: int
    remapped_config: GuildConfig
    verify: VerifyActivationResult
    pull: PullMigrationResult


def build_verify_panel_embed(guild: discord.Guild) -> discord.Embed:
    embed = EmbedFactory.build(
        VERIFY_EMBED_TITLE,
        VERIFY_EMBED_DESCRIPTION,
        lang="vi",
    )
    if guild.icon is not None:
        embed.set_thumbnail(url=guild.icon.url)
    return embed


def build_verify_channel_overwrites(
    channel: discord.TextChannel,
    *bot_members: discord.Member | None,
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    overwrites: dict[
        discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite
    ] = {
        target: discord.PermissionOverwrite.from_pair(*ow.pair())
        for target, ow in channel.overwrites.items()
    }
    overwrites[channel.guild.default_role] = discord.PermissionOverwrite(
        view_channel=True,
        read_message_history=True,
        send_messages=False,
        add_reactions=False,
        create_public_threads=False,
        create_private_threads=False,
    )
    for bot_member in bot_members:
        if bot_member is None:
            continue
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
            manage_messages=True,
        )
    return overwrites


def build_name_id_maps(
    source_guild: discord.Guild,
    target_guild: discord.Guild,
) -> tuple[dict[int, int], dict[int, int]]:
    role_id_map: dict[int, int] = {source_guild.id: target_guild.id}
    target_roles = {r.name: r.id for r in target_guild.roles if not r.is_default()}
    for role in source_guild.roles:
        if role.is_default() or role.managed:
            continue
        mapped = target_roles.get(role.name)
        if mapped is not None:
            role_id_map[role.id] = mapped

    channel_id_map: dict[int, int] = {}
    target_cats = {c.name: c.id for c in target_guild.categories}
    for cat in source_guild.categories:
        mapped = target_cats.get(cat.name)
        if mapped is not None:
            channel_id_map[cat.id] = mapped

    target_ch_by_key: dict[tuple[str, str, str | None], int] = {}
    target_ch_by_name: dict[tuple[str, str], int] = {}
    for ch in target_guild.channels:
        if not isinstance(ch, BackupChannel):
            continue
        kind = "text" if isinstance(ch, discord.TextChannel) else ch.type.name
        cat_name = ch.category.name if ch.category else None
        target_ch_by_key[(kind, ch.name, cat_name)] = ch.id
        target_ch_by_name.setdefault((kind, ch.name), ch.id)

    for ch in source_guild.channels:
        if not isinstance(ch, BackupChannel):
            continue
        kind = "text" if isinstance(ch, discord.TextChannel) else ch.type.name
        cat_name = ch.category.name if ch.category else None
        mapped = target_ch_by_key.get(
            (kind, ch.name, cat_name)
        ) or target_ch_by_name.get((kind, ch.name))
        if mapped is not None:
            channel_id_map[ch.id] = mapped

    return role_id_map, channel_id_map


def remap_guild_config(
    old_cfg: GuildConfig,
    target_guild_id: int,
    role_id_map: Mapping[int, int],
    channel_id_map: Mapping[int, int],
) -> GuildConfig:
    def _map_opt_ch(old_id: int | None) -> int | None:
        return channel_id_map.get(old_id) if old_id else None

    def _map_opt_role(old_id: int | None) -> int | None:
        return role_id_map.get(old_id) if old_id else None

    def _map_req_ch(old_id: int) -> int:
        return channel_id_map.get(old_id, 0) if old_id else 0

    def _map_req_role(old_id: int) -> int:
        return role_id_map.get(old_id, 0) if old_id else 0

    remapped_greeter = replace(
        old_cfg.greeter,
        welcome_1_channel_id=_map_opt_ch(old_cfg.greeter.welcome_1_channel_id),
        welcome_2_channel_id=_map_opt_ch(old_cfg.greeter.welcome_2_channel_id),
        goodbye_channel_id=_map_opt_ch(old_cfg.greeter.goodbye_channel_id),
        auto_role_ids=[
            role_id_map[rid]
            for rid in old_cfg.greeter.auto_role_ids
            if rid in role_id_map
        ],
    )
    remapped_birthday = replace(
        old_cfg.birthday,
        channel_id=_map_opt_ch(old_cfg.birthday.channel_id),
        birthday_role_id=_map_opt_role(old_cfg.birthday.birthday_role_id),
    )

    return replace(
        old_cfg,
        guild_id=target_guild_id,
        trap=_map_req_ch(old_cfg.trap),
        trap_warning=0,
        logs=_map_req_ch(old_cfg.logs),
        alerts=_map_req_ch(old_cfg.alerts),
        room=_map_req_ch(old_cfg.room),
        quarantine_role=_map_req_role(old_cfg.quarantine_role),
        staff_roles=[
            role_id_map[rid] for rid in old_cfg.staff_roles if rid in role_id_map
        ],
        trusted_roles=[
            role_id_map[rid] for rid in old_cfg.trusted_roles if rid in role_id_map
        ],
        event_manager_role_ids=[
            role_id_map[rid]
            for rid in old_cfg.event_manager_role_ids
            if rid in role_id_map
        ],
        channels=[
            channel_id_map[cid] for cid in old_cfg.channels if cid in channel_id_map
        ],
        greeter=remapped_greeter,
        birthday=remapped_birthday,
        voice_stay_channel_id=_map_opt_ch(old_cfg.voice_stay_channel_id),
        security_initialized=old_cfg.security_initialized,
        security_member_role_id=_map_opt_role(old_cfg.security_member_role_id),
        security_verify_channel_id=_map_opt_ch(old_cfg.security_verify_channel_id),
        security_log_channel_id=_map_opt_ch(old_cfg.security_log_channel_id),
        security_exempt_channel_ids=[
            channel_id_map[cid]
            for cid in old_cfg.security_exempt_channel_ids
            if cid in channel_id_map
        ],
    )


async def _find_existing_panel_message(
    channel: discord.TextChannel, author_id: int
) -> discord.Message | None:
    try:
        async for message in channel.history(limit=25):
            if message.author.id == author_id and any(
                getattr(item, "custom_id", None) == VERIFY_PANEL_CUSTOM_ID
                for row in message.components
                for item in getattr(row, "children", ())
            ):
                return message
    except (discord.Forbidden, discord.HTTPException):
        return None
    return None


async def activate_cloned_verify_system(
    bot: Moonys,
    target_guild: discord.Guild,
    remapped_cfg: GuildConfig,
) -> VerifyActivationResult:
    if not remapped_cfg.security_initialized:
        return VerifyActivationResult(
            attempted=False,
            activated=False,
            member_role_id=remapped_cfg.security_member_role_id,
            log_channel_id=remapped_cfg.security_log_channel_id,
            exempt_count=len(remapped_cfg.security_exempt_channel_ids),
            note="Server nguồn chưa kích hoạt `/start`.",
        )

    verify_channel: discord.TextChannel | None = None
    if remapped_cfg.security_verify_channel_id:
        candidate = target_guild.get_channel(remapped_cfg.security_verify_channel_id)
        if isinstance(candidate, discord.TextChannel):
            verify_channel = candidate
    if verify_channel is None:
        verify_channel = find_existing_verify_channel(
            target_guild,
            list(target_guild.channels),
            remapped_cfg,
            log_channel_id=remapped_cfg.security_log_channel_id,
        )
    if verify_channel is None:
        return VerifyActivationResult(
            attempted=True,
            activated=False,
            member_role_id=remapped_cfg.security_member_role_id,
            log_channel_id=remapped_cfg.security_log_channel_id,
            exempt_count=len(remapped_cfg.security_exempt_channel_ids),
            note="Không tìm thấy kênh xác minh trên server mới.",
        )

    security_bot = getattr(bot, "security_bot", None)
    sec_guild = (
        security_bot.get_guild(target_guild.id) if security_bot is not None else None
    )
    sec_me = sec_guild.me if sec_guild is not None else None

    overwrites = build_verify_channel_overwrites(
        verify_channel, target_guild.me, sec_me
    )
    await attempt(
        "Cập nhật quyền kênh xác minh mới",
        verify_channel.edit(overwrites=overwrites, reason=AIO_VERIFY_REASON),
    )

    embed = build_verify_panel_embed(target_guild)
    panel: discord.Message | None = None
    posted_by_security = False

    if sec_guild is not None and security_bot is not None:
        sec_channel = sec_guild.get_channel(verify_channel.id)
        if isinstance(sec_channel, discord.TextChannel):
            sec_cog = security_bot.get_cog("SecurityVerify")
            view: discord.ui.View = (
                VerifyView(sec_cog)
                if isinstance(sec_cog, SecurityVerify)
                else VerifyPanelFallbackView()
            )
            if sec_me is not None:
                panel = await _find_existing_panel_message(sec_channel, sec_me.id)
            if panel is None:
                try:
                    panel = await api(
                        "Đăng bảng xác minh Moonys Security",
                        sec_channel.send(embed=embed, view=view),
                    )
                    posted_by_security = True
                except Problem as exc:
                    log.warning(
                        "MoonysSecurityBot could not post verify panel in %s: %s",
                        target_guild.id,
                        exc,
                    )
            else:
                posted_by_security = True

    if panel is None:
        if target_guild.me is not None:
            panel = await _find_existing_panel_message(
                verify_channel, target_guild.me.id
            )
        if panel is None:
            panel = await api(
                "Đăng bảng xác minh (fallback Moonys BOT)",
                verify_channel.send(embed=embed, view=VerifyPanelFallbackView()),
            )

    pinned = bool(panel.pinned)
    if not pinned:
        pinned = await attempt(
            "Ghim bảng xác minh",
            panel.pin(reason=AIO_VERIFY_REASON),
        )

    await bot.db.configure(
        target_guild.id,
        security_initialized=True,
        security_verify_channel_id=verify_channel.id,
        security_member_role_id=remapped_cfg.security_member_role_id,
        security_log_channel_id=remapped_cfg.security_log_channel_id,
        security_exempt_channel_ids=list(remapped_cfg.security_exempt_channel_ids),
    )

    return VerifyActivationResult(
        attempted=True,
        activated=True,
        verify_channel_id=verify_channel.id,
        member_role_id=remapped_cfg.security_member_role_id,
        log_channel_id=remapped_cfg.security_log_channel_id,
        exempt_count=len(remapped_cfg.security_exempt_channel_ids),
        pinned=pinned,
        posted_by_security_bot=posted_by_security,
    )


async def coordinate_aio_pull_members(
    bot: Moonys,
    target_guild: discord.Guild,
    member_role_id: int | None,
    *,
    limit: int | None = None,
    pace_seconds: float = PULL_PACE_SECONDS,
) -> PullMigrationResult:
    security_bot = getattr(bot, "security_bot", None)
    if security_bot is None:
        return PullMigrationResult(
            attempted=True,
            role_id=member_role_id,
            note="Moonys Security Bot chưa chạy cùng tiến trình — hãy dùng `/pull` trên Moonys Security.",
        )

    sec_guild = security_bot.get_guild(target_guild.id)
    if sec_guild is None:
        return PullMigrationResult(
            attempted=True,
            role_id=member_role_id,
            note="Moonys Security Bot chưa có mặt trong server mới.",
        )

    sec_role = sec_guild.get_role(member_role_id) if member_role_id else None
    existing_ids = {m.id for m in await members(sec_guild)}
    candidates = await bot.db.list_verified_members()
    already_in = sum(1 for rec in candidates if rec.user_id in existing_ids)
    pending = [rec for rec in candidates if rec.user_id not in existing_ids]
    if limit is not None:
        pending = pending[:limit]

    pulled = 0
    failed = 0
    for idx, record in enumerate(pending):
        if idx > 0 and pace_seconds > 0:
            await asyncio.sleep(pace_seconds)
        try:
            added = await security_bot.oauth.restore_member(
                sec_guild,
                record,
                sec_role,
                cross_server=True,
            )
            if added:
                pulled += 1
            else:
                already_in += 1
        except OAuthError as exc:
            failed += 1
            log.warning(
                "AIO pull failed guild=%s user=%s: %s",
                target_guild.id,
                record.user_id,
                exc,
            )

    return PullMigrationResult(
        attempted=True,
        pulled=pulled,
        already_in=already_in,
        failed=failed,
        role_id=sec_role.id if sec_role is not None else member_role_id,
    )


async def run_aio_migration(
    bot: Moonys,
    target_guild: discord.Guild,
    source_guild_id: int,
    *,
    clone_structure: bool = True,
    clone_configs: bool = True,
    pull_members: bool = False,
    pull_limit: int | None = None,
    structure_pacing: float = 0.35,
    pull_pacing: float = PULL_PACE_SECONDS,
) -> AioMigrationResult:
    if source_guild_id == target_guild.id:
        raise Problem.from_key("aio.err.same_guild")

    source_guild = bot.get_guild(source_guild_id)
    snapshot: ServerBackupSnapshot | None = None
    if source_guild is not None:
        snapshot = capture_server_backup(source_guild)
        await bot.db.save(snapshot)
    else:
        snapshot = await bot.db.find(ServerBackupSnapshot, source_guild_id, 0)

    structure_summary: RestoreSummary | None = None
    role_id_map: dict[int, int] = {}
    channel_id_map: dict[int, int] = {}

    if clone_structure:
        if snapshot is None:
            raise Problem.from_key("aio.err.no_source", guild_id=source_guild_id)
        structure_summary = await restore_server_backup(
            target_guild, snapshot, pacing=structure_pacing
        )
        role_id_map.update(structure_summary.role_id_map)
        channel_id_map.update(structure_summary.channel_id_map)

    if source_guild is not None:
        fallback_roles, fallback_channels = build_name_id_maps(
            source_guild, target_guild
        )
        for old_id, new_id in fallback_roles.items():
            role_id_map.setdefault(old_id, new_id)
        for old_id, new_id in fallback_channels.items():
            channel_id_map.setdefault(old_id, new_id)

    old_cfg = await bot.db.config(source_guild_id)
    remapped_cfg = await bot.db.config(target_guild.id)
    autores_cloned = 0

    if clone_configs:
        remapped_cfg = remap_guild_config(
            old_cfg, target_guild.id, role_id_map, channel_id_map
        )
        await bot.db.save(remapped_cfg)
        source_rules = await bot.db.autoresponder_rules(source_guild_id)
        for rule in source_rules:
            cloned_rule = replace(
                rule,
                guild_id=target_guild.id,
                allowed_channel_ids=[
                    channel_id_map[cid]
                    for cid in rule.allowed_channel_ids
                    if cid in channel_id_map
                ],
            )
            await bot.db.save_autoresponder_rule(cloned_rule)
            autores_cloned += 1
        auto_cog: Any = bot.get_cog("AutoResponder")
        if auto_cog is not None and hasattr(auto_cog, "invalidate_cache"):
            auto_cog.invalidate_cache(target_guild.id)

    verify_result = (
        await activate_cloned_verify_system(bot, target_guild, remapped_cfg)
        if clone_configs
        else VerifyActivationResult(
            attempted=False,
            activated=False,
            member_role_id=remapped_cfg.security_member_role_id,
        )
    )
    remapped_cfg = await bot.db.config(target_guild.id)

    pull_result = (
        await coordinate_aio_pull_members(
            bot,
            target_guild,
            remapped_cfg.security_member_role_id,
            limit=pull_limit,
            pace_seconds=pull_pacing,
        )
        if pull_members
        else PullMigrationResult(
            attempted=False, role_id=remapped_cfg.security_member_role_id
        )
    )

    return AioMigrationResult(
        source_guild_id=source_guild_id,
        target_guild_id=target_guild.id,
        structure=structure_summary,
        role_id_map=role_id_map,
        channel_id_map=channel_id_map,
        configs_cloned=clone_configs,
        autores_cloned=autores_cloned,
        remapped_config=remapped_cfg,
        verify=verify_result,
        pull=pull_result,
    )
