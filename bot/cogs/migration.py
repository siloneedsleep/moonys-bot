from __future__ import annotations

from typing import TYPE_CHECKING, Any

from discord import app_commands
from discord.ext import commands

from bot.services.migration import AioMigrationResult, run_aio_migration
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


def _format_aio_report(result: AioMigrationResult, lang: str) -> tuple[str, Tone]:
    sections: list[str] = [
        t(
            lang,
            "aio.report.header",
            source_id=result.source_guild_id,
            target_id=result.target_guild_id,
        )
    ]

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

    p = result.pull
    if p.attempted:
        if p.note:
            sections.append(t(lang, "aio.report.pull_note", note=p.note))
        else:
            role_text = (
                f"<@&{p.role_id}>" if p.role_id else t(lang, "aio.report.no_role")
            )
            sections.append(
                t(
                    lang,
                    "aio.report.pull_done",
                    pulled=p.pulled,
                    already_in=p.already_in,
                    failed=p.failed,
                    role=role_text,
                )
            )

    has_warnings = bool(
        (result.structure and result.structure.errors)
        or (v.attempted and not v.activated)
        or (p.attempted and (p.failed > 0 or p.note))
    )
    return "\n\n".join(sections), Tone.WARN if has_warnings else Tone.SUCCESS


class Migration(MoonCog):
    @hybrid(name="aio", aliases=["migrate", "cloneserver"])
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        source_guild_id="ID server nguồn cần sao chép cấu trúc, cấu hình & Moonys Security",
        clone_structure="Sao chép Role, Danh mục và Kênh kèm phân quyền (mặc định: Bật)",
        clone_configs="Ánh xạ toàn bộ cấu hình bot & tự kích hoạt Moonys Security Verify (mặc định: Bật)",
        pull_members="Kéo toàn bộ thành viên đã xác minh OAuth2 kèm Role Member mới (mặc định: Tắt)",
        pull_limit="Giới hạn số lượng thành viên kéo trong lượt này (bỏ trống = toàn bộ)",
    )
    async def aio(
        self,
        ctx: commands.Context[Any],
        source_guild_id: str,
        clone_structure: bool = True,
        clone_configs: bool = True,
        pull_members: bool = False,
        pull_limit: app_commands.Range[int, 1] | None = None,
    ) -> None:
        """Di chuyển toàn bộ server (Role, Kênh, Cấu hình, Verify & Kéo Mem) All-in-One."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)

        cleaned = source_guild_id.strip()
        if not cleaned.isascii() or not cleaned.isdecimal():
            raise Problem.from_key("aio.err.invalid_guild_id")
        src_id = int(cleaned)

        lock = self.bot.locks.for_key(("aio_migration", guild.id))
        if lock.locked():
            raise Problem.from_key("aio.err.in_progress")

        async with lock:
            await acknowledge(ctx, private=True)
            result = await run_aio_migration(
                self.bot,
                guild,
                src_id,
                clone_structure=clone_structure,
                clone_configs=clone_configs,
                pull_members=pull_members,
                pull_limit=pull_limit,
            )
            body, tone = _format_aio_report(result, lang)
            await respond(
                ctx,
                t(lang, "aio.report.title"),
                body,
                tone,
                private=True,
                lang=lang,
            )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Migration(bot))
