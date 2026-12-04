from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import BugReport
from bot.ui.bug_report_v2 import (
    build_owner_review_card,
    build_reporter_submitted_card,
)
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    sanitize_url,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

BUG_REPORT_COOLDOWN_SECONDS = 60.0


def _report_group(callback: Callable[..., Any]) -> commands.HybridGroup:
    return commands.hybrid_group(
        name="report", invoke_without_command=True, hidden=True
    )(callback)


def _report_subcommand(
    group: commands.HybridGroup, name: str
) -> Callable[..., commands.HybridCommand]:
    return group.command(name=name)


def _install_prefix_bug_parser(cmd: commands.HybridCommand[Any, ..., Any]) -> None:
    original_parse = cmd._parse_arguments

    async def _wrapped_parse(ctx: commands.Context[Any]) -> None:
        if ctx.interaction is not None or ctx.view is None:
            await original_parse(ctx)
            return
        raw = ctx.view.buffer[ctx.view.index :].strip()
        if not raw:
            await original_parse(ctx)
            return
        ctx.view.index = len(ctx.view.buffer)
        parts = raw.split(maxsplit=1)
        target_arg = parts[0].strip()
        desc_arg = parts[1].strip() if len(parts) > 1 else ""
        attachments = getattr(ctx.message, "attachments", None) or []
        first_attachment = attachments[0] if attachments else None
        ctx.args = [ctx.cog, ctx]
        ctx.kwargs = {
            "target": target_arg,
            "description": desc_arg,
            "screenshot": first_attachment,
        }

    cmd._parse_arguments = _wrapped_parse  # type: ignore[method-assign]


def extract_valid_screenshot_url(
    screenshot: discord.Attachment | None,
) -> str | None:
    if screenshot is None:
        return None
    content_type = str(getattr(screenshot, "content_type", "") or "").strip().lower()
    if not content_type.startswith("image/"):
        return None
    return sanitize_url(getattr(screenshot, "url", None))


async def resolve_bot_owner_user(bot: Moonys) -> discord.User | None:
    owner_id: int | None = bot.settings.owner_id
    if not owner_id:
        application = getattr(bot, "application", None)
        app_owner = getattr(application, "owner", None)
        app_owner_id = getattr(app_owner, "id", None)
        if isinstance(app_owner_id, int) and app_owner_id > 0:
            owner_id = app_owner_id
    if not owner_id:
        owner_id = DEFAULT_BOT_OWNER_ID
    user = bot.get_user(owner_id)
    if user is not None:
        return user
    try:
        return await bot.fetch_user(owner_id)
    except discord.HTTPException:
        return None


class BugReporter(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self._user_cooldowns: dict[int, float] = {}
        if isinstance(self.bug, commands.HybridCommand):
            _install_prefix_bug_parser(self.bug)

    @_report_group
    @app_commands.guild_only()
    async def report(self, ctx: commands.Context[Any]) -> None:
        """Gửi báo cáo lỗi hệ thống đến Owner BOT."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        view = ComponentV2Factory.build_card(
            title=t(lang, "bugrep.guide.title"),
            sections=[t(lang, "bugrep.guide.body", prefix=self.bot.settings.prefix)],
            accent_color=V2Palette.BRAND,
            footer_text=t(lang, "bugrep.footer"),
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @_report_subcommand(report, "bug")
    @commands.cooldown(1, 60.0, commands.BucketType.user)
    @app_commands.checks.cooldown(1, 60.0, key=lambda i: i.user.id)
    @app_commands.describe(
        target="Tên lệnh hoặc tính năng bị lỗi (vd: /voiceai, /giftbox, /marry)",
        description="Mô tả chi tiết lỗi và các bước tái hiện",
        screenshot="Ảnh chụp màn hình minh họa lỗi (tùy chọn)",
    )
    async def bug(
        self,
        ctx: commands.Context[Any],
        target: str,
        description: str,
        screenshot: discord.Attachment | None = None,
    ) -> None:
        """Báo cáo lỗi lệnh hoặc tính năng trực tiếp tới Owner BOT."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.interaction.response.defer(ephemeral=True)

        clean_target = target.strip()[:100]
        clean_desc = description.strip()[:1500]
        if not clean_target or not clean_desc:
            raise Problem.from_key("bugrep.err.missing_fields")

        now = float(self.clock())
        last_ts = self._user_cooldowns.get(ctx.author.id)
        if last_ts is not None and (now - last_ts) < BUG_REPORT_COOLDOWN_SECONDS:
            wait_s = max(1, round(BUG_REPORT_COOLDOWN_SECONDS - (now - last_ts)))
            raise Problem.from_key("errors.cooldown", seconds=str(wait_s))

        screenshot_url = extract_valid_screenshot_url(screenshot)
        owner_user = await resolve_bot_owner_user(self.bot)
        if owner_user is None:
            log.warning(
                "Bug report could not resolve Owner BOT user for reporter %s",
                ctx.author.id,
            )
            err_card = ComponentV2Factory.build_card(
                title=t(lang, "bugrep.err.dm_failed_title"),
                sections=[t(lang, "bugrep.err.dm_failed_body")],
                accent_color=V2Palette.DANGER,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                err_card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        saved_report: BugReport | None = None
        for _ in range(5):
            short_hex = uuid4().hex[:6].upper()
            candidate = BugReport(
                guild_id=guild.id,
                id=int(short_hex, 16),
                report_id=f"BUG-{short_hex}",
                guild_name=guild.name,
                origin_channel_id=getattr(ctx.channel, "id", 0),
                reporter_id=ctx.author.id,
                reporter_name=str(ctx.author),
                reporter_avatar_url=user_avatar_url(ctx.author),
                target=clean_target,
                description=clean_desc,
                screenshot_url=screenshot_url,
                status="pending",
                created_at=now,
            )
            try:
                saved_report = await self.bot.db.create_bug_report(candidate)
                break
            except ValueError:
                continue

        if saved_report is None:
            raise Problem.from_key("errors.unhandled")

        review_card = build_owner_review_card(saved_report)
        try:
            await owner_user.send(view=review_card)
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Failed to DM bug report %s to Owner BOT %s: %s",
                saved_report.report_id,
                owner_user.id,
                exc,
            )
            err_card = ComponentV2Factory.build_card(
                title=t(lang, "bugrep.err.dm_failed_title"),
                sections=[
                    t(
                        lang,
                        "bugrep.err.dm_failed_saved",
                        report_id=saved_report.report_id,
                    )
                ],
                accent_color=V2Palette.WARNING,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                err_card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        self._user_cooldowns[ctx.author.id] = now
        confirm_card = build_reporter_submitted_card(saved_report, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            confirm_card,
            private=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(BugReporter(bot))
