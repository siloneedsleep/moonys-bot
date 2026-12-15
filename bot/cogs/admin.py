from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.giveaway import validate_image_url
from bot.database.adapter import Transaction
from bot.database.models import (
    DEFAULT_BOT_BAN_REASON,
    DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID,
    DEFAULT_BOT_LOCK_REASON,
    REDEEM_CODE_RE,
    BotBanScope,
    BotSettings,
    RedeemCode,
    UserBotBan,
    UserEconomy,
    UserLevelData,
    normalize_redeem_code,
)
from bot.economy.config import total_xp_for_level, xp_needed_for_level
from bot.economy.engine import checked_amount, is_infinite_keyword, set_wallet_cash
from bot.services.accounts import accounts, card
from bot.services.ledger import MAX_ADMIN_AMOUNT
from bot.ui.embed_builder_v2 import EmbedBuilderView
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    user_avatar_url,
)
from bot.ui.views import RulesAgreeButton
from bot.utils.ban_guard import (
    format_ban_expiry,
    format_ban_scope_label,
    parse_ban_duration_seconds,
)
from bot.utils.checks import (
    MoonCog,
    check_bot_admin,
    guild_of,
    hybrid,
    is_bot_admin,
    is_bot_owner,
    is_guild_owner,
    is_owner_equivalent,
    require_bot_owner,
    require_guild_owner,
)
from bot.utils.discord_io import (
    Problem,
    RankDenied,
    acknowledge,
    api,
    attempt,
    log_event,
    respond,
)
from bot.utils.embed_factory import Tone
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import (
    SUPPORTED_LANGUAGES,
    guild_lang,
    next_lang,
    normalize_lang,
    t,
)
from bot.utils.mention_helper import resolve_guild_mentions
from bot.utils.time_parser import parse_duration

if TYPE_CHECKING:
    from bot.main import Moonys

LANG_CHOICES = [
    app_commands.Choice(name="🇻🇳 Tiếng Việt (vi)", value="vi"),
    app_commands.Choice(name="🇬🇧 English (en)", value="en"),
]
MESSAGE_LINK_RE = re.compile(
    r"^https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)/?(?:\?.*)?$",
    re.IGNORECASE,
)
MASS_PING_RE = re.compile(r"(?<![\w<])@(?:everyone|here)\b", re.IGNORECASE)
ROLE_MENTION_ID_RE = re.compile(r"<@&(\d+)>")

_LOCK_TARGETS = frozenset({"bot", "web", "all"})
_LOCK_MODE_ON = frozenset({"on", "lock", "bật", "bat", "khóa", "khoa"})
_LOCK_MODE_OFF = frozenset({"off", "unlock", "mở", "mo", "tắt", "tat", "open"})
_LOCK_MODE_TOGGLE = frozenset({"toggle", "đảo", "dao"})


def _normalize_lock_mode(token: str) -> Literal["on", "off", "toggle"] | None:
    low = token.strip().lower()
    if low in _LOCK_MODE_ON:
        return "on"
    if low in _LOCK_MODE_OFF:
        return "off"
    if low in _LOCK_MODE_TOGGLE:
        return "toggle"
    return None


def parse_lock_invocation(
    target: str | None = None,
    mode: str | None = None,
    reason: str | None = None,
) -> tuple[Literal["bot", "web", "all"], Literal["on", "off", "toggle"], str | None]:
    raw_target = (target or "").strip()
    raw_mode = (mode or "").strip()
    raw_reason = (reason or "").strip()

    resolved_target: Literal["bot", "web", "all"] = "bot"
    resolved_mode: Literal["on", "off", "toggle"] = "toggle"
    reason_parts: list[str] = []

    if not raw_target:
        if raw_mode:
            parsed_mode = _normalize_lock_mode(raw_mode)
            if parsed_mode is not None:
                resolved_mode = parsed_mode
            else:
                reason_parts.append(raw_mode)
        if raw_reason:
            reason_parts.append(raw_reason)
    else:
        low_target = raw_target.lower()
        if low_target in _LOCK_TARGETS:
            resolved_target = cast(Literal["bot", "web", "all"], low_target)
            if raw_mode:
                parsed_mode = _normalize_lock_mode(raw_mode)
                if parsed_mode is not None:
                    resolved_mode = parsed_mode
                else:
                    reason_parts.append(raw_mode)
            if raw_reason:
                reason_parts.append(raw_reason)
        else:
            parsed_target_as_mode = _normalize_lock_mode(raw_target)
            if parsed_target_as_mode is not None:
                resolved_mode = parsed_target_as_mode
                if raw_mode:
                    reason_parts.append(raw_mode)
                if raw_reason:
                    reason_parts.append(raw_reason)
            else:
                reason_parts.append(raw_target)
                if raw_mode:
                    reason_parts.append(raw_mode)
                if raw_reason:
                    reason_parts.append(raw_reason)

    combined_reason = " ".join(part for part in reason_parts if part).strip()[:500] or None
    if combined_reason is not None and resolved_mode != "off":
        resolved_mode = "on"
    return resolved_target, resolved_mode, combined_reason


def typing_delay(text: str) -> float:
    return min(max(len(text) * 0.04, 0.8), 3.5)


_resolve_mentions = resolve_guild_mentions


def _needs_mention_everyone(
    guild: discord.Guild,
    text: str,
    ping_role: discord.Role | None = None,
) -> bool:
    if MASS_PING_RE.search(text):
        return True
    if ping_role is not None and (ping_role.is_default() or not ping_role.mentionable):
        return True
    for match in ROLE_MENTION_ID_RE.finditer(text):
        role = guild.get_role(int(match.group(1)))
        if role is not None and not role.mentionable:
            return True
    return False


def parse_reply_target(raw: str) -> tuple[int | None, int | None, int]:
    cleaned = raw.strip()
    if cleaned.isdigit():
        return None, None, int(cleaned)
    match = MESSAGE_LINK_RE.fullmatch(cleaned)
    if match:
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    raise Problem.from_key("say.err.reply_id")


def admin_group(callback: Callable[..., Any]) -> commands.HybridGroup[Any, ..., Any]:
    return commands.hybrid_group(name="admin", invoke_without_command=True)(callback)


def subcommand(
    group: commands.HybridGroup[Any, ..., Any], name: str, **kwargs: Any
) -> Callable[..., commands.HybridCommand[Any, ..., Any]]:
    return group.command(name=name, **kwargs)


def _format_code_rewards(mooncoin: int, xp: int, snowflakes: int) -> str:
    parts: list[str] = []
    if mooncoin > 0:
        parts.append(f"🪙 **{mooncoin:,} MoonCoin**")
    if xp > 0:
        parts.append(f"✨ **{xp:,} EXP**")
    if snowflakes > 0:
        parts.append(f"❄️ **{snowflakes:,} Bông Tuyết**")
    return " · ".join(parts) or "—"


