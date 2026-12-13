from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any, Self, cast

import discord

from bot.database.models import BugReport
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    sanitize_url,
)
from bot.utils.checks import _is_bot_owner_only
from bot.utils.i18n import DEFAULT_LANGUAGE, t
from bot.utils.security_helpers import Locks

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

_REPORT_ID_PATTERN = r"BUG-[0-9A-F]{6}"
_REPORT_LOCKS = Locks()


async def _ephemeral_v2_notice(
    interaction: discord.Interaction,
    title: str,
    body: str,
    *,
    accent: int = V2Palette.DANGER,
    lang: str = DEFAULT_LANGUAGE,
) -> None:
    view = ComponentV2Factory.build_card(
        title=title,
        sections=[body],
        accent_color=accent,
        lang=lang,
    )
    if interaction.response.is_done():
        await interaction.followup.send(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _deliver_reporter_notification(
    bot: Moonys, report: BugReport, notify_view: BaseV2LayoutView
) -> str:
    try:
        reporter: discord.User | None = bot.get_user(report.reporter_id)
        if reporter is None:
            reporter = await bot.fetch_user(report.reporter_id)
        await reporter.send(view=notify_view)
        return "Đã gửi thông báo qua DM người báo cáo"
    except (discord.Forbidden, discord.HTTPException):
        fallback_id = int(bot.settings.bug_report_fallback_channel_id)
        try:
            fallback_ch: Any = bot.get_channel(fallback_id)
            if fallback_ch is None:
                fallback_ch = await bot.fetch_channel(fallback_id)
            send_fn = getattr(fallback_ch, "send", None)
            if not callable(send_fn):
                raise TypeError("Fallback channel is not messageable")
            await send_fn(
                view=notify_view,
                allowed_mentions=discord.AllowedMentions(
                    users=True, roles=False, everyone=False
                ),
            )
            return f"Người báo cáo khóa DM — đã bắn thông báo vào kênh <#{fallback_id}>"
        except (discord.HTTPException, TypeError, AttributeError) as exc:
            log.warning(
                "Could not deliver bug report %s notification via DM or fallback channel %s: %s",
                report.report_id,
                fallback_id,
                exc,
            )
            return (
                f"Không thể gửi DM và kênh dự phòng <#{fallback_id}> hiện không khả dụng"
            )


def build_reporter_accepted_card(
    report: BugReport, *, lang: str = DEFAULT_LANGUAGE
) -> BaseV2LayoutView:
    safe_target = discord.utils.escape_mentions(report.target)
    return ComponentV2Factory.build_card(
        title=f"## {t(lang, 'bugrep.notify.accepted_title')}",
        sections=[
            t(
                lang,
                "bugrep.notify.accepted_body",
                reporter_id=report.reporter_id,
                report_id=report.report_id,
                target=safe_target,
            )
        ],
        accent_color=V2Palette.SUCCESS,
        footer_text=t(lang, "bugrep.footer"),
        lang=lang,
        timeout=None,
    )


def build_reporter_rejected_card(
    report: BugReport, reason: str, *, lang: str = DEFAULT_LANGUAGE
) -> BaseV2LayoutView:
    safe_target = discord.utils.escape_mentions(report.target)
    safe_reason = discord.utils.escape_mentions(reason)
    return ComponentV2Factory.build_card(
        title=f"## {t(lang, 'bugrep.notify.rejected_title')}",
        sections=[
            t(
                lang,
                "bugrep.notify.rejected_body",
                reporter_id=report.reporter_id,
                report_id=report.report_id,
                target=safe_target,
                reason=safe_reason,
            )
        ],
        accent_color=V2Palette.DANGER,
        footer_text=t(lang, "bugrep.footer"),
        lang=lang,
        timeout=None,
    )


def build_owner_review_card(
    report: BugReport,
    *,
    delivery_note: str | None = None,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    if report.status == "accepted":
        accent = V2Palette.SUCCESS
        status_badge = "🟢 ĐÃ TIẾP NHẬN YÊU CẦU"
        disabled = True
    elif report.status == "rejected":
        accent = V2Palette.DANGER
        status_badge = "🔴 ĐÃ TỪ CHỐI YÊU CẦU"
        disabled = True
    else:
        accent = V2Palette.WARNING
        status_badge = "🟡 CHỜ XỬ LÝ"
        disabled = False

    reporter_tag = (
        f"<@{report.reporter_id}> (`{discord.utils.escape_mentions(report.reporter_name)}` · ID `{report.reporter_id}`)"
        if report.reporter_name
        else f"<@{report.reporter_id}> (ID `{report.reporter_id}`)"
    )
    safe_guild = discord.utils.escape_mentions(report.guild_name or "Server")
    safe_target = discord.utils.escape_mentions(report.target)
    safe_desc = discord.utils.escape_mentions(report.description)
    ts_val = int(report.created_at) if report.created_at > 0 else int(time.time())

    papa_line = (
        "👋 *Dạ papa ơi, con vừa nhận được một báo cáo lỗi mới cần papa kiểm tra giúp ạ!*"
        if report.status == "pending"
        else "✨ *Dạ papa, con đã xử lý xong báo cáo này rồi ạ!*"
    )
    details = (
        f"{papa_line}\n\n"
        f"👤 **Người báo cáo:** {reporter_tag}\n"
        f"🏠 **Server:** {safe_guild} (`{report.guild_id}`)\n"
        f"📍 **Kênh báo cáo:** <#{report.origin_channel_id}>\n"
        f"🧩 **Lệnh / Tính năng lỗi:** `{safe_target}`\n"
        f"🕒 **Thời gian:** <t:{ts_val}:f>"
    )
    desc_section = f"📋 **Mô tả chi tiết:**\n{safe_desc}"
    sections: list[str] = [details, desc_section]
    if report.status == "rejected" and report.owner_note:
        sections.append(
            f"📝 **Lý do từ chối:** {discord.utils.escape_mentions(report.owner_note)}"
        )
    if delivery_note:
        sections.append(f"📨 **Trạng thái thông báo:** {delivery_note}")

    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
        BugReportAcceptButton(report.report_id, disabled=disabled),
        BugReportRejectButton(report.report_id, disabled=disabled),
    )
    return ComponentV2Factory.build_card(
        title=f"🐞 Báo Cáo Lỗi #{report.report_id}",
        subtitle=status_badge,
        sections=sections,
        thumbnail_url=sanitize_url(report.reporter_avatar_url),
        banner_url=sanitize_url(report.screenshot_url),
        action_rows=[row],
        accent_color=accent,
        footer_text=t(lang, "bugrep.footer"),
        lang=lang,
        timeout=None,
    )


def build_reporter_submitted_card(
    report: BugReport, *, lang: str = DEFAULT_LANGUAGE
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "bugrep.submitted.title"),
        sections=[
            t(
                lang,
                "bugrep.submitted.body",
                report_id=report.report_id,
                target=discord.utils.escape_mentions(report.target),
            )
        ],
        accent_color=V2Palette.SUCCESS,
        footer_text=t(lang, "bugrep.footer"),
        lang=lang,
    )


