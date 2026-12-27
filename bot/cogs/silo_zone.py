from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import MongoRepository, Transaction
from bot.database.models import UserEconomy
from bot.economy.engine import ensure_not_in_debt, format_mooncoin_balance
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid, is_owner_equivalent
from bot.utils.discord_io import Problem, acknowledge
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang

if TYPE_CHECKING:
    from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase

    from bot.main import Moonys

log = logging.getLogger(__name__)

SILO_SUB_COLLECTION = "silo_zone_subscriptions"
SILO_SUB_PRICE_PER_MONTH = 20_000_000
SILO_SUB_DAYS_PER_MONTH = 30
SILO_SUB_REMIND_DAYS = 3
SILO_SUB_MAX_MONTHS_PER_TX = 12
SILO_DEFAULT_OWNER_ID = 914831312295165982
SILO_WEB_URL = "https://www.siloneedsleep.xyz/moonys/silo-zone"
PLAYGROUND_WEB_URL = "https://www.siloneedsleep.xyz/moonys/playground"


def _zone_brand(is_owner: bool) -> str:
    return "Silo Zone" if is_owner else "Playground"


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            return None
    return None


def compute_stacked_expiry(
    current_expires_at: datetime | None,
    months: int,
    now: datetime | None = None,
) -> datetime:
    safe_months = max(1, min(SILO_SUB_MAX_MONTHS_PER_TX, int(months)))
    ref_now = _as_utc(now) or datetime.now(UTC)
    cur = _as_utc(current_expires_at)
    base = cur if (cur is not None and cur > ref_now) else ref_now
    return base + timedelta(days=safe_months * SILO_SUB_DAYS_PER_MONTH)


