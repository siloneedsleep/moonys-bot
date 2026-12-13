from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import UpdateDraft, UpdateProgressRecord
from bot.services.update_tracker import (
    ReleaseDraft,
    build_manual_release,
    generate_release_changelog,
    parse_update_duration,
    progress_interval,
)
from bot.ui.command_errors_v2 import locked_launcher
from bot.ui.update_tracker_v2 import (
    OpenUpdateButton,
    UpdateDraftModal,
    UpdatePreview,
    update_card,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, sanitize_url
from bot.utils.checks import MoonCog, _is_bot_owner_only, guild_of, is_bot_owner
from bot.utils.discord_io import RankDenied

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def update_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(name="update", invoke_without_command=True, extras={"rank": "OWNER_BOT"})(callback)


def update_command(group: commands.HybridGroup, name: str) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name, extras={"rank": "OWNER_BOT"})


class UpdateTracker(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self.running: dict[tuple[int, int], asyncio.Task[None]] = {}

    async def cog_load(self) -> None:
        self.recover_loop.start()

    async def cog_unload(self) -> None:
        self.recover_loop.cancel()
        pending = list(self.running.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.running.clear()

    @tasks.loop(seconds=30)
    async def recover_loop(self) -> None:
        try:
            for guild in self.bot.guilds:
                for record in await self.bot.db.list_update_progress(guild.id):
                    if record.status == "running" or record.render_pending:
                        self.start_task(record)
        except Exception:
            log.exception("Không thể khôi phục tiến trình cập nhật")

    @recover_loop.before_loop
    async def wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    def start_task(self, record: UpdateProgressRecord, *, initial_delay: bool = False) -> None:
        key = (record.guild_id, record.id)
        current = self.running.get(key)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(self.run_tracker(record.guild_id, record.tracker_id, initial_delay))
        self.running[key] = task
        def discard(completed: asyncio.Task[None]) -> None:
            if self.running.get(key) is completed:
                self.running.pop(key, None)
            if not completed.cancelled() and completed.exception():
                log.error("Tiến trình cập nhật thất bại", exc_info=completed.exception())
        task.add_done_callback(discard)

    async def refresh(self, record: UpdateProgressRecord) -> bool:
        guild = self.bot.get_guild(record.guild_id)
        if guild is None:
            return False
        try:
            channel = guild.get_channel(record.channel_id) or await guild.fetch_channel(record.channel_id)
            if not isinstance(channel, discord.TextChannel) or not record.message_id:
                record.status = "cancelled" if record.status == "running" else record.status
                record.stopped_at = self.clock()
                record.render_pending = False
                await self.bot.db.update_update_progress(record)
                return False
            message = await channel.fetch_message(record.message_id)
            await message.edit(view=update_card(record, guild, self.clock(), ping=True), allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.Forbidden):
            record.status = "cancelled" if record.status == "running" else record.status
            record.stopped_at = self.clock()
            record.render_pending = False
            await self.bot.db.update_update_progress(record)
            return False
        except (discord.HTTPException, discord.RateLimited, OSError, TimeoutError):
            record.render_pending = True
            await self.bot.db.update_update_progress(record)
            log.warning("Chưa thể cập nhật tiến trình %s; sẽ thử lại", record.tracker_id)
            return False
        if record.render_pending:
            record.render_pending = False
            await self.bot.db.update_update_progress(record)
        return True

    async def run_tracker(self, guild_id: int, tracker_id: str, initial_delay: bool = False) -> None:
        if initial_delay:
            first = await self.bot.db.get_update_progress(guild_id, tracker_id)
            if first is not None:
                await asyncio.sleep(min(progress_interval(first.end_at - first.started_at), max(0.0, first.end_at - self.clock())))
        while True:
            async with self.bot.locks.for_key(("update", guild_id, tracker_id)):
                record = await self.bot.db.get_update_progress(guild_id, tracker_id)
                if record is None or (record.status != "running" and not record.render_pending):
                    return
                now = self.clock()
                if record.status == "running" and now >= record.end_at:
                    record.status, record.render_pending = "completed", True
                    await self.bot.db.update_update_progress(record)
                await self.refresh(record)
                if record.status != "running" and not record.render_pending:
                    return
                delay: float = progress_interval(record.end_at - record.started_at)
                if record.status == "running":
                    delay = min(delay, max(0.1, record.end_at - self.clock()))
            await asyncio.sleep(delay)

    async def generate_ai_release(
        self,
        *,
        raw_changes: str,
        version_title: str = "",
        notes: str = "",
    ) -> ReleaseDraft:
        primary = (
            self.bot.settings.gemini_update_model
            or self.bot.settings.gemini_status_model
        )
        return await generate_release_changelog(
            self.bot.gemini_pool,
            raw_changes=raw_changes,
            version_title=version_title,
            notes=notes,
            primary_model=primary,
            fallback_model=self.bot.settings.voice_ai_fallback_model,
        )

    async def publish_draft(
        self,
        draft: UpdateDraft,
        guild: discord.Guild,
        *,
        fallback_channel_id: int | None = None,
    ) -> tuple[UpdateProgressRecord, discord.Message]:
        resolved_channel_id = draft.target_channel_id or fallback_channel_id or 0
        channel: Any = (
            guild.get_channel(resolved_channel_id) if resolved_channel_id else None
        )
        if channel is None and resolved_channel_id:
            try:
                channel = await guild.fetch_channel(resolved_channel_id)
            except (discord.NotFound, discord.Forbidden) as exc:
                raise TypeError("Kênh không hợp lệ") from exc
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Kênh không hợp lệ")
        role = guild.get_role(draft.ping_role_id) if draft.ping_role_id else None
        if draft.ping_role_id and (role is None or role.id == guild.id):
            raise ValueError("Role không hợp lệ")
        release = build_manual_release(
            draft.version_title, draft.raw_changes, draft.notes
        )
        now = self.clock()
        record = UpdateProgressRecord(
            guild.id,
            int(uuid4().hex[:10], 16),
            channel_id=channel.id,
            creator_id=draft.owner_id,
            release_name=release.release_name,
            body_markdown=draft.manual_body or release.body(),
            banner_url=draft.banner_url,
            notify_role_id=role.id if role else None,
            started_at=now,
            end_at=now + draft.duration_seconds,
            status="publishing",
        )
        await self.bot.db.create_update_progress(record)
        try:
            record.status = "running"
            sent = await channel.send(
                view=update_card(record, guild, now, ping=True),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    users=False,
                    roles=[role] if role else [],
                    replied_user=False,
                ),
            )
        except BaseException:
            await self.bot.db.delete_update_progress(record)
            raise
        try:
            record.message_id = sent.id
            await self.bot.db.update_update_progress(record)
        except BaseException:
            try:
                await sent.delete()
            except discord.HTTPException:
                log.exception("Không thể xóa thông báo cập nhật chưa lưu")
            raise
        self.start_task(record, initial_delay=True)
        return record, sent

    async def publish(self, preview: UpdatePreview) -> tuple[UpdateProgressRecord, discord.Message]:
        return await self.publish_draft(preview.to_draft_record(), preview.guild)

    async def open_draft(self, ctx: commands.Context[Any], duration: str | None, channel: discord.TextChannel | None, notify_role: discord.Role | None, banner_url: str | None) -> None:
        guild = guild_of(ctx)
        if not await _is_bot_owner_only(self.bot, ctx.author):
            raise RankDenied("Owner BOT")
        try:
            seconds = parse_update_duration(duration) if duration else None
            banner = sanitize_url(banner_url) if banner_url else None
            if banner_url and not banner:
                raise ValueError("URL banner không hợp lệ.")
            target = channel or ctx.channel
            if not isinstance(target, discord.TextChannel) or target.guild.id != guild.id:
                raise ValueError("Hãy chọn kênh văn bản trong server.")
            if notify_role is None:
                from bot.services.status_update import detect_notification_role
                notify_role = detect_notification_role(guild.roles)
            if notify_role and (notify_role.guild.id != guild.id or notify_role.id == guild.id):
                raise ValueError("Role thông báo không hợp lệ.")
        except ValueError as exc:
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🌙 Cập nhật", sections=[str(exc)], accent_color=V2Palette.DANGER), private=ctx.interaction is not None)
            return
        modal = UpdateDraftModal(self, ctx.author.id, target.id, notify_role.id if notify_role else None, banner, seconds)
        if ctx.interaction:
            await ctx.interaction.response.send_modal(modal)
        else:
            view = locked_launcher(
                "🌙 Cập nhật Moonys",
                "Dạ papa ơi, nhấn nút bên dưới để mở biểu mẫu soạn thông báo cập nhật giúp con nhé!",
                OpenUpdateButton(modal, ctx.author.id),
                author_id=ctx.author.id,
                root="update",
            )
            await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())

    @update_group
    @app_commands.guild_only()
    @is_bot_owner()
    async def update(self, ctx: commands.Context[Any]) -> None:
        """Soạn thông báo cập nhật và theo dõi tiến trình."""
        await self.open_draft(ctx, None, None, None, None)

    @update_command(update, "start")
    @is_bot_owner()
    async def start(self, ctx: commands.Context[Any], duration: str | None = None, channel: discord.TextChannel | None = None, notify_role: discord.Role | None = None, banner_url: str | None = None) -> None:
        """Mở biểu mẫu soạn và xem trước cập nhật."""
        await self.open_draft(ctx, duration, channel, notify_role, banner_url)

    async def stop_tracker(self, ctx: commands.Context[Any], tracker_id: str, status: str) -> None:
        guild = guild_of(ctx)
        if not await _is_bot_owner_only(self.bot, ctx.author):
            raise RankDenied("Owner BOT")
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        tracker_id = tracker_id.lower()
        async with self.bot.locks.for_key(("update", guild.id, tracker_id)):
            record = await self.bot.db.get_update_progress(guild.id, tracker_id)
            if record is None or record.status != "running":
                text = "Không tìm thấy tiến trình đang chạy."
            else:
                record.status, record.stopped_at, record.render_pending = status, self.clock(), True
                await self.bot.db.update_update_progress(record)
                await self.refresh(record)
                if record.render_pending:
                    self.start_task(record)
                text = (
                    f"Dạ papa, con đã {'hoàn tất' if status == 'completed' else 'hủy'} "
                    f"tiến trình `{record.tracker_id}` rồi ạ!"
                )
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🌙 Cập nhật", sections=[text]), private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @update_command(update, "finish")
    @is_bot_owner()
    async def finish(self, ctx: commands.Context[Any], tracker_id: str) -> None:
        """Hoàn tất tiến trình ngay."""
        await self.stop_tracker(ctx, tracker_id, "completed")

    @update_command(update, "cancel")
    @is_bot_owner()
    async def cancel(self, ctx: commands.Context[Any], tracker_id: str) -> None:
        """Hủy tiến trình đang chạy."""
        await self.stop_tracker(ctx, tracker_id, "cancelled")


async def setup(bot: Moonys) -> None:
    await bot.add_cog(UpdateTracker(bot))
