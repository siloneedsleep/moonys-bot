from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import UserEconomy, UserLoan
from bot.economy.engine import format_mooncoin_balance
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.debt_guard import is_user_in_debt
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

MIN_LOAN_AMOUNT = 1_000
MAX_LOAN_AMOUNT = 5_000_000
MIN_LOAN_DURATION_SECONDS = 3_600
MAX_LOAN_DURATION_SECONDS = 30 * 86_400
REMINDER_WINDOW_SECONDS = 86_400
HO_CHI_MINH_TZ = timezone(timedelta(hours=7))

_AMOUNT_SUFFIX_RE = re.compile(
    r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*(k|nghin|nghìn|m|tr|trieu|triệu)\s*(?:mc|mooncoin)?\s*$",
    re.IGNORECASE,
)
_DURATION_TOKEN_RE = re.compile(
    r"(\d+)\s*(w|tuần|tuan|weeks?|week|d|ngày|ngay|days?|day|h|hr|hrs|giờ|gio|hours?|hour|m|min|mins|phút|phut|minutes?|minute)",
    re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"^\s*(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})(?:\s+(\d{1,2}):(\d{2}))?\s*$"
)


def parse_loan_amount(raw: str) -> int:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("loan.err.amount_range")
    suffix_match = _AMOUNT_SUFFIX_RE.match(text)
    if suffix_match:
        num_raw = suffix_match.group(1).replace(",", ".")
        unit = suffix_match.group(2).lower()
        mult = 1_000 if unit in {"k", "nghin", "nghìn"} else 1_000_000
        value = round(float(num_raw) * mult)
    else:
        cleaned = re.sub(r"(?i)\b(mc|mooncoin)\b", "", text)
        cleaned = re.sub(r"[\s,._]+", "", cleaned)
        if not cleaned.isdigit():
            raise ValueError("loan.err.amount_range")
        value = int(cleaned)
    if value < MIN_LOAN_AMOUNT or value > MAX_LOAN_AMOUNT:
        raise ValueError("loan.err.amount_range")
    return value


def parse_loan_due_at(raw: str, *, now: float) -> float:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("loan.err.due_format")

    date_match = _DATE_RE.match(text)
    if date_match:
        day = int(date_match.group(1))
        month = int(date_match.group(2))
        year = int(date_match.group(3))
        hour = int(date_match.group(4)) if date_match.group(4) is not None else 23
        minute = int(date_match.group(5)) if date_match.group(5) is not None else 59
        second = 0 if date_match.group(4) is not None else 59
        try:
            dt = datetime(
                year,
                month,
                day,
                hour,
                minute,
                second,
                tzinfo=HO_CHI_MINH_TZ,
            )
        except ValueError as exc:
            raise ValueError("loan.err.due_format") from exc
        due_ts = dt.timestamp()
    else:
        matches = list(_DURATION_TOKEN_RE.finditer(text))
        remainder = _DURATION_TOKEN_RE.sub("", text).strip()
        if not matches or remainder:
            raise ValueError("loan.err.due_format")
        total_seconds = 0
        for match in matches:
            qty = int(match.group(1))
            unit = match.group(2).lower()
            if unit in {"w", "tuần", "tuan", "week", "weeks"}:
                total_seconds += qty * 7 * 86_400
            elif unit in {"d", "ngày", "ngay", "day", "days"}:
                total_seconds += qty * 86_400
            elif unit in {"h", "hr", "hrs", "giờ", "gio", "hour", "hours"}:
                total_seconds += qty * 3_600
            else:
                total_seconds += qty * 60
        due_ts = float(now) + float(total_seconds)

    delta = due_ts - float(now)
    if delta < MIN_LOAN_DURATION_SECONDS or delta > MAX_LOAN_DURATION_SECONDS:
        raise ValueError("loan.err.due_range")
    return due_ts