def should_send_expiry_reminder(
    doc: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    ref_now = _as_utc(now) or datetime.now(UTC)
    exp = _as_utc(doc.get("expires_at"))
    if exp is None or exp <= ref_now:
        return False
    if (exp - ref_now) > timedelta(days=SILO_SUB_REMIND_DAYS):
        return False
    rem = _as_utc(doc.get("reminded_for_expires_at"))
    return rem is None or abs((rem - exp).total_seconds()) > 1.0


def _mongo_db_of(bot: Moonys) -> AsyncIOMotorDatabase[Any] | None:
    repo = bot.db
    if not isinstance(repo, MongoRepository):
        return None
    db = getattr(repo, "database", None)
    if db is not None:
        return db  # type: ignore[no-any-return]
    return getattr(repo.collection, "database", None)


def _subs_collection(bot: Moonys) -> AsyncIOMotorCollection[dict[str, Any]] | None:
    db = _mongo_db_of(bot)
    if db is None:
        return None
    return db[SILO_SUB_COLLECTION]


async def get_silo_subscription_doc(
    bot: Moonys,
    user_id: int,
) -> dict[str, Any] | None:
    col = _subs_collection(bot)
    if col is None:
        return None
    return await col.find_one({"_id": str(user_id)})


async def purchase_silo_zone_pass(
    bot: Moonys,
    *,
    guild_id: int,
    user_id: int,
    months: int,
    free_owner: bool = False,
) -> dict[str, Any]:
    if months < 1 or months > SILO_SUB_MAX_MONTHS_PER_TX:
        raise Problem(
            f"Số tháng mua phải nằm trong khoảng **1 – {SILO_SUB_MAX_MONTHS_PER_TX}** tháng."
        )

    brand = _zone_brand(free_owner)
    col = _subs_collection(bot)
    if col is None:
        raise Problem(
            f"Bot chưa kết nối MongoDB dùng chung với Web Moonys — không thể kích hoạt {brand} Pass."
        )

    cost = months * SILO_SUB_PRICE_PER_MONTH

    async with bot.locks.for_key(("silo_zone_sub", guild_id, user_id)):
        wallet_after = 0
        infinite_after = False
        charged = 0

        async def debit_wallet(tx: Transaction) -> None:
            nonlocal wallet_after, infinite_after, charged
            account = await tx.get(UserEconomy, guild_id, user_id)
            is_inf = bool(account.infinite_balance or free_owner)
            if not is_inf:
                ensure_not_in_debt(account)
                if account.wallet < cost:
                    missing = cost - max(0, account.wallet)
                    raise Problem(
                        f"Không đủ MoonCoin để mua **{months} tháng** {brand} Pass.\n"
                        f"• Cần: **{cost:,} MC**\n"
                        f"• Hiện có: **{max(0, account.wallet):,} MC**\n"
                        f"• Thiếu: **{missing:,} MC**"
                    )
                account.wallet = max(0, account.wallet - cost)
                charged = cost
                await tx.log_economy_ledger(
                    guild_id,
                    user_id,
                    delta=-cost,
                    account="wallet",
                    reason=f"silo_zone_pass_bot_{months}m",
                    balance_after=account.wallet,
                )
            wallet_after = account.wallet
            infinite_after = is_inf
            await tx.put(account)

        await bot.db.mutate(guild_id, (user_id,), debit_wallet)

        now = datetime.now(UTC)
        uid_str = str(user_id)
        existing = await col.find_one({"_id": uid_str})
        new_expires = compute_stacked_expiry(
            existing.get("expires_at") if isinstance(existing, dict) else None,
            months,
            now=now,
        )
        prev_months = int((existing or {}).get("total_months_purchased") or 0)
        prev_spent = int((existing or {}).get("total_spent_mooncoin") or 0)
        created_at = _as_utc((existing or {}).get("created_at")) or now

        await col.replace_one(
            {"_id": uid_str},
            {
                "_id": uid_str,
                "user_id": uid_str,
                "guild_id": str(guild_id),
                "expires_at": new_expires,
                "total_months_purchased": prev_months + months,
                "total_spent_mooncoin": prev_spent + charged,
                "last_purchased_at": now,
                "last_purchase_source": "bot",
                "reminded_for_expires_at": (existing or {}).get("reminded_for_expires_at"),
                "reminded_at": (existing or {}).get("reminded_at"),
                "dm_reminder_failed": False,
                "created_at": created_at,
                "updated_at": now,
            },
            upsert=True,
        )

        remaining_days = max(1, math.ceil((new_expires - now).total_seconds() / 86400))
        return {
            "months": months,
            "cost": charged,
            "wallet_after": wallet_after,
            "infinite_balance": infinite_after,
            "expires_at": new_expires,
            "remaining_days": remaining_days,
        }


def build_silo_expiry_dm_view(expires_at: datetime) -> BaseV2LayoutView:
    ts = int(expires_at.timestamp())
    view = BaseV2LayoutView(timeout=None)
    items: list[discord.ui.Item[Any]] = []
    items.extend(
        ComponentV2Factory.header(
            "Playground Pass sắp hết hạn",
            emoji="⏰",
            subtitle="Nhắc nhở tự động trước 3 ngày hết quyền truy cập",
        )
    )
    items.append(ComponentV2Factory.separator())
    items.append(
        discord.ui.TextDisplay(
            f"Gói **Playground Pass** của bạn sẽ hết hạn vào **<t:{ts}:F>** (<t:{ts}:R>).\n\n"
            f"Vui lòng nhanh chóng thanh toán gia hạn (**{SILO_SUB_PRICE_PER_MONTH:,} MoonCoin / {SILO_SUB_DAYS_PER_MONTH} ngày**, có thể cộng dồn) "
            f"để tránh bị ngắt phiên **AutoBadge Go Live**, **Game Playtime** và **Custom Presence**.\n\n"
            f"• Gia hạn trên Discord Bot: dùng lệnh `/playground` hoặc `/buy playground`\n"
            f"• Gia hạn trên Web Moonys: bấm nút bên dưới"
        )
    )
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
        discord.ui.Button(
            label="Gia hạn ngay trên Web Moonys",
            style=discord.ButtonStyle.link,
            url=PLAYGROUND_WEB_URL,
            emoji="🌐",
        )
    )
    items.append(row)
    items.append(ComponentV2Factory.footer("Moonys • Playground Subscription"))
    view.add_item(discord.ui.Container(*items, accent_color=V2Palette.WARNING))
    return view


class _BuySiloMonthsButton(discord.ui.Button["SiloZonePassView"]):
    def __init__(self, months: int, style: discord.ButtonStyle) -> None:
        price_m = (months * SILO_SUB_PRICE_PER_MONTH) // 1_000_000
        super().__init__(
            label=f"Mua / Gia hạn +{months} tháng ({price_m}M MC)",
            style=style,
            emoji="💳",
        )
        self.months = months

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_buy(interaction, self.months)


