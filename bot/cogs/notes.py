from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.models import NoteReminder
from bot.services.notes import parse_note_time
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)


def note_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(
        name="note", invoke_without_command=True, extras={"category": "UTILITY"}
    )(callback)


def note_subcommand(
    group: commands.HybridGroup, name: str
) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name, extras={"category": "UTILITY"})


class Notes(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time

    async def cog_load(self) -> None:
        self.reminder_loop.start()

    async def cog_unload(self) -> None:
        self.reminder_loop.cancel()

    @note_group
    @app_commands.guild_only()
    async def note(self, ctx: commands.Context) -> None:
        """Tạo, xem hoặc hủy nhắc việc qua tin nhắn riêng."""
        await self.send_card(ctx, "note.usage")

    async def send_card(
        self, ctx: commands.Context, key: str, **values: object
    ) -> None:
        lang = await guild_lang(self.bot, ctx.guild.id if ctx.guild else None)
        view = ComponentV2Factory.build_card(
            title=t(lang, "note.title"), sections=[t(lang, key, **values)], lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @note_subcommand(note, "add")
    async def add(self, ctx: commands.Context, when: str, *, content: str) -> None:
        """Hẹn nhắc việc: 30s, 15m, 1h30m, 1d hoặc 08:30 (giờ Việt Nam)."""
        now = self.clock()
        trigger = parse_note_time(when, now)
        content = content.strip()[:1000]
        if not content:
            raise Problem.from_key("note.empty")
        note = NoteReminder(
            uuid4().hex[:8],
            ctx.author.id,
            ctx.guild.id if ctx.guild else None,
            content,
            trigger,
            now,
        )
        for _ in range(3):
            try:
                created = await self.bot.db.create_note(note)
                break
            except ValueError:
                note.note_id = uuid4().hex[:8]
        else:
            raise Problem.from_key("note.create_failed")
        if not created:
            raise Problem.from_key("note.limit")
        await self.send_card(
            ctx,
            "note.created",
            note_id=note.note_id,
            timestamp=int(trigger),
            content=content,
        )

    @note_subcommand(note, "list")
    async def list_notes(self, ctx: commands.Context) -> None:
        """Xem nhắc việc đang chờ của bạn."""
        notes = await self.bot.db.pending_notes(ctx.author.id)
        lang = await guild_lang(self.bot, ctx.guild.id if ctx.guild else None)
        lines = [
            f"`{note.note_id}` · <t:{int(note.trigger_at)}:R>\n{discord.utils.escape_markdown(note.content[:100])}"
            for note in notes
        ]
        await self.send_card(
            ctx,
            "note.list_body",
            notes="\n\n".join(lines) or t(lang, "note.empty_list"),
        )

    @note_subcommand(note, "cancel")
    async def cancel(self, ctx: commands.Context, note_id: str) -> None:
        """Hủy nhắc việc theo mã."""
        if not await self.bot.db.cancel_note(ctx.author.id, note_id.strip().lower()):
            raise Problem.from_key("note.not_found")
        await self.send_card(ctx, "note.cancelled", note_id=note_id.strip().lower())

    async def deliver_due(self) -> None:
        for due in await self.bot.db.due_notes(self.clock()):
            token = uuid4().hex
            note = await self.bot.db.claim_note(
                due.user_id, due.note_id, token, self.clock()
            )
            if note is None:
                continue
            try:
                user = self.bot.get_user(note.user_id) or await self.bot.fetch_user(
                    note.user_id
                )
                guild = self.bot.get_guild(note.guild_id) if note.guild_id else None
                lang = await guild_lang(self.bot, note.guild_id)
                source = (
                    discord.utils.escape_markdown(guild.name)
                    if guild
                    else t(lang, "note.source_unknown")
                )
                view = ComponentV2Factory.build_card(
                    title=t(lang, "note.alarm_title"),
                    sections=[
                        t(
                            lang,
                            "note.alarm_body",
                            content=discord.utils.escape_mentions(note.content),
                            timestamp=int(note.trigger_at),
                            source=source,
                            note_id=note.note_id,
                        )
                    ],
                    lang=lang,
                )
                await user.send(
                    view=view, allowed_mentions=discord.AllowedMentions.none()
                )
            except (discord.Forbidden, discord.NotFound):
                await self.bot.db.finish_note(
                    note.user_id, note.note_id, token, "failed_dm"
                )
            except (discord.HTTPException, OSError, TimeoutError):
                log.warning(
                    "Reminder delivery failed for note %s; will retry", note.note_id
                )
                await self.bot.db.finish_note(
                    note.user_id, note.note_id, token, "pending"
                )
            else:
                await self.bot.db.finish_note(note.user_id, note.note_id, token, "sent")

    @tasks.loop(seconds=15)
    async def reminder_loop(self) -> None:
        try:
            await self.deliver_due()
        except Exception:
            log.exception("Reminder scheduler iteration failed")

    @reminder_loop.before_loop
    async def wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Notes(bot))
