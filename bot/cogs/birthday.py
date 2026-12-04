from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import BirthdayConfig, UserBirthday
from bot.ui.birthday_v2 import BirthdayConfigView
from bot.utils.birthday_helper import (
    build_birthday_celebration_payload,
    current_age,
    format_birthday_date,
    is_birthday_today,
    next_birthday_info,
    resolve_timezone,
    validate_birthday_date,
    zodiac_sign,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    member_of,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, api, attempt, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
BIRTHDAY_ROLE_DURATION_SECONDS = 86400
UPCOMING_LIST_LIMIT = 10


class Birthday(MoonCog):
    def __init__(
        self,
        bot: Moonys,
        clock: Callable[[], datetime] = discord.utils.utcnow,
    ) -> None:
        super().__init__(bot)
        self.clock = clock

    async def cog_load(self) -> None:
        if not self.birthday_loop.is_running():
            self.birthday_loop.start()

    async def cog_unload(self) -> None:
        if self.birthday_loop.is_running():
            self.birthday_loop.cancel()

    @tasks.loop(minutes=5)
    async def birthday_loop(self) -> None:
        try:
            await self.process_birthdays()
            await self.cleanup_expired_roles()
        except Exception:
            log.exception("Birthday scheduler tick failed")

    @birthday_loop.before_loop
    async def _before_birthday_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _resolve_member(
        self, guild: discord.Guild, user_id: int
    ) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def process_birthdays(self) -> int:
        now_utc = self.clock()
        now_ts = int(now_utc.timestamp())
        celebrated = 0

        for guild in list(self.bot.guilds):
            config = await self.bot.db.config(guild.id)
            cfg = config.birthday
            if not cfg.enabled:
                continue

            local_now = now_utc.astimezone(resolve_timezone(cfg.timezone))
            if local_now.hour < cfg.announce_hour:
                continue

            records = await self.bot.db.list_guild_birthdays(guild.id)
            for record in records:
                if record.last_celebrated_year == local_now.year:
                    continue
                if not is_birthday_today(record.day, record.month, local_now.date()):
                    continue

                member = await self._resolve_member(guild, record.user_id)
                if member is None or member.bot:
                    continue

                claimed = await self.bot.db.claim_birthday_celebration(
                    guild.id, member.id, local_now.year
                )
                if claimed is None:
                    continue

                if cfg.reward_mooncoin > 0:
                    try:
                        await self.bot.ledger.adjust_balance(
                            guild.id, member.id, "add", cfg.reward_mooncoin
                        )
                    except Exception:
                        log.exception(
                            "Không thể cộng quà MoonCoin sinh nhật cho %s tại server %s",
                            member.id,
                            guild.id,
                        )

                if cfg.birthday_role_id:
                    role = guild.get_role(cfg.birthday_role_id)
                    me = guild.me
                    if (
                        role is not None
                        and not role.is_default()
                        and not role.managed
                        and role.is_assignable()
                        and me is not None
                        and role < me.top_role
                    ):
                        try:
                            if role not in member.roles:
                                await member.add_roles(
                                    role,
                                    reason="Moonys BOT • Cấp Role Sinh nhật (24 giờ)",
                                )
                            claimed.active_birthday_role_until = (
                                now_ts + BIRTHDAY_ROLE_DURATION_SECONDS
                            )
                            await self.bot.db.save_user_birthday(claimed)
                        except (discord.Forbidden, discord.HTTPException) as exc:
                            log.warning(
                                "Không thể cấp Role Sinh nhật cho %s tại server %s: %s",
                                member.id,
                                guild.id,
                                exc,
                            )

                if cfg.channel_id:
                    channel = guild.get_channel(cfg.channel_id)
                    if isinstance(channel, discord.TextChannel):
                        age = (
                            local_now.year - claimed.year
                            if claimed.year is not None
                            else None
                        )
                        content, embed, allowed = build_birthday_celebration_payload(
                            guild,
                            member,
                            cfg,
                            age=age,
                            lang=config.language,
                            bot=self.bot,
                        )
                        await attempt(
                            "Gửi thông báo chúc mừng sinh nhật",
                            channel.send(
                                content=content or None,
                                embed=embed,
                                allowed_mentions=allowed,
                            ),
                        )

                celebrated += 1

        return celebrated

    async def cleanup_expired_roles(self) -> int:
        now_ts = int(self.clock().timestamp())
        due_records = await self.bot.db.due_birthday_roles(now_ts)
        cleaned = 0

        for record in due_records:
            guild = self.bot.get_guild(record.guild_id)
            if guild is None:
                continue

            config = await self.bot.db.config(guild.id)
            role_id = config.birthday.birthday_role_id
            if role_id:
                role = guild.get_role(role_id)
                member = await self._resolve_member(guild, record.user_id)
                if role is not None and member is not None and role in member.roles:
                    try:
                        await member.remove_roles(
                            role,
                            reason="Moonys BOT • Hết hạn Role Sinh nhật (24 giờ)",
                        )
                    except (discord.Forbidden, discord.HTTPException) as exc:
                        log.warning(
                            "Không thể gỡ Role Sinh nhật cho %s tại server %s: %s",
                            member.id,
                            guild.id,
                            exc,
                        )

            guild_id = record.guild_id
            user_id = record.user_id

            async def _clear(
                tx: Transaction, gid: int = guild_id, uid: int = user_id
            ) -> bool:
                current = await tx.find(UserBirthday, gid, uid)
                if (
                    current is None
                    or current.active_birthday_role_until is None
                    or current.active_birthday_role_until > now_ts
                ):
                    return False
                current.active_birthday_role_until = None
                await tx.put(current)
                return True

            if await self.bot.db.run(_clear):
                cleaned += 1

        return cleaned

    def _format_perks(self, cfg: BirthdayConfig, lang: str) -> str:
        if not cfg.enabled:
            return t(lang, "birthday.perk_disabled")
        parts: list[str] = []
        if cfg.reward_mooncoin > 0:
            parts.append(t(lang, "birthday.perk_coin", amount=cfg.reward_mooncoin))
        if cfg.birthday_role_id:
            parts.append(t(lang, "birthday.perk_role", role_id=cfg.birthday_role_id))
        return " • ".join(parts) if parts else t(lang, "birthday.perk_none")

    def _format_countdown(
        self,
        day: int,
        month: int,
        *,
        local_now: datetime,
        announce_hour: int,
        lang: str,
    ) -> str:
        _, next_ts, days_until, is_today = next_birthday_info(
            day, month, now=local_now, announce_hour=announce_hour
        )
        if is_today:
            return t(lang, "birthday.countdown_today", ts=next_ts)
        return t(lang, "birthday.countdown_future", ts=next_ts, days=days_until)

    birthday_slash = app_commands.Group(
        name="birthday",
        description="Quản lý ngày sinh nhật thành viên và cấu hình sinh nhật.",
        guild_only=True,
    )

    @birthday_slash.command(
        name="set",
        description="Đăng ký hoặc cập nhật ngày sinh nhật của bạn trong máy chủ.",
    )
    @app_commands.describe(
        day="Ngày sinh (1 - 31)",
        month="Tháng sinh (1 - 12)",
        year="Năm sinh tùy chọn (1950 trở đi, bỏ trống để ẩn tuổi)",
    )
    async def birthday_slash_set(
        self,
        interaction: discord.Interaction,
        day: int,
        month: int,
        year: int | None = None,
    ) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.birthday_set(ctx, day, month, year)

    @birthday_slash.command(
        name="view",
        description="Xem ngày sinh nhật, cung hoàng đạo và đếm ngược sinh nhật.",
    )
    @app_commands.describe(
        user="Thành viên cần xem sinh nhật (bỏ trống để xem của bạn)"
    )
    async def birthday_slash_view(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.birthday_info(ctx, user)

    @birthday_slash.command(
        name="list",
        description="Xem danh sách 10 sinh nhật sắp tới gần nhất trong máy chủ.",
    )
    async def birthday_slash_list(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.birthday_list(ctx)

    @birthday_slash.command(
        name="remove",
        description="Xóa ngày sinh nhật đã lưu và gỡ Role Sinh nhật nếu đang có.",
    )
    async def birthday_slash_remove(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.birthday_remove(ctx)

    @birthday_slash.command(
        name="config",
        description="Mở bảng cấu hình Hệ thống Sinh nhật (Components V2) cho Owner Server.",
    )
    @is_guild_owner()
    async def birthday_slash_config(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.birthday_config(ctx)

    @hybrid(
        name="birthday-set",
        aliases=["bdset", "setbirthday", "sinhnhat"],
        with_app_command=False,
    )
    async def birthday_set(
        self,
        ctx: commands.Context[Any],
        day: int,
        month: int,
        year: int | None = None,
    ) -> None:
        """Đăng ký hoặc cập nhật ngày sinh nhật của bạn trong máy chủ."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        cfg = config.birthday
        local_now = self.clock().astimezone(resolve_timezone(cfg.timezone))

        valid_day, valid_month, valid_year = validate_birthday_date(
            day, month, year, current_year=local_now.year
        )
        existing = await self.bot.db.user_birthday(guild.id, author.id)
        record = UserBirthday(
            guild_id=guild.id,
            id=author.id,
            day=valid_day,
            month=valid_month,
            year=valid_year,
            last_celebrated_year=(
                existing.last_celebrated_year if existing is not None else None
            ),
            active_birthday_role_until=(
                existing.active_birthday_role_until if existing is not None else None
            ),
        )
        await self.bot.db.save_user_birthday(record)

        countdown = self._format_countdown(
            valid_day,
            valid_month,
            local_now=local_now,
            announce_hour=cfg.announce_hour,
            lang=lang,
        )
        embed = EmbedFactory.build(
            t(lang, "birthday.set_title"),
            t(
                lang,
                "birthday.set_body",
                user=author.mention,
                date=format_birthday_date(valid_day, valid_month, valid_year),
                zodiac=zodiac_sign(valid_day, valid_month, lang=lang),
                countdown=countdown,
                perks=self._format_perks(cfg, lang),
            ),
            Tone.LOVE,
            lang=lang,
        )
        avatar = getattr(author, "display_avatar", None)
        if avatar is not None and getattr(avatar, "url", None):
            embed.set_thumbnail(url=avatar.url)
        await api("Lưu ngày sinh nhật", ctx.send(embed=embed))

    @hybrid(name="birthday", aliases=["bd", "checkbd"], with_app_command=False)
    async def birthday_info(
        self,
        ctx: commands.Context[Any],
        user: discord.Member | None = None,
    ) -> None:
        """Xem ngày sinh nhật, cung hoàng đạo và đếm ngược sinh nhật."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        target = user or author
        if target.bot:
            raise Problem.from_key("birthday.err.bot_target")

        config = await self.bot.db.config(guild.id)
        lang = config.language
        cfg = config.birthday
        record = await self.bot.db.user_birthday(guild.id, target.id)
        if record is None:
            body = (
                t(lang, "birthday.view_missing_self")
                if target.id == author.id
                else t(lang, "birthday.view_missing_other", user=target.mention)
            )
            await respond(
                ctx,
                t(lang, "birthday.view_title"),
                body,
                Tone.WARN,
                lang=lang,
            )
            return

        local_now = self.clock().astimezone(resolve_timezone(cfg.timezone))
        age_line = (
            t(
                lang,
                "birthday.view_age_line",
                age=current_age(
                    record.day, record.month, record.year, local_now.date()
                ),
            )
            if record.year is not None
            else ""
        )
        countdown = self._format_countdown(
            record.day,
            record.month,
            local_now=local_now,
            announce_hour=cfg.announce_hour,
            lang=lang,
        )
        embed = EmbedFactory.build(
            t(lang, "birthday.view_title"),
            t(
                lang,
                "birthday.view_body",
                user=target.mention,
                date=format_birthday_date(record.day, record.month, record.year),
                zodiac=zodiac_sign(record.day, record.month, lang=lang),
                age_line=age_line,
                countdown=countdown,
            ),
            Tone.LOVE,
            lang=lang,
        )
        avatar = getattr(target, "display_avatar", None)
        if avatar is not None and getattr(avatar, "url", None):
            embed.set_thumbnail(url=avatar.url)
        await api("Hiển thị thông tin sinh nhật", ctx.send(embed=embed))

    @hybrid(
        name="birthday-list",
        aliases=["bdlist", "upcomingbd"],
        with_app_command=False,
    )
    async def birthday_list(self, ctx: commands.Context[Any]) -> None:
        """Xem danh sách 10 sinh nhật sắp tới gần nhất trong máy chủ."""
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        cfg = config.birthday
        records = await self.bot.db.list_guild_birthdays(guild.id)
        title = t(lang, "birthday.list_title", guild=guild.name)
        if not records:
            await respond(
                ctx,
                title,
                t(lang, "birthday.list_empty"),
                Tone.BRAND,
                lang=lang,
            )
            return

        local_now = self.clock().astimezone(resolve_timezone(cfg.timezone))
        ranked: list[tuple[int, int, int, int, UserBirthday, int, bool]] = []
        for rec in records:
            _, next_ts, days_until, is_today = next_birthday_info(
                rec.day,
                rec.month,
                now=local_now,
                announce_hour=cfg.announce_hour,
            )
            ranked.append(
                (days_until, rec.month, rec.day, rec.user_id, rec, next_ts, is_today)
            )
        ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        top = ranked[:UPCOMING_LIST_LIMIT]

        lines: list[str] = []
        for idx, (_, _, _, _, rec, next_ts, is_today) in enumerate(top, start=1):
            row_key = "birthday.list_row_today" if is_today else "birthday.list_row"
            lines.append(
                t(
                    lang,
                    row_key,
                    index=idx,
                    user_id=rec.user_id,
                    date=format_birthday_date(rec.day, rec.month),
                    ts=next_ts,
                )
            )
        body = "\n".join(lines) + t(
            lang, "birthday.list_footer", shown=len(top), total=len(records)
        )
        await respond(ctx, title, body, Tone.LOVE, lang=lang)

    @hybrid(
        name="birthday-remove",
        aliases=["bdremove", "delbd"],
        with_app_command=False,
    )
    async def birthday_remove(self, ctx: commands.Context[Any]) -> None:
        """Xóa ngày sinh nhật đã lưu và gỡ Role Sinh nhật nếu đang có."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        deleted = await self.bot.db.delete_user_birthday(guild.id, author.id)
        if not deleted:
            await respond(
                ctx,
                t(lang, "birthday.remove_title"),
                t(lang, "birthday.remove_missing"),
                Tone.WARN,
                lang=lang,
            )
            return

        role_note = ""
        role_id = config.birthday.birthday_role_id
        if role_id:
            role = guild.get_role(role_id)
            if role is not None and role in author.roles:
                try:
                    await author.remove_roles(
                        role,
                        reason="Moonys BOT • Thành viên tự xóa ngày sinh nhật",
                    )
                    role_note = t(lang, "birthday.remove_role_note", role=role.mention)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    log.warning(
                        "Không thể gỡ Role Sinh nhật khi %s xóa sinh nhật tại server %s: %s",
                        author.id,
                        guild.id,
                        exc,
                    )

        await respond(
            ctx,
            t(lang, "birthday.remove_title"),
            t(
                lang,
                "birthday.remove_body",
                guild=guild.name,
                role_note=role_note,
            ),
            Tone.SUCCESS,
            lang=lang,
        )

    @hybrid(
        name="birthday-config",
        aliases=["bdconfig", "cfgbirthday"],
        with_app_command=False,
    )
    @is_guild_owner()
    async def birthday_config(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng cấu hình Hệ thống Sinh nhật (Components V2) cho Owner Server."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if ctx.interaction is not None:
            await api(
                "Mở bảng cấu hình Sinh nhật",
                ctx.interaction.response.defer(ephemeral=True, thinking=True),
            )
            config = await self.bot.db.config(guild.id)
            view = BirthdayConfigView(self.bot, guild, ctx.author.id, config)
            sent_slash = await api(
                "Hiển thị bảng cấu hình Sinh nhật",
                ctx.interaction.edit_original_response(view=view),
            )
            view.message = sent_slash
            return

        config = await self.bot.db.config(guild.id)
        view = BirthdayConfigView(self.bot, guild, ctx.author.id, config)
        sent_prefix = await api(
            "Hiển thị bảng cấu hình Sinh nhật",
            ctx.send(view=view),
        )
        view.message = sent_prefix


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Birthday(bot))