class SiloZonePassView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        user: discord.Member | discord.User,
        wallet: int,
        infinite: bool,
        sub_doc: dict[str, Any] | None,
        *,
        is_owner: bool = False,
        notice: str | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=user.id, lang=lang, timeout=180.0)
        self.bot = bot
        self.guild = guild
        self.user = user
        self.wallet = wallet
        self.infinite = infinite
        self.sub_doc = sub_doc
        self.is_owner = is_owner
        self.notice = notice
        self._render()

    def _render(self) -> None:
        self.clear_items()
        now = datetime.now(UTC)
        exp = _as_utc((self.sub_doc or {}).get("expires_at"))
        active = exp is not None and exp > now

        if self.is_owner:
            status_line = "👑 **Owner — Miễn phí vĩnh viễn**"
            accent = V2Palette.BRAND
        elif active and exp is not None:
            ts = int(exp.timestamp())
            expiring = (exp - now) <= timedelta(days=SILO_SUB_REMIND_DAYS)
            status_line = (
                f"{'⚠️ Sắp hết hạn' if expiring else '✅ Đang hoạt động'} • "
                f"Hết hạn **<t:{ts}:F>** (<t:{ts}:R>)"
            )
            accent = V2Palette.WARNING if expiring else V2Palette.SUCCESS
        else:
            status_line = "🔒 **Chưa kích hoạt / Đã hết hạn**"
            accent = V2Palette.BRAND

        brand = _zone_brand(self.is_owner)
        web_url = SILO_WEB_URL if self.is_owner else PLAYGROUND_WEB_URL
        cmd_hint = "/silozone" if self.is_owner else "/playground"
        bal_str = format_mooncoin_balance(self.wallet, infinite=self.infinite)
        items: list[discord.ui.Item[Any]] = []
        items.extend(
            ComponentV2Factory.header(
                f"{brand} Pass",
                emoji="📡",
                subtitle="AutoBadge Go Live 24/7 • Game Playtime • Custom Presence & GIF",
                thumbnail_url=user_avatar_url(self.user),
            )
        )
        items.append(ComponentV2Factory.separator())

        lines = [
            f"• **Trạng thái:** {status_line}",
            f"• **Đơn giá:** `{SILO_SUB_PRICE_PER_MONTH:,} MoonCoin` / `{SILO_SUB_DAYS_PER_MONTH} ngày` *(tự động cộng dồn)*",
            f"• **Số dư ví:** {bal_str}",
            "• **Nhắc nhở:** Bot tự động nhắn DM nhắc thanh toán trước khi hết hạn **3 ngày**.",
        ]
        if self.notice:
            lines.append(f"\n{self.notice}")

        items.append(discord.ui.TextDisplay("\n".join(lines)))

        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
            _BuySiloMonthsButton(1, discord.ButtonStyle.primary),
            _BuySiloMonthsButton(3, discord.ButtonStyle.success),
            discord.ui.Button(
                label=f"Mở {brand} Web",
                style=discord.ButtonStyle.link,
                url=web_url,
                emoji="🌐",
            ),
        )
        items.append(row)
        items.append(ComponentV2Factory.footer(f"Dùng {cmd_hint} [số_tháng] để mua nhiều tháng hơn (tối đa 12)"))
        self.add_item(discord.ui.Container(*items, accent_color=accent))

    async def handle_buy(self, interaction: discord.Interaction, months: int) -> None:
        await interaction.response.defer()
        receipt = await purchase_silo_zone_pass(
            self.bot,
            guild_id=self.guild.id,
            user_id=self.user.id,
            months=months,
            free_owner=self.is_owner,
        )
        self.wallet = int(receipt["wallet_after"])
        self.infinite = bool(receipt["infinite_balance"])
        self.sub_doc = await get_silo_subscription_doc(self.bot, self.user.id)
        ts = int(receipt["expires_at"].timestamp())
        self.notice = (
            f"✅ **Thanh toán thành công +{months} tháng!** "
            f"Đã trừ `{receipt['cost']:,} MC` • Hạn mới: **<t:{ts}:F>**."
        )
        self._render()
        await interaction.edit_original_response(view=self)


