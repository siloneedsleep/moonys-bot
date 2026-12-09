from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import (
    LixiEnvelope,
    TetConfig,
    UserEconomy,
    UserTetData,
)
from bot.economy.config import vn_date_str, vn_day_bounds
from bot.economy.engine import add_wallet_cash, ensure_not_in_debt
from bot.services.gemini_service import GeminiError
from bot.services.ledger import MAX_AMOUNT
from bot.ui.tet_v2 import (
    BAUCUA_DOOR_MAP,
    BAUCUA_FACE_KEYS,
    BauCuaFace,
    BauCuaPlayerOutcome,
    BauCuaSettlement,
    BauCuaTableView,
    FortuneReading,
    FortuneTierKey,
    TetBoardMode,
    TetConfigView,
    TetLeaderboardView,
    build_baucua_result_card,
    build_fortune_card,
    build_lixi_envelope_view,
    calculate_baucua_payout,
    handle_tet_ui_error,
    roll_fortune_tier,
    send_tet_ephemeral,
    split_lixi_share,
)
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid, is_guild_owner
from bot.utils.discord_io import Problem
from bot.utils.event_gate import ensure_tet_event_access
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.security_helpers import Locks

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

BAUCUA_ROUND_SECONDS = 30.0
LIXI_EXPIRE_SECONDS = 600.0
LIXI_MIN_PER_SLOT = 50
LIXI_MAX_SLOTS = 50
FORTUNE_BUFF_DURATION_SECONDS = 12 * 3600.0

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

FALLBACK_FORTUNES: dict[str, dict[FortuneTierKey, tuple[tuple[str, str, str], ...]]] = {
    "vi": {
        "dai_cat": (
            (
                "Lộc xuân nở rộ như mai vàng trước ngõ, công việc hanh thông, quý nhân nâng đỡ bất ngờ.",
                "Tình cảm ấm áp viên mãn, người độc thân dễ gặp nhân duyên tâm đầu ý hợp.",
                "Mạnh dạn khởi sự kế hoạch lớn ngay đầu năm, giữ tâm sáng ắt gặt quả ngọt.",
            ),
            (
                "Tài khí dồi dào, tiền bạc luân chuyển thuận lợi, làm một hưởng mười.",
                "Gia đạo hòa thuận, đôi lứa thấu hiểu và sẻ chia trọn vẹn niềm vui xuân mới.",
                "Trao đi lời chúc lành và sự hào phóng, phúc lộc sẽ nhân đôi bền vững.",
            ),
        ),
        "trung_cat": (
            (
                "Vận trình sáng sủa, thu nhập ổn định và có thêm khoản lộc nhỏ đầu xuân.",
                "Chuyện tình cảm êm đềm, một cuộc trò chuyện chân thành sẽ gắn kết đôi bên.",
                "Kiên trì với mục tiêu đã chọn, bước đi chắc chắn sẽ mở ra cơ hội mới.",
            ),
            (
                "Công việc thuận buồm xuôi gió, nỗ lực bền bỉ bắt đầu đơm hoa kết trái.",
                "Nhân duyên hài hòa, bạn bè và người thương luôn đồng hành hỗ trợ.",
                "Giữ nhịp sinh hoạt điều độ, ưu tiên hoàn thành từng việc quan trọng.",
            ),
        ),
        "tieu_cat": (
            (
                "Có lộc nhỏ gõ cửa đầu năm, chi tiêu hợp lý sẽ tích tiểu thành đại.",
                "Tình duyên nhẹ nhàng như gió xuân, chậm mà chắc, chớ nên vội vàng.",
                "Chú trọng tích lũy kiến thức và kỹ năng, vận may đang dần khởi sắc.",
            ),
            (
                "Tài chính cân bằng, phù hợp củng cố nền tảng hơn là mạo hiểm lớn.",
                "Một lời hỏi thăm ấm áp đầu năm sẽ hóa giải mọi khoảng cách cũ.",
                "Làm việc có kế hoạch rõ ràng, thành quả tốt đang chờ phía trước.",
            ),
        ),
        "binh_an": (
            (
                "Mọi sự bình ổn, giữ vững nguồn thu hiện tại và tránh đầu tư nóng vội.",
                "Tâm an thì duyên tự đến, trân trọng những người thân yêu bên cạnh.",
                "Dành thời gian nghỉ ngơi tái tạo năng lượng, bình an chính là đại phúc.",
            ),
            (
                "Tài lộc ở mức vừa đủ, chi tiêu chừng mực giúp cả năm thong dong.",
                "Gia đình và tri kỷ là điểm tựa vững chãi nhất trong dịp đầu xuân.",
                "Lắng nghe trực giác, giữ hòa khí trong mọi cuộc giao tiếp đầu năm.",
            ),
        ),
        "tieu_hung": (
            (
                "Đầu năm cần thận trọng túi tiền, tránh tất tay hoặc nghe lời rủ rê vội vã.",
                "Dễ có hiểu lầm nhỏ do lời nói, hãy nhường nhịn để giữ trọn niềm vui xuân.",
                "Lấy tĩnh chế động, làm việc thiện và trao lì xì lấy may để hóa giải vận xui.",
            ),
            (
                "Tài vận thử thách nhẹ lúc khởi đầu, kiên nhẫn qua rằm mọi sự sẽ chuyển tốt.",
                "Chớ để cảm xúc nhất thời làm phai nhạt sự gắn bó bấy lâu.",
                "Kiểm tra kỹ trước khi quyết định, Moonys đã ban bùa chúc phúc trợ lực cho bạn!",
            ),
        ),
    },
    "en": {
        "dai_cat": (
            (
                "Golden blossoms herald abundant prosperity; career breakthroughs and helpful mentors await.",
                "Warmth and harmony surround your heart; new meaningful connections bloom effortlessly.",
                "Launch your boldest New Year plans with confidence and generosity.",
            ),
        ),
        "trung_cat": (
            (
                "Steady fortune flows your way with pleasant spring bonuses on the horizon.",
                "Sincere conversations deepen trust and bring sweet companionship.",
                "Stay consistent with your goals—steady steps unlock lasting rewards.",
            ),
        ),
        "tieu_cat": (
            (
                "Modest lucky gains arrive early; mindful saving turns small sparks into wealth.",
                "Gentle spring breezes favor patience and kindness in relationships.",
                "Focus on sharpening your craft; momentum builds day by day.",
            ),
        ),
        "binh_an": (
            (
                "Finances remain calm and balanced; favor safe choices over hasty risks.",
                "Inner peace attracts genuine warmth from family and close friends.",
                "Rest well and cherish tranquil moments—peace itself is a grand blessing.",
            ),
        ),
        "tieu_hung": (
            (
                "Guard your budget carefully early on and skip impulsive high-stakes wagers.",
                "Speak gently to avoid minor misunderstandings during busy festivities.",
                "Move thoughtfully—Moonys grants you a protective spring blessing buff!",
            ),
        ),
    },
}


