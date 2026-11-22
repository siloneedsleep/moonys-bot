from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.migration import (
    AioMigrationResult,
    capture_server_frame_backup,
    copy_roles_non_destructive,
    deliver_aio_final_report,
    run_aio_restore,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    hybrid_group,
    hybrid_subcommand,
    is_bot_owner,
    require_bot_owner,
)
from bot.utils.discord_io import Problem, acknowledge, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


def _parse_guild_id(raw: str | None, *, fallback: int | None = None) -> int:
    if raw is None or not raw.strip():
        if fallback is not None:
            return fallback
        raise Problem.from_key("aio.err.invalid_guild_id")
    cleaned = raw.strip()
    if cleaned.lower() == "here" and fallback is not None:
        return fallback
    if not cleaned.isascii() or not cleaned.isdecimal():
        raise Problem.from_key("aio.err.invalid_guild_id")
    return int(cleaned)


def _format_aio_report(result: AioMigrationResult, lang: str) -> tuple[str, Tone]:
    source_mode = t(
        lang,
        "aio.report.source_saved"
        if result.used_saved_backup
        else "aio.report.source_live",
    )
    sections: list[str] = [
        t(
            lang,
            "aio.report.header",
            source_id=result.source_guild_id,
            target_id=result.target_guild_id,
        )
        + f" ({source_mode})"
    ]

    w = result.wipe
    sections.append(
        t(
            lang,
            "aio.report.wipe",
            channels=w.channels_deleted,
            roles=w.roles_deleted,
            errors=len(w.errors),
        )
    )

    if result.structure is not None:
        st = result.structure
        err_line = (
            t(lang, "aio.report.structure_errors", count=len(st.errors))
            if st.errors
            else ""
        )
        sections.append(
            t(
                lang,
                "aio.report.structure",
                roles=st.roles_created,
                categories=st.categories_created,
                channels=st.channels_created,
                skipped=st.skipped,
                error_line=err_line,
            )
        )

    if result.configs_cloned:
        sections.append(
            t(
                lang,
                "aio.report.configs",
                roles_mapped=len(result.role_id_map),
                channels_mapped=len(result.channel_id_map),
                autores=result.autores_cloned,
            )
        )

    v = result.verify
    if v.activated:
        verify_ch = f"<#{v.verify_channel_id}>" if v.verify_channel_id else "—"
        member_role = f"<@&{v.member_role_id}>" if v.member_role_id else "—"
        log_ch = f"<#{v.log_channel_id}>" if v.log_channel_id else "—"
        status_line = (
            t(lang, "aio.report.verify_active_full")
            if v.pinned and v.member_role_id
            else t(lang, "aio.report.verify_active_partial")
        )
        sections.append(
            t(
                lang,
                "aio.report.verify_done",
                status=status_line,
                verify_channel=verify_ch,
                member_role=member_role,
                log_channel=log_ch,
                exempt_count=v.exempt_count,
            )
        )
    elif v.attempted:
        sections.append(t(lang, "aio.report.verify_warn", note=v.note))

    if result.bots_renamed > 0 or result.bots_nick_skipped > 0:
        sections.append(
            t(
                lang,
                "aio.report.botnick",
                updated=result.bots_renamed,
                skipped=result.bots_nick_skipped,
            )
        )

    has_warnings = bool(
        w.errors
        or (result.structure and result.structure.errors)
        or (v.attempted and not v.activated)
    )
    return "\n\n".join(sections), Tone.WARN if has_warnings else Tone.SUCCESS


