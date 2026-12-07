from __future__ import annotations

import asyncio
import logging
from io import BytesIO
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pymongo.errors import AutoReconnect

from bot.database.adapter import Transaction
from bot.database.models import DailyQuestProgress, LotteryPool, UserEconomy
from bot.economy.config import ECON
from bot.economy.engine import (
    add_wallet_cash,
    ensure_not_in_debt,
    is_infinite_keyword,
    parse_wager_amount,
    record_daily_action,
)
from bot.services.games import (
    SYMBOLS,
    WEIGHTS,
    Round,
    create_deck,
    draw_card,
    hand_value,
    highlow_payout,
    mines_payout,
    slots_payout,
)
from bot.services.progression import MAX_ENTRY
from bot.ui.games_v2 import (
    TABLE_COLOR,
    blackjack_image,
    game_card,
    game_container,
    result_status,
)
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid, restriction
from bot.utils.discord_io import Problem, attempt
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
_DEFAULT_DRAW_CARD = draw_card


class GameButton(discord.ui.Button):
    def __init__(self, key: str, label: str, disabled: bool = False):
        style = discord.ButtonStyle.secondary
        if key in {"hit", "cash"}:
            style = discord.ButtonStyle.success
        elif key == "stand":
            style = discord.ButtonStyle.danger
        super().__init__(label=label, disabled=disabled, style=style)
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, Table)
        await self.view.play(interaction, self.key)