class Admin(MoonCog):
    @admin_group
    @app_commands.guild_only()
    @is_bot_admin()
    async def admin(self, ctx: commands.Context) -> None:
        """Quản trị hồ sơ MoonCoin và danh sách Bot Admin."""
        await card(ctx, "owo.admin", " · ".join(cmd.name for cmd in self.admin.commands if cmd.name not in {"add", "remove", "list"}))

    async def audit(self, ctx: commands.Context, body: str) -> None:
        guild = guild_of(ctx)
        cfg = await self.bot.db.config(guild.id)
        channel = guild.get_channel(cfg.security_log_channel_id)
        if isinstance(channel, discord.TextChannel):
            view = ComponentV2Factory.build_card(title=t(cfg.language, "owo.admin"), sections=[body])
            await attempt("Ghi nhật ký quản trị", channel.send(view=view, allowed_mentions=discord.AllowedMentions.none()))

    async def manage_admins(self, ctx: commands.Context, action: str, user: discord.Member | None) -> None:
        await require_bot_owner(self.bot, ctx.author, ctx.guild)
        if user is not None and user.bot:
            raise Problem.from_key("economy.err.human_member")

        async def change(tx: Transaction) -> list[int]:
            settings = await tx.get(BotSettings, 0)
            ids = set(settings.bot_admin_ids)
            if user is not None:
                if action == "add":
                    ids.add(user.id)
                else:
                    ids.discard(user.id)
                settings.bot_admin_ids = sorted(ids)
                await tx.put(settings)
            return sorted(ids)

        ids = await self.bot.db.mutate(0, (0,), change)
        if user is not None:
            await self.audit(ctx, f"{ctx.author.mention} · {action} · {user.mention}")
        await card(ctx, "owo.admin", ", ".join(f"<@{uid}>" for uid in ids) or "∅")

    async def edit_profile(self, ctx: commands.Context, user: discord.Member, field: str, op: str, raw: str) -> None:
        if not await check_bot_admin(self.bot, ctx.author, ctx.guild):
            raise RankDenied("Bot Admin")
        if user.bot:
            raise Problem.from_key("economy.err.human_member")
        guild = guild_of(ctx)
        caller_is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        target_is_owner = await is_owner_equivalent(self.bot, guild, user)

        if field in ("xp", "level") and is_infinite_keyword(raw):
            if op == "remove":
                raise Problem("⛔ Không thể trừ `inf`. Hãy dùng `set <số>` để tắt EXP Vô Cực.")
            if not caller_is_owner:
                raise Problem("⛔ Chỉ **Owner BOT** và **Owner Server** mới được kích hoạt EXP Vô Cực (`∞`).")
            if not target_is_owner:
                raise Problem("⛔ Chế độ **EXP Vô Cực (`∞`)** chỉ dành riêng cho **Owner BOT** và **Owner Server**.")

            async def set_inf_xp(tx: Transaction) -> str:
                acc = await tx.get(UserEconomy, guild.id, user.id)
                lvl_doc = await tx.get(UserLevelData, guild.id, user.id)
                acc.infinite_exp = True
                lvl_doc.infinite_exp = True
                await tx.put(acc)
                await tx.put(lvl_doc)
                return f"{ctx.author.mention} · {user.mention} · {field} → ∞ (EXP Vô Cực)"

            inf_res = await self.bot.db.mutate(guild.id, (user.id,), set_inf_xp)
            await self.audit(ctx, inf_res)
            await card(ctx, "owo.admin", inf_res)
            return

        if not caller_is_owner and field in ("xp", "level"):
            if target_is_owner:
                raise Problem("⛔ Bạn không thể chỉnh sửa EXP/Level của **Owner BOT / Owner Server**.")
            lvl_check = await self.bot.db.get(UserLevelData, guild.id, user.id)
            acc_check = await self.bot.db.get(UserEconomy, guild.id, user.id)
            if lvl_check.infinite_exp or acc_check.infinite_exp:
                raise Problem("⛔ Bạn không thể chỉnh sửa tài khoản đang ở chế độ **EXP Vô Cực (`∞`)**.")

        maximum = 10_000 if field == "level" else MAX_ADMIN_AMOUNT
        amount = checked_amount(raw, maximum, zero=field != "level")

        async def sync_finite_level(tx: Transaction) -> None:
            lvl_doc = await tx.get(UserLevelData, guild.id, user.id)
            if lvl_doc.infinite_exp:
                lvl_doc.infinite_exp = False
                await tx.put(lvl_doc)

        if field in ("xp", "level"):
            await self.bot.db.mutate(guild.id, (user.id,), sync_finite_level)

        def change(account: UserEconomy) -> str:
            if field in ("xp", "level"):
                account.infinite_exp = False
            if field == "xp":
                before = total_xp_for_level(account.level) + account.xp
                target_total = {
                    "set": amount,
                    "add": min(maximum, before + amount),
                    "remove": max(0, before - amount),
                }[op]
                lvl = 1
                rem = target_total
                while rem >= xp_needed_for_level(lvl):
                    rem -= xp_needed_for_level(lvl)
                    lvl += 1
                account.level = lvl
                account.xp = rem
                value = target_total
            elif field == "level":
                before = account.level
                value = max(1, amount)
                account.level = value
                account.xp = 0
            elif field in ("balance", "wallet"):
                before = account.wallet
                value = {
                    "set": amount,
                    "add": min(maximum, before + amount),
                    "remove": max(0, before - amount),
                }[op]
                set_wallet_cash(account, value)
            elif field == "streak":
                before = account.daily_streak
                value = {
                    "set": amount,
                    "add": min(maximum, before + amount),
                    "remove": max(0, before - amount),
                }[op]
                account.daily_streak = account.streak = value
            else:
                before = getattr(account, field)
                value = {
                    "set": amount,
                    "add": min(maximum, before + amount),
                    "remove": max(0, before - amount),
                }[op]
                setattr(account, field, value)
            return f"{ctx.author.mention} · {user.mention} · {field} {before:,} → {value:,}"

        result = await accounts(self.bot.db, guild_of(ctx).id, (user.id,), change)
        await self.audit(ctx, result)
        await card(ctx, "owo.admin", result)

    @subcommand(admin, "add")
    @is_bot_owner()
    async def admins_add(self, ctx: commands.Context, user: discord.Member) -> None:
        await self.manage_admins(ctx, "add", user)

    @subcommand(admin, "remove")
    @is_bot_owner()
    async def admins_remove(self, ctx: commands.Context, user: discord.Member) -> None:
        await self.manage_admins(ctx, "remove", user)

    @subcommand(admin, "list")
    @is_bot_owner()
    async def admins_list(self, ctx: commands.Context) -> None:
        await self.manage_admins(ctx, "list", None)

    @subcommand(admin, "add-money")
    @is_bot_admin()
    async def add_money(self, ctx: commands.Context, user: discord.Member, amount: str, account: Literal["wallet", "bank"] = "wallet") -> None:
        await self.edit_profile(ctx, user, ("balance" if account == "wallet" else "bank"), "add", amount)

    @subcommand(admin, "set-money")
    @is_bot_admin()
    async def set_money(self, ctx: commands.Context, user: discord.Member, amount: str, account: Literal["wallet", "bank"] = "wallet") -> None:
        await self.edit_profile(ctx, user, ("balance" if account == "wallet" else "bank"), "set", amount)

    @subcommand(admin, "remove-money")
    @is_bot_admin()
    async def remove_money(self, ctx: commands.Context, user: discord.Member, amount: str, account: Literal["wallet", "bank"] = "wallet") -> None:
        await self.edit_profile(ctx, user, ("balance" if account == "wallet" else "bank"), "remove", amount)

    @subcommand(admin, "set-exp")
    @is_bot_admin()
    async def set_exp(self, ctx: commands.Context, user: discord.Member, action: Literal["set", "add", "remove"], amount: str) -> None:
        await self.edit_profile(ctx, user, "xp", action, amount)

    @subcommand(admin, "set-level")
    @is_bot_admin()
    async def set_level(self, ctx: commands.Context, user: discord.Member, level: str) -> None:
        await self.edit_profile(ctx, user, "level", "set", level)

    @subcommand(admin, "set-streak")
    @is_bot_admin()
    async def set_streak(self, ctx: commands.Context, user: discord.Member, days: str) -> None:
        await self.edit_profile(ctx, user, "streak", "set", days)

    @subcommand(admin, "addcode")
    @is_bot_admin()
    @app_commands.describe(
        code="Mã giftcode (3-32 ký tự chữ, số, -, _; tự động IN HOA)",
        mooncoin="Số MoonCoin thưởng (>= 0)",
        max_uses="Tổng số lượt nhập tối đa toàn server (0 = ∞ Không giới hạn, hoặc số lượt bất kỳ >= 1)",
        xp="Số EXP thưởng thêm (>= 0, tùy chọn)",
        snowflakes="Số Bông Tuyết thưởng thêm (>= 0, tùy chọn)",
        duration="Thời hạn sử dụng (vd: 30m, 12h, 7d; bỏ trống = vĩnh viễn)",
        note="Ghi chú / tên sự kiện hiển thị khi nhập mã (tùy chọn)",
    )
    async def addcode(
        self,
        ctx: commands.Context[Any],
        code: str,
        mooncoin: int = 0,
        max_uses: int = 1,
        xp: int = 0,
        snowflakes: int = 0,
        duration: str | None = None,
        *,
        note: str | None = None,
    ) -> None:
        """Tạo mã giftcode thưởng MoonCoin, EXP hoặc Bông Tuyết."""
        guild = guild_of(ctx)
        if not await check_bot_admin(self.bot, ctx.author, guild):
            raise RankDenied("Bot Admin")
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None

        async def _warn(key: str, **fmt: Any) -> None:
            view = ComponentV2Factory.build_card(
                title=t(lang, "admin.code.title"),
                emoji="⚠️",
                sections=[t(lang, key, **fmt)],
                accent_color=V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Cảnh báo tạo giftcode",
            )

        norm_code = normalize_redeem_code(code)
        if not REDEEM_CODE_RE.fullmatch(norm_code):
            await _warn("admin.code.err_format")
            return
        if (
            mooncoin < 0
            or xp < 0
            or snowflakes < 0
            or mooncoin > MAX_ADMIN_AMOUNT
            or xp > 10_000_000
            or snowflakes > 10_000_000
        ):
            await _warn("admin.code.err_reward_range")
            return
        if mooncoin == 0 and xp == 0 and snowflakes == 0:
            await _warn("admin.code.err_no_reward")
            return
        if max_uses < 0:
            await _warn("admin.code.err_max_uses")
            return

        now = float(self.bot.ledger.clock() if hasattr(self.bot, "ledger") else time.time())
        expires_at: float | None = None
        if duration is not None and duration.strip():
            dur_token = duration.strip().lower()
            if dur_token not in {"none", "0", "permanent", "vinhvien"}:
                try:
                    seconds = parse_duration(
                        duration, min_seconds=60, max_seconds=365 * 86400
                    )
                except (Problem, ValueError, OverflowError):
                    await _warn("admin.code.err_duration")
                    return
                expires_at = now + seconds

        record = RedeemCode(
            guild_id=guild.id,
            code=norm_code,
            mooncoin=mooncoin,
            xp=xp,
            snowflakes=snowflakes,
            max_uses=max_uses,
            expires_at=expires_at,
            note=note,
            created_by=ctx.author.id,
            created_at=now,
            active=True,
        )
        try:
            saved = await self.bot.db.create_redeem_code(record)
        except ValueError:
            await _warn("admin.code.err_duplicate", code=norm_code)
            return

        rewards_text = _format_code_rewards(saved.mooncoin, saved.xp, saved.snowflakes)
        expiry_text = (
            f"<t:{int(saved.expires_at)}:F> (<t:{int(saved.expires_at)}:R>)"
            if saved.expires_at is not None
            else t(lang, "admin.code.permanent")
        )
        note_line = (
            f"\n📝 **{t(lang, 'admin.code.note_label')}:** {discord.utils.escape_mentions(saved.note)}"
            if saved.note
            else ""
        )
        max_uses_text = (
            f"`{t(lang, 'admin.code.unlimited_uses')}`"
            if saved.max_uses <= 0
            else t(lang, "admin.code.finite_uses", max_uses=saved.max_uses)
        )
        body = t(
            lang,
            "admin.code.created_body",
            code=saved.code,
            rewards=rewards_text,
            max_uses_text=max_uses_text,
            expiry=expiry_text,
            note_line=note_line,
        )
        ok_view = ComponentV2Factory.build_card(
            title=t(lang, "admin.code.created_title"),
            emoji="🎟️",
            sections=[body],
            accent_color=V2Palette.SUCCESS,
            brand=guild.name,
            lang=lang,
        )
        audit_uses = "∞ Không giới hạn" if saved.max_uses <= 0 else f"{saved.max_uses:,}"
        await self.audit(
            ctx,
            f"🎟️ {ctx.author.mention} tạo giftcode `{saved.code}` · {rewards_text} · Tối đa `{audit_uses}` lượt · Hạn: {expiry_text}",
        )
        await ComponentV2Factory.send_v2(
            ctx,
            ok_view,
            private=is_slash,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi kết quả tạo giftcode",
        )

    @subcommand(admin, "delcode")
    @is_bot_admin()
    @app_commands.describe(code="Mã giftcode cần vô hiệu hóa / xóa")
    async def delcode(self, ctx: commands.Context[Any], code: str) -> None:
        """Vô hiệu hóa / xóa một mã giftcode đang hoạt động."""
        guild = guild_of(ctx)
        if not await check_bot_admin(self.bot, ctx.author, guild):
            raise RankDenied("Bot Admin")
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None
        norm_code = normalize_redeem_code(code)
        removed = await self.bot.db.deactivate_redeem_code(guild.id, norm_code)
        if removed is None:
            warn_view = ComponentV2Factory.build_card(
                title=t(lang, "admin.code.title"),
                emoji="⚠️",
                sections=[t(lang, "admin.code.err_not_found", code=norm_code or code)],
                accent_color=V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                warn_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Báo không tìm thấy giftcode cần xóa",
            )
            return
        usage_text = (
            f"{removed.used_count:,}/∞"
            if removed.max_uses <= 0
            else f"{removed.used_count:,}/{removed.max_uses:,}"
        )
        await self.audit(
            ctx,
            f"🗑️ {ctx.author.mention} đã vô hiệu hóa giftcode `{removed.code}` (đã dùng `{usage_text}`).",
        )
        done_view = ComponentV2Factory.build_card(
            title=t(lang, "admin.code.deleted_title"),
            emoji="🗑️",
            sections=[
                t(
                    lang,
                    "admin.code.deleted_body",
                    code=removed.code,
                    usage_text=usage_text,
                )
            ],
            accent_color=V2Palette.SUCCESS,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            done_view,
            private=is_slash,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi xác nhận xóa giftcode",
        )

    @subcommand(admin, "listcodes")
    @is_bot_admin()
    async def listcodes(self, ctx: commands.Context[Any]) -> None:
        """Xem danh sách giftcode đang hoạt động trong máy chủ."""
        guild = guild_of(ctx)
        if not await check_bot_admin(self.bot, ctx.author, guild):
            raise RankDenied("Bot Admin")
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None
        codes = await self.bot.db.list_redeem_codes(guild.id, active_only=True)
        now = float(self.bot.ledger.clock() if hasattr(self.bot, "ledger") else time.time())
        if not codes:
            empty_view = ComponentV2Factory.build_card(
                title=t(lang, "admin.code.list_title"),
                emoji="🎟️",
                sections=[t(lang, "admin.code.list_empty")],
                accent_color=V2Palette.BRAND,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                empty_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Gửi danh sách giftcode trống",
            )
            return

        lines: list[str] = []
        for item in codes[:20]:
            rewards = _format_code_rewards(item.mooncoin, item.xp, item.snowflakes)
            if item.max_uses <= 0:
                usage_summary = f"`{item.used_count:,}/∞` (`{t(lang, 'admin.code.unlimited_uses')}`)"
            else:
                remaining = max(0, item.max_uses - item.used_count)
                usage_summary = f"`{item.used_count:,}/{item.max_uses:,}` (còn `{remaining:,}`)"
            if item.expires_at is None:
                exp_label = t(lang, "admin.code.permanent")
            elif now >= item.expires_at:
                exp_label = t(lang, "admin.code.status_expired")
            else:
                exp_label = f"<t:{int(item.expires_at)}:R>"
            note_suffix = f" — *{discord.utils.escape_mentions(item.note)}*" if item.note else ""
            lines.append(
                f"• `{item.code}` · {rewards} · {usage_summary} · {exp_label}{note_suffix}"
            )
        list_view = ComponentV2Factory.build_card(
            title=t(lang, "admin.code.list_title"),
            emoji="🎟️",
            subtitle=t(lang, "admin.code.list_subtitle", count=len(codes)),
            sections=["\n".join(lines)],
            accent_color=V2Palette.BRAND,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            list_view,
            private=is_slash,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi danh sách giftcode",
        )


    async def _apply_language(
        self,
        target: commands.Context[Any] | discord.Interaction,
        lang: str | None,
    ) -> None:
        guild = guild_of(target)
        actor = (
            target.user if isinstance(target, discord.Interaction) else target.author
        )
        await require_guild_owner(self.bot, guild, actor)
        config = await self.bot.db.config(guild.id)
        if lang is not None:
            cleaned = lang.strip().lower()
            if cleaned not in SUPPORTED_LANGUAGES:
                raise Problem.from_key("lang.err.invalid")
            chosen = normalize_lang(cleaned)
        else:
            chosen = next_lang(config.language)
        await self.bot.db.configure(guild.id, language=chosen)
        await respond(
            target,
            t(chosen, "lang.title"),
            t(
                chosen,
                "lang.updated",
                language=t(chosen, f"lang.name.{chosen}"),
                code=chosen,
            ),
            Tone.SUCCESS,
            lang=chosen,
        )

    @hybrid(name="language", aliases=["lang"])
    @is_guild_owner()
    @app_commands.choices(lang=LANG_CHOICES)
    @app_commands.describe(
        lang="Chọn vi (Tiếng Việt) hoặc en (English); bỏ trống để đảo ngôn ngữ"
    )
    async def language(
        self,
        ctx: commands.Context[Any],
        lang: str | None = None,
    ) -> None:
        """Chuyển đổi ngôn ngữ server giữa Tiếng Việt (vi) và English (en)."""
        await self._apply_language(ctx, lang)

    async def _simulate_typing(
        self,
        channel: discord.TextChannel | discord.Thread,
        text: str,
    ) -> None:
        delay = typing_delay(text)
        try:
            async with channel.typing():
                await asyncio.sleep(delay)
        except discord.HTTPException:
            await asyncio.sleep(delay)

    async def _deliver_human_say(
        self,
        guild: discord.Guild,
        target_channel: discord.TextChannel | discord.Thread,
        content: str,
        *,
        lang: str,
        use_embed: bool = False,
        title: str | None = None,
        reply_msg: discord.Message | None = None,
        reply_id: int | None = None,
        mention_reply: bool = True,
        ping_prefix: str = "",
        files: list[discord.File] | None = None,
    ) -> discord.Message:
        me = guild.me
        if me is not None:
            perms = target_channel.permissions_for(me)
            can_send = (
                perms.send_messages_in_threads
                if isinstance(target_channel, discord.Thread)
                else perms.send_messages
            )
            if not (perms.view_channel and can_send):
                raise Problem.from_key(
                    "say.err.no_permission", channel=target_channel.mention
                )

        target_msg = reply_msg
        if target_msg is None and reply_id is not None:
            target_msg = await api(
                "Tải tin nhắn cần trả lời",
                target_channel.fetch_message(reply_id),
            )

        content = resolve_emoji_shortcodes(content, guild, bot=self.bot)
        if title:
            title = resolve_emoji_shortcodes(title, guild, bot=self.bot)

        send_kwargs: dict[str, Any] = {
            "allowed_mentions": discord.AllowedMentions(
                everyone=True,
                users=True,
                roles=True,
                replied_user=mention_reply,
            ),
        }
        if use_embed:
            embed_title = title.strip()[:256] if title and title.strip() else guild.name
            thumb_url = guild_icon_url(guild) or user_avatar_url(self.bot.user)
            say_card = ComponentV2Factory.build_card(
                title=embed_title,
                sections=[content] if content else [],
                thumbnail_url=thumb_url,
                outside_text=ping_prefix or None,
                accent_color=V2Palette.BRAND,
                footer_text="",
                brand=guild.name,
                lang=lang,
            )
            send_kwargs["view"] = say_card
        else:
            combined = f"{ping_prefix} {content}".strip() if ping_prefix else content
            if combined:
                send_kwargs["content"] = combined

        if files:
            send_kwargs["files"] = files

        await self._simulate_typing(target_channel, content or ping_prefix)

        if target_msg is not None:
            return await api(
                "Trả lời tin nhắn dưới danh nghĩa bot",
                target_msg.reply(mention_author=mention_reply, **send_kwargs),
            )
        return await api(
            "Gửi tin nhắn dưới danh nghĩa bot",
            target_channel.send(**send_kwargs),
        )

    @app_commands.command(
        name="say",
        description="Gửi tin nhắn tự nhiên như người thật (gõ phím, ping, reply, ảnh/GIF) dưới danh nghĩa bot.",
    )
    @app_commands.guild_only()
    @is_guild_owner()
    @app_commands.describe(
        message="Nội dung tin nhắn (hỗ trợ \\n để xuống dòng và tự nhận @tên/@role)",
        channel="Kênh đích để gửi (mặc định là kênh hiện tại)",
        ping_user="Chọn thành viên muốn ping ở đầu tin nhắn (tùy chọn)",
        ping_role="Chọn vai trò muốn ping ở đầu tin nhắn (tùy chọn)",
        reply_to="ID hoặc link tin nhắn cần trả lời trực tiếp (tùy chọn)",
        mention_reply="Nhắc tên người được trả lời khi reply (mặc định: Có)",
        attachment="Ảnh, meme, video hoặc GIF gửi kèm (tùy chọn)",
        use_embed="Bọc nội dung trong khung Embed (mặc định: Không)",
        title="Tiêu đề Embed tùy chọn (chỉ dùng khi bật use_embed)",
    )
    async def say(
        self,
        interaction: discord.Interaction,
        message: str = "",
        channel: discord.TextChannel | None = None,
        ping_user: discord.Member | None = None,
        ping_role: discord.Role | None = None,
        reply_to: str | None = None,
        mention_reply: bool = True,
        attachment: discord.Attachment | None = None,
        use_embed: bool = False,
        title: str | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)

        raw_content = message.replace("\\n", "\n").strip()
        resolved_content = resolve_emoji_shortcodes(
            _resolve_mentions(guild, raw_content), guild, bot=self.bot
        )
        resolved_title = (
            resolve_emoji_shortcodes(title, guild, bot=self.bot) if title else title
        )

        prefix_pings: list[str] = []
        if ping_user is not None:
            prefix_pings.append(f"<@{ping_user.id}>")
        if ping_role is not None:
            prefix_pings.append(
                "@everyone" if ping_role.is_default() else f"<@&{ping_role.id}>"
            )
        ping_prefix = " ".join(prefix_pings)

        if not resolved_content and not ping_prefix and attachment is None:
            raise Problem.from_key("say.err.empty")
        combined_len = (
            len(resolved_content)
            if use_embed
            else len(f"{ping_prefix} {resolved_content}".strip())
        )
        limit = 4096 if use_embed else 2000
        if combined_len > limit:
            raise Problem.from_key("say.err.too_long", limit=limit)

        target_channel: Any = channel or interaction.channel
        reply_id: int | None = None
        if reply_to is not None and reply_to.strip():
            link_guild_id, link_channel_id, reply_id = parse_reply_target(reply_to)
            if link_guild_id is not None and link_guild_id != guild.id:
                raise Problem.from_key("say.err.reply_id")
            if link_channel_id is not None:
                if channel is not None and channel.id != link_channel_id:
                    raise Problem.from_key("say.err.reply_channel_mismatch")
                if channel is None:
                    resolved = guild.get_channel_or_thread(link_channel_id)
                    if isinstance(resolved, (discord.TextChannel, discord.Thread)):
                        target_channel = resolved

        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        if not interaction.response.is_done():
            await api(
                "Xác nhận lệnh /say",
                interaction.response.defer(ephemeral=True),
            )

        files: list[discord.File] = []
        if attachment is not None:
            files.append(await api("Tải tệp đính kèm cho /say", attachment.to_file()))

        await self._deliver_human_say(
            guild,
            target_channel,
            resolved_content,
            lang=lang,
            use_embed=use_embed,
            title=resolved_title,
            reply_id=reply_id,
            mention_reply=mention_reply,
            ping_prefix=ping_prefix,
            files=files or None,
        )

        full_text = f"{ping_prefix} {resolved_content}".strip()
        missing_mass_ping_perm = (
            _needs_mention_everyone(guild, full_text, ping_role)
            and guild.me is not None
            and not target_channel.permissions_for(guild.me).mention_everyone
        )
        if missing_mass_ping_perm:
            ack_text = (
                f"{t(lang, 'say.ephemeral_done')}\n"
                f"{t(lang, 'say.warn_mention_everyone')}"
            )
            await api(
                "Xác nhận đã gửi /say kèm lưu ý quyền ping",
                interaction.edit_original_response(content=ack_text),
            )
            return

        await api(
            "Xác nhận đã gửi /say",
            interaction.edit_original_response(content=t(lang, "say.ephemeral_done")),
        )
        await asyncio.sleep(2)
        await attempt(
            "Xóa thông báo tạm /say",
            interaction.delete_original_response(),
        )

    @commands.command(name="say", aliases=["botsay"])
    @commands.guild_only()
    @is_guild_owner()
    async def say_prefix(
        self, ctx: commands.Context[Any], *, message: str = ""
    ) -> None:
        """Gửi tin nhắn tự nhiên không để lại dấu vết lệnh dưới danh nghĩa Moonys BOT."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)

        content = resolve_emoji_shortcodes(
            _resolve_mentions(guild, message.replace("\\n", "\n").strip()),
            guild,
            bot=self.bot,
        )
        attachments = list(ctx.message.attachments)
        if not content and not attachments:
            raise Problem.from_key("say.err.empty")
        if len(content) > 2000:
            raise Problem.from_key("say.err.too_long", limit=2000)

        target_channel = ctx.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        # Download attachments before deleting the invoking command message so CDN URLs stay valid.
        files = [
            await api("Tải tệp đính kèm cho lệnh say", att.to_file())
            for att in attachments
        ]
        reply_msg: discord.Message | None = None
        reply_id: int | None = None
        ref = ctx.message.reference
        if ref is not None:
            if isinstance(ref.resolved, discord.Message):
                reply_msg = ref.resolved
            elif ref.message_id is not None:
                reply_id = ref.message_id

        await attempt("Xóa tin nhắn gọi lệnh say", ctx.message.delete())
        await self._deliver_human_say(
            guild,
            target_channel,
            content,
            lang=lang,
            use_embed=False,
            reply_msg=reply_msg,
            reply_id=reply_id,
            mention_reply=True,
            files=files or None,
        )

    @app_commands.command(
        name="rules",
        description="Đăng bảng Nội quy cộng đồng Moonys kèm avatar server và nút xác minh.",
    )
    @app_commands.guild_only()
    @is_guild_owner()
    @app_commands.describe(
        channel="Kênh đăng bảng Nội quy (mặc định là kênh hiện tại)",
        banner_url="URL ảnh banner lớn ở chân Embed (tùy chọn)",
        verify_role="Role tự động cấp khi thành viên bấm đồng ý Nội quy (tùy chọn)",
    )
    async def rules(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
        banner_url: str | None = None,
        verify_role: discord.Role | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        valid_banner = validate_image_url(banner_url)
        if verify_role is not None and (
            verify_role.is_default()
            or verify_role.managed
            or not verify_role.is_assignable()
        ):
            raise Problem.from_key("rules.err.invalid_role")

        await acknowledge(interaction, private=True)

        thumb_url = guild_icon_url(guild) or user_avatar_url(self.bot.user)
        action_rows: list[discord.ui.ActionRow[Any]] = (
            [discord.ui.ActionRow(RulesAgreeButton(verify_role.id, lang=lang))]
            if verify_role is not None
            else []
        )
        rules_card = ComponentV2Factory.build_card(
            title=resolve_emoji_shortcodes(
                t(lang, "rules.embed.title"), guild, bot=self.bot
            ),
            subtitle=resolve_emoji_shortcodes(
                f"**{t(lang, 'rules.embed.author', guild=guild.name.upper())}**",
                guild,
                bot=self.bot,
            ),
            sections=[
                resolve_emoji_shortcodes(
                    t(lang, "rules.embed.description"), guild, bot=self.bot
                )
            ],
            thumbnail_url=thumb_url,
            banner_url=valid_banner,
            action_rows=action_rows,
            accent_color=V2Palette.BRAND,
            footer_text=resolve_emoji_shortcodes(
                f"-# ✦ {t(lang, 'rules.embed.footer', guild=guild.name)}",
                guild,
                bot=self.bot,
            ),
            timeout=None,
            lang=lang,
        )
        sent = await api("Đăng bảng Nội quy", target_channel.send(view=rules_card))
        role_note = (
            t(lang, "rules.sent_role_note", role=verify_role.mention)
            if verify_role is not None
            else ""
        )
        await respond(
            interaction,
            t(lang, "rules.sent_title"),
            t(
                lang,
                "rules.sent_body",
                channel=target_channel.mention,
                url=sent.jump_url,
                role_note=role_note,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def handle_rules_agree(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        role_id: int,
    ) -> None:
        await acknowledge(interaction, private=True)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await api(
                "Tải thông tin thành viên", guild.fetch_member(interaction.user.id)
            )
        )
        role = guild.get_role(role_id)
        if (
            role is None
            or role.is_default()
            or role.managed
            or not role.is_assignable()
        ):
            raise Problem.from_key("rules.err.role_unavailable")

        if role in member.roles:
            await respond(
                interaction,
                t(lang, "rules.already_verified_title"),
                t(lang, "rules.already_verified_body", role=role.mention),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        await api(
            "Cấp role xác minh Nội quy",
            member.add_roles(role, reason="Thành viên đồng ý Nội quy cộng đồng"),
        )
        await respond(
            interaction,
            t(lang, "rules.verified_title"),
            t(lang, "rules.verified_body", role=role.mention),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @app_commands.command(
        name="embed",
        description="Mở trình thiết kế Embed tương tác Components V2 kèm xem trước trực tiếp.",
    )
    @app_commands.guild_only()
    @is_guild_owner()
    @app_commands.describe(
        channel="Kênh đích để đăng Embed sau khi hoàn tất (mặc định là kênh hiện tại)"
    )
    async def embed_builder(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)
        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        await api(
            "Mở trình thiết kế Embed",
            interaction.response.defer(ephemeral=True, thinking=True),
        )
        view = EmbedBuilderView(
            self.bot,
            guild,
            interaction.user.id,
            target_channel,
            lang=lang,
        )
        sent = await api(
            "Hiển thị trình thiết kế Embed",
            interaction.edit_original_response(view=view),
        )
        view.message = sent

    @hybrid(name="addrole")
    @is_guild_owner()
    @app_commands.describe(
        member="Thành viên cần cấp role",
        role="Role muốn cấp cho thành viên",
        reason="Lý do cấp role lưu trong Audit Log (tùy chọn)",
    )
    async def addrole(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
        role: discord.Role,
        *,
        reason: str | None = None,
    ) -> None:
        """Cấp một role cho thành viên trong server."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        config = await self.bot.db.config(guild.id)
        lang = config.language

        if role.is_default():
            raise Problem.from_key("addrole.err.everyone")
        if role.managed:
            raise Problem.from_key("addrole.err.managed")
        if not role.is_assignable():
            raise Problem.from_key("addrole.err.hierarchy", role=role.mention)

        await acknowledge(ctx, private=True)
        if role in member.roles:
            await respond(
                ctx,
                t(lang, "addrole.already_title"),
                t(
                    lang,
                    "addrole.already_body",
                    member=member.mention,
                    role=role.mention,
                ),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        clean_reason = (reason or "").strip()[:300]
        audit_reason = (
            f"Cấp bởi {ctx.author} ({ctx.author.id}): {clean_reason}"
            if clean_reason
            else f"Cấp bởi {ctx.author} ({ctx.author.id})"
        )[:512]
        await api(
            "Cấp role cho thành viên",
            member.add_roles(role, reason=audit_reason),
        )

        reason_line = (
            t(lang, "addrole.reason_line", reason=clean_reason) if clean_reason else ""
        )
        body = t(
            lang,
            "addrole.done_body",
            member=member.mention,
            role=role.mention,
            actor=ctx.author.mention,
            reason_line=reason_line,
        )
        if config.logs:
            await log_event(
                guild,
                config.logs,
                t(lang, "addrole.done_title"),
                body,
                Tone.BRAND,
                lang=lang,
            )
        await respond(
            ctx,
            t(lang, "addrole.done_title"),
            body,
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def _apply_lock(
        self,
        ctx: commands.Context[Any],
        *,
        target: str = "bot",
        mode: str | None = None,
        reason: str | None = None,
        notice_channel: discord.TextChannel | None = None,
        strict_target: bool = False,
    ) -> None:
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        config = await self.bot.db.config(guild.id)
        lang = config.language

        if strict_target:
            norm_target = str(target or "all").strip().lower()
            if norm_target not in _LOCK_TARGETS:
                raise Problem.from_key("botlock.err.invalid_target")
            resolved_target = cast(Literal["bot", "web", "all"], norm_target)
            norm_mode = _normalize_lock_mode(mode or "off")
            if norm_mode is None:
                raise Problem.from_key("botlock.err.invalid_mode")
            resolved_mode = norm_mode
            clean_reason = (reason or "").strip()[:500] or None
        else:
            resolved_target, resolved_mode, clean_reason = parse_lock_invocation(
                target, mode, reason
            )

        changes: dict[str, Any] = {}
        if notice_channel is not None:
            changes["bot_lock_notice_channel_id"] = notice_channel.id
        elif not config.bot_lock_notice_channel_id:
            changes["bot_lock_notice_channel_id"] = DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID

        if resolved_target == "all" and resolved_mode == "toggle":
            next_all_locked = not (config.bot_commands_locked and config.web_locked)
        else:
            next_all_locked = resolved_mode == "on"

        if resolved_target in ("bot", "all"):
            next_bot_locked = (
                next_all_locked
                if resolved_target == "all"
                else (
                    True
                    if resolved_mode == "on"
                    else False
                    if resolved_mode == "off"
                    else not config.bot_commands_locked
                )
            )
            changes["bot_commands_locked"] = next_bot_locked
            if clean_reason is not None:
                changes["bot_lock_reason"] = clean_reason
            elif not config.bot_lock_reason:
                changes["bot_lock_reason"] = DEFAULT_BOT_LOCK_REASON

        if resolved_target in ("web", "all"):
            next_web_locked = (
                next_all_locked
                if resolved_target == "all"
                else (
                    True
                    if resolved_mode == "on"
                    else False
                    if resolved_mode == "off"
                    else not config.web_locked
                )
            )
            changes["web_locked"] = next_web_locked
            if next_web_locked:
                changes["web_lock_reason"] = (
                    clean_reason
                    if clean_reason is not None
                    else (config.web_lock_reason or DEFAULT_BOT_LOCK_REASON)
                )
                changes["web_locked_by"] = ctx.author.id
                changes["web_locked_at"] = datetime.now(UTC).isoformat()
            else:
                changes["web_locked_by"] = None
                changes["web_locked_at"] = None

        updated = await self.bot.db.configure(guild.id, **changes)

        bot_state = (
            f"{t(lang, 'botlock.state_locked')} — *{updated.bot_lock_reason}*"
            if updated.bot_commands_locked
            else t(lang, "botlock.state_active")
        )
        web_state = (
            f"{t(lang, 'botlock.state_locked')} — *{updated.web_lock_reason}*"
            if updated.web_locked
            else t(lang, "botlock.state_active")
        )
        any_locked = updated.bot_commands_locked or updated.web_locked
        body = "\n".join(
            [
                t(lang, "botlock.status_actor", actor=ctx.author.mention),
                t(lang, "botlock.status_line_bot", state=bot_state),
                t(lang, "botlock.status_line_web", state=web_state),
                t(
                    lang,
                    "botlock.status_line_notice",
                    notice_channel_id=updated.bot_lock_notice_channel_id,
                ),
            ]
        )
        view = ComponentV2Factory.build_card(
            title=t(
                lang,
                "botlock.status_locked_title"
                if any_locked
                else "botlock.status_unlocked_title",
            ),
            sections=[body],
            accent_color=V2Palette.WARNING if any_locked else V2Palette.SUCCESS,
            footer_text=t(lang, "botlock.blocked_footer") if any_locked else None,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Cập nhật trạng thái khóa bảo trì",
        )

    @hybrid(name="lock", aliases=["botlock", "maintlock"])
    @is_guild_owner()
    @app_commands.choices(
        target=[
            app_commands.Choice(name="🤖 Bot", value="bot"),
            app_commands.Choice(name="🌐 Web (/moonys)", value="web"),
            app_commands.Choice(name="🔒 Cả Bot & Web", value="all"),
        ],
        mode=[
            app_commands.Choice(name="🔒 Bật khóa bảo trì (on)", value="on"),
            app_commands.Choice(name="🔓 Mở khóa (off)", value="off"),
            app_commands.Choice(name="🔄 Đảo trạng thái (toggle)", value="toggle"),
        ],
    )
    @app_commands.describe(
        target="Phạm vi khóa: bot, web (/moonys), hoặc all (cả Bot & Web)",
        mode="Chế độ khóa: on (bật), off (tắt), hoặc toggle (đảo trạng thái)",
        notice_channel="Kênh thông báo bảo trì (mặc định: 1576602259356262440)",
        reason="Lý do tạm khóa hiển thị cho thành viên",
    )
    async def lock(
        self,
        ctx: commands.Context[Any],
        target: str = "bot",
        mode: str | None = None,
        notice_channel: discord.TextChannel | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        """Tạm khóa hoặc mở khóa Bot và/hoặc Web /moonys để bảo trì (Owner Server / Owner BOT)."""
        await self._apply_lock(
            ctx,
            target=target,
            mode=mode,
            reason=reason,
            notice_channel=notice_channel,
        )

    @hybrid(name="unlock", aliases=["botunlock"])
    @is_guild_owner()
    @app_commands.choices(
        target=[
            app_commands.Choice(name="🔒 Cả Bot & Web", value="all"),
            app_commands.Choice(name="🤖 Bot", value="bot"),
            app_commands.Choice(name="🌐 Web (/moonys)", value="web"),
        ]
    )
    @app_commands.describe(
        target="Phạm vi mở khóa: bot, web (/moonys), hoặc all (mặc định mở tất cả)",
    )
    async def unlock(
        self,
        ctx: commands.Context[Any],
        target: str = "all",
    ) -> None:
        """Mở khóa lệnh Bot và/hoặc Web /moonys sau khi bảo trì xong."""
        await self._apply_lock(ctx, target=target, mode="off", strict_target=True)

    async def _send_botban_audit(
        self,
        guild: discord.Guild,
        *,
        title: str,
        body: str,
        accent_color: int,
        lang: str,
    ) -> None:
        cfg = await self.bot.db.config(guild.id)
        channel = guild.get_channel(cfg.security_log_channel_id)
        if isinstance(channel, discord.TextChannel):
            view = ComponentV2Factory.build_card(
                title=title,
                sections=[body],
                accent_color=accent_color,
                brand=guild.name,
                lang=lang,
            )
            await attempt(
                "Ghi nhật ký cấm bot",
                channel.send(
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                ),
            )

    @hybrid(name="banbot", aliases=["botban", "bban"])
    @is_bot_admin()
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="Ban Full Bot & Web", value="full"),
            app_commands.Choice(name="Chỉ Ban Economy", value="economy"),
        ]
    )
    @app_commands.describe(
        user="Thành viên cần áp dụng lệnh cấm sử dụng Moonys BOT",
        scope="Phạm vi cấm: Ban Full Bot & Web (full) hoặc Chỉ Ban Economy (economy)",
        duration="Thời hạn cấm (vd: 10m, 1h, 6h, 24h, 3d, 7d, 30d hoặc perm / vĩnh viễn)",
        reason="Lý do cấm sử dụng Moonys BOT",
    )
    async def banbot(
        self,
        ctx: commands.Context[Any],
        user: discord.User,
        scope: str = "full",
        duration: str = "24h",
        *,
        reason: str = DEFAULT_BOT_BAN_REASON,
    ) -> None:
        """Cấm thành viên sử dụng toàn bộ Moonys BOT & Web hoặc chỉ khóa chức năng Economy."""
        guild = guild_of(ctx)
        if not await check_bot_admin(self.bot, ctx.author, guild):
            raise RankDenied("Bot Admin")
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None

        async def _warn(key: str, **fmt: Any) -> None:
            warn_view = ComponentV2Factory.build_card(
                title=t(lang, "botban.title"),
                emoji="⚠️",
                sections=[t(lang, key, **fmt)],
                accent_color=V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                warn_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Cảnh báo thao tác cấm bot",
            )

        bot_uid = getattr(self.bot.user, "id", 0)
        if user.id == ctx.author.id:
            await _warn("botban.err.self")
            return
        if user.id == bot_uid or getattr(user, "bot", False):
            await _warn("botban.err.bot_target")
            return
        if await is_owner_equivalent(self.bot, guild, user):
            await _warn("botban.err.owner_target")
            return

        caller_is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        target_entity: discord.abc.User = guild.get_member(user.id) or user
        if not caller_is_owner and await check_bot_admin(
            self.bot, target_entity, guild
        ):
            await _warn("botban.err.admin_target")
            return

        raw_scope = str(scope or "full").strip().lower()
        if raw_scope not in {"economy", "full"}:
            await _warn("botban.err.invalid_scope")
            return
        norm_scope: BotBanScope = "economy" if raw_scope == "economy" else "full"

        try:
            seconds = parse_ban_duration_seconds(duration)
        except (Problem, ValueError, OverflowError):
            await _warn("botban.err.duration")
            return

        now = float(
            self.bot.ledger.clock() if hasattr(self.bot, "ledger") else time.time()
        )
        expires_at = None if seconds is None else (now + float(seconds))
        cleaned_reason = (str(reason or "").strip() or DEFAULT_BOT_BAN_REASON)[:300]

        saved = await self.bot.db.upsert_bot_ban(
            UserBotBan(
                guild_id=guild.id,
                id=user.id,
                user_id=user.id,
                scope=norm_scope,
                reason=cleaned_reason,
                banned_by=ctx.author.id,
                created_at=now,
                expires_at=expires_at,
                active=True,
            )
        )

        scope_label = format_ban_scope_label(saved.scope, lang=lang)
        expiry_label = format_ban_expiry(saved.expires_at, lang=lang)
        safe_reason = discord.utils.escape_mentions(saved.reason)

        body = t(
            lang,
            "botban.banned_body",
            user=f"<@{saved.user_id}>",
            user_id=saved.user_id,
            scope=scope_label,
            expiry=expiry_label,
            reason=safe_reason,
            actor=ctx.author.mention,
        )
        ban_view = ComponentV2Factory.build_card(
            title=t(lang, "botban.banned_title"),
            sections=[body],
            accent_color=V2Palette.DANGER,
            thumbnail_url=user_avatar_url(target_entity),
            footer_text=t(lang, "botban.blocked_footer"),
            brand=guild.name,
            lang=lang,
        )
        await self._send_botban_audit(
            guild,
            title=t(lang, "botban.audit_ban_title"),
            body=body,
            accent_color=V2Palette.DANGER,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            ban_view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi xác nhận cấm bot",
        )

    @hybrid(name="unbanbot", aliases=["unbotban", "ubb"])
    @is_bot_admin()
    @app_commands.describe(
        user="Thành viên cần gỡ lệnh cấm sử dụng Moonys BOT",
        reason="Lý do gỡ lệnh cấm bot (tùy chọn)",
    )
    async def unbanbot(
        self,
        ctx: commands.Context[Any],
        user: discord.User,
        *,
        reason: str = "Gỡ lệnh cấm bot",
    ) -> None:
        """Gỡ lệnh cấm sử dụng Moonys BOT & Mini App cho thành viên."""
        guild = guild_of(ctx)
        if not await check_bot_admin(self.bot, ctx.author, guild):
            raise RankDenied("Bot Admin")
        lang = await guild_lang(self.bot, guild.id)
        is_slash = ctx.interaction is not None

        async def _warn(key: str, **fmt: Any) -> None:
            warn_view = ComponentV2Factory.build_card(
                title=t(lang, "botban.title"),
                emoji="⚠️",
                sections=[t(lang, key, **fmt)],
                accent_color=V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                warn_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Cảnh báo thao tác gỡ cấm bot",
            )

        caller_is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        target_entity: discord.abc.User = guild.get_member(user.id) or user
        if not caller_is_owner and (
            user.id == ctx.author.id
            or await check_bot_admin(self.bot, target_entity, guild)
        ):
            await _warn("botban.err.unban_hierarchy")
            return

        now = float(
            self.bot.ledger.clock() if hasattr(self.bot, "ledger") else time.time()
        )
        existing = await self.bot.db.get_active_bot_ban(guild.id, user.id, now=now)
        if existing is None:
            await _warn("botban.err.not_banned", user=f"<@{user.id}>")
            return

        await self.bot.db.deactivate_bot_ban(guild.id, user.id, now=now)
        cleaned_reason = (str(reason or "").strip() or "Gỡ lệnh cấm bot")[:300]
        safe_reason = discord.utils.escape_mentions(cleaned_reason)
        prev_scope = format_ban_scope_label(existing.scope, lang=lang)

        body = t(
            lang,
            "botban.unbanned_body",
            user=f"<@{user.id}>",
            user_id=user.id,
            prev_scope=prev_scope,
            reason=safe_reason,
            actor=ctx.author.mention,
        )
        unban_view = ComponentV2Factory.build_card(
            title=t(lang, "botban.unbanned_title"),
            sections=[body],
            accent_color=V2Palette.SUCCESS,
            thumbnail_url=user_avatar_url(target_entity),
            brand=guild.name,
            lang=lang,
        )
        await self._send_botban_audit(
            guild,
            title=t(lang, "botban.audit_unban_title"),
            body=body,
            accent_color=V2Palette.SUCCESS,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            unban_view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi xác nhận gỡ cấm bot",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Admin(bot))