class Migration(MoonCog):
    async def _execute_restore(
        self,
        ctx: commands.Context[Any],
        target_guild_id: str,
        source_guild_id: str | None = None,
    ) -> None:
        await require_bot_owner(self.bot, ctx.author)
        current_guild_id = ctx.guild.id if ctx.guild is not None else None
        lang = (
            await guild_lang(self.bot, current_guild_id)
            if current_guild_id is not None
            else "vi"
        )
        target_id = _parse_guild_id(target_guild_id, fallback=current_guild_id)
        src_id = (
            _parse_guild_id(source_guild_id)
            if source_guild_id and source_guild_id.strip()
            else None
        )
        target_guild = self.bot.get_guild(target_id)
        if target_guild is None and ctx.guild is not None and ctx.guild.id == target_id:
            target_guild = ctx.guild
        if target_guild is None:
            raise Problem.from_key("aio.err.target_not_found", guild_id=target_id)

        lock = self.bot.locks.for_key(("aio_migration", target_guild.id))
        if lock.locked():
            raise Problem.from_key("aio.err.in_progress")

        async with lock:
            await acknowledge(ctx, private=True)
            result = await run_aio_restore(
                self.bot,
                target_guild,
                source_guild_id=src_id,
                owner_user=ctx.author,
            )
            body, tone = _format_aio_report(result, lang)
            report_embed = EmbedFactory.build(
                t(lang, "aio.report.title"), body, tone, lang=lang
            )
            await deliver_aio_final_report(
                self.bot,
                target_guild,
                result,
                report_embed,
                owner_user=ctx.author,
            )
            # If invoked from a channel that wasn't wiped (e.g. another server), also reply cleanly.
            if ctx.guild is None or ctx.guild.id != target_guild.id:
                try:
                    await respond(
                        ctx,
                        t(lang, "aio.report.title"),
                        body,
                        tone,
                        private=True,
                        lang=lang,
                    )
                except (Problem, discord.HTTPException):
                    pass

    @is_bot_owner()
    @app_commands.default_permissions(administrator=True)
    @hybrid_group(
        name="aio",
        aliases=["migrate", "cloneserver"],
        invoke_without_command=True,
    )
    async def aio(
        self,
        ctx: commands.Context[Any],
        target_guild_id: str | None = None,
        source_guild_id: str | None = None,
    ) -> None:
        """Sao lưu khung, xóa sạch kênh/chat cũ và khôi phục toàn bộ server All-in-One."""
        await require_bot_owner(self.bot, ctx.author)
        if target_guild_id is None:
            lang = await guild_lang(self.bot, guild_of(ctx).id)
            await respond(
                ctx,
                t(lang, "aio.guide.title"),
                t(lang, "aio.guide.body"),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return
        await self._execute_restore(ctx, target_guild_id, source_guild_id)

    @is_bot_owner()
    @app_commands.default_permissions(administrator=True)
    @hybrid_subcommand(
        aio,
        name="backup",
        description="Sao lưu bền vững khung server (Role, Kênh, Phân quyền & Cấu hình BOT).",
    )
    @app_commands.describe(
        source_guild_id="ID server cần sao lưu khung (bỏ trống sẽ sao lưu server hiện tại)"
    )
    async def aio_backup(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str | None = None,
    ) -> None:
        """Lưu bản sao lưu khung server bền vững vào DB."""
        await require_bot_owner(self.bot, ctx.author)
        current_guild = guild_of(ctx)
        lang = await guild_lang(self.bot, current_guild.id)
        src_id = _parse_guild_id(source_guild_id, fallback=current_guild.id)
        source_guild = (
            current_guild if src_id == current_guild.id else self.bot.get_guild(src_id)
        )
        if source_guild is None:
            raise Problem.from_key("aio.err.no_source", guild_id=src_id)

        await acknowledge(ctx, private=True)
        frame = await capture_server_frame_backup(self.bot, source_guild)
        autores_count = len(frame.bot_configs_snapshot.get("autoresponder_rules") or [])
        await respond(
            ctx,
            t(lang, "aio.backup.title"),
            t(
                lang,
                "aio.backup.body",
                guild_name=frame.source_guild_name,
                guild_id=frame.source_guild_id,
                roles=len(frame.roles),
                categories=len(frame.categories),
                channels=len(frame.channels),
                autores=autores_count,
                ts=frame.created_at,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @is_bot_owner()
    @app_commands.default_permissions(administrator=True)
    @hybrid_subcommand(
        aio,
        name="restore",
        description="Xóa sạch chat/kênh/role cũ và khôi phục toàn bộ khung & Verify.",
    )
    @app_commands.describe(
        target_guild_id="ID server đích cần xóa cũ và khôi phục khung (hoặc 'here')",
        source_guild_id="ID server nguồn (bỏ trống sẽ dùng bản sao lưu khung mới nhất trong DB)",
    )
    async def aio_restore(
        self,
        ctx: commands.Context[Any],
        target_guild_id: str,
        source_guild_id: str | None = None,
    ) -> None:
        """Xóa sạch server đích và khôi phục toàn bộ khung + cấu hình BOT + Verify."""
        await self._execute_restore(
            ctx,
            target_guild_id,
            source_guild_id,
        )

    @hybrid(name="copy-roles", aliases=["copyroles", "cloneroles"])
    @app_commands.default_permissions(administrator=True)
    @is_bot_owner()
    @app_commands.describe(
        source_guild_id="ID server nguồn để sao chép Role sang",
        target_guild_id="ID server đích (bỏ trống sẽ sao chép vào server hiện tại)",
    )
    async def copy_roles(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str,
        target_guild_id: str | None = None,
    ) -> None:
        """Sao chép Role còn thiếu từ server nguồn sang server đích (không xóa cũ, bỏ qua role Bot)."""
        await require_bot_owner(self.bot, ctx.author)
        current_guild = guild_of(ctx)
        lang = await guild_lang(self.bot, current_guild.id)
        src_id = _parse_guild_id(source_guild_id)
        dst_id = _parse_guild_id(target_guild_id, fallback=current_guild.id)

        source_guild = (
            current_guild if src_id == current_guild.id else self.bot.get_guild(src_id)
        )
        if source_guild is None:
            raise Problem.from_key("copy_roles.err.source_not_found", guild_id=src_id)

        target_guild = (
            current_guild if dst_id == current_guild.id else self.bot.get_guild(dst_id)
        )
        if target_guild is None:
            raise Problem.from_key("aio.err.target_not_found", guild_id=dst_id)

        lock = self.bot.locks.for_key(("copy_roles", target_guild.id))
        if lock.locked():
            raise Problem.from_key("copy_roles.err.in_progress")

        async with lock:
            await acknowledge(ctx, private=True)
            summary = await copy_roles_non_destructive(source_guild, target_guild)
            error_line = (
                t(lang, "copy_roles.error_line", count=len(summary.errors))
                if summary.errors
                else ""
            )
            await respond(
                ctx,
                t(lang, "copy_roles.title"),
                t(
                    lang,
                    "copy_roles.body",
                    source_name=summary.source_guild_name,
                    source_id=summary.source_guild_id,
                    target_name=summary.target_guild_name,
                    target_id=summary.target_guild_id,
                    created=summary.created,
                    skipped_existing=summary.skipped_existing,
                    skipped_bot=summary.skipped_bot_roles,
                    error_line=error_line,
                ),
                Tone.BRAND,
                private=True,
                lang=lang,
            )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Migration(bot))
