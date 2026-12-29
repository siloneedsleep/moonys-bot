from __future__ import annotations

import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.config import (
    DEFAULT_DONATE_MIN_AMOUNT_VND,
    DEFAULT_DONATE_ROLE_ID,
    DEFAULT_DONATE_THANK_CHANNEL_ID,
)
from bot.database.adapter import MongoRepository
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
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


class DonateCog(MoonCog):
    """Tích hợp Donate qua SePay (mdonate / mdnt): tạo VietQR, tự động cảm ơn & cấp role Donator."""

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._indexes_ready = False

    async def cog_load(self) -> None:
        if isinstance(self.bot.db, MongoRepository) and not self.poll_paid_donations.is_running():
            self.poll_paid_donations.start()

    async def cog_unload(self) -> None:
        if self.poll_paid_donations.is_running():
            self.poll_paid_donations.cancel()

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
            int(s.donate_min_amount_vnd if s.donate_min_amount_vnd >= 0 else DEFAULT_DONATE_MIN_AMOUNT_VND),
        )

    @hybrid(
        name="donate",
        aliases=["dnt"],
        description="Ủng hộ Moonys qua VietQR SePay (tự động cảm ơn & cấp role Donator từ 50k)",
    )
    @app_commands.describe(
        amount="Số tiền muốn ủng hộ (VD: 50k, 100k, 50000) hoặc gõ 'top' để xem bảng vinh danh"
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

        bank_code, acc_num, acc_name, role_id, _thank_ch, min_amount = self._donate_settings()
        if not bank_code or not acc_num:
            raise Problem(
                "Hệ thống **SePay Donate** chưa được cấu hình thông tin ngân hàng "
                "(`SEPAY_BANK_CODE`, `SEPAY_ACCOUNT_NUMBER` trong `.env`)."
            )

        col = _donations_collection(self.bot)
        if col is None:
            raise Problem("Bot chưa kết nối MongoDB dùng chung với Web Moonys — không thể tạo đơn Donate.")

        parsed_amount = parse_vnd_amount(amount)
        await self._ensure_indexes()

        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=DONATE_EXPIRE_MINUTES)
        code = generate_donate_code()
        for _ in range(5):
            if await col.find_one({"code": code}) is None:
                break
            code = generate_donate_code()

        channel_id = int(ctx.channel.id) if ctx.channel else 0
        await col.insert_one(
            {
                "code": code,
                "guild_id": int(guild.id),
                "channel_id": channel_id,
                "user_id": int(ctx.author.id),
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
            f"Ủng hộ từ **{format_vnd(min_amount)}** trở lên (tính cả cộng dồn) "
            f"sẽ tự động nhận role <@&{role_id}>!"
            if min_amount > 0
            else f"Tự động cấp role <@&{role_id}> ngay khi chuyển khoản thành công!"
        )

        body = (
            f"Cảm ơn {ctx.author.mention} đã ủng hộ duy trì **Moonys**! 💙\n\n"
            f"**Thông tin chuyển khoản (SePay · VietQR)**\n"
            f"• **Ngân hàng:** `{bank_code}`\n"
            f"• **Số tài khoản:** `{acc_num}`"
            f"{holder_line}\n"
            f"{amount_line}\n"
            f"• **Nội dung CK bắt buộc:** `{code}`\n\n"
            f"🎁 {role_note}\n"
            f"⏱️ Mã có hiệu lực trong **{DONATE_EXPIRE_MINUTES} phút** (<t:{int(expires_at.timestamp())}:R>). "
            f"Chuyển xong hệ thống tự xác nhận sau **~5–15 giây**!"
        )

        view = ComponentV2Factory.build_card(
            title="Ủng Hộ Moonys · VietQR SePay",
            subtitle=f"Mã giao dịch: {code}",
            emoji="💎",
            accent_color=V2Palette.GOLD,
            sections=(body,),
            banner_url=qr_url,
            thumbnail_url=user_avatar_url(ctx.author),
            footer_text="SePay Auto-Verify · Nhập đúng nội dung CK để hệ thống tự cộng",
        )
        await ComponentV2Factory.send_v2(ctx, view)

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
            body = "Chưa có lượt ủng hộ nào được ghi nhận. Gõ `mdonate` hoặc `mdnt 50k` để mở hàng nhé!"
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

        mention = member.mention if member is not None else f"<@{user_id}>"
        thank_body = (
            f"Cảm ơn {mention} rất nhiều vì đã ủng hộ **Moonys**! 💖\n\n"
            f"• **Số tiền vừa ủng hộ:** `{format_vnd(paid_amount)}`\n"
            f"• **Tổng ủng hộ tích lũy:** `{format_vnd(total_donated)}`\n"
            f"• **Cổng thanh toán:** `{gateway}` · Mã `{code}`\n"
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

        # Best-effort DM receipt
        if member is not None:
            try:
                await member.send(view=thank_view)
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
                    "thanked_channels": thanked_channels,
                }
            },
        )

    @tasks.loop(seconds=8)
    async def poll_paid_donations(self) -> None:
        col = _donations_collection(self.bot)
        if col is None:
            return
        try:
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
        except Exception:
            log.exception("Lỗi vòng lặp poll_paid_donations")

    @poll_paid_donations.before_loop
    async def _before_poll(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(DonateCog(bot))
