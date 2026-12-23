from __future__ import annotations

import asyncio
import contextlib
import logging
import pkgutil
from typing import Any, TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

import bot.cogs
from bot.cogs.verify_start import VerifyGateButton
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import MongoRepository, Repository, open_repository
from bot.database.models import LevelingConfig
from bot.economy.engine import gain_chat_xp, process_say_trigger
from bot.services.dashboard_sync import dashboard_sync
from bot.services.ledger import Ledger
from bot.ui.bug_report_v2 import BugReportAcceptButton, BugReportRejectButton
from bot.ui.command_errors_v2 import (
    MEMBER_V2_COMMANDS,
    announcement_command_error,
    member_command_error,
)
from bot.ui.confession_v2 import ConfessionButton
from bot.ui.gacha_v2 import GachaPayoutPaidButton
from bot.ui.pick_role_v2 import PickRoleButton, PickRoleSelect
from bot.ui.temp_voice_v2 import TempVoiceButton
from bot.ui.tet_events_v2 import (
    TetReminderAllButton,
    TetReminderOneButton,
    TetScheduleEditButton,
)
from bot.ui.tet_v2 import LixiClaimButton
from bot.ui.ticket_v2 import TicketButton, TicketOpenSelect, TicketRateButton
from bot.ui.update_tracker_v2 import (
    UpdateDraftCancelButton,
    UpdateDraftChannelSelect,
    UpdateDraftEditButton,
    UpdateDraftRoleSelect,
    UpdateDraftRunButton,
)
from bot.ui.views import (
    GiveawayJoinButton,
    GiveawayListButton,
    IncidentButton,
    RulesAgreeButton,
)
from bot.ui.vote_v2 import VoteEndButton, VoteOptionButton, VoteVotersButton
from bot.utils.ban_guard import enforce_bot_ban
from bot.utils.checks import Handled, command_guard
from bot.utils.command_tree import MoonysTree, sync_global_commands
from bot.utils.debt_guard import (
    debt_notification_scope,
    enforce_debt_command_lock,
    send_debt_cleared_notice,
)
from bot.utils.discord_io import Problem, failure
from bot.utils.gemini_pool import GeminiKeyPool
from bot.utils.security_helpers import Locks

C = TypeVar("C", bound=commands.Cog)
log = logging.getLogger(__name__)


COMPACT_PREFIX = "m"
PRIMARY_ENTRY_POINT_COMMAND_TYPE = 4


class ActivitySafeMoonysTree(MoonysTree):
    async def sync(
        self, *, guild: discord.abc.Snowflake | None = None
    ) -> list[app_commands.AppCommand]:
        if guild is not None:
            return await super().sync(guild=guild)

        app_id = self.client.application_id
        if app_id is None:
            raise app_commands.MissingApplicationID

        tree_commands = self.get_commands()
        translator = self.translator
        if translator is not None:
            payload: list[dict[str, Any]] = [
                await cmd.get_translated_payload(self, translator)
                for cmd in tree_commands
            ]
        else:
            payload = [cmd.to_dict(self) for cmd in tree_commands]

        seen_names = {
            str(entry.get("name", "")).strip().lower()
            for entry in payload
            if entry.get("name")
        }
        seen_entry_ids: set[str] = set()

        try:
            existing: list[Any] = list(
                await self.client.http.get_global_commands(app_id)
            )
        except discord.HTTPException as exc:
            log.warning(
                "Không thể tải danh sách lệnh Global hiện có để giữ Entry Point (type=4): %s",
                exc,
            )
            existing = []

        for raw_cmd in existing:
            if not isinstance(raw_cmd, dict):
                continue
            if raw_cmd.get("type") != PRIMARY_ENTRY_POINT_COMMAND_TYPE:
                continue
            name_key = str(raw_cmd.get("name") or "").strip().lower()
            cmd_id = str(raw_cmd.get("id") or "").strip()
            if name_key and name_key in seen_names:
                continue
            if cmd_id and cmd_id in seen_entry_ids:
                continue
            if name_key:
                seen_names.add(name_key)
            if cmd_id:
                seen_entry_ids.add(cmd_id)
            payload.append(dict(raw_cmd))

        try:
            data = await self.client.http.bulk_upsert_global_commands(
                app_id, payload=payload
            )
        except discord.HTTPException as exc:
            if exc.status == 400 and exc.code == 50035:
                raise app_commands.CommandSyncFailure(
                    exc, tree_commands  # type: ignore[arg-type]
                ) from None
            raise

        synced: list[app_commands.AppCommand] = []
        for item in data:
            normalized = (
                item
                if "description" in item and item["description"] is not None
                else {**item, "description": ""}
            )
            synced.append(
                app_commands.AppCommand(
                    data=cast(Any, normalized), state=self._state
                )
            )
        return synced


def _prefix_variants(prefix: str) -> tuple[str, ...]:
    bases: list[str] = [prefix, COMPACT_PREFIX]
    variants: list[str] = []
    for base in bases:
        for candidate in (base, base.lower(), base.upper()):
            if candidate and candidate not in variants:
                variants.append(candidate)
    # Match longest prefixes first so "m!" is never shadowed by compact "m".
    variants.sort(key=len, reverse=True)
    return tuple(variants)


