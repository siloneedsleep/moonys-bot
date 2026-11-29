from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import VotePollRecord
from bot.services.update_tracker import parse_update_duration
from bot.services.vote import public_voters, toggle_ballot
from bot.ui.command_errors_v2 import locked_launcher
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, sanitize_url
from bot.ui.vote_v2 import OpenVoteButton, VoteCreateModal, notice, poll_card
from bot.utils.checks import (
    MoonCog,
    guild_of,
    is_guild_owner,
    is_owner_equivalent,
    require_guild_owner,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def vote_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(name="vote", invoke_without_command=True, extras={"rank": "OWNER_SERVER"})(callback)


def vote_command(group: commands.HybridGroup, name: str) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name, extras={"rank": "OWNER_SERVER"})


class Vote(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time

    async def cog_load(self) -> None:
        self.expiry_loop.start()

    async def cog_unload(self) -> None:
        self.expiry_loop.cancel()

    @tasks.loop(seconds=30)
    async def expiry_loop(self) -> None:
        try:
            await self.process_due()
        except Exception:
            log.exception("Không thể kiểm tra bình chọn hết hạn")

    @expiry_loop.before_loop
    async def wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def create_poll(self, guild: discord.Guild, owner_id: int, channel_id: int, role_id: int | None,
                          duration: int | None, multiple: bool, anonymous: bool, banner: str | None,
                          question: str, description: str, options: list[dict[str, str]]) -> tuple[VotePollRecord, discord.Message]:
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise TypeError("Kênh không hợp lệ")
        role = guild.get_role(role_id) if role_id else None
        if role_id and (role is None or role.id == guild.id):
            raise ValueError("Role không hợp lệ")
        now = self.clock()
        poll = VotePollRecord(guild.id, int(uuid4().hex[:10], 16), channel_id=channel.id, creator_id=owner_id,
            question=question, description=description, options=options, multiple=multiple, anonymous=anonymous,
            banner_url=banner, created_at=now, end_at=now + duration if duration else None)
        await self.bot.db.create_vote_poll(poll)
        try:
            sent = await channel.send(view=poll_card(poll, guild, ping_role_id=role.id if role else None),
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role] if role else [], replied_user=False))
        except BaseException:
            await self.bot.db.delete_vote_poll(poll)
            raise
        try:
            poll.message_id = sent.id
            await self.bot.db.update_vote_poll(poll)
        except BaseException:
            try:
                await sent.delete()
            except discord.HTTPException:
                log.exception("Không thể xóa bình chọn chưa lưu")
            raise
        return poll, sent

    async def mark_rendered(self, poll: VotePollRecord) -> None:
        async def save(tx: Transaction) -> None:
            current = await tx.find(VotePollRecord, poll.guild_id, poll.id)
            if current is not None:
                current.render_pending = current.revision != poll.revision
                await tx.put(current)
        await self.bot.db.run(save)

    async def refresh(self, poll: VotePollRecord, message: discord.Message | None = None) -> bool:
        guild = self.bot.get_guild(poll.guild_id)
        if guild is None:
            return False
        try:
            if message is None:
                channel = guild.get_channel(poll.channel_id) or await guild.fetch_channel(poll.channel_id)
                if not isinstance(channel, discord.TextChannel) or not poll.message_id:
                    return False
                message = await channel.fetch_message(poll.message_id)
            await message.edit(view=poll_card(poll, guild), allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            async def missing(tx: Transaction) -> None:
                current = await tx.find(VotePollRecord, poll.guild_id, poll.id)
                if current is not None:
                    current.closed, current.render_pending = True, False
                    await tx.put(current)
            await self.bot.db.run(missing)
            return False
        except (discord.HTTPException, discord.RateLimited, OSError, TimeoutError):
            log.warning("Chưa thể cập nhật bình chọn %s; sẽ thử lại", poll.poll_id)
            return False
        await self.mark_rendered(poll)
        return True

    async def mutate_ballot(self, guild_id: int, poll_id: str, user_id: int, index: int) -> tuple[VotePollRecord, bool | None]:
        key = self.bot.db._short_record_key(poll_id)
        if key is None:
            raise ValueError("Không tìm thấy bình chọn.")
        async def update(tx: Transaction) -> tuple[VotePollRecord, bool | None]:
            current = await tx.find(VotePollRecord, guild_id, key)
            if current is None:
                raise ValueError("Không tìm thấy bình chọn.")
            if current.closed:
                raise ValueError("Bình chọn đã kết thúc.")
            if current.end_at is not None and current.end_at <= self.clock():
                current.closed, current.render_pending = True, True
                current.revision += 1
                await tx.put(current)
                return current, None
            selected = toggle_ballot(current, user_id, index, secret=self.bot.settings.vote_anonymous_secret or self.bot.settings.token)
            current.render_pending = True
            current.revision += 1
            await tx.put(current)
            return current, selected
        return await self.bot.db.run(update)

    async def close_poll(self, guild_id: int, poll_id: str) -> VotePollRecord | None:
        key = self.bot.db._short_record_key(poll_id)
        if key is None:
            return None
        async def close(tx: Transaction) -> VotePollRecord | None:
            current = await tx.find(VotePollRecord, guild_id, key)
            if current is not None and not current.closed:
                current.closed, current.render_pending = True, True
                current.revision += 1
                await tx.put(current)
            return current
        return await self.bot.db.run(close)

    @staticmethod
    def matches_message(interaction: discord.Interaction, poll: VotePollRecord) -> bool:
        return interaction.guild_id == poll.guild_id and interaction.channel_id == poll.channel_id and interaction.message is not None and interaction.message.id == poll.message_id

    async def cast_vote(self, interaction: discord.Interaction, poll_id: str, index: int) -> None:
        if interaction.guild is None or interaction.user.bot:
            await notice(interaction, "Không thể bỏ phiếu tại đây.", danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.locks.for_key(("vote", interaction.guild.id, poll_id)):
            existing = await self.bot.db.get_vote_poll(interaction.guild.id, poll_id)
            if existing is None or not self.matches_message(interaction, existing):
                await notice(interaction, "Không tìm thấy bình chọn này.", danger=True)
                return
            try:
                poll, selected = await self.mutate_ballot(interaction.guild.id, poll_id, interaction.user.id, index)
            except ValueError as exc:
                await notice(interaction, str(exc), danger=True)
                return
            updated = await self.refresh(poll, interaction.message)
        result = "Bình chọn đã hết hạn." if selected is None else "Đã ghi nhận phiếu." if selected else "Đã rút lựa chọn."
        if not updated and selected is not None:
            result += " Thẻ sẽ được cập nhật lại sau."
        await notice(interaction, result)

    async def show_voters(self, interaction: discord.Interaction, poll_id: str) -> None:
        if interaction.guild is None:
            await notice(interaction, "Hãy dùng trong server.", danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        poll = await self.bot.db.get_vote_poll(interaction.guild.id, poll_id)
        if poll is None or not self.matches_message(interaction, poll):
            await notice(interaction, "Không tìm thấy bình chọn.", danger=True)
            return
        try:
            lists = public_voters(poll)
        except PermissionError as exc:
            await notice(interaction, str(exc), danger=True)
            return
        from bot.ui.vote_v2 import VoterListView
        view = VoterListView(interaction.user.id, poll, lists)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def end_from_button(self, interaction: discord.Interaction, poll_id: str) -> None:
        guild = interaction.guild
        if guild is None or not await is_owner_equivalent(self.bot, guild, interaction.user):
            await notice(interaction, "Chỉ chủ server hoặc Owner BOT được kết thúc.", danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.locks.for_key(("vote", guild.id, poll_id)):
            existing = await self.bot.db.get_vote_poll(guild.id, poll_id)
            if existing is None or not self.matches_message(interaction, existing):
                await notice(interaction, "Không tìm thấy bình chọn.", danger=True)
                return
            poll = await self.close_poll(guild.id, poll_id)
            if poll is not None and poll.render_pending:
                await self.refresh(poll, interaction.message)
        await notice(interaction, "Đã kết thúc bình chọn.")

    async def process_due(self) -> None:
        for due in await self.bot.db.due_vote_polls(self.clock()):
            if self.bot.get_guild(due.guild_id) is None:
                continue
            async with self.bot.locks.for_key(("vote", due.guild_id, due.poll_id)):
                poll = await self.bot.db.get_vote_poll(due.guild_id, due.poll_id)
                if poll is None:
                    continue
                if not poll.closed and poll.end_at is not None and poll.end_at <= self.clock():
                    poll = await self.close_poll(due.guild_id, due.poll_id)
                if poll and poll.render_pending:
                    await self.refresh(poll)

    @vote_group
    @app_commands.guild_only()
    @is_guild_owner()
    async def vote(self, ctx: commands.Context[Any]) -> None:
        """Tạo và quản lý bình chọn tương tác."""
        await require_guild_owner(self.bot, ctx.guild, ctx.author)
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🗳️ Bình chọn", sections=["Dùng `/vote create`, `/vote list`, `/vote end` hoặc `/vote delete`."]), private=ctx.interaction is not None)

    @vote_command(vote, "create")
    @is_guild_owner()
    async def create(self, ctx: commands.Context[Any], duration: str | None = None, multiple: bool = False,
                     anonymous: bool = False, channel: discord.TextChannel | None = None, ping_role: discord.Role | None = None,
                     banner_url: str | None = None) -> None:
        """Tạo bình chọn mới."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        try:
            seconds = parse_update_duration(duration, maximum=30 * 86400) if duration else None
            banner = sanitize_url(banner_url) if banner_url else None
            if banner_url and not banner:
                raise ValueError("URL banner không hợp lệ.")
            target = channel or ctx.channel
            if not isinstance(target, discord.TextChannel) or target.guild.id != guild.id:
                raise ValueError("Hãy chọn kênh văn bản trong server.")
            if ping_role and (ping_role.guild.id != guild.id or ping_role.id == guild.id):
                raise ValueError("Role thông báo không hợp lệ.")
        except ValueError as exc:
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🗳️ Bình chọn", sections=[str(exc)], accent_color=V2Palette.DANGER), private=ctx.interaction is not None)
            return
        modal = VoteCreateModal(self, ctx.author.id, target.id, ping_role.id if ping_role else None, seconds, multiple, anonymous, banner)
        if ctx.interaction:
            await ctx.interaction.response.send_modal(modal)
        else:
            view = locked_launcher("🗳️ Tạo bình chọn", "Nhấn nút để mở biểu mẫu.", OpenVoteButton(modal, ctx.author.id), author_id=ctx.author.id, root="vote")
            await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())

    @vote_command(vote, "end")
    @is_guild_owner()
    async def end(self, ctx: commands.Context[Any], poll_id: str) -> None:
        """Kết thúc bình chọn."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        poll_id = poll_id.lower()
        async with self.bot.locks.for_key(("vote", guild.id, poll_id)):
            poll = await self.close_poll(guild.id, poll_id)
            if poll and poll.render_pending:
                await self.refresh(poll)
        text = f"Đã kết thúc bình chọn `{poll_id}`." if poll else "Không tìm thấy bình chọn."
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🗳️ Bình chọn", sections=[text]), private=ctx.interaction is not None)

    @vote_command(vote, "list")
    @is_guild_owner()
    async def list_polls(self, ctx: commands.Context[Any]) -> None:
        """Xem bình chọn đang chạy và gần đây."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        polls = await self.bot.db.list_vote_polls(guild.id)
        lines = []
        for poll in polls[:20]:
            link = f"https://discord.com/channels/{guild.id}/{poll.channel_id}/{poll.message_id}"
            lines.append(f"`{poll.poll_id}` · {'Đã đóng' if poll.closed else 'Đang mở'} · {len(poll.votes)} người · [Mở]({link})")
        view = ComponentV2Factory.build_card(title="🗳️ Bình chọn gần đây", sections=["\n".join(lines) or "Chưa có bình chọn."])
        await ComponentV2Factory.send_v2(ctx, view, private=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @vote_command(vote, "delete")
    @is_guild_owner()
    async def delete(self, ctx: commands.Context[Any], poll_id: str) -> None:
        """Xóa một bình chọn."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if ctx.interaction:
            await ctx.defer(ephemeral=True)
        poll_id = poll_id.lower()
        async with self.bot.locks.for_key(("vote", guild.id, poll_id)):
            poll = await self.bot.db.get_vote_poll(guild.id, poll_id)
            if poll is None:
                text = "Không tìm thấy bình chọn."
            else:
                try:
                    channel = guild.get_channel(poll.channel_id) or await guild.fetch_channel(poll.channel_id)
                    if not isinstance(channel, discord.TextChannel):
                        raise TypeError("Kênh bình chọn không còn khả dụng.")
                    message = await channel.fetch_message(poll.message_id)
                    await message.delete()
                except discord.NotFound:
                    pass
                await self.bot.db.delete_vote_poll(poll)
                text = f"Đã xóa bình chọn `{poll_id}`."
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🗳️ Bình chọn", sections=[text]), private=ctx.interaction is not None)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Vote(bot))