class BugReportRejectModal(discord.ui.Modal, title="Từ chối báo cáo lỗi"):
    def __init__(self, report_id: str) -> None:
        super().__init__(timeout=300)
        self.report_id = report_id
        self.reason_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Lý do từ chối",
            placeholder="Nhập lý do từ chối để gửi cho người báo cáo...",
            style=discord.TextStyle.paragraph,
            required=True,
            min_length=3,
            max_length=500,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        if not await _is_bot_owner_only(bot, interaction.user):
            await _ephemeral_v2_notice(
                interaction,
                t(DEFAULT_LANGUAGE, "errors.action_unavailable"),
                t(DEFAULT_LANGUAGE, "bugrep.err.owner_only"),
            )
            return
        reason = str(self.reason_input).strip()[:500]
        if len(reason) < 3:
            await _ephemeral_v2_notice(
                interaction,
                t(DEFAULT_LANGUAGE, "errors.action_unavailable"),
                t(DEFAULT_LANGUAGE, "bugrep.err.reason_short"),
            )
            return

        async with _REPORT_LOCKS.for_key(self.report_id):
            existing = await bot.db.get_bug_report(self.report_id)
            if existing is None or existing.status != "pending":
                await _ephemeral_v2_notice(
                    interaction,
                    t(DEFAULT_LANGUAGE, "bugrep.already_title"),
                    t(DEFAULT_LANGUAGE, "bugrep.err.already_processed"),
                    accent=V2Palette.WARNING,
                )
                return

            await interaction.response.defer()
            updated = await bot.db.update_bug_report_status(
                self.report_id,
                "rejected",
                owner_note=reason,
                resolved_at=time.time(),
            )
            assert updated is not None
            notify_card = build_reporter_rejected_card(updated, reason)
            delivery_note = await _deliver_reporter_notification(
                bot, updated, notify_card
            )
            resolved_view = build_owner_review_card(
                updated, delivery_note=delivery_note
            )
            await interaction.edit_original_response(
                view=resolved_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class BugReportAcceptButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=rf"bugrep:accept:(?P<report_id>{_REPORT_ID_PATTERN})",
):
    def __init__(self, report_id: str, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Đã tiếp nhận yêu cầu",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"bugrep:accept:{report_id}",
                disabled=disabled,
            )
        )
        self.report_id = report_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["report_id"], disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        if not await _is_bot_owner_only(bot, interaction.user):
            await _ephemeral_v2_notice(
                interaction,
                t(DEFAULT_LANGUAGE, "errors.action_unavailable"),
                t(DEFAULT_LANGUAGE, "bugrep.err.owner_only"),
            )
            return

        async with _REPORT_LOCKS.for_key(self.report_id):
            existing = await bot.db.get_bug_report(self.report_id)
            if existing is None or existing.status != "pending":
                await _ephemeral_v2_notice(
                    interaction,
                    t(DEFAULT_LANGUAGE, "bugrep.already_title"),
                    t(DEFAULT_LANGUAGE, "bugrep.err.already_processed"),
                    accent=V2Palette.WARNING,
                )
                return

            await interaction.response.defer()
            updated = await bot.db.update_bug_report_status(
                self.report_id,
                "accepted",
                resolved_at=time.time(),
            )
            assert updated is not None
            notify_card = build_reporter_accepted_card(updated)
            delivery_note = await _deliver_reporter_notification(
                bot, updated, notify_card
            )
            resolved_view = build_owner_review_card(
                updated, delivery_note=delivery_note
            )
            await interaction.edit_original_response(
                view=resolved_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class BugReportRejectButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=rf"bugrep:reject:(?P<report_id>{_REPORT_ID_PATTERN})",
):
    def __init__(self, report_id: str, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Từ chối yêu cầu",
                emoji="❌",
                style=discord.ButtonStyle.danger,
                custom_id=f"bugrep:reject:{report_id}",
                disabled=disabled,
            )
        )
        self.report_id = report_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(match["report_id"], disabled=getattr(item, "disabled", False))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        if not await _is_bot_owner_only(bot, interaction.user):
            await _ephemeral_v2_notice(
                interaction,
                t(DEFAULT_LANGUAGE, "errors.action_unavailable"),
                t(DEFAULT_LANGUAGE, "bugrep.err.owner_only"),
            )
            return

        existing = await bot.db.get_bug_report(self.report_id)
        if existing is None or existing.status != "pending":
            await _ephemeral_v2_notice(
                interaction,
                t(DEFAULT_LANGUAGE, "bugrep.already_title"),
                t(DEFAULT_LANGUAGE, "bugrep.err.already_processed"),
                accent=V2Palette.WARNING,
            )
            return

        await interaction.response.send_modal(BugReportRejectModal(self.report_id))