class Moonys(commands.Bot):
    db: Repository
    ledger: Ledger
    gemini_pool: GeminiKeyPool

    def cog(self, model: type[C]) -> C:
        cog = self.get_cog(model.__cog_name__)
        if cog is None:
            raise Problem.from_key(
                "errors.module_unavailable", module=model.__cog_name__
            )
        return cast(C, cog)

    def __init__(self, settings: Settings, *, db: Repository | None = None) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        intents.moderation = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(
                *_prefix_variants(settings.prefix)
            ),
            case_insensitive=True,
            strip_after_prefix=True,
            intents=intents,
            help_command=None,
            tree_cls=ActivitySafeMoonysTree,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=True, roles=True, replied_user=True
            ),
            max_ratelimit_timeout=30.0,
        )
        self.settings = settings
        self.gemini_pool = GeminiKeyPool(
            keys_file=settings.gemini_keys_file,
            env_api_key=settings.gemini_api_key,
            default_primary_model=settings.voice_ai_model,
            default_fallback_model=settings.voice_ai_fallback_model,
        )
        self._chat_rewards = commands.CooldownMapping.from_cooldown(1, 60, commands.BucketType.member)
        self.locks = Locks()
        self._owns_repository = db is None
        self._target_guild_synced = False
        self._dashboard_sync_task: asyncio.Task[None] | None = None
        if db is not None:
            self.db = db
        self.add_check(command_guard)
        self.before_invoke(self._before_command_invoke)

    async def _before_command_invoke(self, ctx: commands.Context[Any]) -> None:
        await enforce_bot_ban(ctx)
        await enforce_debt_command_lock(ctx)

    async def invoke(self, ctx: commands.Context[Any]) -> None:
        channel = (
            ctx.channel
            if isinstance(getattr(ctx, "channel", None), discord.abc.Messageable)
            else None
        )
        with debt_notification_scope(channel):
            await super().invoke(ctx)

    async def _handle_debt_cleared(
        self,
        guild_id: int,
        user_id: int,
        _old_wallet: int,
        new_wallet: int,
        new_infinite: bool,
    ) -> None:
        await send_debt_cleared_notice(
            self,
            guild_id,
            user_id,
            new_wallet,
            infinite=new_infinite,
        )

    async def sync_commands(self) -> tuple[list[int], list[app_commands.AppCommand]]:
        return await sync_global_commands(self)

    async def _try_sync_target_guild(self) -> None:
        try:
            await self.sync_commands()
            self._target_guild_synced = True
        except (discord.HTTPException, discord.RateLimited) as exc:
            self._target_guild_synced = False
            log.warning(
                "Chưa thể đồng bộ lệnh Slash Global (%s). "
                "Bot vẫn khởi động bình thường và sẽ thử đồng bộ lại khi sẵn sàng.",
                exc,
            )

    async def _ensure_default_level_up_channel(self, guild_id: int) -> None:
        default_cid = self.settings.level_up_channel_id

        async def _enforce(tx: Any) -> None:
            raw = await tx.read(LevelingConfig.bucket, guild_id, 0)
            if raw is None or not raw.get("level_up_channel_id"):
                cfg = await tx.get(LevelingConfig, guild_id)
                cfg.level_up_channel_id = default_cid
                await tx.put(cfg)

        await self.db.mutate(guild_id, (0,), _enforce)

    async def setup_hook(self) -> None:
        await self.gemini_pool.reload()
        if self._owns_repository:
            self.db = await open_repository(self.settings)
        self.db.on_debt_cleared(self._handle_debt_cleared)
        await self._ensure_default_level_up_channel(ALLOWED_GUILD_ID)
        self.ledger = Ledger(self.db)
        for module in pkgutil.iter_modules(bot.cogs.__path__, "bot.cogs."):
            if not module.ispkg:
                await self.load_extension(module.name)
                if module.name == "bot.cogs.moderation":
                    for slash_demoted in ("mute", "unban", "unmute", "warn"):
                        self.tree.remove_command(slash_demoted)
                        pref_cmd = self.get_command(slash_demoted)
                        if isinstance(pref_cmd, commands.HybridCommand):
                            pref_cmd.with_app_command = False
                            pref_cmd.app_command = None
        self.add_dynamic_items(
            IncidentButton,
            GiveawayJoinButton,
            GiveawayListButton,
            RulesAgreeButton,
            VerifyGateButton,
            PickRoleButton,
            PickRoleSelect,
            TempVoiceButton,
            ConfessionButton,
            BugReportAcceptButton,
            BugReportRejectButton,
            TicketOpenSelect,
            TicketButton,
            TicketRateButton,
            UpdateDraftChannelSelect,
            UpdateDraftRoleSelect,
            UpdateDraftRunButton,
            UpdateDraftEditButton,
            UpdateDraftCancelButton,
            VoteOptionButton,
            VoteVotersButton,
            VoteEndButton,
            LixiClaimButton,
            TetReminderAllButton,
            TetReminderOneButton,
            TetScheduleEditButton,
            GachaPayoutPaidButton,
        )
        if isinstance(self.db, MongoRepository):
            self._dashboard_sync_task = asyncio.create_task(dashboard_sync(self))
        await self._try_sync_target_guild()

    async def on_ready(self) -> None:
        await self._ensure_default_level_up_channel(ALLOWED_GUILD_ID)
        if not self._target_guild_synced:
            await self._try_sync_target_guild()
        owner_cog = self.get_cog("Owner")
        if owner_cog is not None and hasattr(owner_cog, "restore_presence"):
            await owner_cog.restore_presence()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.id == ALLOWED_GUILD_ID:
            await self._try_sync_target_guild()

    async def on_message(self, message: discord.Message) -> None:
        if (
            message.author.bot
            or message.guild is None
            or message.guild.id != ALLOWED_GUILD_ID
        ):
            return
        prefixes = await self.get_prefix(message)
        prefix_tuple = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
        is_prefixed = message.content.startswith(prefix_tuple)
        ctx = await self.get_context(message) if is_prefixed else None
        if ctx is None or not ctx.valid:
            if (
                message.content.lower().startswith(("/", self.settings.prefix.lower()))
                or not message.content.strip()
            ):
                return
            cfg = await self.db.config(message.guild.id)
            if not cfg.economy or message.channel.id == cfg.trap:
                return
            parent = (
                message.channel.parent
                if isinstance(message.channel, discord.Thread)
                else message.channel
            )
            parent_id = getattr(parent, "id", message.channel.id)
            channel_banned = (
                (parent_id in cfg.channels)
                if cfg.mode == "BLACKLIST"
                else (bool(cfg.channels) and parent_id not in cfg.channels)
            )
            if channel_banned:
                return
            known = frozenset(
                token.lower()
                for cmd in self.commands
                for token in (cmd.name, *cmd.aliases)
            )
            now = float(self.ledger.clock())
            if (
                await self.db.get_active_bot_ban(
                    message.guild.id, message.author.id, now=now
                )
                is not None
            ):
                return
            rng = self.ledger.random

            async def passive_rewards(tx: Any) -> None:
                await process_say_trigger(
                    tx,
                    message.guild.id,  # type: ignore[union-attr]
                    message.author.id,
                    message.content,
                    now=now,
                    rng=rng,
                    prefix=self.settings.prefix,
                    known_commands=known,
                )
                await gain_chat_xp(
                    tx,
                    message.guild.id,  # type: ignore[union-attr]
                    message.author.id,
                    message.content,
                    now=now,
                    rng=rng,
                    prefix=self.settings.prefix,
                    known_commands=known,
                )

            with debt_notification_scope(message.channel):
                await self.db.mutate(message.guild.id, (message.author.id,), passive_rewards)
            kitchen_cog = self.get_cog("TetKitchen")
            if kitchen_cog is not None and hasattr(
                kitchen_cog, "maybe_drop_chat_ingredient"
            ):
                await kitchen_cog.maybe_drop_chat_ingredient(message, now=now)
            events_cog = self.get_cog("TetEvents")
            if events_cog is not None and hasattr(events_cog, "record_xongdat_chat"):
                await events_cog.record_xongdat_chat(
                    message.guild.id, message.author.id, now
                )
            return
        config = await self.db.config(message.guild.id)
        if message.channel.id == config.trap:
            return
        await self.process_commands(message)

    async def on_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        command = getattr(ctx, "command", None)
        if isinstance(error, Handled):
            return
        if command and command.qualified_name.split()[0] in MEMBER_V2_COMMANDS:
            await member_command_error(ctx, error)
            return
        if command and command.qualified_name.split()[0] in {"update", "vote"}:
            await announcement_command_error(ctx, error, command.qualified_name.split()[0])
            return
        if command and command.qualified_name.split()[0] in {"tempvoice", "confess", "ticket"}:
            root_cmd = command.qualified_name.split()[0]
            cog_name = (
                "TempVoice"
                if root_cmd == "tempvoice"
                else "Confession"
                if root_cmd == "confess"
                else "Ticket"
            )
            cog = self.get_cog(cog_name)
            if cog is not None and not isinstance(error, commands.CheckFailure):
                original = getattr(error, "original", error)
                detail = str(original) if isinstance(original, Problem) else "Không thể hoàn tất thao tác. Hãy kiểm tra quyền và tham số."
                await cast(Any, cog).reply(ctx, detail)
                return
        if not isinstance(error, (Handled, commands.CommandNotFound)):
            await failure(ctx, error)

    async def close(self) -> None:
        if self._dashboard_sync_task is not None:
            self._dashboard_sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._dashboard_sync_task
            self._dashboard_sync_task = None
        try:
            await super().close()
        finally:
            await self.gemini_pool.close()
            if self._owns_repository and hasattr(self, "db"):
                await self.db.close()
                del self.db


async def main() -> None:
    settings = Settings.load()
    async with Moonys(settings) as client:
        await client.start(settings.token)


if __name__ == "__main__":
    discord.utils.setup_logging(level=logging.INFO)
    asyncio.run(main())