class SiloZoneCog(MoonCog):
    """Quản lý thuê bao Playground Pass / Silo Zone Pass (20M MC/30 ngày, cộng dồn) & nhắc DM trước 3 ngày."""

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._indexes_ready = False

    async def cog_load(self) -> None:
        if isinstance(self.bot.db, MongoRepository) and not self.expiry_reminder_loop.is_running():
            self.expiry_reminder_loop.start()

    async def cog_unload(self) -> None:
        if self.expiry_reminder_loop.is_running():
            self.expiry_reminder_loop.cancel()

    @hybrid("ECONOMY", name="playground", aliases=["pg", "pgpass", "silozone", "sz", "silopass"])
    @app_commands.describe(
        months="Số tháng muốn mua/gia hạn ngay (1–12, mỗi tháng 20.000.000 MoonCoin, cộng dồn). Để trống để mở bảng quản lý."
    )
    async def playground(
        self,
        ctx: commands.Context[Any],
        months: int | None = None,
    ) -> None:
        """Xem trạng thái hoặc mua/gia hạn gói Playground Pass (20M MoonCoin / 30 ngày)."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        is_owner = (
            ctx.author.id == SILO_DEFAULT_OWNER_ID
            or await is_owner_equivalent(self.bot, guild, ctx.author)
        )
        brand = _zone_brand(is_owner)
        notice: str | None = None

        if months is not None:
            await acknowledge(ctx)
            receipt = await purchase_silo_zone_pass(
                self.bot,
                guild_id=guild.id,
                user_id=ctx.author.id,
                months=months,
                free_owner=is_owner,
            )
            ts = int(receipt["expires_at"].timestamp())
            notice = (
                f"✅ **Đã kích hoạt +{months} tháng {brand} Pass!** "
                f"Trừ `{receipt['cost']:,} MC` • Hạn sử dụng mới: **<t:{ts}:F>**."
            )

        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        sub_doc = await get_silo_subscription_doc(self.bot, ctx.author.id)
        view = SiloZonePassView(
            self.bot,
            guild,
            ctx.author,
            wallet.wallet,
            bool(wallet.infinite_balance or is_owner),
            sub_doc,
            is_owner=is_owner,
            notice=notice,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action=f"Gửi bảng {brand} Pass")

    async def run_expiry_reminder_scan(self, now: datetime | None = None) -> int:
        col = _subs_collection(self.bot)
        if col is None:
            return 0
        if not self._indexes_ready:
            try:
                await col.create_index("expires_at")
                self._indexes_ready = True
            except Exception as exc:  # noqa: BLE001
                log.debug("Bo qua tao index silo_zone_subscriptions: %s", exc)

        ref_now = _as_utc(now) or datetime.now(UTC)
        cutoff = ref_now + timedelta(days=SILO_SUB_REMIND_DAYS)
        cursor = col.find({"expires_at": {"$gt": ref_now, "$lte": cutoff}})
        sent_count = 0

        async for doc in cursor:
            if not should_send_expiry_reminder(doc, now=ref_now):
                continue
            uid_raw = str(doc.get("user_id") or doc.get("_id") or "").strip()
            if not uid_raw.isdigit():
                continue
            uid = int(uid_raw)
            if uid == SILO_DEFAULT_OWNER_ID:
                continue

            exp = _as_utc(doc.get("expires_at"))
            if exp is None:
                continue

            dm_failed = False
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                dm_view = build_silo_expiry_dm_view(exp)
                await user.send(view=dm_view)
                sent_count += 1
                log.info("Da gui DM nhac het han Silo Zone cho user %s (het han %s)", uid, exp.isoformat())
            except discord.Forbidden:
                dm_failed = True
                log.info("Khong the gui DM Silo Zone cho user %s (user tat DM)", uid)
            except Exception:
                log.exception("Loi khi gui DM nhac het han Silo Zone cho user %s", uid)
                continue

            await col.update_one(
                {"_id": str(uid)},
                {
                    "$set": {
                        "reminded_for_expires_at": exp,
                        "reminded_at": ref_now,
                        "dm_reminder_failed": dm_failed,
                        "updated_at": ref_now,
                    }
                },
            )
        return sent_count

    @tasks.loop(minutes=15)
    async def expiry_reminder_loop(self) -> None:
        try:
            await self.run_expiry_reminder_scan()
        except Exception:
            log.exception("Loi trong vong quet nhac het han Silo Zone")

    @expiry_reminder_loop.before_loop
    async def _before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(SiloZoneCog(bot))