class Table(BaseV2LayoutView):
    def __init__(
        self,
        ledger,
        game: Round,
        kind: str,
        lang: str,
        count: int,
        player_name: str = "",
    ):
        super().__init__(author_id=game.user, lang=lang, timeout=45)
        self.ledger = ledger
        self.game = game
        self.kind = kind
        self.player_name = (
            player_name
            if isinstance(player_name, str) and player_name
            else str(game.user)
        )
        self.credit: int | None = None
        self.timed_out = False
        self.image_bytes: bytes | None = None
        self.lock = asyncio.Lock()
        rng = ledger.random
        self.deck: list[tuple[int, int]] = []
        self.hand: list[int] = []
        self.dealer: list[int] = []
        self.hand_suits: list[int] = []
        self.dealer_suits: list[int] = []
        self.mines: set[int] = set()
        self.opened: set[int] = set()
        self.hint = 0
        self.hidden = 0
        if kind == "blackjack":
            self.deck = create_deck(rng)
            for _ in range(2):
                rank, suit = self._deal_card()
                self.hand.append(rank)
                self.hand_suits.append(suit)
            for _ in range(2):
                rank, suit = self._deal_card()
                self.dealer.append(rank)
                self.dealer_suits.append(suit)
        elif kind == "mines":
            if not 1 <= count <= 15:
                raise Problem.from_key("owo.bet")
            self.mines = set(rng.sample(range(16), count))
        else:
            self.hint, self.hidden = rng.randint(1, 100), rng.randint(1, 100)
        self.render()

    def _deal_card(self) -> tuple[int, int]:
        rng = self.ledger.random
        if draw_card is _DEFAULT_DRAW_CARD:
            if not self.deck:
                self.deck = create_deck(rng)
            return self.deck.pop()
        rank = draw_card(rng)
        for index, (deck_rank, suit) in enumerate(self.deck):
            if deck_rank == rank:
                self.deck.pop(index)
                return rank, suit
        return rank, rng.randrange(4)

    def rows(self):
        if self.kind == "mines":
            buttons = [
                GameButton(
                    str(i),
                    "💣"
                    if self.done and i in self.mines
                    else "💎"
                    if i in self.opened
                    else str(i + 1),
                    self.done or i in self.opened,
                )
                for i in range(16)
            ]
            return [
                discord.ui.ActionRow(*buttons[i : i + 4]) for i in range(0, 16, 4)
            ] + [
                discord.ui.ActionRow(
                    GameButton(
                        "cash", t(self.lang, "owo.cash"), self.done or not self.opened
                    )
                )
            ]
        keys = (
            ["up", "down", "equal"]
            if self.kind == "highlow"
            else ["hit", "stand", "double"]
        )
        return [
            discord.ui.ActionRow(
                *(
                    GameButton(
                        key,
                        t(self.lang, "owo." + key),
                        self.done
                        or (
                            key == "double"
                            and (len(self.hand) != 2 or self.game.wager * 2 > MAX_ENTRY)
                        ),
                    )
                    for key in keys
                )
            )
        ]

    def render(self, result: str = "") -> None:
        color = TABLE_COLOR
        status = result or t(self.lang, "game.turn")
        if self.credit is not None:
            status, color = result_status(self.lang, self.game.wager, self.credit)
            if self.timed_out:
                status = t(self.lang, "owo.forfeit") + "\n" + status
        details = []
        if self.kind == "blackjack":
            dealer = list(zip(self.dealer, self.dealer_suits, strict=True))
            visible_dealer: list[tuple[int, int] | None] = (
                list(dealer) if self.done else [dealer[0], None]
            )
            dealer_score = (
                str(hand_value(self.dealer))
                if self.done
                else f"{hand_value(self.dealer[:1])}+?"
            )
            self.image_bytes = blackjack_image(
                t(self.lang, "game.dealer"),
                self.player_name,
                visible_dealer,
                list(zip(self.hand, self.hand_suits, strict=True)),
                dealer_score,
                str(hand_value(self.hand)),
            )
            if self.done and hand_value(self.hand) > 21:
                status = t(self.lang, "game.bust") + "\n" + status
            elif self.done and len(self.hand) == 2 and hand_value(self.hand) == 21:
                status = "🃏 Blackjack!\n" + status
            elif self.done and len(self.dealer) == 2 and hand_value(self.dealer) == 21:
                status = t(self.lang, "game.dealer_blackjack") + "\n" + status
        elif self.kind == "mines":
            details = [
                t(
                    self.lang,
                    "game.mines_end" if self.done else "game.mines",
                    mines=len(self.mines),
                    safe=len(self.opened),
                    credit=self.safe_credit(),
                )
            ]
        else:
            details = [
                t(
                    self.lang,
                    "game.highlow",
                    hint=self.hint,
                    hidden=self.hidden if self.done else "?",
                )
            ]
        self.clear_items()
        self.add_item(
            game_container(
                discord.utils.escape_markdown(self.player_name),
                self.game.wager,
                self.kind,
                self.lang,
                details=details,
                status=status,
                color=color,
                image_url="attachment://blackjack.png" if self.image_bytes else None,
            )
        )
        for row in self.rows():
            self.add_item(row)

    def files(self) -> list[discord.File]:
        return (
            [discord.File(BytesIO(self.image_bytes), filename="blackjack.png")]
            if self.image_bytes
            else []
        )

    def safe_credit(self) -> int:
        return (
            mines_payout(self.game.wager, len(self.mines), len(self.opened))
            if self.opened
            else 0
        )

    async def settle(self, credit: int, *, timeout: bool = False) -> None:
        await self.ledger.games.finish(self.game, credit)
        self.credit = credit
        self.timed_out = timeout
        self.done = True
        self.stop()
        self.render(
            t(self.lang, "owo.forfeit")
            if timeout
            else t(self.lang, "owo.result", credit=credit)
        )

    async def blackjack_move(self, key: str) -> int | None:
        if key not in {"hit", "stand", "double"}:
            raise Problem.from_key("buttons.choice_recorded")
        if key == "double":
            if len(self.hand) != 2:
                raise Problem.from_key("buttons.choice_recorded")
            await self.ledger.games.double(self.game)
        if key != "stand":
            rank, suit = self._deal_card()
            self.hand.append(rank)
            self.hand_suits.append(suit)
        total = hand_value(self.hand)
        if total > 21:
            return 0
        if key == "hit" and total < 21:
            return None
        while hand_value(self.dealer) < 17:
            rank, suit = self._deal_card()
            self.dealer.append(rank)
            self.dealer_suits.append(suit)
        other = hand_value(self.dealer)
        if total == other:
            return self.game.wager
        return 2 * self.game.wager if other > 21 or total > other else 0

    async def play(self, interaction: discord.Interaction, key: str) -> None:
        if not await self.interaction_check(interaction):
            return
        if interaction.message is not None:
            self.message = interaction.message
        await interaction.response.defer()
        async with self.lock:
            if self.done:
                return
            reason = await restriction(
                cast("Moonys", interaction.client),
                interaction.user,
                interaction.channel,
                "ECONOMY",
            )
            if reason:
                raise Problem(reason)
            credit = None
            if self.kind == "highlow":
                credit = highlow_payout(self.game.wager, self.hint, self.hidden, key)
            elif self.kind == "blackjack":
                credit = await self.blackjack_move(key)
            elif key == "cash":
                if not self.opened:
                    raise Problem.from_key("buttons.choice_recorded")
                credit = self.safe_credit()
            else:
                if not key.isdigit():
                    raise Problem.from_key("buttons.choice_recorded")
                tile = int(key)
                if not 0 <= tile < 16 or tile in self.opened:
                    raise Problem.from_key("buttons.choice_recorded")
                if tile in self.mines:
                    credit = 0
                else:
                    self.opened.add(tile)
                    if len(self.opened) + len(self.mines) == 16:
                        credit = self.safe_credit()
            if credit is None:
                self.render()
            else:
                await self.settle(credit)
            await ComponentV2Factory.edit_v2(
                interaction, self, attachments=self.files()
            )

    async def on_timeout(self) -> None:
        async with self.lock:
            if not self.done:
                await self.settle(0, timeout=True)
                if self.message is not None:
                    await attempt(
                        "Đóng bàn chơi hết giờ",
                        self.message.edit(view=self, attachments=self.files()),
                    )
                elif self.interaction is not None:
                    await attempt(
                        "Đóng bàn chơi hết giờ",
                        self.interaction.edit_original_response(
                            view=self, attachments=self.files()
                        ),
                    )


