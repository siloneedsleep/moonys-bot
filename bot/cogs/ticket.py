from __future__ import annotations

import io
import logging
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import TicketConfig, TicketRecord
from bot.services.ticket_service import (
    ticket_staff,
    transition_ticket,
    validate_creation,
)
from bot.ui.ticket_v2 import (
    TicketCreateModal,
    TicketSetupView,
    find_category,
    ticket_close_confirm_view,
    ticket_control_view,
    ticket_dm_rating_view,
    ticket_notice,
    ticket_panel_view,
)
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, guild_icon_url
from bot.utils.checks import (
    MoonCog,
    guild_of,
    is_owner_equivalent,
    require_guild_owner,
)
from bot.utils.discord_io import Problem
from bot.utils.ticket_transcript import build_ticket_transcript

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def ticket_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(
        name="ticket",
        aliases=["tk", "hotro"],
        invoke_without_command=True,
    )(callback)


def ticket_command(
    group: commands.HybridGroup, name: str
) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name)


class Ticket(MoonCog):
    async def reply(
        self,
        ctx: commands.Context[Any],
        text: str,
        *,
        tone: V2Palette = V2Palette.BRAND,
        private: bool = False,
    ) -> None:
        view = ComponentV2Factory.build_card(
            title="🎫 Hỗ trợ Ticket",
            sections=[text],
            accent_color=tone,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=private or ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def publish_panel(
        self,
        guild: discord.Guild,
        cfg: TicketConfig,
        channel: discord.abc.Messageable,
    ) -> discord.Message:
        if not isinstance(channel, discord.TextChannel):
            raise Problem("Chỉ có thể đăng bảng Ticket vào kênh văn bản thường.")
        view = ticket_panel_view(cfg, guild)
        message: discord.Message | None = None
        if cfg.panel_channel_id == channel.id and cfg.panel_message_id:
            try:
                existing = await channel.fetch_message(cfg.panel_message_id)
                await existing.edit(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                message = existing
            except discord.HTTPException:
                message = None
        if message is None:
            message = await channel.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        cfg.panel_channel_id = channel.id
        cfg.panel_message_id = message.id
        await self.bot.db.upsert_ticket_config(cfg)
        return message

    async def refresh_control_message(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        cfg: TicketConfig,
        ticket: TicketRecord,
    ) -> None:
        cat = find_category(cfg, ticket.category_key)
        view = ticket_control_view(ticket, cat, guild=guild)
        if ticket.control_message_id:
            try:
                msg = await channel.fetch_message(ticket.control_message_id)
                await msg.edit(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except discord.HTTPException:
                pass
        sent = await channel.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        ticket.control_message_id = sent.id
        await self.bot.db.update_ticket_record(ticket)

    async def open_category_modal(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        category_key: str,
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or guild.id != guild_id or not isinstance(member, discord.Member):
            await ticket_notice(
                interaction,
                "Chỉ có thể mở Ticket bên trong máy chủ.",
                tone=V2Palette.DANGER,
            )
            return
        cfg = await self.bot.db.get_ticket_config(guild.id)
        open_tickets = await self.bot.db.list_open_tickets_for_user(guild.id, member.id)
        try:
            validate_creation(cfg, member.id, len(open_tickets))
        except ValueError as exc:
            err_map = {
                "disabled": "Hệ thống Ticket hiện đang tạm tắt.",
                "blacklisted": "Bạn đang bị hạn chế tạo Ticket tại máy chủ này.",
                "limit": f"Bạn đã đạt giới hạn `{max(1, min(5, cfg.max_open_per_user))}` Ticket đang mở. Hãy đóng Ticket cũ trước.",
            }
            await ticket_notice(
                interaction,
                err_map.get(str(exc), "Không thể tạo Ticket lúc này."),
                tone=V2Palette.WARNING,
            )
            return
        category = find_category(cfg, category_key) or cfg.categories[0]
        await interaction.response.send_modal(TicketCreateModal(self, category))

    async def create_ticket_from_modal(
        self,
        interaction: discord.Interaction,
        category_key: str,
        subject: str,
        details: str,
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await ticket_notice(
                interaction,
                "Chỉ có thể tạo Ticket bên trong máy chủ.",
                tone=V2Palette.DANGER,
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        async with self.bot.locks.for_key(("ticket-create", guild.id, member.id)):
            cfg = await self.bot.db.get_ticket_config(guild.id)
            open_tickets = await self.bot.db.list_open_tickets_for_user(guild.id, member.id)
            try:
                validate_creation(cfg, member.id, len(open_tickets))
            except ValueError as exc:
                err_map = {
                    "disabled": "Hệ thống Ticket hiện đang tạm tắt.",
                    "blacklisted": "Bạn đang bị hạn chế tạo Ticket tại máy chủ này.",
                    "limit": f"Bạn đã đạt giới hạn `{max(1, min(5, cfg.max_open_per_user))}` Ticket đang mở.",
                }
                await interaction.edit_original_response(
                    view=ComponentV2Factory.build_card(
                        title="🎫 Hỗ trợ Ticket",
                        sections=[err_map.get(str(exc), "Không thể tạo Ticket lúc này.")],
                        accent_color=V2Palette.WARNING,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            category = find_category(cfg, category_key) or cfg.categories[0]
            number = await self.bot.db.increment_ticket_counter(guild.id)

            overwrites: dict[
                discord.Role | discord.Member | discord.Object,
                discord.PermissionOverwrite,
            ] = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                member: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    embed_links=True,
                ),
            }
            if guild.me is not None:
                overwrites[guild.me] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    manage_channels=True,
                    manage_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    embed_links=True,
                )
            for rid in cfg.staff_role_ids:
                role = guild.get_role(rid)
                if role is not None and role.id != guild.default_role.id:
                    overwrites[role] = discord.PermissionOverwrite(
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                    )

            parent_cat = (
                guild.get_channel(cfg.category_id) if cfg.category_id else None
            )
            cat_target = (
                parent_cat if isinstance(parent_cat, discord.CategoryChannel) else None
            )
            prefix = (category.channel_prefix or "ticket").strip().lower()
            channel_name = f"{prefix}-{number:04d}"[:100]
            channel = await guild.create_text_channel(
                channel_name,
                category=cat_target,
                overwrites=overwrites,
                topic=f"Ticket #{number:04d} • Mở bởi {member.id}",
                reason=f"Moonys Ticket #{number:04d} ({member.id})",
            )

            ticket = TicketRecord(
                guild.id,
                secrets.randbits(39) | 1,
                ticket_number=number,
                channel_id=channel.id,
                opener_id=member.id,
                category_key=category.key,
                subject=subject[:120],
                details=details[:1500],
                status="open",
                created_at=time.time(),
            )
            try:
                control_view = ticket_control_view(ticket, category, guild=guild)
                msg = await channel.send(
                    view=control_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                ticket.control_message_id = msg.id
                await self.bot.db.create_ticket_record(ticket)
            except Exception:
                try:
                    await channel.delete(reason="Moonys Ticket rollback")
                except discord.HTTPException:
                    pass
                raise

        await interaction.edit_original_response(
            view=ComponentV2Factory.build_card(
                title="✅ Đã tạo Ticket thành công",
                sections=[
                    (
                        f"Kênh hỗ trợ của bạn đã sẵn sàng tại {channel.mention}.\n"
                        f"• **Danh mục:** {category.label}\n"
                        f"• **Số thứ tự:** `#{number:04d}`"
                    )
                ],
                accent_color=V2Palette.SUCCESS,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def close_ticket_flow(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        ticket_id: int,
        actor: discord.Member,
        *,
        reason: str = "",
    ) -> TicketRecord:
        async with self.bot.locks.for_key(("ticket", guild.id, f"{ticket_id:010x}")):
            cfg = await self.bot.db.get_ticket_config(guild.id)
            is_staff = await ticket_staff(self.bot, actor, cfg)
            is_owner = await is_owner_equivalent(self.bot, guild, actor)
            ticket = await transition_ticket(
                self.bot.db,
                guild.id,
                ticket_id,
                actor.id,
                "close",
                staff=is_staff,
                guild_owner=is_owner,
                reason=reason,
            )

            file_log, msg_count = await build_ticket_transcript(
                channel,
                ticket,
                staff_role_ids=set(cfg.staff_role_ids),
            )
            raw_html = file_log.fp.read()
            filename = file_log.filename

            log_channel = (
                guild.get_channel(cfg.log_channel_id) if cfg.log_channel_id else None
            )
            if isinstance(log_channel, discord.TextChannel):
                try:
                    log_card = ComponentV2Factory.build_card(
                        title=f"📜 Lưu trữ Ticket #{ticket.ticket_number:04d}",
                        sections=[
                            (
                                f"• **Người mở:** <@{ticket.opener_id}>\n"
                                f"• **Staff tiếp nhận:** {f'<@{ticket.claimed_by_id}>' if ticket.claimed_by_id else '—'}\n"
                                f"• **Người đóng:** <@{actor.id}>\n"
                                f"• **Lý do:** {ticket.close_reason}\n"
                                f"• **Số tin nhắn:** `{msg_count}`"
                            )
                        ],
                        thumbnail_url=guild_icon_url(guild),
                        accent_color=V2Palette.SLATE,
                        brand=guild.name,
                    )
                    await log_channel.send(
                        view=log_card,
                        file=discord.File(io.BytesIO(raw_html), filename=filename),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    ticket.transcript_saved = True
                except discord.HTTPException:
                    log.warning(
                        "Không thể gửi HTML transcript Ticket #%04d vào log channel %s",
                        ticket.ticket_number,
                        log_channel.id,
                    )
            else:
                # Allow deletion cleanly when no log channel is configured yet.
                ticket.transcript_saved = True

            await self.bot.db.update_ticket_record(ticket)

            for uid in dict.fromkeys([ticket.opener_id, *ticket.added_user_ids]):
                member_obj = guild.get_member(uid)
                if member_obj is not None:
                    try:
                        await channel.set_permissions(
                            member_obj,
                            view_channel=True,
                            send_messages=False,
                            read_message_history=True,
                            reason=f"Moonys Ticket #{ticket.ticket_number:04d} closed",
                        )
                    except discord.HTTPException:
                        pass

            if cfg.closed_category_id:
                closed_cat = guild.get_channel(cfg.closed_category_id)
                if isinstance(closed_cat, discord.CategoryChannel):
                    try:
                        await channel.edit(
                            category=closed_cat,
                            reason=f"Moonys Ticket #{ticket.ticket_number:04d} closed",
                        )
                    except discord.HTTPException:
                        pass

            await self.refresh_control_message(guild, channel, cfg, ticket)

            opener = guild.get_member(ticket.opener_id)
            if opener is None:
                try:
                    opener = await self.bot.fetch_user(ticket.opener_id)  # type: ignore[assignment]
                except discord.HTTPException:
                    opener = None
            if opener is not None:
                try:
                    await opener.send(
                        view=ticket_dm_rating_view(guild.name, ticket),
                        file=discord.File(io.BytesIO(raw_html), filename=filename),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    pass
            return ticket

    async def handle_button(
        self,
        interaction: discord.Interaction,
        action: str,
        target: str,
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await ticket_notice(
                interaction,
                "Thao tác Ticket chỉ dùng được trong máy chủ.",
                tone=V2Palette.DANGER,
            )
            return

        if action == "cat":
            await self.open_category_modal(interaction, guild.id, target)
            return

        cfg = await self.bot.db.get_ticket_config(guild.id)
        ticket = await self.bot.db.get_ticket_by_id(guild.id, target)
        if ticket is None:
            await ticket_notice(
                interaction,
                "Không tìm thấy dữ liệu Ticket này.",
                tone=V2Palette.DANGER,
            )
            return

        if action == "close":
            is_staff = await ticket_staff(self.bot, member, cfg)
            if not is_staff and ticket.opener_id != member.id:
                await ticket_notice(
                    interaction,
                    "Chỉ người mở Ticket hoặc Staff mới có thể đóng Ticket.",
                    tone=V2Palette.DANGER,
                )
                return
            await interaction.response.send_message(
                view=ticket_close_confirm_view(ticket.ticket_id),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if action == "cancel":
            await interaction.response.edit_message(
                view=ComponentV2Factory.build_card(
                    title="🎫 Hỗ trợ Ticket",
                    sections=["Đã hủy thao tác đóng Ticket."],
                    accent_color=V2Palette.SLATE,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        channel = guild.get_channel(ticket.channel_id)
        if not isinstance(channel, discord.TextChannel):
            await ticket_notice(
                interaction,
                "Kênh Ticket không còn tồn tại.",
                tone=V2Palette.DANGER,
            )
            return

        if action == "confirm":
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                closed = await self.close_ticket_flow(
                    guild, channel, ticket.id, member
                )
            except ValueError:
                await interaction.edit_original_response(
                    view=ComponentV2Factory.build_card(
                        title="🎫 Hỗ trợ Ticket",
                        sections=["Không thể đóng Ticket ở trạng thái hiện tại."],
                        accent_color=V2Palette.WARNING,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            await interaction.edit_original_response(
                view=ComponentV2Factory.build_card(
                    title="🔒 Đã đóng Ticket",
                    sections=[
                        f"Ticket **#{closed.ticket_number:04d}** đã được đóng và lưu bản HTML Transcript."
                    ],
                    accent_color=V2Palette.SUCCESS,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        is_staff = await ticket_staff(self.bot, member, cfg)
        is_owner = await is_owner_equivalent(self.bot, guild, member)
        await interaction.response.defer(ephemeral=True, thinking=True)

        async with self.bot.locks.for_key(("ticket", guild.id, ticket.ticket_id)):
            try:
                updated = await transition_ticket(
                    self.bot.db,
                    guild.id,
                    ticket.id,
                    member.id,
                    cast(Any, action),
                    staff=is_staff,
                    guild_owner=is_owner,
                )
            except ValueError as exc:
                err_texts = {
                    "claim_denied": "Chỉ Staff mới được nhận xử lý Ticket đang mở chưa có người nhận.",
                    "unclaim_denied": "Chỉ Staff đang nhận (hoặc Owner) mới được nhả xử lý Ticket.",
                    "reopen_denied": "Chỉ Staff mới được mở lại Ticket đã đóng.",
                    "delete_denied": "Chỉ Staff mới được xóa Ticket sau khi đã lưu Transcript.",
                }
                await interaction.edit_original_response(
                    view=ComponentV2Factory.build_card(
                        title="🎫 Hỗ trợ Ticket",
                        sections=[
                            err_texts.get(str(exc), "Không thể thực hiện thao tác này.")
                        ],
                        accent_color=V2Palette.DANGER,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            if action == "reopen":
                for uid in dict.fromkeys([updated.opener_id, *updated.added_user_ids]):
                    member_obj = guild.get_member(uid)
                    if member_obj is not None:
                        try:
                            await channel.set_permissions(
                                member_obj,
                                view_channel=True,
                                send_messages=True,
                                read_message_history=True,
                                attach_files=True,
                                embed_links=True,
                                reason=f"Moonys Ticket #{updated.ticket_number:04d} reopened",
                            )
                        except discord.HTTPException:
                            pass
                if cfg.category_id:
                    open_cat = guild.get_channel(cfg.category_id)
                    if isinstance(open_cat, discord.CategoryChannel):
                        try:
                            await channel.edit(
                                category=open_cat,
                                reason=f"Moonys Ticket #{updated.ticket_number:04d} reopened",
                            )
                        except discord.HTTPException:
                            pass
            if action == "delete":
                await interaction.edit_original_response(
                    view=ComponentV2Factory.build_card(
                        title="🗑️ Đang xóa kênh Ticket",
                        sections=[
                            f"Kênh Ticket **#{updated.ticket_number:04d}** sẽ bị xóa ngay bây giờ."
                        ],
                        accent_color=V2Palette.WARNING,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await channel.delete(reason=f"Moonys Ticket #{updated.ticket_number:04d} deleted")
                return

            await self.refresh_control_message(guild, channel, cfg, updated)

        action_done = {
            "claim": f"Bạn đã nhận xử lý Ticket **#{updated.ticket_number:04d}**.",
            "unclaim": f"Đã nhả quyền xử lý Ticket **#{updated.ticket_number:04d}**.",
            "reopen": f"Đã mở lại Ticket **#{updated.ticket_number:04d}**.",
        }.get(action, "Đã cập nhật Ticket.")
        await interaction.edit_original_response(
            view=ComponentV2Factory.build_card(
                title="🎫 Hỗ trợ Ticket",
                sections=[action_done],
                accent_color=V2Palette.SUCCESS,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_rating(
        self,
        interaction: discord.Interaction,
        guild_id: int,
        ticket_id: str,
        stars: int,
    ) -> None:
        key = int(ticket_id, 16)
        async with self.bot.locks.for_key(("ticket", guild_id, ticket_id)):
            try:
                ticket = await transition_ticket(
                    self.bot.db,
                    guild_id,
                    key,
                    interaction.user.id,
                    "rate",
                    staff=False,
                    rating=stars,
                )
            except ValueError:
                await ticket_notice(
                    interaction,
                    "Ticket này đã được đánh giá trước đó hoặc bạn không phải người mở Ticket.",
                    tone=V2Palette.WARNING,
                )
                return

        guild = self.bot.get_guild(guild_id)
        guild_name = guild.name if guild is not None else "Moonys"
        await interaction.response.edit_message(
            view=ticket_dm_rating_view(guild_name, ticket, rated=stars),
            allowed_mentions=discord.AllowedMentions.none(),
        )

        if guild is not None:
            cfg = await self.bot.db.get_ticket_config(guild.id)
            log_ch = guild.get_channel(cfg.log_channel_id) if cfg.log_channel_id else None
            if isinstance(log_ch, discord.TextChannel):
                try:
                    await log_ch.send(
                        view=ComponentV2Factory.build_card(
                            title=f"⭐ Đánh giá Ticket #{ticket.ticket_number:04d}",
                            sections=[
                                (
                                    f"• **Người đánh giá:** <@{ticket.opener_id}>\n"
                                    f"• **Staff tiếp nhận:** {f'<@{ticket.claimed_by_id}>' if ticket.claimed_by_id else '—'}\n"
                                    f"• **Số sao:** {'⭐' * stars} (`{stars}/5`)"
                                )
                            ],
                            accent_color=V2Palette.GOLD,
                        ),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    pass

    @ticket_group
    @app_commands.guild_only()
    async def ticket(self, ctx: commands.Context[Any]) -> None:
        """Quản lý hệ thống Ticket hỗ trợ và bảng điều khiển."""
        await self.reply(
            ctx,
            "Dùng `/ticket panel` để đăng bảng mở Ticket, `/ticket claim`, `/ticket close`, `/ticket add`, `/ticket remove`, hoặc `/ticket stats`.",
        )

    @ticket_command(ticket, "setup")
    async def setup_command(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng cấu hình hệ thống Ticket (Components V2)."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        view = TicketSetupView(self, guild, ctx.author.id)
        await view.build()
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @ticket_command(ticket, "panel")
    @app_commands.describe(channel="Kênh văn bản muốn đăng bảng Ticket (mặc định: kênh hiện tại)")
    async def panel_command(
        self,
        ctx: commands.Context[Any],
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Đăng hoặc cập nhật bảng mở Ticket."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        async with self.bot.locks.for_key(("ticket-config", guild.id)):
            cfg = await self.bot.db.get_ticket_config(guild.id)
            target = channel or ctx.channel
            message = await self.publish_panel(guild, cfg, target)
        await self.reply(
            ctx,
            f"Đã đăng bảng Ticket thành công tại {message.jump_url}",
            tone=V2Palette.SUCCESS,
            private=True,
        )

    async def _require_channel_ticket(
        self,
        ctx: commands.Context[Any],
        *,
        require_staff: bool = True,
    ) -> tuple[discord.Guild, discord.TextChannel, TicketConfig, TicketRecord, bool]:
        guild = guild_of(ctx)
        if not isinstance(ctx.channel, discord.TextChannel) or not isinstance(
            ctx.author, discord.Member
        ):
            raise Problem("Lệnh này chỉ dùng được bên trong kênh Ticket văn bản.")
        cfg = await self.bot.db.get_ticket_config(guild.id)
        ticket = await self.bot.db.get_ticket_by_channel(guild.id, ctx.channel.id)
        if ticket is None:
            raise Problem("Kênh hiện tại không phải là một kênh Ticket.")
        is_staff = await ticket_staff(self.bot, ctx.author, cfg)
        if require_staff and not is_staff:
            raise Problem("Chỉ Staff hỗ trợ mới có quyền dùng lệnh này.")
        return guild, ctx.channel, cfg, ticket, is_staff

    @ticket_command(ticket, "claim")
    async def claim_command(self, ctx: commands.Context[Any]) -> None:
        """Nhận xử lý Ticket hiện tại."""
        guild, channel, cfg, ticket, is_staff = await self._require_channel_ticket(ctx)
        async with self.bot.locks.for_key(("ticket", guild.id, ticket.ticket_id)):
            try:
                updated = await transition_ticket(
                    self.bot.db,
                    guild.id,
                    ticket.id,
                    ctx.author.id,
                    "claim",
                    staff=is_staff,
                    guild_owner=await is_owner_equivalent(self.bot, guild, ctx.author),
                )
            except ValueError as exc:
                raise Problem("Ticket đã có người nhận xử lý hoặc đã đóng.") from exc
            await self.refresh_control_message(guild, channel, cfg, updated)
        await self.reply(
            ctx,
            f"🙋 <@{ctx.author.id}> đã nhận xử lý Ticket **#{updated.ticket_number:04d}**.",
            tone=V2Palette.SUCCESS,
        )

    @ticket_command(ticket, "close")
    @app_commands.describe(reason="Lý do đóng Ticket (tùy chọn)")
    async def close_command(
        self,
        ctx: commands.Context[Any],
        *,
        reason: str = "",
    ) -> None:
        """Đóng Ticket hiện tại, xuất HTML Transcript và gửi DM đánh giá."""
        guild, channel, _, ticket, is_staff = await self._require_channel_ticket(
            ctx, require_staff=False
        )
        member = cast(discord.Member, ctx.author)
        if not is_staff and ticket.opener_id != member.id:
            raise Problem("Chỉ người mở Ticket hoặc Staff mới có quyền đóng Ticket.")
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.interaction.response.defer(ephemeral=True, thinking=True)
        try:
            closed = await self.close_ticket_flow(
                guild, channel, ticket.id, member, reason=reason
            )
        except ValueError as exc:
            raise Problem("Ticket này đã được đóng trước đó.") from exc
        await self.reply(
            ctx,
            f"🔒 Đã đóng Ticket **#{closed.ticket_number:04d}** và lưu bản HTML Transcript.",
            tone=V2Palette.SUCCESS,
        )

    @ticket_command(ticket, "add")
    @app_commands.describe(member="Thành viên muốn thêm vào kênh Ticket")
    async def add_command(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
    ) -> None:
        """Thêm thành viên vào kênh Ticket hiện tại."""
        if member.bot:
            raise Problem("Không thể thêm tài khoản bot vào danh sách Ticket.")
        guild, channel, _, ticket, _ = await self._require_channel_ticket(ctx)
        await channel.set_permissions(
            member,
            view_channel=True,
            send_messages=ticket.status == "open",
            read_message_history=True,
            attach_files=True,
            embed_links=True,
            reason=f"Moonys Ticket #{ticket.ticket_number:04d} add user",
        )
        async with self.bot.locks.for_key(("ticket", guild.id, ticket.ticket_id)):
            current = await self.bot.db.get_ticket_by_id(guild.id, ticket.ticket_id)
            if current is not None:
                if member.id not in current.added_user_ids:
                    current.added_user_ids.append(member.id)
                await self.bot.db.update_ticket_record(current)
        await self.reply(
            ctx,
            f"✅ Đã thêm {member.mention} vào Ticket **#{ticket.ticket_number:04d}**.",
            tone=V2Palette.SUCCESS,
        )

    @ticket_command(ticket, "remove")
    @app_commands.describe(member="Thành viên cần mời khỏi kênh Ticket")
    async def remove_command(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
    ) -> None:
        """Gỡ quyền xem của một thành viên khỏi kênh Ticket."""
        guild, channel, cfg, ticket, _ = await self._require_channel_ticket(ctx)
        if (
            member.id == ticket.opener_id
            or await ticket_staff(self.bot, member, cfg)
            or await is_owner_equivalent(self.bot, guild, member)
        ):
            raise Problem("Không thể gỡ người mở Ticket, Staff hoặc Owner khỏi Ticket.")
        await channel.set_permissions(
            member,
            overwrite=None,
            reason=f"Moonys Ticket #{ticket.ticket_number:04d} remove user",
        )
        async with self.bot.locks.for_key(("ticket", guild.id, ticket.ticket_id)):
            current = await self.bot.db.get_ticket_by_id(guild.id, ticket.ticket_id)
            if current is not None:
                current.added_user_ids = [
                    uid for uid in current.added_user_ids if uid != member.id
                ]
                await self.bot.db.update_ticket_record(current)
        await self.reply(
            ctx,
            f"➖ Đã gỡ {member.mention} khỏi Ticket **#{ticket.ticket_number:04d}**.",
            tone=V2Palette.WARNING,
        )

    @ticket_command(ticket, "stats")
    async def stats_command(self, ctx: commands.Context[Any]) -> None:
        """Xem thống kê Ticket và điểm đánh giá Staff."""
        guild = guild_of(ctx)
        cfg = await self.bot.db.get_ticket_config(guild.id)
        if not isinstance(ctx.author, discord.Member) or not await ticket_staff(
            self.bot, ctx.author, cfg
        ):
            raise Problem("Chỉ Staff hỗ trợ mới có quyền xem thống kê Ticket.")
        stats = await self.bot.db.get_ticket_stats(guild.id)
        avg = (
            f"{stats['average_rating']:.2f}⭐"
            if stats["average_rating"] is not None
            else "*Chưa có đánh giá*"
        )
        resolved = stats.get("resolved", {})
        top_lines = [
            f"• <@{uid}>: **{count}** Ticket"
            for uid, count in sorted(
                resolved.items(), key=lambda item: (-item[1], item[0])
            )[:5]
        ]
        body = (
            f"• **Tổng Ticket:** `{stats['total']:,}` "
            f"(🟢 Mở: `{stats['open']:,}` • 🔒 Đóng: `{stats['closed']:,}`)\n"
            f"• **Đánh giá trung bình:** {avg}\n\n"
            f"**🏆 Top Staff xử lý:**\n" + ("\n".join(top_lines) or "*Chưa có dữ liệu*")
        )
        await self.reply(ctx, body, tone=V2Palette.BRAND)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Ticket(bot))