class LoanApplicationModal(discord.ui.Modal):
    def __init__(
        self,
        bot: Moonys,
        cog: Loan,
        guild: discord.Guild,
        borrower_id: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(title=t(lang, "loan.modal_title"))
        self.bot = bot
        self.cog = cog
        self.guild = guild
        self.borrower_id = borrower_id
        self.lang = lang

        self.amount_input: discord.ui.TextInput[LoanApplicationModal] = (
            discord.ui.TextInput(
                label="Số tiền muốn vay (MoonCoin)",
                placeholder="Từ 1,000 đến 5,000,000 (vd: 50000, 500,000, 1.5m)",
                required=True,
                min_length=3,
                max_length=24,
            )
        )
        self.due_input: discord.ui.TextInput[LoanApplicationModal] = (
            discord.ui.TextInput(
                label="Chừng nào trả? (vd: 3d, 48h, DD/MM/YYYY)",
                placeholder="Từ 1 giờ đến 30 ngày (vd: 24h, 3d, 7 ngày, 25/12/2026)",
                required=True,
                min_length=2,
                max_length=32,
            )
        )
        self.reason_input: discord.ui.TextInput[LoanApplicationModal] = (
            discord.ui.TextInput(
                label="Lý do vay (tùy chọn)",
                placeholder="Ghi chú mục đích vay (không bắt buộc)",
                required=False,
                max_length=200,
                style=discord.TextStyle.paragraph,
            )
        )
        self.add_item(self.amount_input)
        self.add_item(self.due_input)
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.borrower_id:
            warn = ComponentV2Factory.build_card(
                title=t(self.lang, "v2.owner_denied_title"),
                sections=[t(self.lang, "v2.owner_denied_body")],
                accent_color=V2Palette.WARNING,
                brand=self.guild.name,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                warn,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Từ chối nộp đơn vay khác người gọi",
            )
            return

        now = float(self.bot.ledger.clock())
        try:
            principal = parse_loan_amount(self.amount_input.value)
            due_at = parse_loan_due_at(self.due_input.value, now=now)
        except ValueError as err:
            err_key = str(err) if str(err).startswith("loan.") else "loan.err.due_format"
            err_card = ComponentV2Factory.build_card(
                title=t(self.lang, "loan.err.title"),
                emoji="⚠️",
                sections=[
                    t(
                        self.lang,
                        err_key,
                        min_amount=MIN_LOAN_AMOUNT,
                        max_amount=MAX_LOAN_AMOUNT,
                    )
                ],
                accent_color=V2Palette.WARNING,
                brand=self.guild.name,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                err_card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Báo lỗi dữ liệu đơn vay",
            )
            return

        reason = self.reason_input.value.strip()[:200] or None
        status, loan, updated_wallet = await self.cog.create_loan_atomic(
            guild_id=self.guild.id,
            user_id=interaction.user.id,
            principal=principal,
            due_at=due_at,
            reason=reason,
            now=now,
        )
        if status != "ok" or loan is None or updated_wallet is None:
            reject_key = (
                "loan.err.in_debt_or_overdue"
                if status == "in_debt"
                else "loan.err.already_active"
            )
            reject_card = ComponentV2Factory.build_card(
                title=t(self.lang, "loan.err.title"),
                emoji="🚫",
                sections=[t(self.lang, reject_key)],
                accent_color=V2Palette.DANGER,
                brand=self.guild.name,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                reject_card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Từ chối tạo khoản vay trùng/đang nợ",
            )
            return

        due_ts = int(loan.due_at)
        reason_line = (
            t(self.lang, "loan.receipt_reason_line", reason=loan.reason)
            if loan.reason
            else ""
        )
        receipt = ComponentV2Factory.build_card(
            title=t(self.lang, "loan.receipt_title"),
            emoji="✅",
            sections=[
                t(
                    self.lang,
                    "loan.receipt_body",
                    user=interaction.user.mention,
                    loan_id=loan.loan_id,
                    amount=loan.principal,
                    balance=format_mooncoin_balance(
                        updated_wallet.wallet, updated_wallet.infinite_balance
                    ),
                    due_full=f"<t:{due_ts}:F>",
                    due_rel=f"<t:{due_ts}:R>",
                    reason_line=reason_line,
                ),
                t(self.lang, "loan.receipt_warning"),
            ],
            accent_color=V2Palette.SUCCESS,
            footer_text=t(self.lang, "loan.footer"),
            brand=self.guild.name,
            lang=self.lang,
        )
        await ComponentV2Factory.send_v2(
            interaction,
            receipt,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi biên lai giải ngân khoản vay",
        )


class LoanOpenModalButton(discord.ui.Button["LoanOpenModalView"]):
    def __init__(self, label: str) -> None:
        super().__init__(
            label=label,
            emoji="📝",
            style=discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.open_modal(interaction)


class LoanOpenModalView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        cog: Loan,
        guild: discord.Guild,
        author_id: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, timeout=120.0, lang=lang)
        self.bot = bot
        self.cog = cog
        self.guild = guild
        self._render()

    def _render(self) -> None:
        self.clear_items()
        row = discord.ui.ActionRow(
            LoanOpenModalButton(t(self.lang, "loan.btn_open_form"))
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "loan.prompt_title"),
                emoji="🏦",
                sections=[
                    t(
                        self.lang,
                        "loan.prompt_body",
                        min_amount=MIN_LOAN_AMOUNT,
                        max_amount=MAX_LOAN_AMOUNT,
                    )
                ],
                action_rows=[row],
                accent_color=V2Palette.BRAND,
                footer_text=t(self.lang, "loan.footer"),
                brand=self.guild.name,
            )
        )

    async def open_modal(self, interaction: discord.Interaction) -> None:
        existing = await self.bot.db.get_active_or_overdue_loan(
            self.guild.id, interaction.user.id
        )
        wallet = await self.bot.db.get(UserEconomy, self.guild.id, interaction.user.id)
        if is_user_in_debt(wallet) or (existing is not None and existing.status == "overdue"):
            card = ComponentV2Factory.build_card(
                title=t(self.lang, "loan.err.title"),
                emoji="🚫",
                sections=[t(self.lang, "loan.err.in_debt_or_overdue")],
                accent_color=V2Palette.DANGER,
                brand=self.guild.name,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Chặn mở form vay khi đang nợ",
            )
            return
        if existing is not None and existing.status == "active":
            card = ComponentV2Factory.build_card(
                title=t(self.lang, "loan.err.title"),
                emoji="ℹ️",
                sections=[t(self.lang, "loan.err.already_active")],
                accent_color=V2Palette.WARNING,
                brand=self.guild.name,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                card,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Thông báo đã có khoản vay đang mở",
            )
            return
        await interaction.response.send_modal(
            LoanApplicationModal(
                self.bot,
                self.cog,
                self.guild,
                interaction.user.id,
                lang=self.lang,
            )
        )