@dataclass(slots=True)
class BauCuaTable:
    guild_id: int
    channel_id: int
    host_id: int
    min_bet: int
    max_bet: int
    default_stake: int
    ends_at: float
    bets: dict[int, dict[BauCuaFace, int]] = field(default_factory=dict)
    user_stakes: dict[int, int] = field(default_factory=dict)
    settled: bool = False
    message: Any = None
    timer_task: asyncio.Task[None] | None = None


class Tet(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self.sys_rng: random.Random = random.SystemRandom()
        self._table_locks = Locks()
        self._envelope_locks = Locks()
        self._user_locks = Locks()
        self._active_tables: dict[tuple[int, int], BauCuaTable] = {}

    async def cog_load(self) -> None:
        if not self.cleanup_expired_lixi.is_running():
            self.cleanup_expired_lixi.start()

    async def cog_unload(self) -> None:
        if self.cleanup_expired_lixi.is_running():
            self.cleanup_expired_lixi.cancel()
        active = list(self._active_tables.values())
        self._active_tables.clear()
        for table in active:
            if table.timer_task is not None and not table.timer_task.done():
                table.timer_task.cancel()
            if not table.settled and table.bets:
                table.settled = True
                with contextlib.suppress(Exception):
                    await self._refund_baucua_bets(table)

    async def _ensure_event_enabled(self, guild_id: int) -> TetConfig:
        cfg = await self.bot.db.get_tet_config(guild_id)
        if not cfg.enabled:
            raise Problem.from_key("tet.err.disabled")
        return cfg

    async def _refund_baucua_bets(self, table: BauCuaTable) -> None:
        if not table.bets:
            return
        refunds = {
            uid: sum(doors.values())
            for uid, doors in table.bets.items()
            if sum(doors.values()) > 0
        }
        if not refunds:
            return
        now = float(self.clock())

        async def _refund_tx(tx: Transaction) -> None:
            for uid, total_refund in refunds.items():
                wallet = await tx.get(UserEconomy, table.guild_id, uid)
                add_wallet_cash(wallet, total_refund)
                await tx.log_economy_ledger(
                    table.guild_id,
                    uid,
                    delta=total_refund,
                    account="wallet",
                    reason="baucua_refund",
                    balance_after=wallet.wallet,
                    ts=now,
                )
                await tx.put(wallet)

        await self.bot.db.mutate(
            table.guild_id, tuple(sorted(refunds.keys())), _refund_tx
        )

    async def place_baucua_bet(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        door: BauCuaFace,
        amount: int | None = None,
    ) -> tuple[int, int, int]:
        if door not in BAUCUA_DOOR_MAP:
            raise Problem.from_key("tet.err.baucua_invalid_door")
        key = (guild_id, channel_id)
        async with self._table_locks.for_key(key):
            table = self._active_tables.get(key)
            now = float(self.clock())
            if table is None or table.settled or now >= table.ends_at:
                raise Problem.from_key("tet.err.baucua_closed")

            stake = int(
                amount
                if amount is not None
                else table.user_stakes.get(user_id, table.default_stake)
            )
            if not table.min_bet <= stake <= table.max_bet:
                raise Problem.from_key(
                    "tet.err.baucua_bet_range",
                    min_bet=f"{table.min_bet:,}",
                    max_bet=f"{table.max_bet:,}",
                )

            already_wagered = sum(table.bets.get(user_id, {}).values())
            if already_wagered + stake > table.max_bet:
                raise Problem.from_key(
                    "tet.err.baucua_user_cap",
                    max_bet=f"{table.max_bet:,}",
                    remaining=f"{max(0, table.max_bet - already_wagered):,}",
                )

            async with self._user_locks.for_key((guild_id, user_id)):
                async def _deduct(tx: Transaction) -> int:
                    wallet = await tx.get(UserEconomy, guild_id, user_id)
                    ensure_not_in_debt(wallet)
                    if not wallet.infinite_balance:
                        if wallet.wallet < stake:
                            raise Problem.from_key(
                                "economy.err.insufficient",
                                amount=stake,
                                balance=wallet.wallet,
                            )
                        add_wallet_cash(wallet, -stake)
                        await tx.log_economy_ledger(
                            guild_id,
                            user_id,
                            delta=-stake,
                            account="wallet",
                            reason=f"baucua_bet:{door}",
                            balance_after=wallet.wallet,
                            ts=now,
                        )
                        await tx.put(wallet)
                    return wallet.wallet

                new_balance = await self.bot.db.mutate(
                    guild_id, (user_id,), _deduct
                )
                user_doors = table.bets.setdefault(user_id, {})
                user_doors[door] = user_doors.get(door, 0) + stake
                return stake, user_doors[door], new_balance

    async def set_baucua_user_stake(
        self,
        interaction: discord.Interaction,
        table_view: BauCuaTableView,
        stake: int,
    ) -> None:
        table = table_view.table
        lang = table_view.lang
        if table.settled or self.clock() >= table.ends_at:
            await send_tet_ephemeral(
                interaction,
                title=t(lang, "tet.baucua.title"),
                body=t(lang, "tet.err.baucua_closed"),
                accent_color=int(V2Palette.WARNING),
            )
            return
        if not table.min_bet <= stake <= table.max_bet:
            await send_tet_ephemeral(
                interaction,
                title=t(lang, "tet.baucua.title"),
                body=t(
                    lang,
                    "tet.err.baucua_bet_range",
                    min_bet=f"{table.min_bet:,}",
                    max_bet=f"{table.max_bet:,}",
                ),
                accent_color=int(V2Palette.DANGER),
            )
            return
        table.user_stakes[interaction.user.id] = stake
        await send_tet_ephemeral(
            interaction,
            title=t(lang, "tet.baucua.title"),
            body=t(lang, "tet.baucua.stake_updated", amount=f"{stake:,}"),
            accent_color=int(V2Palette.TET_GOLD),
        )

    async def handle_baucua_door_click(
        self,
        interaction: discord.Interaction,
        table_view: BauCuaTableView,
        door: BauCuaFace,
    ) -> None:
        lang = table_view.lang
        try:
            stake, door_total, balance = await self.place_baucua_bet(
                table_view.table.guild_id,
                table_view.table.channel_id,
                interaction.user.id,
                door,
            )
        except Problem as exc:
            await handle_tet_ui_error(interaction, exc, lang)
            return
        except Exception as exc:
            log.exception("Unexpected error placing Bau Cua bet")
            await handle_tet_ui_error(interaction, exc, lang)
            return

        table_view.rebuild()
        spec = BAUCUA_DOOR_MAP[door]
        door_label = f"{spec.emoji} {t(lang, spec.label_key)}"
        confirm_body = t(
            lang,
            "tet.baucua.bet_placed",
            amount=f"{stake:,}",
            door=door_label,
            door_total=f"{door_total:,}",
            balance=f"{balance:,}",
        )
        try:
            await interaction.response.edit_message(
                view=table_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass
        await send_tet_ephemeral(
            interaction,
            title=t(lang, "tet.baucua.title"),
            body=confirm_body,
            accent_color=int(V2Palette.TET_GOLD),
        )

    async def _auto_settle_baucua(self, table: BauCuaTable) -> None:
        delay = max(0.0, table.ends_at - float(self.clock()))
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self.settle_baucua_table(table)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "Unexpected error settling Bau Cua table in channel %s",
                table.channel_id,
            )

    async def settle_baucua_table(
        self,
        table: BauCuaTable,
        *,
        forced_roll: tuple[BauCuaFace, BauCuaFace, BauCuaFace] | None = None,
    ) -> BauCuaSettlement | None:
        key = (table.guild_id, table.channel_id)
        async with self._table_locks.for_key(key):
            if table.settled:
                return None
            table.settled = True
            self._active_tables.pop(key, None)

            rolled: tuple[BauCuaFace, BauCuaFace, BauCuaFace] = (
                forced_roll
                if forced_roll is not None
                else (
                    self.sys_rng.choice(BAUCUA_FACE_KEYS),
                    self.sys_rng.choice(BAUCUA_FACE_KEYS),
                    self.sys_rng.choice(BAUCUA_FACE_KEYS),
                )
            )
            face_counts = Counter(rolled)
            outcomes: list[BauCuaPlayerOutcome] = []
            total_pot = 0

            for uid, user_doors in table.bets.items():
                staked = sum(user_doors.values())
                if staked <= 0:
                    continue
                total_pot += staked
                payout = sum(
                    calculate_baucua_payout(amt, face_counts[face])
                    for face, amt in user_doors.items()
                )
                outcomes.append(
                    BauCuaPlayerOutcome(
                        user_id=uid,
                        staked=staked,
                        payout=payout,
                        net_profit=payout - staked,
                    )
                )

            if outcomes:
                now = float(self.clock())
                outcome_by_uid = {item.user_id: item for item in outcomes}
                participants = tuple(sorted(outcome_by_uid.keys()))

                async def _settle_tx(tx: Transaction) -> None:
                    for uid in participants:
                        out = outcome_by_uid[uid]
                        if out.payout > 0:
                            wallet = await tx.get(UserEconomy, table.guild_id, uid)
                            add_wallet_cash(wallet, out.payout)
                            await tx.log_economy_ledger(
                                table.guild_id,
                                uid,
                                delta=out.payout,
                                account="wallet",
                                reason="baucua_payout",
                                balance_after=wallet.wallet,
                                ts=now,
                            )
                            await tx.put(wallet)
                        u_tet = await tx.get(UserTetData, table.guild_id, uid)
                        u_tet.baucua_net_profit += out.net_profit
                        if out.net_profit > 0:
                            u_tet.baucua_wins += 1
                        await tx.put(u_tet)

                try:
                    await self.bot.db.mutate(
                        table.guild_id, participants, _settle_tx
                    )
                except Exception:
                    log.exception(
                        "Failed settling Bau Cua payouts in guild %s; refunding stakes",
                        table.guild_id,
                    )
                    await self._refund_baucua_bets(table)
                    raise

            settlement = BauCuaSettlement(
                guild_id=table.guild_id,
                channel_id=table.channel_id,
                rolled=rolled,
                total_pot=total_pot,
                outcomes=outcomes,
            )

        if table.message is not None and hasattr(table.message, "edit"):
            guild = self.bot.get_guild(table.guild_id)
            lang = await guild_lang(self.bot, table.guild_id)
            result_view = build_baucua_result_card(
                settlement, guild=guild, lang=lang
            )
            with contextlib.suppress(discord.HTTPException):
                await table.message.edit(
                    view=result_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        return settlement

    @hybrid("ECONOMY", aliases=["bc", "lắc"])
    @app_commands.describe(bet="Mức cược mặc định mỗi lần bấm cửa (MoonCoin)")
    async def baucua(
        self, ctx: commands.Context[Any], bet: int | None = None
    ) -> None:
        """Mở sòng Bầu Cua Tôm Cá đầu xuân (30 giây đặt cược)."""
        guild = guild_of(ctx)
        cfg = await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)

        if bet is not None and not cfg.baucua_min_bet <= bet <= cfg.baucua_max_bet:
            raise Problem.from_key(
                "tet.err.baucua_bet_range",
                min_bet=f"{cfg.baucua_min_bet:,}",
                max_bet=f"{cfg.baucua_max_bet:,}",
            )

        default_stake = int(bet) if bet is not None else cfg.baucua_min_bet
        key = (guild.id, ctx.channel.id)
        async with self._table_locks.for_key(key):
            existing = self._active_tables.get(key)
            if existing is not None and not existing.settled and self.clock() < existing.ends_at:
                raise Problem.from_key("tet.err.baucua_active_channel")
            now = float(self.clock())
            table = BauCuaTable(
                guild_id=guild.id,
                channel_id=ctx.channel.id,
                host_id=ctx.author.id,
                min_bet=cfg.baucua_min_bet,
                max_bet=cfg.baucua_max_bet,
                default_stake=default_stake,
                ends_at=now + BAUCUA_ROUND_SECONDS,
                user_stakes={ctx.author.id: default_stake},
            )
            self._active_tables[key] = table

        view = BauCuaTableView(self, table, guild=guild, lang=lang)
        try:
            sent = await ComponentV2Factory.send_v2(
                ctx,
                view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except BaseException:
            self._active_tables.pop(key, None)
            raise

        table.message = sent
        table.timer_task = asyncio.create_task(self._auto_settle_baucua(table))

    async def _generate_lixi_id(self) -> str:
        for _ in range(8):
            candidate = secrets.token_hex(5)
            if await self.bot.db.find_lixi_envelope_by_id(candidate) is None:
                return candidate
        return f"{int(self.clock() * 1000) & 0xFFFFFFFFFF:010x}"

    @hybrid("ECONOMY", aliases=["baolixi", "redpacket"])
    @app_commands.describe(
        total_amount="Tổng số MoonCoin bỏ vào bao lì xì",
        slots="Số người tối đa được nhận (1 - 50)",
        note="Lời chúc Tết đầu năm đính kèm bao lì xì",
    )
    async def lixi(
        self,
        ctx: commands.Context[Any],
        total_amount: int,
        slots: int,
        *,
        note: str | None = None,
    ) -> None:
        """Phát bao lì xì đỏ đầu năm cho các thành viên trong kênh."""
        guild = guild_of(ctx)
        await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)

        if not 1 <= slots <= LIXI_MAX_SLOTS:
            raise Problem.from_key(
                "tet.err.lixi_slots_range", max_slots=LIXI_MAX_SLOTS
            )
        min_total = slots * LIXI_MIN_PER_SLOT
        if total_amount < min_total:
            raise Problem.from_key(
                "tet.err.lixi_min_total",
                min_total=f"{min_total:,}",
                per_slot=LIXI_MIN_PER_SLOT,
            )
        if total_amount > MAX_AMOUNT:
            raise Problem.from_key(
                "economy.err.amount_range", max_amount=MAX_AMOUNT
            )

        clean_note = clamp_text(
            " ".join(str(note or "").splitlines()).strip(),
            200,
        )
        if not clean_note:
            clean_note = t(lang, "tet.lixi.default_note")

        envelope_id = await self._generate_lixi_id()
        now = float(self.clock())
        expires_at = now + LIXI_EXPIRE_SECONDS

        async with self._user_locks.for_key((guild.id, ctx.author.id)):
            async def _create_tx(tx: Transaction) -> LixiEnvelope:
                wallet = await tx.get(UserEconomy, guild.id, ctx.author.id)
                ensure_not_in_debt(wallet)
                if not wallet.infinite_balance:
                    if wallet.wallet < total_amount:
                        raise Problem.from_key(
                            "economy.err.insufficient",
                            amount=total_amount,
                            balance=wallet.wallet,
                        )
                    add_wallet_cash(wallet, -total_amount)
                    await tx.log_economy_ledger(
                        guild.id,
                        ctx.author.id,
                        delta=-total_amount,
                        account="wallet",
                        reason=f"lixi_send:{envelope_id}",
                        balance_after=wallet.wallet,
                        ts=now,
                    )
                    await tx.put(wallet)

                u_tet = await tx.get(UserTetData, guild.id, ctx.author.id)
                u_tet.lixi_sent_total += total_amount
                await tx.put(u_tet)

                env = LixiEnvelope(
                    guild_id=guild.id,
                    envelope_id=envelope_id,
                    channel_id=ctx.channel.id,
                    sender_id=ctx.author.id,
                    total_amount=total_amount,
                    remaining_amount=total_amount,
                    max_claims=slots,
                    note=clean_note,
                    claimed_by={},
                    expires_at=expires_at,
                    closed=False,
                )
                await tx.put(env)
                return env

            env = await self.bot.db.mutate(
                guild.id, (ctx.author.id,), _create_tx
            )

        view = build_lixi_envelope_view(
            env,
            sender_avatar_url=user_avatar_url(ctx.author),
            lang=lang,
        )
        sent = await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if sent is not None and getattr(sent, "id", None):
            env.message_id = int(sent.id)
            await self.bot.db.upsert_lixi_envelope(env)

    async def _refund_envelope_locked(
        self, env: LixiEnvelope, *, now: float
    ) -> tuple[bool, LixiEnvelope]:
        async with self._user_locks.for_key((env.guild_id, env.sender_id)):
            async def _refund_tx(tx: Transaction) -> tuple[bool, LixiEnvelope]:
                fresh = await tx.find(LixiEnvelope, env.guild_id, env.id)
                if fresh is None:
                    return False, env
                if fresh.closed or fresh.remaining_amount <= 0 or now < fresh.expires_at:
                    return False, fresh
                refund = fresh.remaining_amount
                fresh.remaining_amount = 0
                fresh.closed = True
                await tx.put(fresh)

                sender_wallet = await tx.get(
                    UserEconomy, fresh.guild_id, fresh.sender_id
                )
                add_wallet_cash(sender_wallet, refund)
                await tx.log_economy_ledger(
                    fresh.guild_id,
                    fresh.sender_id,
                    delta=refund,
                    account="wallet",
                    reason=f"lixi_refund:{fresh.envelope_id}",
                    balance_after=sender_wallet.wallet,
                    ts=now,
                )
                await tx.put(sender_wallet)

                sender_tet = await tx.get(
                    UserTetData, fresh.guild_id, fresh.sender_id
                )
                sender_tet.lixi_sent_total = max(
                    0, sender_tet.lixi_sent_total - refund
                )
                await tx.put(sender_tet)
                return True, fresh

            return await self.bot.db.mutate(
                env.guild_id, (env.sender_id,), _refund_tx
            )

    async def _refresh_lixi_message(
        self, env: LixiEnvelope, *, expired: bool = False
    ) -> None:
        if not env.channel_id or not env.message_id:
            return
        guild = self.bot.get_guild(env.guild_id)
        if guild is None:
            return
        channel = guild.get_channel(env.channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        lang = await guild_lang(self.bot, env.guild_id)
        sender = guild.get_member(env.sender_id) or self.bot.get_user(env.sender_id)
        view = build_lixi_envelope_view(
            env,
            sender_avatar_url=user_avatar_url(sender),
            lang=lang,
            expired=expired,
        )
        with contextlib.suppress(discord.HTTPException):
            partial = channel.get_partial_message(env.message_id)
            await partial.edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def claim_lixi_for_user(
        self,
        guild_id: int,
        envelope_id: str,
        claimer_id: int,
    ) -> tuple[LixiEnvelope, int, int]:
        clean_id = envelope_id.strip().lower()
        async with self._envelope_locks.for_key(clean_id):
            env = await self.bot.db.get_lixi_envelope(guild_id, clean_id)
            if env is None:
                env = await self.bot.db.find_lixi_envelope_by_id(clean_id)
            if env is None or env.guild_id != guild_id:
                raise Problem.from_key("tet.err.lixi_not_found")

            now = float(self.clock())
            if not env.closed and env.remaining_amount > 0 and now >= env.expires_at:
                _, closed_env = await self._refund_envelope_locked(env, now=now)
                await self._refresh_lixi_message(closed_env, expired=True)
                raise Problem.from_key("tet.err.lixi_expired")

            if claimer_id == env.sender_id:
                raise Problem.from_key("tet.err.lixi_self_claim")

            uid_key = str(claimer_id)
            if uid_key in env.claimed_by:
                raise Problem.from_key(
                    "tet.err.lixi_already_claimed",
                    amount=f"{env.claimed_by[uid_key]:,}",
                )

            if (
                env.closed
                or env.remaining_amount <= 0
                or len(env.claimed_by) >= env.max_claims
            ):
                raise Problem.from_key("tet.err.lixi_empty")

            async with self._user_locks.for_key((guild_id, claimer_id)):
                async def _claim_tx(
                    tx: Transaction,
                ) -> tuple[LixiEnvelope, int, int]:
                    fresh = await tx.find(LixiEnvelope, guild_id, env.id)
                    if fresh is None:
                        raise Problem.from_key("tet.err.lixi_not_found")
                    if uid_key in fresh.claimed_by:
                        raise Problem.from_key(
                            "tet.err.lixi_already_claimed",
                            amount=f"{fresh.claimed_by[uid_key]:,}",
                        )
                    if (
                        fresh.closed
                        or fresh.remaining_amount <= 0
                        or len(fresh.claimed_by) >= fresh.max_claims
                    ):
                        raise Problem.from_key("tet.err.lixi_empty")
                    if now >= fresh.expires_at:
                        raise Problem.from_key("tet.err.lixi_expired")

                    slots_left = fresh.max_claims - len(fresh.claimed_by)
                    share = split_lixi_share(
                        fresh.remaining_amount, slots_left, self.sys_rng
                    )
                    fresh.remaining_amount = max(0, fresh.remaining_amount - share)
                    fresh.claimed_by[uid_key] = share
                    if (
                        len(fresh.claimed_by) >= fresh.max_claims
                        or fresh.remaining_amount <= 0
                    ):
                        fresh.closed = True
                    await tx.put(fresh)

                    wallet = await tx.get(UserEconomy, guild_id, claimer_id)
                    add_wallet_cash(wallet, share)
                    await tx.log_economy_ledger(
                        guild_id,
                        claimer_id,
                        delta=share,
                        account="wallet",
                        reason=f"lixi_claim:{clean_id}",
                        balance_after=wallet.wallet,
                        ts=now,
                    )
                    await tx.put(wallet)

                    u_tet = await tx.get(UserTetData, guild_id, claimer_id)
                    u_tet.lixi_received_total += share
                    await tx.put(u_tet)
                    return fresh, share, wallet.wallet

                return await self.bot.db.mutate(
                    guild_id, (claimer_id,), _claim_tx
                )

    async def handle_lixi_claim(
        self, interaction: discord.Interaction, envelope_id: str
    ) -> None:
        if interaction.guild is None:
            return
        lang = await guild_lang(self.bot, interaction.guild.id)
        try:
            updated_env, share, new_balance = await self.claim_lixi_for_user(
                interaction.guild.id,
                envelope_id,
                interaction.user.id,
            )
        except Problem as exc:
            await handle_tet_ui_error(interaction, exc, lang)
            return
        except Exception as exc:
            log.exception("Unexpected error claiming Lixi envelope %s", envelope_id)
            await handle_tet_ui_error(interaction, exc, lang)
            return

        sender = interaction.guild.get_member(
            updated_env.sender_id
        ) or self.bot.get_user(updated_env.sender_id)
        card_view = build_lixi_envelope_view(
            updated_env,
            sender_avatar_url=user_avatar_url(sender),
            lang=lang,
        )
        await interaction.response.edit_message(
            view=card_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        drop_note = ""
        kitchen_cog = self.bot.get_cog("TetKitchen")
        if kitchen_cog is not None and hasattr(
            kitchen_cog, "maybe_drop_activity_ingredient"
        ):
            dropped = await kitchen_cog.maybe_drop_activity_ingredient(
                interaction.guild.id, interaction.user.id
            )
            if dropped:
                from bot.ui.tet_kitchen_v2 import ingredient_label

                drop_note = f"\n\n{t(lang, 'tet.kitchen.activity_drop_line', item=ingredient_label(dropped, lang))}"
        await send_tet_ephemeral(
            interaction,
            title=t(lang, "tet.lixi.claim_success_title"),
            body=t(
                lang,
                "tet.lixi.claim_success_body",
                amount=f"{share:,}",
                sender_id=updated_env.sender_id,
                balance=f"{new_balance:,}",
            )
            + drop_note,
            accent_color=int(V2Palette.TET_GOLD),
        )

    async def refund_due_lixi_envelopes(
        self, *, now: float | None = None
    ) -> int:
        stamp = float(self.clock() if now is None else now)
        due_list = await self.bot.db.due_lixi_envelopes(stamp)
        refunded_count = 0
        for env in due_list:
            async with self._envelope_locks.for_key(env.envelope_id):
                did_refund, updated = await self._refund_envelope_locked(
                    env, now=stamp
                )
            if did_refund:
                refunded_count += 1
                await self._refresh_lixi_message(updated, expired=True)
        return refunded_count

    @tasks.loop(seconds=60)
    async def cleanup_expired_lixi(self) -> None:
        try:
            await self.refund_due_lixi_envelopes()
        except Exception:
            log.exception("Error while refunding expired Lixi envelopes")

    @cleanup_expired_lixi.before_loop
    async def _before_cleanup_lixi(self) -> None:
        await self.bot.wait_until_ready()

    async def _generate_ai_fortune(
        self,
        *,
        tier_key: FortuneTierKey,
        tier_label: str,
        user_name: str,
        lang: str,
    ) -> tuple[str, str, str, bool]:
        if self.bot.gemini_pool.has_available_keys:
            lang_instruction = (
                "Viết bằng tiếng Việt trang nhã, ấm áp, mang đậm không khí Tết Nguyên Đán Xuân Đinh Mùi 2027."
                if lang == "vi"
                else "Write in warm, poetic English celebrating Lunar New Year 2027 (Year of the Fire Goat)."
            )
            prompt = (
                f"Người xin quẻ đầu xuân: {user_name}\n"
                f"Quẻ bốc được: {tier_label}\n"
                f"{lang_instruction}\n"
                "Hãy trả về ĐÚNG một JSON object duy nhất với 3 trường chuỗi ngắn gọn "
                "(mỗi trường 1-2 câu, tối đa 180 ký tự, không dùng markdown codefence):\n"
                '{"tai_loc": "...", "tinh_duyen": "...", "loi_khuyen": "..."}'
            )

            async def _call(client: Any, model_name: str) -> dict[str, Any]:
                return await client.generate_content(
                    model_name,
                    contents=[{"role": "user", "parts": [{"text": prompt}]}],
                    generation_config={
                        "temperature": 0.8,
                        "maxOutputTokens": 320,
                        "responseMimeType": "application/json",
                    },
                    timeout=12.0,
                )

            try:
                payload = await self.bot.gemini_pool.execute(
                    _call,
                    primary_model=self.bot.settings.gemini_model,
                    fallback_model=self.bot.settings.voice_ai_fallback_model,
                )
                candidates = payload.get("candidates") or []
                parts = (
                    candidates[0].get("content", {}).get("parts", [])
                    if candidates
                    else []
                )
                raw_text = "".join(
                    str(part.get("text", ""))
                    for part in parts
                    if isinstance(part, dict)
                ).strip()
                cleaned = _CODE_FENCE_RE.sub("", raw_text).strip()
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    tai_loc = clamp_text(
                        discord.utils.escape_mentions(
                            str(parsed.get("tai_loc") or "").strip()
                        ),
                        260,
                    )
                    tinh_duyen = clamp_text(
                        discord.utils.escape_mentions(
                            str(parsed.get("tinh_duyen") or "").strip()
                        ),
                        260,
                    )
                    loi_khuyen = clamp_text(
                        discord.utils.escape_mentions(
                            str(parsed.get("loi_khuyen") or "").strip()
                        ),
                        260,
                    )
                    if tai_loc and tinh_duyen and loi_khuyen:
                        return tai_loc, tinh_duyen, loi_khuyen, True
            except (GeminiError, ValueError, KeyError, TypeError, TimeoutError):
                pass
            except Exception:
                log.debug("Gemini fortune fallback triggered", exc_info=True)

        bank = FALLBACK_FORTUNES.get(lang, FALLBACK_FORTUNES["vi"])
        entries = bank.get(tier_key) or FALLBACK_FORTUNES["vi"][tier_key]
        tai_loc, tinh_duyen, loi_khuyen = self.sys_rng.choice(entries)
        return tai_loc, tinh_duyen, loi_khuyen, False

    async def draw_fortune_for_user(
        self,
        guild_id: int,
        user: discord.abc.User,
        *,
        lang: str = DEFAULT_LANGUAGE,
    ) -> FortuneReading:
        async with self._user_locks.for_key((guild_id, user.id)):
            await self._ensure_event_enabled(guild_id)
            now = float(self.clock())
            today_vn = vn_date_str(now)
            _, next_midnight = vn_day_bounds(now)

            current = await self.bot.db.get_user_tet_data(guild_id, user.id)
            if current.last_fortune_date == today_vn:
                raise Problem.from_key(
                    "tet.err.fortune_cooldown", ready=next_midnight
                )

            tier_spec = roll_fortune_tier(self.sys_rng)
            buff_type: Literal["xp_boost", "work_boost"] = self.sys_rng.choice(
                ("xp_boost", "work_boost")
            )
            buff_pct = int(
                self.sys_rng.randint(tier_spec.buff_min, tier_spec.buff_max)
            )
            buff_until = now + FORTUNE_BUFF_DURATION_SECONDS
            tier_label = t(lang, f"tet.fortune.tier.{tier_spec.key}")

            tai_loc, tinh_duyen, loi_khuyen, is_ai = await self._generate_ai_fortune(
                tier_key=tier_spec.key,
                tier_label=tier_label,
                user_name=user.display_name,
                lang=lang,
            )

            async def _save_fortune(tx: Transaction) -> None:
                fresh = await tx.get(UserTetData, guild_id, user.id)
                if fresh.last_fortune_date == today_vn:
                    raise Problem.from_key(
                        "tet.err.fortune_cooldown", ready=next_midnight
                    )
                fresh.last_fortune_date = today_vn
                fresh.active_buff_type = buff_type
                fresh.active_buff_percent = buff_pct
                fresh.active_buff_until = buff_until
                await tx.put(fresh)

            await self.bot.db.mutate(guild_id, (user.id,), _save_fortune)
            return FortuneReading(
                tier_key=tier_spec.key,
                tai_loc=tai_loc,
                tinh_duyen=tinh_duyen,
                loi_khuyen=loi_khuyen,
                buff_type=buff_type,
                buff_percent=buff_pct,
                buff_until=buff_until,
                ai_generated=is_ai,
            )

    @hybrid("UTILITY", aliases=["xinxam", "fortune"])
    async def gieoque(self, ctx: commands.Context[Any]) -> None:
        """Xin xăm / gieo quẻ đầu xuân Đinh Mùi 2027 & nhận bùa may mắn 12 giờ."""
        guild = guild_of(ctx)
        await ensure_tet_event_access(
            self.bot, guild, ctx.author, ctx, now=float(self.clock())
        )
        lang = await guild_lang(self.bot, guild.id)
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()
        reading = await self.draw_fortune_for_user(
            guild.id, ctx.author, lang=lang
        )
        view = build_fortune_card(ctx.author, reading, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid("UTILITY", aliases=["ttop", "bxhtet"])
    @app_commands.describe(mode="Bảng xếp hạng muốn xem (Lì Xì hoặc Bầu Cua)")
    async def tettop(
        self,
        ctx: commands.Context[Any],
        mode: TetBoardMode = "lixi",
    ) -> None:
        """Xem bảng xếp hạng Đại Gia Phát Lì Xì và Thần Bài Bầu Cua."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        records = await self.bot.db.list_user_tet_data(guild.id)
        caller_data = await self.bot.db.get_user_tet_data(
            guild.id, ctx.author.id
        )
        clean_mode: TetBoardMode = "baucua" if mode == "baucua" else "lixi"
        view = TetLeaderboardView(
            author_id=ctx.author.id,
            guild=guild,
            records=records,
            caller_data=caller_data,
            mode=clean_mode,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid()
    @is_guild_owner()
    async def tetconfig(self, ctx: commands.Context[Any]) -> None:
        """Cấu hình sự kiện Tết Nguyên Đán 2027 cho server."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        cfg = await self.bot.db.get_tet_config(guild.id)
        view = TetConfigView(
            self.bot,
            guild,
            ctx.author.id,
            cfg,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            private=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Tet(bot))
