from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import ConfessionConfig, ConfessionEntry, ConfessionReply
from bot.ui.confession_v2 import (
    ConfessionSetup,
    RejectModal,
    SubmissionModal,
    notice,
    panel_view,
    public_view,
    review_view,
)
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import (
    MoonCog,
    check_guild_owner,
    guild_of,
    is_owner_equivalent,
    require_guild_owner,
)
from bot.utils.confession_helpers import (
    compute_author_hash,
    redact_user_ids,
    sanitize_confession_text,
    validate_confession_submission,
)
from bot.utils.discord_io import Problem
from bot.utils.security_helpers import trusted_owner_ids

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


async def owner_safe_config(bot: Moonys, guild: discord.Guild, member: discord.Member, cfg: ConfessionConfig) -> ConfessionConfig:
    """Keep owner protection even when the ban list changes outside Discord."""
    if member.id in cfg.banned_user_ids and await is_owner_equivalent(bot, guild, member):
        return replace(cfg, banned_user_ids=[uid for uid in cfg.banned_user_ids if uid != member.id])
    return cfg


def confession_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(name="confess", aliases=["cfs", "confession", "tamsu"], invoke_without_command=True)(callback)


def confession_command(group: commands.HybridGroup, name: str) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name)


def private_review_channel(guild: discord.Guild, channel: discord.TextChannel, cfg: ConfessionConfig) -> bool:
    if channel.guild.id != guild.id or channel.permissions_for(guild.default_role).view_channel:
        return False
    for role in guild.roles:
        if role.id == guild.id or role.id in cfg.staff_role_ids or role.permissions.administrator:
            continue
        if channel.permissions_for(role).view_channel:
            return False
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True:
            continue
        if isinstance(target, discord.Role):
            if target.id not in cfg.staff_role_ids:
                return False
        elif isinstance(target, discord.Member):
            allowed_ids = trusted_owner_ids(None, guild) | (
                {guild.me.id} if guild.me else set()
            )
            if target.id not in allowed_ids:
                return False
        else:
            return False
    return guild.default_role.id not in cfg.staff_role_ids


async def staff_allowed(bot: Moonys, member: discord.Member, cfg: ConfessionConfig) -> bool:
    return (await check_guild_owner(bot, member.guild, member) or member.guild_permissions.administrator
            or member.guild_permissions.manage_messages or any(role.id != member.guild.id and role.id in cfg.staff_role_ids for role in member.roles))


