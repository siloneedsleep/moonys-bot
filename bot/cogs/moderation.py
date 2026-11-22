from __future__ import annotations

import time
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import UserWarning, UserWarningsRecord
from bot.utils.checks import (
    MoonCog,
    check_bot_owner,
    check_guild_owner,
    guild_of,
    hybrid,
    member_of,
)
from bot.utils.discord_io import Problem, acknowledge, api, log_event, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import system_bot_ids
from bot.utils.time_parser import (
    MAX_TIMEOUT_SECONDS,
    format_duration,
    parse_duration,
)

if TYPE_CHECKING:
    from bot.main import Moonys

DEFAULT_MOD_REASON = "Vi phạm nội quy máy chủ"


def _clean_reason(raw: str | None, lang: str) -> str:
    cleaned = (raw or "").strip()[:300]
    return cleaned or t(lang, "mod.default_reason")


def _audit_reason(actor: discord.abc.User, reason: str) -> str:
    return f"Mod {actor} ({actor.id}): {reason}"[:512]


class Moderation(MoonCog):
    async def _require_mod_perm(
        self,
        ctx: commands.Context[Any],
        perm_name: str,
        lang: str,
    ) -> discord.Member:
        guild = guild_of(ctx)
        invoker = member_of(ctx)
        if await check_guild_owner(self.bot, guild, invoker):
            return invoker
        if getattr(invoker.guild_permissions, perm_name, False):
            return invoker
        perm_label = t(lang, f"help.perm.{perm_name}")
        raise Problem.from_key("mod.err.missing_perm", perm=perm_label)

    async def _check_hierarchy(
        self,
        guild: discord.Guild,
        invoker: discord.Member,
        target: discord.Member | discord.User,
        *,
        check_bot_role: bool = True,
    ) -> None:
        if target.id == invoker.id:
            raise Problem.from_key("mod.err.self_target")
        if target.id in system_bot_ids(self.bot, guild):
            raise Problem.from_key("mod.err.bot_target")
        if target.id == guild.owner_id:
            raise Problem.from_key("mod.err.owner_target")
        if await check_bot_owner(self.bot, target):
            raise Problem.from_key("mod.err.bot_owner_target")
        if not isinstance(target, discord.Member):
            return
        invoker_is_owner = await check_guild_owner(self.bot, guild, invoker)
        if not invoker_is_owner and target.top_role >= invoker.top_role:
            raise Problem.from_key("mod.err.below_your_role")
        if check_bot_role:
            me = guild.me
            if me is None or target.top_role >= me.top_role:
                raise Problem.from_key("mod.err.outside_hierarchy")

    async def _dm_punishment(
        self,
        target: discord.Member | discord.User,
        guild: discord.Guild,
        action_key: str,
        reason: str,
        *,
        lang: str,
        duration_text: str | None = None,
        tone: Tone = Tone.DANGER,
    ) -> None:
        if target.bot:
            return
        duration_line = (
            t(lang, "mod.dm_duration_line", duration=duration_text)
            if duration_text
            else ""
        )
        embed = EmbedFactory.build(
            t(lang, "mod.dm_title", action=t(lang, f"mod.action.{action_key}")),
            t(
                lang,
                "mod.dm_body",
                guild=guild.name,
                action=t(lang, f"mod.action.{action_key}"),
                reason=reason,
                duration_line=duration_line,
            ),
            tone,
            lang=lang,
        )
        try:
            await target.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    @hybrid(name="ban", aliases=["cam"])
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(
        user="Thành viên hoặc ID tài khoản cần Ban vĩnh viễn",
        reason="Lý do xử phạt",
        delete_days="Số ngày tin nhắn gần nhất cần xóa (0 - 7)",
    )
    async def ban(
        self,
        ctx: commands.Context[Any],
        user: discord.Member | discord.User,
        reason: str = DEFAULT_MOD_REASON,
        delete_days: app_commands.Range[int, 0, 7] = 0,
    ) -> None:
        """Ban vĩnh viễn thành viên hoặc ID tài khoản khỏi máy chủ và ghi nhật ký bảo mật."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "ban_members", lang)
        resolved = guild.get_member(user.id) or user
        await self._check_hierarchy(guild, invoker, resolved, check_bot_role=True)
        if not 0 <= delete_days <= 7:
            raise Problem.from_key("mod.err.delete_days")

        clean_reason = _clean_reason(reason, lang)
        await acknowledge(ctx)
        await self._dm_punishment(
            resolved, guild, "ban", clean_reason, lang=lang, tone=Tone.DANGER
        )
        await api(
            "Ban thành viên khỏi máy chủ",
            guild.ban(
                resolved,
                reason=_audit_reason(invoker, clean_reason),
                delete_message_seconds=delete_days * 86400,
            ),
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.ban_body",
            user=f"{resolved.mention} (`{resolved.id}`)",
            actor=invoker.mention,
            reason=clean_reason,
            days=delete_days,
        )
        await log_event(
            guild, config.logs, t(lang, "mod.ban_title"), body, Tone.DANGER, lang=lang
        )
        await respond(ctx, t(lang, "mod.ban_title"), body, Tone.DANGER, lang=lang)

    @hybrid(name="unban", aliases=["ub"])
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(
        user_id="ID tài khoản Discord cần gỡ Ban",
        reason="Lý do gỡ Ban (tùy chọn)",
    )
    async def unban(
        self,
        ctx: commands.Context[Any],
        user_id: str,
        *,
        reason: str = DEFAULT_MOD_REASON,
    ) -> None:
        """Gỡ lệnh Ban cho một tài khoản theo ID người dùng."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "ban_members", lang)
        cleaned = user_id.strip().lstrip("<@!").rstrip(">")
        if not cleaned.isdigit():
            raise Problem.from_key("mod.err.user_id")
        uid = int(cleaned)
        clean_reason = _clean_reason(reason, lang)

        await acknowledge(ctx)
        await api(
            "Gỡ Ban tài khoản",
            guild.unban(
                discord.Object(id=uid),
                reason=_audit_reason(invoker, clean_reason),
            ),
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.unban_body",
            user=f"<@{uid}> (`{uid}`)",
            actor=invoker.mention,
            reason=clean_reason,
        )
        await log_event(
            guild,
            config.logs,
            t(lang, "mod.unban_title"),
            body,
            Tone.SUCCESS,
            lang=lang,
        )
        await respond(ctx, t(lang, "mod.unban_title"), body, Tone.SUCCESS, lang=lang)

    @hybrid(name="mute", aliases=["m", "timeout"])
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(
        user="Thành viên cần Mute (Timeout)",
        duration="Thời lượng Mute (VD: 10m, 2h, 7d — tối đa 28 ngày)",
        reason="Lý do xử phạt",
    )
    async def mute(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
        duration: str,
        *,
        reason: str = DEFAULT_MOD_REASON,
    ) -> None:
        """Áp dụng Timeout (Mute) cho thành viên trong khoảng thời gian chỉ định (tối đa 28 ngày)."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "moderate_members", lang)
        await self._check_hierarchy(guild, invoker, user, check_bot_role=True)
        seconds = parse_duration(
            duration,
            min_seconds=5,
            max_seconds=MAX_TIMEOUT_SECONDS,
            range_error_key="mod.err.mute_duration_range",
        )
        clean_reason = _clean_reason(reason, lang)
        dur_text = format_duration(seconds, lang)
        until_ts = int(time.time()) + seconds

        await acknowledge(ctx)
        await self._dm_punishment(
            user,
            guild,
            "mute",
            clean_reason,
            lang=lang,
            duration_text=dur_text,
            tone=Tone.WARN,
        )
        await api(
            "Timeout thành viên",
            user.timeout(
                timedelta(seconds=seconds),
                reason=_audit_reason(invoker, clean_reason),
            ),
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.mute_body",
            user=f"{user.mention} (`{user.id}`)",
            actor=invoker.mention,
            duration=dur_text,
            until=until_ts,
            reason=clean_reason,
        )
        await log_event(
            guild, config.logs, t(lang, "mod.mute_title"), body, Tone.WARN, lang=lang
        )
        await respond(ctx, t(lang, "mod.mute_title"), body, Tone.WARN, lang=lang)

    @hybrid(name="unmute", aliases=["um", "untimeout"])
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(
        user="Thành viên cần gỡ Mute (Timeout)",
        reason="Lý do gỡ Mute (tùy chọn)",
    )
    async def unmute(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
        *,
        reason: str = DEFAULT_MOD_REASON,
    ) -> None:
        """Gỡ trạng thái Timeout (Mute) ngay lập tức cho thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "moderate_members", lang)
        await self._check_hierarchy(guild, invoker, user, check_bot_role=True)
        if not user.is_timed_out():
            raise Problem.from_key("mod.err.not_muted", user=user.mention)
        clean_reason = _clean_reason(reason, lang)

        await acknowledge(ctx)
        await api(
            "Gỡ Timeout thành viên",
            user.timeout(None, reason=_audit_reason(invoker, clean_reason)),
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.unmute_body",
            user=f"{user.mention} (`{user.id}`)",
            actor=invoker.mention,
            reason=clean_reason,
        )
        await log_event(
            guild,
            config.logs,
            t(lang, "mod.unmute_title"),
            body,
            Tone.SUCCESS,
            lang=lang,
        )
        await respond(ctx, t(lang, "mod.unmute_title"), body, Tone.SUCCESS, lang=lang)

    @hybrid(name="kick", aliases=["k"])
    @app_commands.default_permissions(kick_members=True)
    @app_commands.describe(
        user="Thành viên cần Kick khỏi máy chủ",
        reason="Lý do Kick",
    )
    async def kick(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
        *,
        reason: str = DEFAULT_MOD_REASON,
    ) -> None:
        """Đá (Kick) thành viên khỏi máy chủ và ghi nhật ký bảo mật."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "kick_members", lang)
        await self._check_hierarchy(guild, invoker, user, check_bot_role=True)
        clean_reason = _clean_reason(reason, lang)

        await acknowledge(ctx)
        await self._dm_punishment(
            user, guild, "kick", clean_reason, lang=lang, tone=Tone.WARN
        )
        await api(
            "Kick thành viên khỏi máy chủ",
            user.kick(reason=_audit_reason(invoker, clean_reason)),
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.kick_body",
            user=f"{user.mention} (`{user.id}`)",
            actor=invoker.mention,
            reason=clean_reason,
        )
        await log_event(
            guild, config.logs, t(lang, "mod.kick_title"), body, Tone.WARN, lang=lang
        )
        await respond(ctx, t(lang, "mod.kick_title"), body, Tone.WARN, lang=lang)

    @hybrid(name="warn", aliases=["canhcao"])
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(
        user="Thành viên cần cảnh cáo",
        reason="Lý do cảnh cáo",
    )
    async def warn(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
        *,
        reason: str,
    ) -> None:
        """Gửi cảnh cáo và lưu lịch sử vi phạm của thành viên vào cơ sở dữ liệu."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "moderate_members", lang)
        await self._check_hierarchy(guild, invoker, user, check_bot_role=False)
        clean_reason = reason.strip()[:300]
        if not clean_reason:
            raise Problem.from_key("mod.err.warn_reason_required")

        warn_id = f"W-{uuid.uuid4().hex[:6].upper()}"
        now_ts = int(time.time())
        entry = UserWarning(
            warn_id=warn_id,
            moderator_id=invoker.id,
            reason=clean_reason,
            created_at=now_ts,
        )

        async def append_warning(tx: Transaction) -> int:
            record = await tx.get(UserWarningsRecord, guild.id, user.id)
            record.warnings.append(entry)
            await tx.put(record)
            return len(record.warnings)

        total_warns = await self.bot.db.run(append_warning)
        await self._dm_punishment(
            user, guild, "warn", clean_reason, lang=lang, tone=Tone.WARN
        )
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.warn_body",
            user=f"{user.mention} (`{user.id}`)",
            actor=invoker.mention,
            warn_id=warn_id,
            reason=clean_reason,
            total=total_warns,
        )
        await log_event(
            guild, config.logs, t(lang, "mod.warn_title"), body, Tone.WARN, lang=lang
        )
        await respond(ctx, t(lang, "mod.warn_title"), body, Tone.WARN, lang=lang)

    @hybrid(name="warnings", aliases=["warns"])
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(user="Thành viên cần xem lịch sử cảnh cáo")
    async def warnings(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
    ) -> None:
        """Xem danh sách lịch sử cảnh cáo đã lưu của một thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if ctx.author.id != user.id:
            await self._require_mod_perm(ctx, "moderate_members", lang)
        record = await self.bot.db.find(UserWarningsRecord, guild.id, user.id)
        items = record.warnings if record is not None else []
        if not items:
            body = t(lang, "mod.warnings_empty", user=user.mention)
        else:
            lines = [
                f"• `{w.warn_id}` • {w.reason} — bởi <@{w.moderator_id}> (<t:{w.created_at}:R>)"
                for w in reversed(items[-20:])
            ]
            body = t(
                lang,
                "mod.warnings_body",
                user=f"{user.mention} (`{user.id}`)",
                total=len(items),
                items="\n".join(lines),
            )
        await respond(ctx, t(lang, "mod.warnings_title"), body, Tone.BRAND, lang=lang)

    @hybrid(name="clearwarns", aliases=["cw", "xoawarn"])
    @app_commands.default_permissions(moderate_members=True)
    @app_commands.describe(user="Thành viên cần xóa toàn bộ lịch sử cảnh cáo")
    async def clearwarns(
        self,
        ctx: commands.Context[Any],
        user: discord.Member,
    ) -> None:
        """Xóa toàn bộ lịch sử cảnh cáo của một thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "moderate_members", lang)
        await self._check_hierarchy(guild, invoker, user, check_bot_role=False)

        async def clear_all(tx: Transaction) -> int:
            record = await tx.find(UserWarningsRecord, guild.id, user.id)
            if record is None or not record.warnings:
                return 0
            count = len(record.warnings)
            await tx.delete(record)
            return count

        cleared = await self.bot.db.run(clear_all)
        if cleared == 0:
            raise Problem.from_key("mod.err.no_warnings", user=user.mention)
        config = await self.bot.db.config(guild.id)
        body = t(
            lang,
            "mod.clearwarns_body",
            user=f"{user.mention} (`{user.id}`)",
            count=cleared,
            actor=invoker.mention,
        )
        await log_event(
            guild,
            config.logs,
            t(lang, "mod.clearwarns_title"),
            body,
            Tone.SUCCESS,
            lang=lang,
        )
        await respond(
            ctx, t(lang, "mod.clearwarns_title"), body, Tone.SUCCESS, lang=lang
        )

    @hybrid(name="purge", aliases=["clear", "xoa"])
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.describe(
        amount="Số lượng tin nhắn cần xóa (1 - 100)",
        user="Chỉ xóa tin nhắn của thành viên này (tùy chọn)",
    )
    async def purge(
        self,
        ctx: commands.Context[Any],
        amount: app_commands.Range[int, 1, 100],
        user: discord.Member | None = None,
    ) -> None:
        """Xóa hàng loạt tin nhắn gần nhất trong kênh (có thể lọc theo thành viên)."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        invoker = await self._require_mod_perm(ctx, "manage_messages", lang)
        if not 1 <= amount <= 100:
            raise Problem.from_key("mod.err.purge_range")
        channel = ctx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        if ctx.interaction is not None:
            await acknowledge(ctx, True)
        else:
            try:
                await ctx.message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass

        if user is not None:
            matched = 0

            def _match_user(msg: discord.Message) -> bool:
                nonlocal matched
                if msg.author.id == user.id and matched < amount:
                    matched += 1
                    return True
                return False

            deleted = await api(
                "Xóa tin nhắn theo thành viên",
                channel.purge(limit=min(amount * 5, 500), check=_match_user),
            )
        else:
            deleted = await api(
                "Xóa hàng loạt tin nhắn",
                channel.purge(limit=amount),
            )

        count = len(deleted)
        config = await self.bot.db.config(guild.id)
        filter_note = (
            t(lang, "mod.purge_filter_user", user=user.mention) if user else ""
        )
        log_body = t(
            lang,
            "mod.purge_log_body",
            count=count,
            channel=channel.mention,
            actor=invoker.mention,
            filter_note=filter_note,
        )
        await log_event(
            guild,
            config.logs,
            t(lang, "mod.purge_title"),
            log_body,
            Tone.WARN,
            lang=lang,
        )
        reply_body = t(
            lang,
            "mod.purge_done_body",
            count=count,
            channel=channel.mention,
            filter_note=filter_note,
        )
        if ctx.interaction is not None:
            await respond(
                ctx,
                t(lang, "mod.purge_title"),
                reply_body,
                Tone.SUCCESS,
                private=True,
                lang=lang,
            )
        else:
            await api(
                "Gửi xác nhận xóa tin nhắn",
                channel.send(
                    embed=EmbedFactory.build(
                        t(lang, "mod.purge_title"),
                        reply_body,
                        Tone.SUCCESS,
                        lang=lang,
                    ),
                    delete_after=6,
                ),
            )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Moderation(bot))
