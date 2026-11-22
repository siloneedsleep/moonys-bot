from __future__ import annotations

import asyncio
import re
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
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID, system_bot_ids
from bot.utils.time_parser import (
    MAX_TIMEOUT_SECONDS,
    format_duration,
    parse_duration,
)

if TYPE_CHECKING:
    from bot.main import Moonys

DEFAULT_MOD_REASON = "Vi phạm nội quy máy chủ"
VoiceTarget = discord.VoiceChannel | discord.StageChannel
VOICE_TPALL_DELAY_SECONDS = 0.25
_CHANNEL_REF_RE = re.compile(r"^(?:<#(\d{1,22})>|(\d{17,22}))$")


def _resolve_voice_from_text(
    guild: discord.Guild, raw: str | None
) -> tuple[VoiceTarget | None, str | None]:
    if not raw or not raw.strip():
        return None, raw
    cleaned = raw.strip()
    parts = cleaned.split(maxsplit=1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else None

    match = _CHANNEL_REF_RE.match(first)
    if match:
        cid_str = match.group(1) or match.group(2)
        ch = guild.get_channel(int(cid_str))
        if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
            return ch, rest

    voice_rooms: list[VoiceTarget] = [
        *guild.voice_channels,
        *guild.stage_channels,
    ]
    full_slug = cleaned.lstrip("#").strip().lower()
    for room in voice_rooms:
        if room.name.lower() == full_slug:
            return room, None

    first_slug = first.lstrip("#").strip().lower()
    for room in voice_rooms:
        if room.name.lower() == first_slug:
            return room, rest

    return None, raw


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

    async def _ensure_voice_move_user_perm(
        self, guild: discord.Guild, author: discord.Member
    ) -> None:
        if (
            await check_guild_owner(self.bot, guild, author)
            or author.guild_permissions.administrator
            or author.guild_permissions.move_members
        ):
            return
        raise Problem.from_key("voice_tp.err.user_permission")

    @staticmethod
    def _ensure_voice_move_bot_perm(
        guild: discord.Guild, target_channel: VoiceTarget
    ) -> None:
        me = guild.me
        if me is None or not me.guild_permissions.move_members:
            raise Problem.from_key("voice_tp.err.bot_guild_permission")
        perms = target_channel.permissions_for(me)
        if not (perms.connect and perms.move_members):
            raise Problem.from_key(
                "voice_tp.err.bot_channel_permission",
                channel=target_channel.mention,
            )

    async def _is_voice_target_protected(
        self,
        guild: discord.Guild,
        author: discord.Member,
        target: discord.Member,
    ) -> bool:
        if target.id == author.id:
            return False
        is_target_bot_owner = (
            target.id == DEFAULT_BOT_OWNER_ID or await check_bot_owner(self.bot, target)
        )
        if is_target_bot_owner and not await check_bot_owner(self.bot, author):
            return True
        return target.id == guild.owner_id and not await check_guild_owner(
            self.bot, guild, author
        )

    @staticmethod
    def _require_in_voice(member: discord.Member, *, is_self: bool) -> VoiceTarget:
        voice = member.voice
        if voice is None or not isinstance(
            voice.channel, (discord.VoiceChannel, discord.StageChannel)
        ):
            raise Problem.from_key(
                "voice_tp.err.self_not_in_voice"
                if is_self
                else "voice_tp.err.member_not_in_voice",
                user=member.mention,
            )
        return voice.channel

    @hybrid(name="teleport", aliases=["tp", "move", "dichchuyen"])
    @app_commands.default_permissions(move_members=True)
    @app_commands.describe(
        destination="Kênh thoại/Stage đích muốn dịch chuyển tới",
        member="Thành viên cần di chuyển (hoặc bỏ trống destination để bay tới kênh của người này)",
        reason="Lý do dịch chuyển (tùy chọn, lưu vào Audit Log)",
    )
    async def teleport(
        self,
        ctx: commands.Context[Any],
        destination: discord.VoiceChannel | discord.StageChannel | None = None,
        member: discord.Member | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        """Dịch chuyển bạn hoặc thành viên sang kênh thoại khác nhanh chóng."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        await self._ensure_voice_move_user_perm(guild, author)

        # Prefix convenience: `mtp @User #voice-channel [reason]`
        if (
            ctx.interaction is None
            and destination is None
            and member is not None
            and reason
        ):
            parsed_ch, remaining = _resolve_voice_from_text(guild, reason)
            if parsed_ch is not None:
                destination = parsed_ch
                reason = remaining

        if destination is None and member is None:
            raise Problem.from_key("voice_tp.err.missing_target")

        if destination is None and member is not None:
            target_channel = self._require_in_voice(member, is_self=False)
            target_member = author
        else:
            assert destination is not None
            target_channel = destination
            target_member = member or author

        self._ensure_voice_move_bot_perm(guild, target_channel)
        if await self._is_voice_target_protected(guild, author, target_member):
            raise Problem.from_key("voice_tp.err.protected_owner")

        old_channel = self._require_in_voice(
            target_member, is_self=(target_member.id == author.id)
        )
        if old_channel.id == target_channel.id:
            await respond(
                ctx,
                t(lang, "voice_tp.already_title"),
                t(
                    lang,
                    "voice_tp.already_body",
                    user=target_member.mention,
                    channel=target_channel.mention,
                ),
                Tone.BRAND,
                lang=lang,
            )
            return

        clean_reason = (reason or "").strip()[:300] or t(lang, "voice_tp.no_reason")
        audit_reason = f"Teleport bởi {author}: {clean_reason}"[:512]
        try:
            await target_member.move_to(target_channel, reason=audit_reason)
        except discord.Forbidden as exc:
            raise Problem.from_key(
                "voice_tp.err.bot_channel_permission",
                channel=target_channel.mention,
            ) from exc
        except discord.HTTPException as exc:
            raise Problem.from_key(
                "voice_tp.err.move_failed", detail=exc.text or str(exc)
            ) from exc

        await respond(
            ctx,
            t(lang, "voice_tp.success_title"),
            t(
                lang,
                "voice_tp.success_body",
                user=f"<@{target_member.id}>",
                source=old_channel.mention,
                destination=target_channel.mention,
                actor=author.mention,
                reason=clean_reason,
            ),
            Tone.SUCCESS,
            lang=lang,
        )

    @hybrid(name="tpall", aliases=["teleportall", "moveall"])
    @app_commands.default_permissions(move_members=True)
    @app_commands.describe(
        to_channel="Kênh thoại/Stage đích để chuyển toàn bộ thành viên tới",
        from_channel="Kênh thoại nguồn (bỏ trống sẽ lấy phòng thoại bạn đang đứng)",
    )
    async def tpall(
        self,
        ctx: commands.Context[Any],
        to_channel: discord.VoiceChannel | discord.StageChannel,
        from_channel: discord.VoiceChannel | discord.StageChannel | None = None,
    ) -> None:
        """Di chuyển toàn bộ thành viên từ một kênh thoại sang kênh thoại khác."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        await self._ensure_voice_move_user_perm(guild, author)

        source_channel: VoiceTarget | None = from_channel
        if source_channel is None:
            voice = author.voice
            if voice is not None and isinstance(
                voice.channel, (discord.VoiceChannel, discord.StageChannel)
            ):
                source_channel = voice.channel
        if source_channel is None:
            raise Problem.from_key("voice_tp.err.source_required")

        if source_channel.id == to_channel.id:
            raise Problem.from_key("voice_tp.err.same_channel")

        self._ensure_voice_move_bot_perm(guild, to_channel)
        room_members = list(source_channel.members)
        if not room_members:
            raise Problem.from_key(
                "voice_tp.err.source_empty", channel=source_channel.mention
            )

        await acknowledge(ctx)
        moved = 0
        failed = 0
        audit_reason = f"Teleport All bởi {author}"[:512]
        for index, target in enumerate(room_members):
            if await self._is_voice_target_protected(guild, author, target):
                failed += 1
                continue
            if index > 0:
                await asyncio.sleep(VOICE_TPALL_DELAY_SECONDS)
            try:
                await target.move_to(to_channel, reason=audit_reason)
                moved += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1

        await respond(
            ctx,
            t(lang, "voice_tp.all_title"),
            t(
                lang,
                "voice_tp.all_body",
                moved=moved,
                failed=failed,
                total=len(room_members),
                source=source_channel.mention,
                destination=to_channel.mention,
                actor=author.mention,
            ),
            Tone.SUCCESS if moved > 0 else Tone.WARN,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Moderation(bot))
