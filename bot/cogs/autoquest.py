from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import (
    AUTOQUEST_DAYS_PER_MONTH,
    AUTOQUEST_PRICE_PER_MONTH,
    AUTOQUEST_SELF_SERVICE_COOLDOWN_SECONDS,
    AutoQuestAccess,
    UserEconomy,
    format_autoquest_iso_utc,
    generate_autoquest_license_key,
    parse_autoquest_iso_utc,
)
from bot.economy.engine import format_mooncoin_balance
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    private_notice,
)
from bot.utils.checks import (
    Handled,
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    is_owner_equivalent,
    require_guild_owner,
)
from bot.utils.debt_guard import (
    DebtLockedError,
    build_debt_locked_v2_view,
    is_user_in_debt,
)
from bot.utils.discord_io import RankDenied
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

AUTOQUEST_MIN_MONTHS = 1
AUTOQUEST_MAX_MONTHS = 12
AUTOQUEST_MAX_GRANT_DAYS = 36_500


def _is_active_access(
    record: AutoQuestAccess | None, now: datetime
) -> tuple[bool, bool, datetime | None]:
    if record is None or record.status != "active" or not record.license_key_hash:
        return False, False, None
    if record.expires_at is None:
        return True, True, None
    expires_dt = parse_autoquest_iso_utc(record.expires_at)
    if expires_dt is None:
        return False, False, None
    return expires_dt > now, False, expires_dt


def _remaining_days(expires_dt: datetime | None, now: datetime) -> int | None:
    if expires_dt is None:
        return None
    seconds_left = (expires_dt - now).total_seconds()
    if seconds_left <= 0:
        return 0
    return max(1, math.ceil(seconds_left / 86_400.0))


def _masked_prefix(prefix: str) -> str:
    cleaned = prefix.strip().upper()
    return f"{cleaned}-••••-••••" if cleaned else ""


def _cooldown_ready_ts(iso_value: str | None, now: datetime) -> int | None:
    last_dt = parse_autoquest_iso_utc(iso_value)
    if last_dt is None:
        return None
    elapsed = (now - last_dt).total_seconds()
    if elapsed >= AUTOQUEST_SELF_SERVICE_COOLDOWN_SECONDS:
        return None
    return int((last_dt + timedelta(seconds=AUTOQUEST_SELF_SERVICE_COOLDOWN_SECONDS)).timestamp())


def _build_key_panel_sections(
    access: AutoQuestAccess | None,
    now: datetime,
    lang: str,
) -> tuple[list[str], int, bool]:
    is_active, is_permanent, expires_dt = _is_active_access(access, now)
    if access is None:
        status_label = t(lang, "autoquest.status.none")
        expiry_label = t(lang, "autoquest.expiry.none")
        accent = int(V2Palette.SLATE)
    elif access.status == "revoked":
        status_label = t(lang, "autoquest.status.revoked")
        expiry_label = t(lang, "autoquest.expiry.none")
        accent = int(V2Palette.DANGER)
    elif not is_active:
        status_label = t(lang, "autoquest.status.expired")
        exp_ts = int(expires_dt.timestamp()) if expires_dt is not None else 0
        expiry_label = (
            f"<t:{exp_ts}:F>" if exp_ts > 0 else t(lang, "autoquest.expiry.none")
        )
        accent = int(V2Palette.WARNING)
    elif is_permanent:
        status_label = t(lang, "autoquest.status.active")
        expiry_label = t(lang, "autoquest.expiry.permanent")
        accent = int(V2Palette.SUCCESS)
    else:
        assert expires_dt is not None
        days_left = _remaining_days(expires_dt, now) or 1
        status_label = t(lang, "autoquest.status.active")
        expiry_label = t(
            lang,
            "autoquest.expiry.days",
            days=days_left,
            ts=int(expires_dt.timestamp()),
        )
        accent = int(V2Palette.SUCCESS)

    prefix_display = (
        f"`{_masked_prefix(access.license_key_prefix)}`"
        if access is not None and is_active and access.license_key_prefix
        else t(lang, "autoquest.key.none")
    )
    device_display = (
        t(lang, "autoquest.device.bound")
        if access is not None and is_active and access.device_id
        else t(lang, "autoquest.device.unbound")
    )
    body = t(
        lang,
        "autoquest.panel.body",
        status=status_label,
        expiry=expiry_label,
        key_prefix=prefix_display,
        device=device_display,
    )
    hint = (
        t(lang, "autoquest.panel.hint_active")
        if is_active
        else t(lang, "autoquest.panel.hint_inactive")
    )
    return [body, hint], accent, is_active


