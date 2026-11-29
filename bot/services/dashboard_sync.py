from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import discord
from pymongo import ReturnDocument

from bot.database.adapter import MongoRepository
from bot.database.models import ConfessionEntry, PickRolePanel
from bot.ui.pick_role_v2 import panel_view
from bot.utils.confession_helpers import sanitize_confession_text

if TYPE_CHECKING:
    from bot.cogs.autoresponder import AutoResponder
    from bot.cogs.confession import Confession
    from bot.main import Moonys

log = logging.getLogger(__name__)


async def apply_revisions(bot: Moonys, revisions: list[dict[str, Any]], seen: dict[str, str]) -> None:
    """Invalidate in-process caches after a committed dashboard transaction."""
    for item in revisions:
        key, revision, bucket = item.get("_id"), item.get("revision"), item.get("bucket")
        guild = item.get("guild_id")
        if not isinstance(key, str) or not isinstance(revision, str) or not isinstance(guild, int) or bot.get_guild(guild) is None:
            continue
        if seen.get(key) == revision:
            continue
        if bucket == "config":
            bot.db._config.pop(guild, None)
        elif bucket == "autoresponder":
            cog = bot.get_cog("AutoResponder")
            if cog is not None:
                await cast("AutoResponder", cog).refresh_cache(guild)
        seen[key] = revision


async def process_confession_job(bot: Moonys, job: dict[str, Any]) -> str:
    guild_id, confession_id = job.get("guild_id"), job.get("confession_id")
    if not isinstance(guild_id, int) or not isinstance(confession_id, str) or job.get("action") not in ("approve", "reject"):
        raise ValueError("Yêu cầu không hợp lệ")
    guild = bot.get_guild(guild_id)
    raw_cog = bot.get_cog("Confession")
    if guild is None or raw_cog is None:
        raise ValueError("Server hoặc hệ thống confession không khả dụng")
    cog = cast("Confession", raw_cog)
    async with bot.locks.for_key(("confession-entry", guild_id, confession_id)):
        entry = await bot.db.get_confession_by_id(guild_id, confession_id)
        if not entry:
            raise ValueError("Không tìm thấy confession")
        if entry.status != "pending":
            return "Bài đã được xử lý"
        if entry.publishing:
            async with bot.locks.for_key(("confession-publish", guild_id)):
                recovered = await cog.recover_publication(guild, entry)
            if recovered:
                return "Bài đã được đăng"
            raise ValueError("Trạng thái đăng chưa rõ; staff cần kiểm tra kênh Discord")
        cfg = await bot.db.get_confession_config(guild_id)
        if cfg.require_approval and await cog.private_queue(guild, cfg, entry.review_channel_id) is None:
            raise ValueError("Kênh duyệt không còn riêng tư hoặc không khả dụng")
        if job["action"] == "approve":
            entry = await cog.publish_entry(guild, entry, None)
            message = f"Đã duyệt confession #{entry.number or 0:03d}"
        else:
            reason = sanitize_confession_text(str(job.get("reason") or ""), 500) or None
            entry_key = entry.id
            async def reject(tx: Any) -> ConfessionEntry:
                current = await tx.find(ConfessionEntry, guild_id, entry_key)
                if current is None or current.status != "pending" or current.publishing:
                    raise ValueError("Bài đã được xử lý")
                current.status, current.reject_reason, current.reviewed_at = "rejected", reason, time.time()
                await tx.put(current)
                return current
            entry = await bot.db.run(reject)
            await cog.update_review(guild, cfg, entry)
            message = "Đã từ chối confession"
        author = guild.get_member(entry.author_id)
        if author:
            try:
                from bot.ui.v2_factory import ComponentV2Factory
                await author.send(view=ComponentV2Factory.build_card(title="💌 Confession", sections=[message]), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass
        return message


async def process_one_job(bot: Moonys, collection: Any, guild_ids: list[int]) -> bool:
    now = time.time()
    claim = uuid4().hex
    job = await collection.find_one_and_update(
        {"guild_id": {"$in": guild_ids}, "kind": {"$in": ["confession", "pickrole"]}, "$or": [{"status": "queued"}, {"status": "processing", "lease_until": {"$lte": now}}]},
        {"$set": {"status": "processing", "claim": claim, "lease_until": now + 300}},
        sort=[("created_at", 1)], return_document=ReturnDocument.AFTER,
    )
    if not job:
        return False
    try:
        result = await (process_confession_job(bot, job) if job["kind"] == "confession" else process_pickrole_job(bot, job))
    except (ValueError, discord.HTTPException, TimeoutError, OSError):
        log.exception("Không thể xử lý confession từ dashboard")
        await collection.update_one({"_id": job["_id"], "claim": claim}, {"$set": {"status": "failed", "result": "Không thể hoàn tất. Hãy kiểm tra trạng thái trong Discord.", "finished_at": time.time()}})
    else:
        await collection.update_one({"_id": job["_id"], "claim": claim}, {"$set": {"status": "done", "result": result, "finished_at": time.time()}})
    return True


async def process_pickrole_job(bot: Moonys, job: dict[str, Any]) -> str:
    guild_id, panel_id, action = job.get("guild_id"), job.get("panel_id"), job.get("action")
    if not isinstance(guild_id, int) or not isinstance(panel_id, int) or action not in ("update", "delete"):
        raise ValueError("Yêu cầu không hợp lệ")
    guild = bot.get_guild(guild_id)
    if guild is None:
        raise ValueError("Server không khả dụng")
    async with bot.locks.for_key(("pickrole-panel", guild_id, panel_id)):
        panel = await bot.db.find(PickRolePanel, guild_id, panel_id)
        if panel is None:
            if action == "delete":
                return "Bảng đã được xóa"
            raise ValueError("Không tìm thấy bảng")
        channel = guild.get_channel(panel.channel_id)
        if not isinstance(channel, discord.TextChannel) or not panel.message_id:
            raise ValueError("Kênh hoặc tin nhắn bảng không khả dụng")
        try:
            message = await channel.fetch_message(panel.message_id)
        except discord.NotFound:
            if action != "delete":
                raise
            message = None
        if action == "delete":
            if message is not None:
                try:
                    await message.delete()
                except discord.NotFound:
                    pass
            await bot.db.delete(panel)
            return "Đã xóa bảng vai trò"
        style, mode = job.get("ui_style"), job.get("selection_mode")
        if style not in ("buttons", "select") or mode not in ("unique", "multiple"):
            raise ValueError("Kiểu bảng không hợp lệ")
        panel.ui_style, panel.selection_mode = style, mode
        assert message is not None
        await message.edit(view=panel_view(panel, guild), allowed_mentions=discord.AllowedMentions.none())
        await bot.db.save(panel)
        return "Đã cập nhật bảng vai trò"


async def dashboard_sync(bot: Moonys) -> None:
    if not isinstance(bot.db, MongoRepository):
        return
    collection = bot.db.collection.database.dashboard_change_revisions
    jobs = bot.db.collection.database.dashboard_jobs
    seen: dict[str, str] = {}
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            guild_ids = [guild.id for guild in bot.guilds]
            rows = await collection.find({"guild_id": {"$in": guild_ids}}).to_list(length=1000)
            await apply_revisions(bot, rows, seen)
            for _ in range(10):
                if not await process_one_job(bot, jobs, guild_ids):
                    break
        except Exception:
            log.exception("Không thể đồng bộ thay đổi dashboard")
        await asyncio.sleep(5)