class LoanRepayButton(discord.ui.Button["LoanStatusView"]):
    def __init__(self, label: str, *, disabled: bool = False) -> None:
        super().__init__(
            label=label,
            emoji="💳",
            style=discord.ButtonStyle.success,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.repay_now(interaction)


class LoanStatusView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        cog: Loan,
        guild: discord.Guild,
        author_id: int,
        loan: UserLoan,
        wallet: UserEconomy,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, timeout=120.0, lang=lang)
        self.bot = bot
        self.cog = cog
        self.guild = guild
        self.loan = loan
        self.wallet = wallet
        self._lock = asyncio.Lock()
        self._render(active=True)

    def _render(self, *, active: bool) -> None:
        self.clear_items()
        due_ts = int(self.loan.due_at)
        reason_line = (
            t(self.lang, "loan.receipt_reason_line", reason=self.loan.reason)
            if self.loan.reason
            else ""
        )
        rows = (
            [discord.ui.ActionRow(LoanRepayButton(t(self.lang, "loan.btn_repay_now")))]
            if active
            else []
        )
        title_key = "loan.status_title" if active else "loan.repaid_title"
        body_key = "loan.status_body" if active else "loan.repaid_body"
        accent = V2Palette.BRAND if active else V2Palette.SUCCESS
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, title_key),
                emoji="💳" if active else "✅",
                sections=[
                    t(
                        self.lang,
                        body_key,
                        loan_id=self.loan.loan_id,
                        principal=self.loan.principal,
                        remaining=self.loan.remaining,
                        balance=format_mooncoin_balance(
                            self.wallet.wallet, self.wallet.infinite_balance
                        ),
                        due_full=f"<t:{due_ts}:F>",
                        due_rel=f"<t:{due_ts}:R>",
                        reason_line=reason_line,
                    )
                ],
                action_rows=rows,
                accent_color=accent,
                footer_text=t(self.lang, "loan.footer"),
                brand=self.guild.name,
            )
        )

    async def repay_now(self, interaction: discord.Interaction) -> None:
        async with self._lock:
            now = float(self.bot.ledger.clock())
            status, updated_loan, updated_wallet, paid_amount = (
                await self.cog.repay_active_loan_atomic(
                    guild_id=self.guild.id,
                    user_id=interaction.user.id,
                    now=now,
                )
            )
            if status == "insufficient" and updated_loan is not None and updated_wallet is not None:
                shortfall = max(1, updated_loan.remaining - updated_wallet.wallet)
                warn = ComponentV2Factory.build_card(
                    title=t(self.lang, "loan.err.title"),
                    emoji="⚠️",
                    sections=[
                        t(
                            self.lang,
                            "loan.err.insufficient_repay",
                            remaining=updated_loan.remaining,
                            balance=format_mooncoin_balance(
                                updated_wallet.wallet, updated_wallet.infinite_balance
                            ),
                            shortfall=shortfall,
                        )
                    ],
                    accent_color=V2Palette.WARNING,
                    brand=self.guild.name,
                    lang=self.lang,
                )
                await ComponentV2Factory.send_v2(
                    interaction,
                    warn,
                    private=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                    action="Thông báo thiếu số dư trả nợ sớm",
                )
                return

            if status != "ok" or updated_loan is None or updated_wallet is None:
                info = ComponentV2Factory.build_card(
                    title=t(self.lang, "loan.repaid_title"),
                    emoji="ℹ️",
                    sections=[t(self.lang, "loan.err.no_active_loan")],
                    accent_color=V2Palette.BRAND,
                    brand=self.guild.name,
                    lang=self.lang,
                )
                await ComponentV2Factory.send_v2(
                    interaction,
                    info,
                    private=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                    action="Thông báo không còn khoản vay đang mở",
                )
                return

            self.loan = updated_loan
            self.loan.principal = max(self.loan.principal, paid_amount)
            self.wallet = updated_wallet
            self._render(active=False)
            self.stop()
            if not interaction.response.is_done():
                await interaction.response.edit_message(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.edit_original_response(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )


class Loan(MoonCog):
    async def cog_load(self) -> None:
        self.loan_watchdog.start()

    async def cog_unload(self) -> None:
        self.loan_watchdog.cancel()

    @tasks.loop(minutes=5)
    async def loan_watchdog(self) -> None:
        await self.process_open_loans()

    @loan_watchdog.before_loop
    async def before_loan_watchdog(self) -> None:
        await self.bot.wait_until_ready()

    async def create_loan_atomic(
        self,
        *,
        guild_id: int,
        user_id: int,
        principal: int,
        due_at: float,
        reason: str | None,
        now: float,
    ) -> tuple[
        Literal["ok", "in_debt", "already_active"],
        UserLoan | None,
        UserEconomy | None,
    ]:
        loan_id = secrets.token_hex(4)

        async def _op(
            tx: Transaction,
        ) -> tuple[
            Literal["ok", "in_debt", "already_active"],
            UserLoan | None,
            UserEconomy | None,
        ]:
            wallet = await tx.get(UserEconomy, guild_id, user_id)
            if is_user_in_debt(wallet):
                return "in_debt", None, wallet
            rows = await tx.ranked(UserLoan.bucket, guild_id, None)
            for row in rows:
                if int(row.get("user_id", 0) or 0) != int(user_id):
                    continue
                st = str(row.get("status", "")).strip().lower()
                if st == "overdue":
                    return "in_debt", None, wallet
                if st == "active":
                    return "already_active", None, wallet

            loan = UserLoan(
                guild_id=guild_id,
                loan_id=loan_id,
                user_id=user_id,
                principal=principal,
                remaining=principal,
                reason=reason,
                created_at=now,
                due_at=due_at,
                warned_24h=False,
                status="active",
            )
            updated_wallet, _ = await tx.apply_wallet_delta(
                guild_id,
                user_id,
                principal,
                reason=f"loan_borrow:{loan.loan_id}",
                ts=now,
            )
            await tx.put(loan)
            return "ok", loan, updated_wallet

        return await self.bot.db.mutate(guild_id, (user_id,), _op)

    async def repay_active_loan_atomic(
        self,
        *,
        guild_id: int,
        user_id: int,
        now: float,
    ) -> tuple[
        Literal["ok", "insufficient", "none"],
        UserLoan | None,
        UserEconomy | None,
        int,
    ]:
        async def _op(
            tx: Transaction,
        ) -> tuple[
            Literal["ok", "insufficient", "none"],
            UserLoan | None,
            UserEconomy | None,
            int,
        ]:
            wallet = await tx.get(UserEconomy, guild_id, user_id)
            rows = await tx.ranked(UserLoan.bucket, guild_id, None)
            target_loan: UserLoan | None = None
            for row in rows:
                if int(row.get("user_id", 0) or 0) != int(user_id):
                    continue
                if str(row.get("status", "")).strip().lower() == "active":
                    target_loan = UserLoan(
                        **{
                            k: v
                            for k, v in row.items()
                            if k
                            in {
                                "guild_id",
                                "id",
                                "loan_id",
                                "user_id",
                                "principal",
                                "remaining",
                                "reason",
                                "created_at",
                                "due_at",
                                "warned_24h",
                                "status",
                            }
                        }
                    )
                    break
            if target_loan is None:
                return "none", None, wallet, 0
            if not wallet.infinite_balance and wallet.wallet < target_loan.remaining:
                return "insufficient", target_loan, wallet, 0

            paid = target_loan.remaining
            if paid > 0 and not wallet.infinite_balance:
                wallet, _ = await tx.apply_wallet_delta(
                    guild_id,
                    user_id,
                    -paid,
                    reason=f"loan_repay:{target_loan.loan_id}",
                    ts=now,
                )
            target_loan.remaining = 0
            target_loan.status = "repaid"
            await tx.put(target_loan)
            return "ok", target_loan, wallet, paid

        return await self.bot.db.mutate(guild_id, (user_id,), _op)

    async def _resolve_borrower_user(
        self, guild_id: int, user_id: int
    ) -> discord.abc.Messageable | None:
        guild = self.bot.get_guild(guild_id)
        if guild is not None:
            member = guild.get_member(user_id)
            if member is not None:
                return member
        cached = self.bot.get_user(user_id)
        if cached is not None:
            return cached
        try:
            return await self.bot.fetch_user(user_id)
        except (discord.HTTPException, AttributeError):
            return None

    async def _resolve_reminder_fallback_channel(
        self, guild_id: int
    ) -> discord.abc.Messageable | None:
        ch_id = self.bot.settings.loan_reminder_channel_id
        if not ch_id:
            return None
        guild = self.bot.get_guild(guild_id)
        if guild is not None:
            ch = guild.get_channel(ch_id)
            if isinstance(ch, discord.abc.Messageable):
                return ch
        global_ch = self.bot.get_channel(ch_id)
        if isinstance(global_ch, discord.abc.Messageable):
            return global_ch
        try:
            fetched = await self.bot.fetch_channel(ch_id)
            if isinstance(fetched, discord.abc.Messageable):
                return fetched
        except (discord.HTTPException, AttributeError):
            return None
        return None

    async def _notify_borrower_with_fallback(
        self,
        loan: UserLoan,
        *,
        embed: discord.Embed,
    ) -> bool:
        user = await self._resolve_borrower_user(loan.guild_id, loan.user_id)
        if user is not None:
            try:
                await user.send(embed=embed)
                return True
            except (discord.Forbidden, discord.HTTPException):
                pass

        fallback_channel = await self._resolve_reminder_fallback_channel(loan.guild_id)
        if fallback_channel is None:
            return False
        try:
            await fallback_channel.send(
                content=f"<@{loan.user_id}>",
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    users=True,
                    roles=False,
                    everyone=False,
                ),
            )
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Không thể gửi thông báo khoản vay %s tới kênh fallback %s: %s",
                loan.loan_id,
                self.bot.settings.loan_reminder_channel_id,
                exc,
            )
            return False

    async def process_open_loans(self, *, now: float | None = None) -> None:
        stamp = float(self.bot.ledger.clock()) if now is None else float(now)
        open_loans = await self.bot.db.list_open_loans()
        for loan in open_loans:
            if loan.status != "active":
                continue
            if stamp >= loan.due_at:
                await self._enforce_due_loan(loan, now=stamp)
            elif 0 < (loan.due_at - stamp) <= REMINDER_WINDOW_SECONDS and not loan.warned_24h:
                await self._warn_24h_loan(loan)

    async def _warn_24h_loan(self, loan: UserLoan) -> None:
        async def _mark_warned(tx: Transaction) -> UserLoan | None:
            fresh = await tx.find(UserLoan, loan.guild_id, loan.id)
            if fresh is None or fresh.status != "active" or fresh.warned_24h:
                return None
            fresh.warned_24h = True
            await tx.put(fresh)
            return fresh

        marked = await self.bot.db.mutate(loan.guild_id, (loan.user_id,), _mark_warned)
        if marked is None:
            return

        lang = await guild_lang(self.bot, marked.guild_id)
        due_ts = int(marked.due_at)
        embed = discord.Embed(
            title=t(lang, "loan.warn_24h_title"),
            description=t(
                lang,
                "loan.warn_24h_body",
                user_id=marked.user_id,
                loan_id=marked.loan_id,
                remaining=marked.remaining,
                due_full=f"<t:{due_ts}:F>",
                due_rel=f"<t:{due_ts}:R>",
            ),
            color=int(V2Palette.WARNING),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text=t(lang, "loan.footer"))
        await self._notify_borrower_with_fallback(marked, embed=embed)

    async def _enforce_due_loan(self, loan: UserLoan, *, now: float) -> None:
        async def _settle(
            tx: Transaction,
        ) -> tuple[Literal["skip", "repaid", "overdue"], UserLoan | None, int]:
            fresh = await tx.find(UserLoan, loan.guild_id, loan.id)
            if fresh is None or fresh.status != "active":
                return "skip", None, 0
            wallet = await tx.get(UserEconomy, fresh.guild_id, fresh.user_id)
            owed = fresh.remaining
            if wallet.infinite_balance or wallet.wallet >= owed:
                if owed > 0 and not wallet.infinite_balance:
                    wallet, _ = await tx.apply_wallet_delta(
                        fresh.guild_id,
                        fresh.user_id,
                        -owed,
                        reason=f"loan_auto_repay:{fresh.loan_id}",
                        ts=now,
                    )
                fresh.remaining = 0
                fresh.status = "repaid"
                await tx.put(fresh)
                return "repaid", fresh, wallet.wallet

            wallet, _ = await tx.apply_wallet_delta(
                fresh.guild_id,
                fresh.user_id,
                -owed,
                reason=f"loan_overdue:{fresh.loan_id}",
                ts=now,
            )
            fresh.remaining = abs(min(0, wallet.wallet))
            fresh.status = "overdue"
            await tx.put(fresh)
            return "overdue", fresh, wallet.wallet

        outcome, updated_loan, new_wallet = await self.bot.db.mutate(
            loan.guild_id,
            (loan.user_id,),
            _settle,
        )
        if outcome == "skip" or updated_loan is None:
            return

        lang = await guild_lang(self.bot, updated_loan.guild_id)
        if outcome == "repaid":
            embed = discord.Embed(
                title=t(lang, "loan.auto_repaid_title"),
                description=t(
                    lang,
                    "loan.auto_repaid_body",
                    user_id=updated_loan.user_id,
                    loan_id=updated_loan.loan_id,
                    amount=updated_loan.principal,
                    balance=format_mooncoin_balance(new_wallet, False),
                ),
                color=int(V2Palette.SUCCESS),
                timestamp=discord.utils.utcnow(),
            )
        else:
            embed = discord.Embed(
                title=t(lang, "loan.overdue_lock_title"),
                description=t(
                    lang,
                    "loan.overdue_lock_body",
                    user_id=updated_loan.user_id,
                    loan_id=updated_loan.loan_id,
                    debt=format_mooncoin_balance(new_wallet, False),
                ),
                color=int(V2Palette.DANGER),
                timestamp=discord.utils.utcnow(),
            )
        embed.set_footer(text=t(lang, "loan.footer"))
        await self._notify_borrower_with_fallback(updated_loan, embed=embed)

    @hybrid("ECONOMY", name="voan", aliases=["vay", "loan", "vaytien"])
    async def voan(self, ctx: commands.Context[Any]) -> None:
        """Vay MoonCoin có kỳ hạn hoặc xem/thanh toán khoản vay đang mở."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        existing = await self.bot.db.get_active_or_overdue_loan(
            guild.id, ctx.author.id
        )

        if is_user_in_debt(wallet) or (
            existing is not None and existing.status == "overdue"
        ):
            blocked = ComponentV2Factory.build_card(
                title=t(lang, "loan.err.title"),
                emoji="🚫",
                sections=[
                    t(
                        lang,
                        "loan.err.in_debt_or_overdue",
                    )
                ],
                accent_color=V2Palette.DANGER,
                footer_text=t(lang, "loan.footer"),
                brand=guild.name,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                blocked,
                private=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Từ chối vay mới do đang nợ/quá hạn",
            )
            return

        if existing is not None and existing.status == "active":
            status_view = LoanStatusView(
                self.bot,
                self,
                guild,
                ctx.author.id,
                existing,
                wallet,
                lang=lang,
            )
            status_view.interaction = ctx.interaction
            sent = await ComponentV2Factory.send_v2(
                ctx,
                status_view,
                allowed_mentions=discord.AllowedMentions.none(),
                action="Hiển thị trạng thái khoản vay",
            )
            status_view.message = sent
            return

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.interaction.response.send_modal(
                LoanApplicationModal(
                    self.bot,
                    self,
                    guild,
                    ctx.author.id,
                    lang=lang,
                )
            )
            return

        prompt_view = LoanOpenModalView(
            self.bot,
            self,
            guild,
            ctx.author.id,
            lang=lang,
        )
        sent_prompt = await ComponentV2Factory.send_v2(
            ctx,
            prompt_view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Hiển thị thẻ mở form vay tiền",
        )
        prompt_view.message = sent_prompt


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Loan(bot))
