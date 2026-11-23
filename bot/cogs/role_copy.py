from __future__ import annotations

import asyncio
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.role_copy import (
    RoleCopyProgress,
    build_role_copy_plan,
    execute_role_copy,
)
from bot.ui.role_copy_v2 import NO_MENTIONS, RoleCopyDashboard, RoleCopyPreview
from bot.utils.checks import MoonCog, guild_of, hybrid, is_bot_owner, require_bot_owner
from bot.utils.discord_io import Problem, acknowledge, api, attempt
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


def parse_guild_id(raw: str) -> int:
    value = raw.strip()
    if len(value) <= 20 and value.isascii() and value.isdecimal():
        number = int(value)
        if 0 < number < 1 << 64:
            return number
    raise Problem.from_key("role_copy.err.invalid_id")


def target_permissions(guild: discord.Guild) -> discord.Permissions:
    me = guild.me
    if me is None or not me.guild_permissions.manage_roles:
        raise Problem.from_key("role_copy.err.permission")
    return me.guild_permissions


class RoleCopy(MoonCog):
    def guild_pair(
        self, source_id: int, target_id: int
    ) -> tuple[discord.Guild, discord.Guild]:
        if source_id == target_id:
            raise Problem.from_key("role_copy.err.same_guild")
        source = self.bot.get_guild(source_id)
        target = self.bot.get_guild(target_id)
        if source is None or source.unavailable:
            raise Problem.from_key("role_copy.err.source", id=source_id)
        if target is None or target.unavailable:
            raise Problem.from_key("role_copy.err.target", id=target_id)
        target_permissions(target)
        return source, target

    @is_bot_owner()
    @hybrid(name="copy_role", aliases=["copyrole", "cr"])
    @app_commands.describe(
        source_guild_id=t("vi", "role_copy.param_source"),
        target_guild_id=t("vi", "role_copy.param_target"),
    )
    async def copy_role(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str,
        target_guild_id: str | None = None,
    ) -> None:
        """Xem trước và sao chép role còn thiếu sang máy chủ đích."""
        await self.show_preview(ctx, source_guild_id, target_guild_id)

    @is_bot_owner()
    @hybrid(name="copy-roles", aliases=["copyroles", "cloneroles"])
    @app_commands.describe(
        source_guild_id=t("vi", "role_copy.param_source"),
        target_guild_id=t("vi", "role_copy.param_target"),
    )
    async def copy_roles(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str,
        target_guild_id: str | None = None,
    ) -> None:
        """Mở bảng sao chép role của lệnh copy_role."""
        await self.show_preview(ctx, source_guild_id, target_guild_id)

    async def show_preview(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str,
        target_guild_id: str | None,
    ) -> None:
        await require_bot_owner(self.bot, ctx.author)
        current = guild_of(ctx)
        source_id = parse_guild_id(source_guild_id)
        target_id = (
            current.id if target_guild_id is None else parse_guild_id(target_guild_id)
        )
        source, target = self.guild_pair(source_id, target_id)
        if self.bot.locks.for_key(("aio_migration", target.id)).locked():
            raise Problem.from_key("role_copy.err.in_progress")
        await acknowledge(ctx, private=True)
        lang = await guild_lang(self.bot, current.id)
        # Freeze the preview inputs since a role can change between button clicks.
        source_plan = build_role_copy_plan(
            source.roles, target.roles, target_permissions(target)
        )
        view = RoleCopyPreview(
            self.bot, ctx.author.id, lang, source, target, source_plan, self.run_copy
        )
        await api(
            t(lang, "role_copy.preview_action"),
            ctx.send(
                view=view,
                ephemeral=ctx.interaction is not None,
                allowed_mentions=NO_MENTIONS,
            ),
        )

    async def run_copy(
        self, interaction: discord.Interaction, preview: RoleCopyPreview
    ) -> None:
        lock = self.bot.locks.for_key(("aio_migration", preview.target.id))
        if lock.locked():
            raise Problem.from_key("role_copy.err.in_progress")
        async with lock:
            await interaction.response.defer()
            source, target = self.guild_pair(preview.source.id, preview.target.id)
            plan = preview.plan
            initial = await api(preview.text("fetch_action"), target.fetch_roles())
            progress = RoleCopyProgress(
                len(plan.to_create), current_name=plan.to_create[0].name
            )
            abort_event = asyncio.Event()
            dashboard = RoleCopyDashboard(preview, progress, abort_event)
            await api(
                preview.text("edit_action"),
                interaction.edit_original_response(
                    view=dashboard, allowed_mentions=NO_MENTIONS
                ),
            )
            preview.stop()
            last_update = monotonic()
            last_processed = 0

            async def update() -> None:
                nonlocal last_update, last_processed
                now = monotonic()
                if progress.processed - last_processed < 3 and now - last_update < 2.5:
                    return
                last_update = now
                last_processed = progress.processed
                dashboard.render()
                await attempt(
                    preview.text("edit_action"),
                    interaction.edit_original_response(
                        view=dashboard, allowed_mentions=NO_MENTIONS
                    ),
                )

            await execute_role_copy(
                source,
                target,
                plan,
                initial,
                progress,
                abort_event,
                update,
                invoker_id=preview.owner_id,
                copy_icons=preview.copy_icons,
                sync_hierarchy=preview.sync_hierarchy,
            )
            dashboard.render(finished=True)
            await api(
                preview.text("edit_action"),
                interaction.edit_original_response(
                    view=dashboard, allowed_mentions=NO_MENTIONS
                ),
            )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(RoleCopy(bot))
