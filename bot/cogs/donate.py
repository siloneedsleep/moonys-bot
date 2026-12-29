from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pymongo.errors import OperationFailure, PyMongoError

from bot.config import (
    DEFAULT_DONATE_MIN_AMOUNT_VND,
    DEFAULT_DONATE_ROLE_ID,
    DEFAULT_DONATE_THANK_CHANNEL_ID,
)
from bot.database.adapter import MongoRepository, Transaction
from bot.database.models import UserEconomy
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    private_notice,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem

if TYPE_CHECKING:
    from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase

    from bot.main import Moonys

log = logging.getLogger(__name__)

SEPAY_DONATIONS_COLLECTION = "sepay_donations"
DONATE_CODE_PREFIX = "MDNT"
DONATE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
DONATE_CODE_LEN = 6
DONATE_EXPIRE_MINUTES = 30
DONATE_MAX_AMOUNT_VND = 100_000_000
DONATE_MC_MIN_AMOUNT_VND = 50_000
DONATE_MC_STEP_VND = 10_000
DONATE_MC_PER_STEP = 1_000_000


def compute_donate_mooncoin_bonus(paid_amount_vnd: int) -> int:
    """50,000 VND or more awards 1,000,000 MoonCoin per 10,000 VND (50k -> 5M MC)."""
    amount = int(paid_amount_vnd)
    if amount < DONATE_MC_MIN_AMOUNT_VND:
        return 0
    return (amount // DONATE_MC_STEP_VND) * DONATE_MC_PER_STEP


def format_vnd(amount: int) -> str:
    return f"{int(amount):,}".replace(",", ".") + "đ"


def generate_donate_code() -> str:
    suffix = "".join(secrets.choice(DONATE_CODE_ALPHABET) for _ in range(DONATE_CODE_LEN))
    return f"{DONATE_CODE_PREFIX}{suffix}"


def parse_vnd_amount(raw: str | None) -> int | None:
    """Parse flexible Vietnamese currency input like '50k', '100.000', '1m', '50000'."""
    if raw is None:
        return None
    text = raw.strip().lower().replace(" ", "").replace("vnd", "").replace("đ", "").replace("d", "")
    if not text:
        return None

    m = re.fullmatch(r"(\d+(?:[.,]\d+)?)(k|m|tr)?", text)
    if not m:
        raise Problem(
            "Số tiền không hợp lệ. Ví dụ hợp lệ: `50k`, `100k`, `50000`, `1m` (hoặc để trống để tự nhập khi quét QR)."
        )

    num_str, unit = m.group(1), m.group(2)
    if unit:
        val = float(num_str.replace(",", "."))
        mult = 1_000 if unit == "k" else 1_000_000
        amount = round(val * mult)
    else:
        digits = num_str.replace(".", "").replace(",", "")
        amount = int(digits)

    if amount < 1_000:
        raise Problem("Số tiền donate tối thiểu khi nhập sẵn trên QR là **1.000đ**.")
    if amount > DONATE_MAX_AMOUNT_VND:
        raise Problem(f"Số tiền tối đa mỗi lần tạo QR là **{format_vnd(DONATE_MAX_AMOUNT_VND)}**.")
    return amount


def build_sepay_qr_url(
    *,
    bank_code: str,
    account_number: str,
    code: str,
    amount: int | None = None,
) -> str:
    params: dict[str, str] = {
        "acc": account_number.strip(),
        "bank": bank_code.strip(),
        "des": code.strip(),
        "template": "compact",
    }
    if amount is not None and amount > 0:
        params["amount"] = str(int(amount))
    return f"https://qr.sepay.vn/img?{urlencode(params)}"


def resolve_thank_channel_ids(
    order_channel_id: int | None,
    fixed_thank_channel_id: int | None,
) -> list[int]:
    """Return deduplicated list of channel IDs: command channel + fixed thank-you channel."""
    out: list[int] = []
    for cid in (order_channel_id, fixed_thank_channel_id):
        if isinstance(cid, int) and cid > 0 and cid not in out:
            out.append(cid)
    return out


def _mongo_db_of(bot: Moonys) -> AsyncIOMotorDatabase[Any] | None:
    repo = bot.db
    if not isinstance(repo, MongoRepository):
        return None
    db = getattr(repo, "database", None)
    if db is not None:
        return db  # type: ignore[no-any-return]
    return getattr(repo.collection, "database", None)


def _donations_collection(bot: Moonys) -> AsyncIOMotorCollection[dict[str, Any]] | None:
    db = _mongo_db_of(bot)
    if db is None:
        return None
    return db[SEPAY_DONATIONS_COLLECTION]


class DonateAmountModal(discord.ui.Modal, title="Ủng Hộ Moonys · Nhập Số Tiền"):
    amount_input: discord.ui.TextInput[DonateAmountModal] = discord.ui.TextInput(
        label="Số tiền muốn ủng hộ (VND)",
        placeholder="VD: 50k, 100k, 50000 — hoặc bỏ trống để tự nhập khi quét QR",
        required=False,
        max_length=24,
    )

    def __init__(
        self,
        cog: DonateCog,
        *,
        guild_id: int,
        channel_id: int,
        default_amount: str = "",
    ) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.guild_id = guild_id
        self.channel_id = channel_id
        if default_amount:
            self.amount_input.default = default_amount

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_val = self.amount_input.value.strip() if self.amount_input.value else None
        try:
            parsed_amount = parse_vnd_amount(raw_val)
            qr_view = await self.cog.create_donation_qr_view(
                guild_id=self.guild_id,
                channel_id=self.channel_id,
                user=interaction.user,
                parsed_amount=parsed_amount,
            )
        except Problem as exc:
            await private_notice(interaction, str(exc), danger=True)
            return
        await ComponentV2Factory.send_v2(
            interaction,
            qr_view,
            private=True,
            action="Gửi mã QR Donate riêng tư",
        )


class _OpenAmountModalButton(discord.ui.Button[Any]):
    def __init__(
        self,
        cog: DonateCog,
        *,
        guild_id: int,
        channel_id: int,
        label: str = "Nhập số tiền / Tạo QR",
        default_amount: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
    ) -> None:
        super().__init__(label=label, emoji="💎", style=style)
        self.cog = cog
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.default_amount = default_amount

    async def callback(self, interaction: discord.Interaction) -> None:
        modal = DonateAmountModal(
            self.cog,
            guild_id=self.guild_id,
            channel_id=self.channel_id,
            default_amount=self.default_amount,
        )
        await interaction.response.send_modal(modal)


class _QuickQrButton(discord.ui.Button[Any]):
    def __init__(
        self,
        cog: DonateCog,
        *,
        guild_id: int,
        channel_id: int,
        preset_amount: int | None,
        label: str,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(label=label, emoji="⚡", style=style)
        self.cog = cog
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.preset_amount = preset_amount

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            qr_view = await self.cog.create_donation_qr_view(
                guild_id=self.guild_id,
                channel_id=self.channel_id,
                user=interaction.user,
                parsed_amount=self.preset_amount,
            )
        except Problem as exc:
            await private_notice(interaction, str(exc), danger=True)
            return
        await ComponentV2Factory.send_v2(
            interaction,
            qr_view,
            private=True,
            action="Gửi mã QR Donate riêng tư",
        )


class DonateCog(MoonCog):
    """Tích hợp Donate qua SePay (mdonate / mdnt): tạo VietQR riêng tư, tự động cảm ơn & cấp role Donator."""

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._indexes_ready = False
        self._watch_task: asyncio.Task[None] | None = None
        self._drain_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if isinstance(self.bot.db, MongoRepository):
            if not self.poll_paid_donations.is_running():
                self.poll_paid_donations.start()
            if self._watch_task is None or self._watch_task.done():
                self._watch_task = asyncio.create_task(self._watch_paid_donations())

    async def cog_unload(self) -> None:
        if self.poll_paid_donations.is_running():
            self.poll_paid_donations.cancel()
        if self._watch_task is not None and not self._watch_task.done():
            self._watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task
        self._watch_task = None

    async def _ensure_indexes(self) -> bool:
        if self._indexes_ready:
            return True
        col = _donations_collection(self.bot)
        if col is None:
            return False
        await col.create_index([("code", 1)], unique=True)
        await col.create_index([("sepay_tx_id", 1)], unique=True, sparse=True)
        await col.create_index([("status", 1), ("fulfilled", 1)])
        await col.create_index([("guild_id", 1), ("user_id", 1), ("status", 1)])
        self._indexes_ready = True
        return True

    def _donate_settings(self) -> tuple[str, str, str, int, int, int]:
        s = self.bot.settings
        return (
            s.sepay_bank_code.strip(),
            s.sepay_account_number.strip(),
            s.sepay_account_name.strip(),
            int(s.donate_role_id or DEFAULT_DONATE_ROLE_ID),
            int(s.donate_thank_channel_id or DEFAULT_DONATE_THANK_CHANNEL_ID),
            int(
                s.donate_min_amount_vnd
                if s.donate_min_amount_vnd >= 0
                else DEFAULT_DONATE_MIN_AMOUNT_VND
            ),
        )

    async def create_donation_qr_view(
        self,
        *,
        guild_id: int,
        channel_id: int,
        user: discord.User | discord.Member,
        parsed_amount: int | None,
    ) -> discord.ui.LayoutView:
        bank_code, acc_num, acc_name, role_id, _thank_ch, min_amount = self._donate_settings()
        if not bank_code or not acc_num:
            raise Problem(
                "Hệ thống **SePay Donate** chưa được cấu hình thông tin ngân hàng "
                "(`SEPAY_BANK_CODE`, `SEPAY_ACCOUNT_NUMBER` trong `.env`)."
            )

        col = _donations_collection(self.bot)
        if col is None:
            raise Problem("Bot chưa kết nối MongoDB dùng chung với Web Moonys — không thể tạo đơn Donate.")

        await self._ensure_indexes()

        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=DONATE_EXPIRE_MINUTES)
        code = generate_donate_code()
        for _ in range(5):
            if await col.find_one({"code": code}) is None:
                break
            code = generate_donate_code()

        await col.insert_one(
            {
                "code": code,
                "guild_id": int(guild_id),
                "channel_id": int(channel_id),
                "user_id": int(user.id),
                "expected_amount": parsed_amount,
                "status": "pending",
                "paid_amount": 0,
                "fulfilled": False,
                "fulfilling": False,
                "role_granted": False,
                "created_at": now,
                "expires_at": expires_at,
            }
        )

        qr_url = build_sepay_qr_url(
            bank_code=bank_code,
            account_number=acc_num,
            code=code,
            amount=parsed_amount,
        )

        amount_line = (
            f"• **Số tiền:** `{format_vnd(parsed_amount)}`"
            if parsed_amount is not None
            else "• **Số tiền:** Tự nhập khi quét QR"
        )
        holder_line = f"\n• **Chủ tài khoản:** `{acc_name}`" if acc_name else ""
        role_note = (
            f"Ủng hộ từ **{format_vnd(min_amount)}** trở lên sẽ tự động nhận role <@&{role_id}> "
            f"+ thưởng **1.000.000 MoonCoin / mỗi 10.000đ** (50k = **5.000.000 MC**)!"
            if min_amount > 0
            else f"Tự động cấp role <@&{role_id}> + thưởng **1.000.000 MC / mỗi 10.000đ** (từ 50k)!"
        )

        body = (
            f"Cảm ơn {user.mention} đã ủng hộ duy trì **Moonys**! 💙\n\n"
            f"**Thông tin chuyển khoản (SePay · VietQR)**\n"
            f"• **Ngân hàng:** `{bank_code}`\n"
            f"• **Số tài khoản:** `{acc_num}`"
            f"{holder_line}\n"
            f"{amount_line}\n"
            f"• **Nội dung CK bắt buộc:** `{code}`\n\n"
            f"🎁 {role_note}\n"
            f"⏱️ Mã có hiệu lực trong **{DONATE_EXPIRE_MINUTES} phút** (<t:{int(expires_at.timestamp())}:R>). "
            f"Chuyển xong hệ thống tự xác nhận **gần như tức thì (~1–3 giây)**, gửi cảm ơn qua **DM**, kênh vinh danh và kênh này!"
        )

        return ComponentV2Factory.build_card(
            title="Ủng Hộ Moonys · VietQR SePay",
            subtitle=f"Chỉ mình bạn xem được · Mã: {code}",
            emoji="💎",
            accent_color=V2Palette.GOLD,
            sections=(body,),
            banner_url=qr_url,
            thumbnail_url=user_avatar_url(user),
            footer_text="SePay Auto-Verify · Nhập đúng nội dung CK để hệ thống tự xác nhận",
        )

    @hybrid(
        name="donate",
        aliases=["dnt"],
        description="Ủng hộ Moonys qua VietQR SePay (tự động cảm ơn & cấp role Donator từ 50k)",
    )
    @app_commands.describe(
        amount="Số tiền muốn ủng hộ (VD: 50k, 100k, 50000) hoặc 'top' xem BXH (bỏ trống để mở bảng nhập)"
    )
    async def donate(
        self,
        ctx: commands.Context[Moonys],
        amount: str | None = None,
    ) -> None:
        guild = guild_of(ctx)
        if amount and amount.strip().lower() in {"top", "lb", "leaderboard", "bxh"}:
            await self._send_leaderboard(ctx, guild)
            return

        bank_code, acc_num, _acc_name, role_id, _thank_ch, min_amount = self._donate_settings()
        if not bank_code or not acc_num:
            raise Problem(
                "Hệ thống **SePay Donate** chưa được cấu hình thông tin ngân hàng "
                "(`SEPAY_BANK_CODE`, `SEPAY_ACCOUNT_NUMBER` trong `.env`)."
            )

        channel_id = int(ctx.channel.id) if ctx.channel else 0

        # Slash command (/donate): can open Modal directly or send ephemeral QR immediately
        if ctx.interaction is not None:
            if amount is None or not amount.strip():
                modal = DonateAmountModal(
                    self,
                    guild_id=int(guild.id),
                    channel_id=channel_id,
                )
                await ctx.interaction.response.send_modal(modal)
                return

            parsed_amount = parse_vnd_amount(amount)
            qr_view = await self.create_donation_qr_view(
                guild_id=int(guild.id),
                channel_id=channel_id,
                user=ctx.author,
                parsed_amount=parsed_amount,
            )
            await ComponentV2Factory.send_v2(
                ctx.interaction,
                qr_view,
                private=True,
                action="Gửi mã QR Donate riêng tư",
            )
            return

        # Prefix command (mdnt / mdonate): show prompt card with buttons so Modal & ephemeral QR work
        parsed_preset = parse_vnd_amount(amount) if (amount and amount.strip()) else None
        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
        prompt_perk = (
            f"🎁 Ủng hộ từ **{format_vnd(min_amount)}** tự động nhận role <@&{role_id}> "
            f"+ thưởng **1.000.000 MC / mỗi 10.000đ** (50k = **5M MC**)!"
        )
        if parsed_preset is not None:
            row.add_item(
                _QuickQrButton(
                    self,
                    guild_id=int(guild.id),
                    channel_id=channel_id,
                    preset_amount=parsed_preset,
                    label=f"Tạo QR {format_vnd(parsed_preset)} (riêng tư)",
                    style=discord.ButtonStyle.primary,
                )
            )
            row.add_item(
                _OpenAmountModalButton(
                    self,
                    guild_id=int(guild.id),
                    channel_id=channel_id,
                    label="Đổi số tiền",
                    default_amount=str(parsed_preset),
                    style=discord.ButtonStyle.secondary,
                )
            )
            prompt_body = (
                f"{ctx.author.mention}, bấm nút bên dưới để nhận **mã QR VietQR {format_vnd(parsed_preset)}** "
                f"(hiển thị riêng tư, chỉ mình bạn xem được).\n"
                f"{prompt_perk}"
            )
        else:
            row.add_item(
                _OpenAmountModalButton(
                    self,
                    guild_id=int(guild.id),
                    channel_id=channel_id,
                    label="Nhập số tiền",
                    style=discord.ButtonStyle.primary,
                )
            )
            row.add_item(
                _QuickQrButton(
                    self,
                    guild_id=int(guild.id),
                    channel_id=channel_id,
                    preset_amount=None,
                    label="Bỏ trống số tiền (tự nhập khi quét)",
                    style=discord.ButtonStyle.secondary,
                )
            )
            prompt_body = (
                f"{ctx.author.mention}, chọn **Nhập số tiền** (mở bảng nhập nhanh) hoặc **Bỏ trống số tiền** "
                f"để nhận mã QR VietQR hiển thị riêng tư (chỉ mình bạn xem được).\n"
                f"{prompt_perk}"
            )

        prompt_view = ComponentV2Factory.build_card(
            title="Ủng Hộ Moonys · Chọn Mức Donate",
            subtitle="Mã QR sẽ chỉ hiển thị riêng cho bạn",
            emoji="💎",
            accent_color=V2Palette.GOLD,
            sections=(prompt_body,),
            action_rows=(row,),
            author_id=int(ctx.author.id),
            timeout=180.0,
            footer_text="SePay Auto-Verify · Hoặc dùng /donate để mở bảng nhập trực tiếp",
        )
        await ComponentV2Factory.send_v2(ctx, prompt_view, delete_after=180.0)

    async def _send_leaderboard(
        self,
        ctx: commands.Context[Moonys],
        guild: discord.Guild,
    ) -> None:
        col = _donations_collection(self.bot)
        if col is None:
            raise Problem("Bot chưa kết nối MongoDB.")

        pipeline: list[dict[str, Any]] = [
            {"$match": {"guild_id": int(guild.id), "status": "paid"}},
            {
                "$group": {
                    "_id": "$user_id",
                    "total": {"$sum": "$paid_amount"},
                    "count": {"$sum": 1},
                }
            },
            {"$sort": {"total": -1}},
            {"$limit": 10},
        ]
        rows = await col.aggregate(pipeline).to_list(length=10)
        if not rows:
            body = "Chưa có lượt ủng hộ nào được ghi nhận. Gõ `mdonate` hoặc `mdnt` để mở hàng nhé!"
        else:
            medals = ["🥇", "🥈", "🥉"]
            lines: list[str] = []
            for idx, row in enumerate(rows):
                prefix = medals[idx] if idx < 3 else f"**#{idx + 1}**"
                uid = int(row["_id"])
                total = int(row.get("total") or 0)
                cnt = int(row.get("count") or 0)
                lines.append(f"{prefix} <@{uid}> — **{format_vnd(total)}** ({cnt} lần)")
            body = "\n".join(lines)

        view = ComponentV2Factory.build_card(
            title="Bảng Vinh Danh Donator Moonys",
            subtitle=f"Top {len(rows)} nhà hảo tâm tại {guild.name}",
            emoji="🏆",
            accent_color=V2Palette.GOLD,
            sections=(body,),
            footer_text="Cảm ơn mọi đóng góp giúp Moonys hoạt động 24/7!",
        )
        await ComponentV2Factory.send_v2(ctx, view)

    async def _total_donated_by_user(
        self,
        col: AsyncIOMotorCollection[dict[str, Any]],
        guild_id: int,
        user_id: int,
    ) -> int:
        pipeline: list[dict[str, Any]] = [
            {
                "$match": {
                    "guild_id": int(guild_id),
                    "user_id": int(user_id),
                    "status": "paid",
                }
            },
            {"$group": {"_id": None, "total": {"$sum": "$paid_amount"}}},
        ]
        rows = await col.aggregate(pipeline).to_list(length=1)
        return int(rows[0].get("total") or 0) if rows else 0

    async def _fulfill_donation(
        self,
        col: AsyncIOMotorCollection[dict[str, Any]],
        doc: dict[str, Any],
    ) -> None:
        _, _, _, role_id, fixed_thank_ch, min_amount = self._donate_settings()
        guild_id = int(doc.get("guild_id") or 0)
        user_id = int(doc.get("user_id") or 0)
        order_ch_id = int(doc.get("channel_id") or 0)
        paid_amount = int(doc.get("paid_amount") or 0)
        code = str(doc.get("code") or "")
        gateway = str(doc.get("gateway") or "SePay")

        guild = self.bot.get_guild(guild_id)
        if guild is None:
            try:
                guild = await self.bot.fetch_guild(guild_id)
            except discord.HTTPException:
                guild = None

        member: discord.Member | None = None
        if guild is not None and user_id > 0:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.HTTPException:
                    member = None

        total_donated = await self._total_donated_by_user(col, guild_id, user_id)
        qualifies_for_role = paid_amount >= min_amount or total_donated >= min_amount

        role_granted = False
        role_note = ""
        if qualifies_for_role and guild is not None and member is not None:
            role = guild.get_role(role_id)
            if role is not None:
                if role in member.roles:
                    role_granted = True
                    role_note = f"👑 Đã sở hữu role <@&{role_id}>!"
                else:
                    try:
                        await member.add_roles(
                            role,
                            reason=f"SePay Donate auto-role ({code} · {format_vnd(paid_amount)})",
                        )
                        role_granted = True
                        role_note = f"👑 Đã tự động cấp role <@&{role_id}>!"
                    except discord.Forbidden:
                        log.warning(
                            "Không đủ quyền cấp role Donator %s cho user %s (hãy kéo role Bot lên cao hơn).",
                            role_id,
                            user_id,
                        )
                        role_note = f"⚠️ Đã đạt mốc nhận <@&{role_id}> (hãy báo BQT nếu chưa thấy role)."
                    except discord.HTTPException as exc:
                        log.warning("Lỗi Discord HTTP khi cấp role %s: %s", role_id, exc)
            else:
                log.warning("Không tìm thấy role Donator %s trong guild %s", role_id, guild_id)
        elif not qualifies_for_role and min_amount > 0:
            remaining = max(0, min_amount - total_donated)
            role_note = (
                f"💫 Tổng ủng hộ hiện tại: **{format_vnd(total_donated)}** "
                f"(còn **{format_vnd(remaining)}** để mở khóa role <@&{role_id}>)."
            )

        bonus_mc = compute_donate_mooncoin_bonus(paid_amount)
        mooncoin_awarded = 0
        if bonus_mc > 0 and guild_id > 0 and user_id > 0:
            try:
                async with self.bot.locks.for_key(("donate_mc", guild_id, user_id)):
                    async def credit_wallet(tx: Transaction) -> None:
                        account = await tx.get(UserEconomy, guild_id, user_id)
                        account.wallet = max(0, account.wallet) + bonus_mc
                        await tx.log_economy_ledger(
                            guild_id,
                            user_id,
                            delta=bonus_mc,
                            account="wallet",
                            reason=f"sepay_donate_bonus_{code}",
                            balance_after=account.wallet,
                        )
                        await tx.put(account)

                    await self.bot.db.mutate(guild_id, (user_id,), credit_wallet)
                mooncoin_awarded = bonus_mc
            except Exception:
                log.exception(
                    "Lỗi cộng %s MoonCoin thưởng donate %s cho user %s",
                    bonus_mc,
                    code,
                    user_id,
                )

        mc_line = (
            f"\n• **Thưởng MoonCoin:** `+{mooncoin_awarded:,} MC` 🪙"
            if mooncoin_awarded > 0
            else ""
        )

        mention = member.mention if member is not None else f"<@{user_id}>"
        thank_body = (
            f"Cảm ơn {mention} rất nhiều vì đã ủng hộ **Moonys**! 💖\n\n"
            f"• **Số tiền vừa ủng hộ:** `{format_vnd(paid_amount)}`\n"
            f"• **Tổng ủng hộ tích lũy:** `{format_vnd(total_donated)}`\n"
            f"• **Cổng thanh toán:** `{gateway}` · Mã `{code}`"
            f"{mc_line}\n"
            f"{role_note}"
        )

        thank_view = ComponentV2Factory.build_card(
            title="Cảm Ơn Đã Ủng Hộ Moonys!",
            subtitle=f"Xác nhận tự động qua SePay · {format_vnd(paid_amount)}",
            emoji="💖",
            accent_color=V2Palette.GOLD,
            sections=(thank_body,),
            thumbnail_url=user_avatar_url(member) if member is not None else None,
            footer_text="Moonys Community · Cảm ơn sự đồng hành của bạn!",
        )

        thanked_channels: list[int] = []
        for ch_id in resolve_thank_channel_ids(order_ch_id, fixed_thank_ch):
            channel = self.bot.get_channel(ch_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(ch_id)
                except discord.HTTPException:
                    channel = None
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                try:
                    await channel.send(view=thank_view)
                    thanked_channels.append(ch_id)
                except discord.HTTPException as exc:
                    log.warning("Không thể gửi lời cảm ơn vào kênh %s: %s", ch_id, exc)

        # Send DM receipt (fetch User fallback if member not in cache)
        dm_target: discord.abc.Messageable | None = member
        if dm_target is None and user_id > 0:
            try:
                dm_target = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            except discord.HTTPException:
                dm_target = None
        dm_sent = False
        if dm_target is not None:
            try:
                await dm_target.send(view=thank_view)
                dm_sent = True
            except discord.HTTPException:
                pass

        await col.update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "fulfilled": True,
                    "fulfilling": False,
                    "fulfilled_at": datetime.now(UTC),
                    "role_granted": role_granted,
                    "mooncoin_awarded": mooncoin_awarded,
                    "thanked_channels": thanked_channels,
                    "dm_sent": dm_sent,
                }
            },
        )

    async def _drain_paid_donations(self) -> None:
        col = _donations_collection(self.bot)
        if col is None:
            return
        async with self._drain_lock:
            await self._ensure_indexes()
            for _ in range(10):
                doc = await col.find_one_and_update(
                    {
                        "status": "paid",
                        "fulfilled": False,
                        "fulfilling": {"$ne": True},
                    },
                    {"$set": {"fulfilling": True}},
                    return_document=True,
                )
                if doc is None:
                    break
                try:
                    await self._fulfill_donation(col, doc)
                except Exception:
                    log.exception("Lỗi xử lý fulfillment đơn donate %s", doc.get("code"))
                    await col.update_one(
                        {"_id": doc["_id"]},
                        {"$set": {"fulfilling": False}},
                    )

    async def _watch_paid_donations(self) -> None:
        await self.bot.wait_until_ready()
        pipeline: list[dict[str, Any]] = [
            {
                "$match": {
                    "$or": [
                        {"updateDescription.updatedFields.status": "paid"},
                        {"fullDocument.status": "paid"},
                    ]
                }
            }
        ]
        backoff = 2.0
        while True:
            col = _donations_collection(self.bot)
            if col is None:
                return
            try:
                await self._ensure_indexes()
                async with col.watch(pipeline, full_document="updateLookup") as stream:
                    log.info("SePay Donate Change Stream active (real-time mode).")
                    self.poll_paid_donations.change_interval(seconds=30.0)
                    backoff = 2.0
                    # Drain any orders paid just before stream connected
                    await self._drain_paid_donations()
                    async for _change in stream:
                        await self._drain_paid_donations()
            except asyncio.CancelledError:
                raise
            except OperationFailure as exc:
                # Standalone MongoDB without replica set doesn't support Change Streams
                log.warning(
                    "MongoDB Change Stream không khả dụng (%s) — chuyển sang poll nhanh 2 giây.",
                    exc,
                )
                self.poll_paid_donations.change_interval(seconds=2.0)
                return
            except PyMongoError as exc:
                log.warning(
                    "SePay Change Stream mất kết nối (%s) — thử kết nối lại sau %.0fs.",
                    exc,
                    backoff,
                )
                self.poll_paid_donations.change_interval(seconds=3.0)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            except Exception:
                log.exception("Lỗi không mong đợi trong SePay Change Stream")
                self.poll_paid_donations.change_interval(seconds=3.0)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    @tasks.loop(seconds=30)
    async def poll_paid_donations(self) -> None:
        try:
            await self._drain_paid_donations()
        except Exception:
            log.exception("Lỗi vòng lặp poll_paid_donations")

    @poll_paid_donations.before_loop
    async def _before_poll(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(DonateCog(bot))