class Confession(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.cooldowns: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self.bot.user is None:
            return
        for guild in self.bot.guilds:
            rows = await self.bot.db.ranked(ConfessionEntry, guild.id, None)
            for row in rows:
                if not row.get("publishing") or row.get("status") != "pending":
                    continue
                async with self.bot.locks.for_key(("confession-publish", guild.id)):
                    entry = await self.bot.db.find(ConfessionEntry, guild.id, row["id"])
                    if entry and entry.publishing:
                        await self.recover_publication(guild, entry)

    async def recover_publication(self, guild: discord.Guild, entry: ConfessionEntry) -> ConfessionEntry | None:
        if self.bot.user is None or not entry.public_channel_id:
            return None
        channel = guild.get_channel(entry.public_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        expected = ComponentV2Factory.footer(
            f"Ẩn danh với cộng đồng • 0 phản hồi • Mã {entry.confession_id}", brand="Moonys Confession"
        ).content
        try:
            async for message in channel.history(limit=1000):
                if message.author.id != self.bot.user.id:
                    continue
                for component in message.components:
                    data = component.to_dict()
                    if data.get("type") != 17:
                        continue
                    children = data.get("components", [])
                    if not isinstance(children, list):
                        continue
                    displays = [child.get("content") for child in children if isinstance(child, dict) and child.get("type") == 10]
                    if displays and displays[-1] == expected:
                        entry.status, entry.publishing, entry.public_message_id = "approved", False, message.id
                        await self.bot.db.update_confession_entry(entry)
                        await self.update_review(guild, await self.bot.db.get_confession_config(guild.id), entry)
                        return entry
        except (discord.HTTPException, TimeoutError, OSError):
            log.warning("Không thể đối chiếu bài confession %s", entry.confession_id)
        return None

    async def reply(self, ctx: commands.Context, text: str) -> None:
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="💌 Confession", sections=[text]),
            private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    async def publish_panel(self, guild: discord.Guild, cfg: ConfessionConfig, fallback: object = None) -> discord.Message:
        target: object = guild.get_channel(cfg.panel_channel_id or cfg.public_channel_id or 0)
        if not isinstance(target, discord.TextChannel):
            target = fallback
        if not isinstance(target, discord.TextChannel) or target.guild.id != guild.id:
            raise ValueError("Hãy chọn kênh công khai trước.")
        if cfg.panel_message_id and cfg.panel_channel_id == target.id:
            try:
                message = await target.fetch_message(cfg.panel_message_id)
            except discord.NotFound:
                message = await target.send(view=panel_view(cfg, guild), allowed_mentions=discord.AllowedMentions.none())
            else:
                await message.edit(view=panel_view(cfg, guild), allowed_mentions=discord.AllowedMentions.none())
        else:
            message = await target.send(view=panel_view(cfg, guild), allowed_mentions=discord.AllowedMentions.none())
        cfg.panel_channel_id, cfg.panel_message_id = target.id, message.id
        await self.bot.db.upsert_confession_config(cfg)
        return message

    async def button(self, interaction: discord.Interaction, action: str, target: str) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await notice(interaction, "Chỉ dùng được trong server.")
            return
        cfg = await self.bot.db.get_confession_config(guild.id)
        if action == "open":
            if target != str(guild.id) or not cfg.enabled:
                await notice(interaction, "Hệ thống confession không khả dụng.")
                return
            valid_panel = interaction.message and interaction.message.id == cfg.panel_message_id and interaction.channel_id == cfg.panel_channel_id
            if not valid_panel:
                entries = await self.bot.db.ranked(ConfessionEntry, guild.id, None)
                valid_panel = any(row.get("status") == "approved" and row.get("public_message_id") == getattr(interaction.message, "id", None)
                                  and interaction.channel_id == (row.get("public_channel_id") or cfg.public_channel_id) for row in entries)
            if not valid_panel:
                await notice(interaction, "Bảng này không còn hiệu lực.")
                return
            await interaction.response.send_modal(SubmissionModal(self, allow_images=cfg.allow_images))
            return
        entry = await self.bot.db.get_confession_by_id(guild.id, target)
        if entry is None:
            await notice(interaction, "Không tìm thấy confession.")
            return
        if action == "reply":
            if not cfg.enabled or not cfg.allow_replies or entry.status != "approved" or not interaction.message or interaction.message.id != entry.public_message_id or interaction.channel_id != (entry.public_channel_id or cfg.public_channel_id):
                await notice(interaction, "Không thể trả lời confession này.")
                return
            await interaction.response.send_modal(SubmissionModal(self, entry_id=entry.confession_id))
            return
        if not await staff_allowed(self.bot, interaction.user, cfg) or interaction.channel_id != (entry.review_channel_id or cfg.review_channel_id) or not interaction.message or interaction.message.id != entry.review_message_id:
            await notice(interaction, "Bạn không có quyền kiểm duyệt tại đây.")
            return
        if action == "reject":
            await interaction.response.send_modal(RejectModal(self, entry.confession_id))
        elif action in ("approve", "ban"):
            await self.moderate(interaction, entry.confession_id, cast(Literal["approve", "ban"], action))

    async def private_queue(self, guild: discord.Guild, cfg: ConfessionConfig, channel_id: int | None = None) -> discord.TextChannel | None:
        channel = guild.get_channel(channel_id or cfg.review_channel_id or 0)
        if not isinstance(channel, discord.TextChannel):
            return None
        try:
            fresh = await guild.fetch_channel(channel.id)
        except discord.HTTPException:
            return None
        if not isinstance(fresh, discord.TextChannel) or not private_review_channel(guild, fresh, cfg):
            return None
        return fresh

    async def submit(self, interaction: discord.Interaction, text: str, image_url: str | None, entry_id: str | None) -> None:
        guild, member = interaction.guild, interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await notice(interaction, "Chỉ dùng được trong server.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = "Không thể gửi nội dung. Vui lòng thử lại."
        async with self.bot.locks.for_key(("confession-user", guild.id, member.id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            cfg = await owner_safe_config(self.bot, guild, member, cfg)
            valid, error = validate_confession_submission(text, image_url, cfg, member, min_length=2 if entry_id else 10, max_length=1000 if entry_id else 2000)
            now = time.monotonic()
            key = guild.id, member.id
            remaining = max(0, min(3600, max(10, cfg.cooldown_seconds)) - (now - self.cooldowns.get(key, -1e12)))
            if not valid:
                result = error or result
            elif remaining:
                result = f"Vui lòng chờ {int(remaining) + 1} giây trước khi gửi tiếp."
            else:
                try:
                    if entry_id:
                        await self.submit_reply(guild, member, cfg, entry_id, text)
                    else:
                        await self.submit_new(guild, member, cfg, text, image_url)
                except ValueError as exc:
                    result = str(exc)
                except (discord.Forbidden, discord.NotFound):
                    result = "Discord từ chối thao tác. Hãy liên hệ staff để kiểm tra cấu hình."
                except (discord.HTTPException, TimeoutError, OSError):
                    self.cooldowns[key] = now
                    result = "Chưa xác định được trạng thái gửi. Đừng gửi lại ngay; hãy liên hệ staff kiểm tra."
                else:
                    self.cooldowns[key] = now
                    result = "Đã gửi nội dung. Danh tính không hiển thị trong bài công khai."
        await interaction.edit_original_response(view=ComponentV2Factory.build_card(title="💌 Confession", sections=[result]), allowed_mentions=discord.AllowedMentions.none())

    async def submit_new(self, guild: discord.Guild, member: discord.Member, cfg: ConfessionConfig, text: str, image_url: str | None) -> None:
        public = guild.get_channel(cfg.public_channel_id or 0)
        if not isinstance(public, discord.TextChannel):
            raise ValueError("Chưa cấu hình kênh confession.")  # noqa: TRY004
        review = await self.private_queue(guild, cfg) if cfg.review_channel_id else None
        if cfg.require_approval and review is None:
            raise ValueError("Kênh duyệt phải được cấu hình riêng tư trước khi gửi.")
        if cfg.review_channel_id and review is None:
            raise ValueError("Kênh duyệt không riêng tư hoặc không còn tồn tại.")
        entry = ConfessionEntry(guild.id, secrets.randbits(40), author_id=member.id, author_hash=compute_author_hash(guild.id, member.id),
            content=sanitize_confession_text(text), image_url=image_url or None, created_at=time.time())
        await self.bot.db.create_confession_entry(entry)
        async with self.bot.locks.for_key(("confession-entry", guild.id, entry.confession_id)):
            if review is not None:
                try:
                    message = await review.send(view=review_view(entry), allowed_mentions=discord.AllowedMentions.none())
                except (discord.Forbidden, discord.NotFound):
                    await self.bot.db.delete(entry)
                    raise
                except (discord.HTTPException, TimeoutError, OSError):
                    log.warning("Chưa xác định được trạng thái gửi thẻ duyệt %s", entry.confession_id)
                    raise
                entry.review_message_id, entry.review_channel_id = message.id, review.id
                await self.bot.db.update_confession_entry(entry)
            if not cfg.require_approval:
                await self.publish_entry(guild, entry, None)

    async def publish_entry(self, guild: discord.Guild, entry: ConfessionEntry, reviewer_id: int | None) -> ConfessionEntry:
        async with self.bot.locks.for_key(("confession-publish", guild.id)):
            try:
                return await self._publish_locked(guild, entry, reviewer_id)
            except (discord.HTTPException, TimeoutError, OSError):
                current = await self.bot.db.find(ConfessionEntry, guild.id, entry.id)
                if current and current.publishing:
                    recovered = await self.recover_publication(guild, current)
                    if recovered:
                        return recovered
                raise

    async def _publish_locked(self, guild: discord.Guild, entry: ConfessionEntry, reviewer_id: int | None) -> ConfessionEntry:
        cfg = await self.bot.db.get_confession_config(guild.id)
        public = guild.get_channel(cfg.public_channel_id or 0)
        if not isinstance(public, discord.TextChannel):
            raise ValueError("Kênh confession không còn tồn tại.")  # noqa: TRY004
        async def reserve(tx: Transaction) -> ConfessionEntry:
            current = await tx.get(ConfessionEntry, guild.id, entry.id)
            config = await tx.get(ConfessionConfig, guild.id)
            if current.status != "pending" or current.publishing:
                raise ValueError("Bài này đã được xử lý hoặc đang đăng.")
            if config.public_channel_id != public.id:
                raise ValueError("Kênh confession vừa thay đổi; hãy thử lại.")
            if current.number is None:
                config.counter += 1
                current.number = config.counter
                await tx.put(config)
            current.publishing = True
            current.public_channel_id = public.id
            current.reviewer_id, current.reviewed_at = reviewer_id, time.time()
            await tx.put(current)
            return current
        entry = await self.bot.db.run(reserve)
        # Ambiguous failures remain reserved to prevent duplicate publication on retry.
        try:
            message = await public.send(view=public_view(entry, cfg, guild, self.bot), allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.NotFound):
            async def release(tx: Transaction) -> None:
                current = await tx.get(ConfessionEntry, guild.id, entry.id)
                config = await tx.get(ConfessionConfig, guild.id)
                if current.publishing and current.status == "pending":
                    current.publishing = False
                    current.public_channel_id = None
                    current.reviewer_id, current.reviewed_at = None, None
                    if current.number == config.counter:
                        current.number = None
                        config.counter -= 1
                        await tx.put(config)
                    await tx.put(current)
            await self.bot.db.run(release)
            raise
        entry.status, entry.publishing, entry.public_message_id, entry.public_channel_id = "approved", False, message.id, public.id
        entry.reviewer_id, entry.reviewed_at = reviewer_id, time.time()
        await self.bot.db.update_confession_entry(entry)
        await self.update_review(guild, cfg, entry)
        return entry

    async def update_review(self, guild: discord.Guild, cfg: ConfessionConfig, entry: ConfessionEntry) -> None:
        channel = await self.private_queue(guild, cfg, entry.review_channel_id)
        if channel and entry.review_message_id:
            try:
                message = await channel.fetch_message(entry.review_message_id)
                await message.edit(view=review_view(entry), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.warning("Không thể cập nhật thẻ duyệt confession %s", entry.confession_id)

    async def moderate(self, interaction: discord.Interaction, entry_id: str, action: Literal["approve", "reject", "ban"], reason: str = "") -> None:
        guild, member = interaction.guild, interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await notice(interaction, "Chỉ dùng được trong server.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = "Không thể xử lý confession."
        async with self.bot.locks.for_key(("confession-entry", guild.id, entry_id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            entry = await self.bot.db.get_confession_by_id(guild.id, entry_id)
            if not entry or not await staff_allowed(self.bot, member, cfg) or interaction.channel_id != (entry.review_channel_id or cfg.review_channel_id) or not interaction.message or interaction.message.id != entry.review_message_id or await self.private_queue(guild, cfg, entry.review_channel_id) is None:
                result = "Bạn không có quyền kiểm duyệt tại đây."
            elif entry.status != "pending" or entry.publishing:
                result = "Bài này đã được xử lý hoặc đang đăng."
            elif action == "ban" and await is_owner_equivalent(self.bot, guild, entry.author_id):
                result = "Không thể chặn Owner Server hoặc Owner BOT."
            else:
                try:
                    if action == "approve":
                        entry = await self.publish_entry(guild, entry, member.id)
                        result = f"Đã duyệt confession #{entry.number:03d}."
                    else:
                        entry_key = entry.id
                        async def reject(tx: Transaction) -> ConfessionEntry:
                            current = await tx.find(ConfessionEntry, guild.id, entry_key)
                            if current is None or current.status != "pending" or current.publishing:
                                raise ValueError("Bài đã được xử lý.")
                            current.status, current.reviewer_id, current.reviewed_at = "rejected", member.id, time.time()
                            current.reject_reason = sanitize_confession_text(reason, 500) or None
                            if action == "ban":
                                config = await tx.get(ConfessionConfig, guild.id)
                                config.banned_user_ids = list(set(config.banned_user_ids + [current.author_id]))
                                await tx.put(config)
                            await tx.put(current)
                            return current
                        async with self.bot.locks.for_key(("confession-config", guild.id)):
                            entry = await self.bot.db.run(reject)
                            cfg = await self.bot.db.get_confession_config(guild.id)
                        await self.update_review(guild, cfg, entry)
                        result = "Đã từ chối confession." if action == "reject" else "Đã từ chối và chặn tác giả."
                    author = guild.get_member(entry.author_id)
                    if author:
                        try:
                            dm_text = result + (f"\nLý do: {entry.reject_reason}" if entry.status == "rejected" and entry.reject_reason else "")
                            await author.send(view=ComponentV2Factory.build_card(title="💌 Confession", sections=[dm_text]), allowed_mentions=discord.AllowedMentions.none())
                        except discord.HTTPException:
                            pass
                except (ValueError, discord.HTTPException):
                    result = "Không thể xử lý bài; hãy kiểm tra kênh và quyền của bot."
        await interaction.edit_original_response(view=ComponentV2Factory.build_card(title="💌 Confession", sections=[result]), allowed_mentions=discord.AllowedMentions.none())

    async def finish_reply(self, guild_id: int, reply_key: int, message_id: int) -> int:
        async def finish(tx: Transaction) -> int:
            reply = await tx.find(ConfessionReply, guild_id, reply_key)
            if reply is None:
                raise ValueError("Không tìm thấy phản hồi.")
            entry = await tx.find(ConfessionEntry, guild_id, int(reply.confession_id, 16))
            if entry is None:
                raise ValueError("Không tìm thấy confession.")
            if reply.message_id is None:
                reply.message_id = message_id
                entry.reply_count += 1
                await tx.put(reply)
                await tx.put(entry)
            return entry.reply_count
        return await self.bot.db.run(finish)

    async def submit_reply(self, guild: discord.Guild, member: discord.Member, cfg: ConfessionConfig, entry_id: str, text: str) -> None:
        async with self.bot.locks.for_key(("confession-entry", guild.id, entry_id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            cfg = await owner_safe_config(self.bot, guild, member, cfg)
            entry = await self.bot.db.get_confession_by_id(guild.id, entry_id)
            valid, reason = validate_confession_submission(text, None, cfg, member, min_length=2, max_length=1000)
            if not valid:
                raise ValueError(reason or "Không thể gửi phản hồi.")
            if not cfg.allow_replies or entry is None or entry.status != "approved" or not entry.public_message_id:
                raise ValueError("Không thể trả lời confession này.")
            channel = guild.get_channel(entry.public_channel_id or cfg.public_channel_id or 0)
            if not isinstance(channel, discord.TextChannel):
                raise ValueError("Kênh confession không còn tồn tại.")  # noqa: TRY004
            if cfg.review_channel_id and await self.private_queue(guild, cfg) is None:
                raise ValueError("Kênh kiểm duyệt không riêng tư hoặc không còn tồn tại.")
            if entry.thread_id:
                thread = guild.get_thread(entry.thread_id)
                if thread is None:
                    fetched = await guild.fetch_channel(entry.thread_id)
                    if not isinstance(fetched, discord.Thread):
                        raise ValueError("Không tìm thấy cuộc thảo luận.")
                    thread = fetched
            else:
                public_message = await channel.fetch_message(entry.public_message_id)
                thread = public_message.thread
                if thread is None:
                    try:
                        thread = await public_message.fetch_thread()
                    except discord.NotFound:
                        thread = await public_message.create_thread(name=f"💬 Thảo luận Confession #{entry.number or 0:03d}", auto_archive_duration=1440)
                entry.thread_id = thread.id
                await self.bot.db.update_confession_entry(entry)
            number = max(entry.reply_sequence, entry.reply_count) + 1
            content = redact_user_ids(sanitize_confession_text(text, 1000), member.id, entry.author_id)
            reply = ConfessionReply(guild.id, secrets.randbits(40), confession_id=entry.confession_id, reply_number=number,
                author_id=member.id, author_hash=compute_author_hash(guild.id, member.id), is_op=member.id == entry.author_id,
                content=content, created_at=time.time())
            title = "✍️ Tác giả ẩn danh (OP)" if reply.is_op else f"💬 Phản hồi ẩn danh #{number}"
            async def reserve_reply(tx: Transaction) -> None:
                current = await tx.find(ConfessionEntry, guild.id, entry.id)
                if current is None or current.status != "approved" or max(current.reply_sequence, current.reply_count) != number - 1:
                    raise ValueError("Trạng thái confession đã thay đổi.")
                if await tx.find(ConfessionReply, guild.id, reply.id):
                    raise ValueError("Mã phản hồi bị trùng.")
                current.reply_sequence = number
                await tx.put(reply)
                await tx.put(current)
            await self.bot.db.run(reserve_reply)
            try:
                sent = await thread.send(view=ComponentV2Factory.build_card(title=title, sections=[content], footer_text=f"Mã {reply.reply_id}", brand="Moonys Confession"), allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.NotFound):
                async def release_reply(tx: Transaction) -> None:
                    current = await tx.find(ConfessionEntry, guild.id, entry.id)
                    pending = await tx.find(ConfessionReply, guild.id, reply.id)
                    if current and pending and pending.message_id is None and current.reply_sequence == number:
                        current.reply_sequence = number - 1
                        await tx.put(current)
                        await tx.delete(pending)
                await self.bot.db.run(release_reply)
                raise
            except (discord.HTTPException, TimeoutError, OSError):
                log.warning("Chưa xác định được trạng thái gửi phản hồi %s", reply.reply_id)
                raise
            confirmed_count = await self.finish_reply(guild.id, reply.id, sent.id)
            if cfg.review_channel_id:
                review = await self.private_queue(guild, cfg)
                if review:
                    try:
                        await review.send(view=ComponentV2Factory.build_card(title="💬 Phản hồi confession", sections=[f"#{entry.number} • {reply.author_hash}\n{content[:500]}"]), allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        log.warning("Không thể gửi bản kiểm duyệt phản hồi %s", reply.reply_id)
            try:
                public_message = await channel.fetch_message(entry.public_message_id)
                entry.reply_count = confirmed_count
                await public_message.edit(view=public_view(entry, cfg, guild, self.bot), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.warning("Không thể cập nhật số phản hồi confession %s", entry.confession_id)

    @confession_group
    @app_commands.guild_only()
    async def confess(self, ctx: commands.Context) -> None:
        """Gửi và quản lý confession ẩn danh."""
        await self.reply(ctx, "Dùng `/confess send` hoặc nút gửi trên bảng confession. Không gửi nội dung qua tin nhắn prefix công khai.")

    @confession_command(confess, "setup")
    async def setup_command(self, ctx: commands.Context) -> None:
        """Thiết lập kênh confession và kiểm duyệt."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        view = ConfessionSetup(self, guild, ctx.author.id)
        await view.build()
        await ComponentV2Factory.send_v2(ctx, view, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @confession_command(confess, "send")
    async def send_command(self, ctx: commands.Context) -> None:
        """Mở biểu mẫu gửi confession riêng tư."""
        if ctx.interaction is None:
            await self.reply(ctx, "Dùng `/confess send` hoặc bấm nút trên bảng để không lộ nội dung trong chat.")
            return
        cfg = await self.bot.db.get_confession_config(guild_of(ctx).id)
        if not cfg.enabled:
            await self.reply(ctx, "Hệ thống confession đang tắt.")
            return
        await ctx.interaction.response.send_modal(SubmissionModal(self, allow_images=cfg.allow_images))

    @confession_command(confess, "panel")
    async def panel_command(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        """Đăng hoặc cập nhật bảng gửi confession."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        async with self.bot.locks.for_key(("confession-config", guild.id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            if channel is not None:
                cfg.panel_channel_id, cfg.panel_message_id = channel.id, None
            message = await self.publish_panel(guild, cfg, channel or ctx.channel)
        await self.reply(ctx, f"Đã đăng bảng: {message.jump_url}")

    async def require_staff(self, ctx: commands.Context) -> tuple[discord.Guild, ConfessionConfig]:
        guild = guild_of(ctx)
        cfg = await self.bot.db.get_confession_config(guild.id)
        if not isinstance(ctx.author, discord.Member) or not await staff_allowed(self.bot, ctx.author, cfg):
            raise Problem("Bạn không có quyền kiểm duyệt confession.")
        return guild, cfg

    @confession_command(confess, "delete")
    async def delete_command(self, ctx: commands.Context, number: int) -> None:
        """Xóa confession công khai và cuộc thảo luận."""
        guild, _ = await self.require_staff(ctx)
        entry = await self.bot.db.get_confession_by_number(guild.id, number)
        if not entry:
            raise Problem("Không tìm thấy confession.")
        async with self.bot.locks.for_key(("confession-entry", guild.id, entry.confession_id)):
            entry = await self.bot.db.get_confession_by_id(guild.id, entry.confession_id)
            if not entry or entry.status != "approved":
                raise Problem("Confession không còn khả dụng.")
            cfg = await self.bot.db.get_confession_config(guild.id)
            channel = guild.get_channel(entry.public_channel_id or cfg.public_channel_id or 0)
            if not isinstance(channel, discord.TextChannel):
                raise Problem("Không tìm thấy kênh confession.")
            if entry.thread_id:
                thread = guild.get_thread(entry.thread_id)
                if thread is None:
                    try:
                        candidate = await guild.fetch_channel(entry.thread_id)
                    except discord.NotFound:
                        candidate = None
                    if isinstance(candidate, discord.Thread):
                        thread = candidate
                if thread:
                    await thread.delete(reason="Moonys • xóa confession")
            if entry.public_message_id:
                try:
                    message = await channel.fetch_message(entry.public_message_id)
                    await message.delete()
                except discord.NotFound:
                    pass
            entry.status = "deleted"
            await self.bot.db.update_confession_entry(entry)
        await self.reply(ctx, "Đã xóa confession.")

    @confession_command(confess, "ban")
    async def ban_command(self, ctx: commands.Context, number: int) -> None:
        """Chặn tác giả của confession mà không công khai danh tính."""
        guild, _ = await self.require_staff(ctx)
        entry = await self.bot.db.get_confession_by_number(guild.id, number)
        if not entry:
            raise Problem("Không tìm thấy confession.")
        if await is_owner_equivalent(self.bot, guild, entry.author_id):
            raise Problem("Không thể chặn Owner Server hoặc Owner BOT.")
        async with self.bot.locks.for_key(("confession-config", guild.id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            cfg.banned_user_ids = list(set(cfg.banned_user_ids + [entry.author_id]))
            await self.bot.db.upsert_confession_config(cfg)
        await self.reply(ctx, "Đã chặn tác giả confession.")

    @confession_command(confess, "unban")
    async def unban_command(self, ctx: commands.Context, user_id: str) -> None:
        """Gỡ chặn một tài khoản theo ID."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if not user_id.isascii() or not user_id.isdigit() or len(user_id) > 20:
            raise Problem("ID không hợp lệ.")
        async with self.bot.locks.for_key(("confession-config", guild.id)):
            cfg = await self.bot.db.get_confession_config(guild.id)
            cfg.banned_user_ids = [uid for uid in cfg.banned_user_ids if uid != int(user_id)]
            await self.bot.db.upsert_confession_config(cfg)
        await self.reply(ctx, "Đã cập nhật danh sách chặn.")

    @confession_command(confess, "stats")
    async def stats_command(self, ctx: commands.Context) -> None:
        """Xem thống kê confession."""
        guild, _ = await self.require_staff(ctx)
        stats = await self.bot.db.get_confession_stats(guild.id)
        await self.reply(ctx, f"✅ Đã đăng: {stats['approved']} • ⏳ Chờ: {stats['pending']} • ❌ Từ chối: {stats['rejected']}\n💬 Phản hồi: {stats['replies']} • 🚫 Bị chặn: {stats['banned']}")


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Confession(bot))