class Gambling(MoonCog):
    async def cog_load(self) -> None:
        self.draw_lotteries.add_exception_type(OperationalError, AutoReconnect)
        self.draw_lotteries.start()

    async def cog_unload(self) -> None:
        self.draw_lotteries.cancel()

    async def table(
        self, ctx: commands.Context[Any], bet: str, kind: str, count: int = 3
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        game = await ledger.games.begin(
            guild.id, ctx.author.id, bet, kind=kind
        )
        settled = False
        try:
            view = Table(ledger, game, kind, lang, count, ctx.author.display_name)
            view.interaction = ctx.interaction
            if kind == "blackjack" and 21 in (
                hand_value(view.hand),
                hand_value(view.dealer),
            ):
                player = hand_value(view.hand) == 21
                dealer = hand_value(view.dealer) == 21
                await view.settle(
                    game.wager
                    if player and dealer
                    else game.wager * 5 // 2
                    if player
                    else 0
                )
                settled = True
            await ComponentV2Factory.send_v2(
                ctx,
                view,
                files=view.files(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except BaseException:
            if not settled:
                await ledger.games.finish(game, game.wager, played=False)
            raise

    @hybrid("ECONOMY", aliases=["bj"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 250,000, all, half, 1.5k)")
    async def blackjack(self, ctx: commands.Context, bet: str):
        """Chơi xì dách với nhà cái."""
        await self.table(ctx, bet, "blackjack")

    @hybrid("ECONOMY")
    @app_commands.describe(
        bet="Số điểm MoonCoin đặt (50 - 250,000, all, half, 1.5k)",
        mines_count="Số ô mìn trên lưới 4x4 (1–15, mặc định 3)",
    )
    async def mines(
        self,
        ctx: commands.Context,
        bet: str,
        mines_count: commands.Range[int, 1, 15] = 3,
    ):
        """Mở ô tìm kim cương và rút thưởng trước khi gặp mìn."""
        await self.table(ctx, bet, "mines", mines_count)

    @hybrid("ECONOMY", aliases=["hl"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 250,000, all, half, 1.5k)")
    async def highlow(self, ctx: commands.Context, bet: str):
        """Đoán số ẩn cao hơn, thấp hơn hoặc bằng gợi ý."""
        await self.table(ctx, bet, "highlow")

    async def animate(
        self, ctx: commands.Context[Any], bet: str, snail: int | None
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        kind = "slots" if snail is None else "snailgarden"
        game = await ledger.games.begin(
            guild.id, ctx.author.id, bet, kind=kind
        )
        player = discord.utils.escape_markdown(str(ctx.author.display_name))
        msg: discord.Message | None = None
        settled = False
        try:
            view = game_card(
                player,
                game.wager,
                kind,
                lang,
                details=[
                    "🎰 ▫️ │ ▫️ │ ▫️" if snail is None else f"🐌 #{snail} · ① ② ③ ④"
                ],
            )
            msg = await ComponentV2Factory.send_v2(
                ctx, view, allowed_mentions=discord.AllowedMentions.none()
            )
            if snail is None:
                reels = ledger.random.choices(SYMBOLS, weights=WEIGHTS, k=3)
                for frame in (
                    f"🎰 {reels[0]} │ ▫️ │ ▫️",
                    f"🎰 {reels[0]} │ {reels[1]} │ ▫️",
                ):
                    await asyncio.sleep(0.75)
                    if msg:
                        await attempt(
                            "Cập nhật vòng quay Slots",
                            msg.edit(
                                view=game_card(
                                    player, game.wager, kind, lang, details=[frame]
                                )
                            ),
                        )
                await asyncio.sleep(0.75)
                result = f"🎰 {' │ '.join(reels)}"
                credit = slots_payout(reels, game.wager)
            else:
                order = ledger.random.sample(range(1, 5), 4)
                lanes: list[str] = []
                for tick in range(1, 5):
                    await asyncio.sleep(0.7)
                    lanes = [
                        f"#{lane} " + "·" * (tick * (4 - order.index(lane))) + "🐌"
                        for lane in range(1, 5)
                    ]
                    if msg and tick < 4:
                        await attempt(
                            "Cập nhật đường đua ốc sên",
                            msg.edit(
                                view=game_card(
                                    player,
                                    game.wager,
                                    kind,
                                    lang,
                                    details=[f"🐌 #{snail}", "\n".join(lanes)],
                                )
                            ),
                        )
                result = f"🐌 #{snail}\n" + "\n".join(lanes) + f"\n🏁 #{order[0]}"
                credit = game.wager * 7 // 2 if snail == order[0] else 0
            await ledger.games.finish(game, credit)
            settled = True
        except BaseException:
            if not settled:
                await ledger.games.finish(game, game.wager, played=False)
            raise
        if msg:
            status, color = result_status(lang, game.wager, credit)
            await attempt(
                "Hiển thị kết quả trò chơi",
                msg.edit(
                    view=game_card(
                        player,
                        game.wager,
                        kind,
                        lang,
                        details=[result],
                        status=status,
                        color=color,
                    )
                ),
            )

    @hybrid("ECONOMY", aliases=["sl"])
    @app_commands.describe(bet="Số điểm MoonCoin đặt (50 - 250,000, all, half, 1.5k)")
    async def slots(self, ctx: commands.Context, bet: str):
        """Quay ba cuộn biểu tượng."""
        await self.animate(ctx, bet, None)

    @hybrid("ECONOMY", aliases=["sg", "snail"])
    @app_commands.describe(
        bet="Số điểm MoonCoin đặt (50 - 250,000, all, half, 1.5k)",
        snail="Làn ốc sên bạn chọn (1–4)",
    )
    async def snailgarden(
        self, ctx: commands.Context, bet: str, snail: commands.Range[int, 1, 4]
    ):
        """Chọn một trong bốn ốc sên để đua."""
        await self.animate(ctx, bet, snail)

    @hybrid("ECONOMY", aliases=["lot"])
    @app_commands.describe(bet="Số điểm MoonCoin góp vào quỹ (50 - 250,000, all, half, 1.5k)")
    async def lottery(self, ctx: commands.Context, bet: str):
        """Góp MoonCoin vào kỳ quay sáu giờ."""
        guild, uid = guild_of(ctx).id, ctx.author.id
        now = int(self.bot.ledger.clock())
        lang = await guild_lang(self.bot, guild)

        async def buy(tx: Transaction) -> tuple[int, str, str | None]:
            pool = await tx.get(LotteryPool, guild)
            user = await tx.get(UserEconomy, guild, uid)
            ensure_not_in_debt(user)
            if is_infinite_keyword(bet):
                raise Problem.from_key("owo.bet")
            try:
                remaining = ECON.LOTTERY_MAX_ENTRY - pool.entries.get(str(uid), 0)
                effective_wallet = (
                    remaining
                    if user.infinite_balance
                    else min(user.wallet, remaining)
                )
                amt = parse_wager_amount(
                    bet,
                    effective_wallet,
                    min_entry=ECON.MIN_ARCADE_ENTRY,
                    max_entry=ECON.LOTTERY_MAX_ENTRY,
                )
            except ValueError as exc:
                raise Problem.from_key("owo.bet") from exc
            weight = pool.entries.get(str(uid), 0) + amt
            if weight > ECON.LOTTERY_MAX_ENTRY:
                raise Problem.from_key("owo.bet")
            if pool.closes and now >= pool.closes:
                raise Problem.from_key("owo.drawing")
            pool.closes = pool.closes or (now // 21600 + 1) * 21600
            pool.ends_at = pool.closes
            pool.drawn = False
            pool.entries[str(uid)] = weight
            pool.total_pool = sum(pool.entries.values())
            if not user.infinite_balance:
                add_wallet_cash(user, -amt)
                await tx.log_economy_ledger(
                    guild,
                    uid,
                    delta=-amt,
                    account="wallet",
                    reason="lottery_entry",
                    balance_after=user.wallet,
                    ts=now,
                )
            progress = await tx.get(DailyQuestProgress, guild, uid)
            await record_daily_action(
                tx, user, progress, "game", now=now, rng=self.bot.ledger.random
            )
            await tx.put(progress)
            await tx.put(user)
            await tx.put(pool)
            total = pool.total_pool
            detail = t(
                lang,
                "game.lottery",
                weight=weight,
                total=total,
                chance=f"{100 * weight / total:.2f}",
                closes=pool.closes,
            )
            prev = (
                t(
                    lang,
                    "game.lottery_prev",
                    winner=pool.last_winner,
                    prize=pool.last_prize,
                )
                if pool.last_winner
                else None
            )
            return amt, detail, prev

        amount, detail, prev = await self.bot.db.mutate(guild, (0, uid), buy)
        details = [detail, prev] if prev else [detail]
        await ComponentV2Factory.send_v2(
            ctx,
            game_card(
                discord.utils.escape_markdown(str(ctx.author.display_name)),
                amount,
                "lottery",
                lang,
                details=details,
                status=t(lang, "game.entry_saved"),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @tasks.loop(seconds=30)
    async def draw_lotteries(self) -> None:
        now = int(self.bot.ledger.clock())
        for data in await self.bot.db.due(LotteryPool, now):
            pool = LotteryPool(**data)
            try:
                if not pool.entries:

                    async def clear_empty(
                        tx: Transaction, pool: LotteryPool = pool
                    ) -> None:
                        live = await tx.get(LotteryPool, pool.guild_id)
                        if not live.entries and live.closes == pool.closes:
                            live.closes = 0
                            live.ends_at = 0
                            await tx.put(live)

                    await self.bot.db.mutate(pool.guild_id, (0,), clear_empty)
                    continue

                winner = int(
                    self.bot.ledger.random.choices(
                        list(pool.entries), weights=list(pool.entries.values()), k=1
                    )[0]
                )

                async def draw(
                    tx: Transaction, pool: LotteryPool = pool, winner: int = winner
                ) -> None:
                    live = await tx.get(LotteryPool, pool.guild_id)
                    if (
                        not live.closes
                        or live.closes != pool.closes
                        or live.entries != pool.entries
                    ):
                        return
                    user = await tx.get(UserEconomy, pool.guild_id, winner)
                    prize = sum(live.entries.values())
                    live.last_winner, live.last_prize = winner, prize
                    add_wallet_cash(user, prize)
                    await tx.log_economy_ledger(
                        pool.guild_id,
                        winner,
                        delta=prize,
                        account="wallet",
                        reason="lottery_win",
                        balance_after=user.wallet,
                        ts=now,
                    )
                    live.entries.clear()
                    live.total_pool = 0
                    live.closes = 0
                    live.ends_at = 0
                    live.round_id += 1
                    await tx.put(live)
                    await tx.put(user)

                await self.bot.db.mutate(pool.guild_id, (0, winner), draw)
            except (OperationalError, AutoReconnect):
                raise
            except Exception:
                log.exception("Failed drawing lottery for guild %s", pool.guild_id)

    @draw_lotteries.before_loop
    async def wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Gambling(bot))