class AutoQuestRotateKeyButton(discord.ui.Button["AutoQuestKeyView"]):
    def __init__(self, *, label: str, disabled: bool) -> None:
        super().__init__(
            label=label,
            emoji="🔄",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_rotate_key(interaction)


class AutoQuestResetDeviceButton(discord.ui.Button["AutoQuestKeyView"]):
    def __init__(self, *, label: str, disabled: bool) -> None:
        super().__init__(
            label=label,
            emoji="💻",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_reset_device(interaction)


class AutoQuestKeyView(BaseV2LayoutView):
    def __init__(
        self,
        cog: AutoQuest,
        guild_id: int,
        author_id: int,
        access: AutoQuestAccess | None,
        *,
        brand: str,
        lang: str,
        timeout: float | None = 180.0,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=timeout)
        self.cog = cog
        self.guild_id = int(guild_id)
        self.target_user_id = int(author_id)
        self.brand = brand
        self.access = access
        self._rebuild(access)

    def _rebuild(self, access: AutoQuestAccess | None) -> None:
        self.access = access
        self.clear_items()
        now = self.cog._now_utc()
        sections, accent, is_active = _build_key_panel_sections(access, now, self.lang)
        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
            AutoQuestRotateKeyButton(
                label=t(self.lang, "autoquest.btn.rotate_key"),
                disabled=not is_active,
            ),
            AutoQuestResetDeviceButton(
                label=t(self.lang, "autoquest.btn.reset_device"),
                disabled=not is_active,
            ),
        )
        container = ComponentV2Factory.build_container(
            title=t(self.lang, "autoquest.panel.title"),
            sections=sections,
            action_rows=[row],
            accent_color=accent,
            footer_text=t(self.lang, "autoquest.footer"),
            brand=self.brand,
        )
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is None or interaction.user.id == self.author_id:
            return True
        await private_notice(
            interaction,
            t(self.lang, "v2.err.owner_only"),
            danger=True,
        )
        return False

    async def _send_private_card(
        self,
        interaction: discord.Interaction,
        *,
        title: str,
        body: str,
        accent: V2Palette,
        use_followup: bool = False,
    ) -> None:
        view = ComponentV2Factory.build_card(
            title=title,
            sections=[body],
            accent_color=accent,
            footer_text=t(self.lang, "autoquest.footer"),
            brand=self.brand,
            lang=self.lang,
        )
        if use_followup or interaction.response.is_done():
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

    async def handle_rotate_key(self, interaction: discord.Interaction) -> None:
        async with self.cog._lock_for(self.guild_id, self.target_user_id):
            now = self.cog._now_utc()
            access = await self.cog.bot.db.get_autoquest_access(
                self.guild_id, self.target_user_id
            )
            is_active, _, _ = _is_active_access(access, now)
            if not is_active or access is None:
                await self._send_private_card(
                    interaction,
                    title=t(self.lang, "autoquest.err.title"),
                    body=t(self.lang, "autoquest.err.not_active"),
                    accent=V2Palette.DANGER,
                )
                return
            ready_ts = _cooldown_ready_ts(access.key_rotated_at, now)
            if ready_ts is not None:
                await self._send_private_card(
                    interaction,
                    title=t(self.lang, "autoquest.cooldown.title"),
                    body=t(self.lang, "autoquest.cooldown.rotate", ts=ready_ts),
                    accent=V2Palette.WARNING,
                )
                return
            new_key, new_hash, new_prefix = generate_autoquest_license_key()
            now_iso = format_autoquest_iso_utc(now)
            access.license_key_hash = new_hash
            access.license_key_prefix = new_prefix
            access.device_id = None
            access.key_rotated_at = now_iso
            access.updated_at = now_iso
            saved = await self.cog.bot.db.upsert_autoquest_access(
                self.guild_id, self.target_user_id, access
            )
        self._rebuild(saved)
        await interaction.response.edit_message(view=self)
        await self._send_private_card(
            interaction,
            title=t(self.lang, "autoquest.rotate.success_title"),
            body=t(
                self.lang,
                "autoquest.rotate.success_body",
                license_key=new_key,
                prefix=_masked_prefix(new_prefix),
            ),
            accent=V2Palette.SUCCESS,
            use_followup=True,
        )

    async def handle_reset_device(self, interaction: discord.Interaction) -> None:
        async with self.cog._lock_for(self.guild_id, self.target_user_id):
            now = self.cog._now_utc()
            access = await self.cog.bot.db.get_autoquest_access(
                self.guild_id, self.target_user_id
            )
            is_active, _, _ = _is_active_access(access, now)
            if not is_active or access is None:
                await self._send_private_card(
                    interaction,
                    title=t(self.lang, "autoquest.err.title"),
                    body=t(self.lang, "autoquest.err.not_active"),
                    accent=V2Palette.DANGER,
                )
                return
            if not access.device_id:
                await self._send_private_card(
                    interaction,
                    title=t(self.lang, "autoquest.device.already_unbound_title"),
                    body=t(self.lang, "autoquest.device.already_unbound_body"),
                    accent=V2Palette.WARNING,
                )
                return
            ready_ts = _cooldown_ready_ts(access.device_reset_at, now)
            if ready_ts is not None:
                await self._send_private_card(
                    interaction,
                    title=t(self.lang, "autoquest.cooldown.title"),
                    body=t(self.lang, "autoquest.cooldown.device", ts=ready_ts),
                    accent=V2Palette.WARNING,
                )
                return
            now_iso = format_autoquest_iso_utc(now)
            access.device_id = None
            access.device_reset_at = now_iso
            access.updated_at = now_iso
            saved = await self.cog.bot.db.upsert_autoquest_access(
                self.guild_id, self.target_user_id, access
            )
        self._rebuild(saved)
        await interaction.response.edit_message(view=self)
        await self._send_private_card(
            interaction,
            title=t(self.lang, "autoquest.device.reset_title"),
            body=t(self.lang, "autoquest.device.reset_body"),
            accent=V2Palette.SUCCESS,
            use_followup=True,
        )


class AutoQuest(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._user_locks: dict[tuple[int, int], asyncio.Lock] = {}

    def _lock_for(self, guild_id: int, user_id: int) -> asyncio.Lock:
        key = (int(guild_id), int(user_id))
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    def _now_utc(self) -> datetime:
        return datetime.now(UTC)

    async def cog_command_error(
        self, ctx: commands.Context[Any], error: Exception
    ) -> None:
        if isinstance(error, (Handled, RankDenied)):
            raise error
        if isinstance(
            error,
            (
                commands.BadArgument,
                commands.MissingRequiredArgument,
                commands.MemberNotFound,
                commands.RangeError,
            ),
        ):
            guild = ctx.guild
            lang = await guild_lang(self.bot, guild.id) if guild is not None else "vi"
            brand = guild.name if guild is not None else "Moonys Community"
            view = ComponentV2Factory.build_card(
                title=t(lang, "autoquest.err.title"),
                sections=[t(lang, "autoquest.err.invalid_args")],
                accent_color=V2Palette.DANGER,
                footer_text=t(lang, "autoquest.footer"),
                brand=brand,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                view,
                private=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            raise Handled() from error
        raise error

    async def _send_dm_card(
        self,
        user: discord.abc.Messageable,
        *,
        title: str,
        body: str,
        brand: str,
        lang: str,
    ) -> bool:
        view = ComponentV2Factory.build_card(
            title=title,
            sections=[body],
            accent_color=V2Palette.SUCCESS,
            footer_text=t(lang, "autoquest.footer"),
            brand=brand,
            lang=lang,
        )
        try:
            await user.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    @hybrid(name="buyauto", aliases=["muaauto", "buyquest"])
    @app_commands.describe(
        months="Số tháng muốn mua hoặc cộng dồn (1 - 12 tháng, 10,000,000 MC / 30 ngày)"
    )
    async def buyauto(
        self,
        ctx: commands.Context[Any],
        months: int = 1,
    ) -> None:
        """Mua hoặc gia hạn gói quyền truy cập Silo AutoQuest bằng MoonCoin."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        brand = guild.name
        is_slash = ctx.interaction is not None
        author = ctx.author

        if months < AUTOQUEST_MIN_MONTHS or months > AUTOQUEST_MAX_MONTHS:
            view = ComponentV2Factory.build_card(
                title=t(lang, "autoquest.err.title"),
                sections=[
                    t(
                        lang,
                        "autoquest.err.invalid_months",
                        min_m=AUTOQUEST_MIN_MONTHS,
                        max_m=AUTOQUEST_MAX_MONTHS,
                    )
                ],
                accent_color=V2Palette.DANGER,
                footer_text=t(lang, "autoquest.footer"),
                brand=brand,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        async with self._lock_for(guild.id, author.id):
            now = self._now_utc()
            open_loan = await self.bot.db.get_active_or_overdue_loan(
                guild.id, author.id
            )
            wallet_pre = await self.bot.db.get(UserEconomy, guild.id, author.id)
            if is_user_in_debt(wallet_pre):
                debt_view = build_debt_locked_v2_view(
                    wallet_pre.wallet, lang=lang, brand=brand
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    debt_view,
                    private=is_slash,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                raise DebtLockedError(wallet_pre.wallet)
            if (
                open_loan is not None
                and open_loan.status == "overdue"
                and not await is_owner_equivalent(self.bot, guild, author)
            ):
                eff_debt = -max(1, int(open_loan.remaining))
                debt_view = build_debt_locked_v2_view(
                    eff_debt, lang=lang, brand=brand
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    debt_view,
                    private=is_slash,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                raise DebtLockedError(eff_debt)

            existing = await self.bot.db.get_autoquest_access(guild.id, author.id)
            if (
                existing is not None
                and existing.status == "active"
                and existing.expires_at is None
                and bool(existing.license_key_hash)
            ):
                perm_view = ComponentV2Factory.build_card(
                    title=t(lang, "autoquest.buy.already_permanent_title"),
                    sections=[
                        t(
                            lang,
                            "autoquest.buy.already_permanent_body",
                            prefix=_masked_prefix(existing.license_key_prefix)
                            or "MNQ-••••",
                        )
                    ],
                    accent_color=V2Palette.SUCCESS,
                    footer_text=t(lang, "autoquest.footer"),
                    brand=brand,
                    lang=lang,
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    perm_view,
                    private=is_slash,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            total_cost = months * AUTOQUEST_PRICE_PER_MONTH
            added_days = months * AUTOQUEST_DAYS_PER_MONTH
            now_ts = now.timestamp()

            async def _deduct(tx: Any) -> tuple[str, UserEconomy]:
                eco = await tx.get(UserEconomy, guild.id, author.id)
                if is_user_in_debt(eco):
                    return "debt", eco
                if not eco.infinite_balance:
                    if eco.wallet < total_cost:
                        return "insufficient", eco
                    eco, _ = await tx.apply_wallet_delta(
                        guild.id,
                        author.id,
                        -total_cost,
                        reason=f"autoquest_buy:{months}m",
                        ts=now_ts,
                    )
                return "ok", eco

            tx_status, wallet_after = await self.bot.db.mutate(
                guild.id, (author.id,), _deduct
            )
            if tx_status == "debt":
                debt_view = build_debt_locked_v2_view(
                    wallet_after.wallet, lang=lang, brand=brand
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    debt_view,
                    private=is_slash,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                raise DebtLockedError(wallet_after.wallet)
            if tx_status == "insufficient":
                ins_view = ComponentV2Factory.build_card(
                    title=t(lang, "autoquest.err.title"),
                    sections=[
                        t(
                            lang,
                            "autoquest.err.insufficient_funds",
                            months=months,
                            days=added_days,
                            needed=f"{total_cost:,}",
                            balance=format_mooncoin_balance(
                                wallet_after.wallet, wallet_after.infinite_balance
                            ),
                        )
                    ],
                    accent_color=V2Palette.DANGER,
                    footer_text=t(lang, "autoquest.footer"),
                    brand=brand,
                    lang=lang,
                )
                await ComponentV2Factory.send_v2(
                    ctx,
                    ins_view,
                    private=is_slash,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            existing = await self.bot.db.get_autoquest_access(guild.id, author.id)
            old_exp = parse_autoquest_iso_utc(existing.expires_at) if existing else None
            is_renewal = (
                existing is not None
                and existing.status == "active"
                and bool(existing.license_key_hash)
                and old_exp is not None
                and old_exp > now
            )
            if is_renewal:
                assert existing is not None and old_exp is not None
                new_exp = old_exp + timedelta(days=added_days)
                key_hash = existing.license_key_hash
                key_prefix = existing.license_key_prefix
                device_id = existing.device_id
                device_reset_at = existing.device_reset_at
                key_rotated_at = existing.key_rotated_at
                issued_key: str | None = None
            else:
                new_exp = now + timedelta(days=added_days)
                issued_key, key_hash, key_prefix = generate_autoquest_license_key()
                device_id = None
                device_reset_at = None
                key_rotated_at = None

            record = AutoQuestAccess(
                guild_id=guild.id,
                user_id=author.id,
                status="active",
                license_key_hash=key_hash,
                license_key_prefix=key_prefix,
                expires_at=format_autoquest_iso_utc(new_exp),
                device_id=device_id,
                source="purchase",
                granted_by=None,
                total_months_bought=(
                    (existing.total_months_bought if existing else 0) + months
                ),
                device_reset_at=device_reset_at,
                key_rotated_at=key_rotated_at,
                updated_at=format_autoquest_iso_utc(now),
            )
            await self.bot.db.upsert_autoquest_access(guild.id, author.id, record)

        paid_str = (
            t(lang, "autoquest.buy.paid_infinite")
            if wallet_after.infinite_balance
            else f"{total_cost:,} MoonCoin"
        )
        balance_str = format_mooncoin_balance(
            wallet_after.wallet, wallet_after.infinite_balance
        )
        exp_ts = int(new_exp.timestamp())
        masked = _masked_prefix(key_prefix)

        if is_slash:
            key_line = (
                t(lang, "autoquest.buy.key_new", license_key=issued_key)
                if issued_key is not None
                else t(lang, "autoquest.buy.key_kept", prefix=masked)
            )
            slash_view = ComponentV2Factory.build_card(
                title=t(lang, "autoquest.buy.success_title"),
                sections=[
                    t(
                        lang,
                        "autoquest.buy.success_private",
                        days=added_days,
                        paid=paid_str,
                        exp_ts=exp_ts,
                        balance=balance_str,
                        key_line=key_line,
                    )
                ],
                accent_color=V2Palette.SUCCESS,
                footer_text=t(lang, "autoquest.footer"),
                brand=brand,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                slash_view,
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        dm_key_line = (
            t(lang, "autoquest.buy.key_new", license_key=issued_key)
            if issued_key is not None
            else t(lang, "autoquest.buy.key_kept", prefix=masked)
        )
        dm_sent = await self._send_dm_card(
            author,
            title=t(lang, "autoquest.buy.dm_title"),
            body=t(
                lang,
                "autoquest.buy.success_private",
                days=added_days,
                paid=paid_str,
                exp_ts=exp_ts,
                balance=balance_str,
                key_line=dm_key_line,
            ),
            brand=brand,
            lang=lang,
        )
        public_note = (
            t(lang, "autoquest.buy.dm_sent_note")
            if dm_sent
            else t(lang, "autoquest.buy.dm_closed_note")
        )
        public_view = ComponentV2Factory.build_card(
            title=t(lang, "autoquest.buy.success_title"),
            sections=[
                t(
                    lang,
                    "autoquest.buy.success_public",
                    days=added_days,
                    paid=paid_str,
                    exp_ts=exp_ts,
                    prefix=masked,
                    dm_note=public_note,
                )
            ],
            accent_color=V2Palette.SUCCESS,
            footer_text=t(lang, "autoquest.footer"),
            brand=brand,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            public_view,
            private=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid(name="addauto", aliases=["grantauto", "themauto"])
    @is_guild_owner()
    @app_commands.describe(
        member="Thành viên được cấp quyền Silo AutoQuest",
        days="Số ngày cộng thêm (>0) hoặc 0 để cấp quyền VĨNH VIỄN",
    )
    async def addauto(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
        days: int = 30,
    ) -> None:
        """Cấp hoặc cộng dồn quyền truy cập Silo AutoQuest cho thành viên (Owner)."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        brand = guild.name
        is_slash = ctx.interaction is not None

        if member.bot or days < 0 or days > AUTOQUEST_MAX_GRANT_DAYS:
            err_key = (
                "autoquest.err.bot_target"
                if member.bot
                else "autoquest.err.invalid_days"
            )
            err_view = ComponentV2Factory.build_card(
                title=t(lang, "autoquest.err.title"),
                sections=[t(lang, err_key, max_days=AUTOQUEST_MAX_GRANT_DAYS)],
                accent_color=V2Palette.DANGER,
                footer_text=t(lang, "autoquest.footer"),
                brand=brand,
                lang=lang,
            )
            await ComponentV2Factory.send_v2(
                ctx,
                err_view,
                private=is_slash,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        async with self._lock_for(guild.id, member.id):
            now = self._now_utc()
            existing = await self.bot.db.get_autoquest_access(guild.id, member.id)
            old_exp = parse_autoquest_iso_utc(existing.expires_at) if existing else None
            has_active_key = (
                existing is not None
                and existing.status == "active"
                and bool(existing.license_key_hash)
                and (
                    existing.expires_at is None
                    or (old_exp is not None and old_exp > now)
                )
            )
            if days == 0:
                new_expires_iso: str | None = None
            elif (
                existing is not None
                and existing.status == "active"
                and existing.expires_at is None
            ):
                new_expires_iso = None
            elif (
                existing is not None
                and existing.status == "active"
                and old_exp is not None
                and old_exp > now
            ):
                new_expires_iso = format_autoquest_iso_utc(old_exp + timedelta(days=days))
            else:
                new_expires_iso = format_autoquest_iso_utc(now + timedelta(days=days))

            if has_active_key:
                assert existing is not None
                key_hash = existing.license_key_hash
                key_prefix = existing.license_key_prefix
                device_id = existing.device_id
                device_reset_at = existing.device_reset_at
                key_rotated_at = existing.key_rotated_at
                issued_key: str | None = None
            else:
                issued_key, key_hash, key_prefix = generate_autoquest_license_key()
                device_id = None
                device_reset_at = None
                key_rotated_at = None

            record = AutoQuestAccess(
                guild_id=guild.id,
                user_id=member.id,
                status="active",
                license_key_hash=key_hash,
                license_key_prefix=key_prefix,
                expires_at=new_expires_iso,
                device_id=device_id,
                source="owner_grant",
                granted_by=ctx.author.id,
                total_months_bought=(
                    existing.total_months_bought if existing is not None else 0
                ),
                device_reset_at=device_reset_at,
                key_rotated_at=key_rotated_at,
                updated_at=format_autoquest_iso_utc(now),
            )
            await self.bot.db.upsert_autoquest_access(guild.id, member.id, record)

        if new_expires_iso is None:
            expiry_str = t(lang, "autoquest.expiry.permanent")
        else:
            parsed_new_exp = parse_autoquest_iso_utc(new_expires_iso)
            assert parsed_new_exp is not None
            expiry_str = f"<t:{int(parsed_new_exp.timestamp())}:F>"

        masked = _masked_prefix(key_prefix)
        dm_note = t(lang, "autoquest.add.dm_kept_note")
        if issued_key is not None:
            dm_ok = await self._send_dm_card(
                member,
                title=t(lang, "autoquest.add.dm_title"),
                body=t(
                    lang,
                    "autoquest.add.dm_body",
                    server=brand,
                    expiry=expiry_str,
                    license_key=issued_key,
                ),
                brand=brand,
                lang=lang,
            )
            dm_note = (
                t(lang, "autoquest.add.dm_sent_note")
                if dm_ok
                else t(lang, "autoquest.add.dm_failed_note")
            )

        sections = [
            t(
                lang,
                "autoquest.add.success_body",
                user_id=member.id,
                expiry=expiry_str,
                prefix=masked,
                dm_note=dm_note,
            )
        ]
        if is_slash and issued_key is not None:
            sections.append(
                t(lang, "autoquest.add.owner_key_line", license_key=issued_key)
            )

        view = ComponentV2Factory.build_card(
            title=t(lang, "autoquest.add.success_title"),
            sections=sections,
            accent_color=V2Palette.SUCCESS,
            footer_text=t(lang, "autoquest.footer"),
            brand=brand,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=is_slash,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid(
        name="removeauto",
        aliases=["delauto", "xoaauto", "revokeauto"],
    )
    @is_guild_owner()
    @app_commands.describe(member="Thành viên cần thu hồi quyền Silo AutoQuest")
    async def removeauto(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
    ) -> None:
        """Thu hồi ngay lập tức quyền truy cập Silo AutoQuest của thành viên (Owner)."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        brand = guild.name
        is_slash = ctx.interaction is not None

        async with self._lock_for(guild.id, member.id):
            await self.bot.db.revoke_autoquest_access(guild.id, member.id)

        view = ComponentV2Factory.build_card(
            title=t(lang, "autoquest.remove.success_title"),
            sections=[t(lang, "autoquest.remove.success_body", user_id=member.id)],
            accent_color=V2Palette.WARNING,
            footer_text=t(lang, "autoquest.footer"),
            brand=brand,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=is_slash,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid(name="autokey", aliases=["keyauto"])
    async def autokey(self, ctx: commands.Context[Any]) -> None:
        """Xem trạng thái bản quyền Silo AutoQuest, đổi License Key hoặc gỡ thiết bị cũ."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        access = await self.bot.db.get_autoquest_access(guild.id, ctx.author.id)
        view = AutoQuestKeyView(
            self,
            guild.id,
            ctx.author.id,
            access,
            brand=guild.name,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(AutoQuest(bot))
