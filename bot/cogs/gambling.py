from __future__ import annotations

import asyncio
from sqlite3 import OperationalError
from typing import TYPE_CHECKING, cast

from pymongo.errors import AutoReconnect

if TYPE_CHECKING:
    from bot.main import Moonys

import discord
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import LotteryPool, UserEconomy
from bot.services.accounts import card
from bot.services.games import (
    SYMBOLS,
    WEIGHTS,
    Round,
    draw_card,
    hand_value,
    highlow_payout,
    mines_payout,
    slots_payout,
)
from bot.services.progression import MAX_BET, parse_bet_amount, record_event
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid, restriction
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t


class GameButton(discord.ui.Button):
    def __init__(self, key: str, label: str, disabled: bool = False):
        super().__init__(label=label, disabled=disabled)
        self.key = key

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, Table)
        await self.view.play(interaction, self.key)


class Table(BaseV2LayoutView):
    def __init__(self, ledger, game: Round, kind: str, lang: str, count: int):
        super().__init__(author_id=game.user, lang=lang, timeout=45)
        self.ledger = ledger
        self.game = game
        self.kind = kind
        self.lock = asyncio.Lock()
        rng = ledger.random
        self.hand = [draw_card(rng), draw_card(rng)]
        self.dealer = [draw_card(rng), draw_card(rng)]
        self.mines = set(rng.sample(range(16), count))
        self.opened: set[int] = set()
        self.hint, self.hidden = rng.randint(1, 100), rng.randint(1, 100)
        self.render()

    def rows(self):
        if self.kind == "mines":
            buttons = [
                GameButton(
                    str(i), "💎" if i in self.opened else str(i + 1), i in self.opened
                )
                for i in range(16)
            ]
            return [
                discord.ui.ActionRow(*buttons[i : i + 4]) for i in range(0, 16, 4)
            ] + [
                discord.ui.ActionRow(
                    GameButton("cash", t(self.lang, "owo.cash"), not self.opened)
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
                        key == "double" and len(self.hand) != 2,
                    )
                    for key in keys
                )
            )
        ]

    def render(self, result: str = "") -> None:
        if self.kind == "blackjack":
            dealer = self.dealer if result else [self.dealer[0], "?"]
            detail = f"🃏 {self.hand} ({hand_value(self.hand)}) · 🎩 {dealer}"
        elif self.kind == "mines":
            detail = f"💣 {len(self.mines)} · 💎 {len(self.opened)} · {self.safe_credit():,} MC"
        else:
            detail = f"{self.hint} ↔ {self.hidden if result else '?'}"
        self.clear_items()
        self.add_item(
            ComponentV2Factory.build_container(
                title=self.kind.title(),
                sections=[detail, result],
                action_rows=[] if result else self.rows(),
            )
        )

    def safe_credit(self) -> int:
        return (
            mines_payout(self.game.wager, len(self.mines), len(self.opened))
            if self.opened
            else 0
        )

    async def settle(self, credit: int, *, timeout: bool = False) -> None:
        await self.ledger.games.finish(self.game, credit)
        self.done = True
        self.stop()
        self.render(
            t(self.lang, "owo.forfeit")
            if timeout
            else t(self.lang, "owo.result", credit=credit)
        )

    async def blackjack_move(self, key: str) -> int | None:
        if key == "double":
            if len(self.hand) != 2:
                raise Problem.from_key("buttons.choice_recorded")
            await self.ledger.games.double(self.game)
        if key != "stand":
            self.hand.append(draw_card(self.ledger.random))
        total = hand_value(self.hand)
        if total > 21:
            return 0
        if key == "hit" and total < 21:
            return None
        while hand_value(self.dealer) < 17:
            self.dealer.append(draw_card(self.ledger.random))
        other = hand_value(self.dealer)
        if total == other:
            return self.game.wager
        return 2 * self.game.wager if other > 21 or total > other else 0

    async def play(self, interaction: discord.Interaction, key: str) -> None:
        if not await self.interaction_check(interaction):
            return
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
            elif int(key) in self.mines:
                credit = 0
            else:
                self.opened.add(int(key))
                if len(self.opened) + len(self.mines) == 16:
                    credit = self.safe_credit()
            if credit is None:
                self.render()
            else:
                await self.settle(credit)
            await ComponentV2Factory.edit_v2(interaction, self)

    async def on_timeout(self) -> None:
        async with self.lock:
            if not self.done:
                await self.settle(0, timeout=True)
                if self.message:
                    await self.message.edit(view=self)


class Gambling(MoonCog):
    async def cog_load(self) -> None:
        self.draw_lotteries.add_exception_type(OperationalError, AutoReconnect)
        self.draw_lotteries.start()

    async def cog_unload(self) -> None:
        self.draw_lotteries.cancel()

    async def table(self, ctx, bet: str, kind: str, count: int = 3):
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        game = await ledger.games.begin(guild.id, ctx.author.id, bet)
        try:
            view = Table(ledger, game, kind, lang, count)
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
            await ComponentV2Factory.send_v2(ctx, view)
        except BaseException:
            await ledger.games.finish(game, game.wager, played=False)
            raise

    @hybrid("ECONOMY", aliases=["bj"])
    async def blackjack(self, ctx: commands.Context, bet: str):
        """Chơi xì dách với nhà cái."""
        await self.table(ctx, bet, "blackjack")

    @hybrid("ECONOMY")
    async def mines(
        self,
        ctx: commands.Context,
        bet: str,
        mines_count: commands.Range[int, 1, 15] = 3,
    ):
        """Mở ô tìm kim cương và rút thưởng trước khi gặp mìn."""
        await self.table(ctx, bet, "mines", mines_count)

    @hybrid("ECONOMY", aliases=["hl"])
    async def highlow(self, ctx: commands.Context, bet: str):
        """Đoán số ẩn cao hơn, thấp hơn hoặc bằng gợi ý."""
        await self.table(ctx, bet, "highlow")

    async def animate(self, ctx, bet: str, snail: int | None):
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        ledger = self.bot.ledger
        game = await ledger.games.begin(guild.id, ctx.author.id, bet)
        try:
            name = "Slots" if snail is None else "Snail Garden"
            msg = await card(ctx, name, "🎰 …" if snail is None else "🐌 ① ② ③ ④")
            if snail is None:
                reels = ledger.random.choices(SYMBOLS, weights=WEIGHTS, k=3)
                await asyncio.sleep(0.8)
                result, credit = " │ ".join(reels), slots_payout(reels, game.wager)
            else:
                order = ledger.random.sample(range(1, 5), 4)
                for tick in range(1, 5):
                    await asyncio.sleep(0.7)
                    lanes = [
                        f"#{lane} " + "·" * (tick * (4 - order.index(lane))) + "🐌"
                        for lane in range(1, 5)
                    ]
                    if msg and tick < 4:
                        await msg.edit(
                            view=ComponentV2Factory.build_card(
                                title=name, sections=["\n".join(lanes)]
                            )
                        )
                result = "\n".join(lanes) + f"\n🏁 #{order[0]}"
                credit = game.wager * 7 // 2 if snail == order[0] else 0
            await ledger.games.finish(game, credit)
        except BaseException:
            await ledger.games.finish(game, game.wager, played=False)
            raise
        if msg:
            await msg.edit(
                view=ComponentV2Factory.build_card(
                    title=name, sections=[result, t(lang, "owo.result", credit=credit)]
                )
            )

    @hybrid("ECONOMY", aliases=["sl"])
    async def slots(self, ctx: commands.Context, bet: str):
        """Quay ba cuộn biểu tượng."""
        await self.animate(ctx, bet, None)

    @hybrid("ECONOMY", aliases=["sg", "snail"])
    async def snailgarden(
        self, ctx: commands.Context, bet: str, snail: commands.Range[int, 1, 4]
    ):
        """Chọn một trong bốn ốc sên để đua."""
        await self.animate(ctx, bet, snail)

    @hybrid("ECONOMY", aliases=["lot"])
    async def lottery(self, ctx: commands.Context, bet: str):
        """Góp MoonCoin vào kỳ quay sáu giờ."""
        guild, uid = guild_of(ctx).id, ctx.author.id
        now = int(self.bot.ledger.clock())

        async def buy(tx: Transaction):
            pool = await tx.get(LotteryPool, guild)
            user = await tx.get(UserEconomy, guild, uid)
            try:
                remaining = MAX_BET - pool.entries.get(str(uid), 0)
                amt = parse_bet_amount(bet, min(user.balance, remaining))
            except ValueError as exc:
                raise Problem.from_key("owo.bet") from exc
            weight = pool.entries.get(str(uid), 0) + amt
            if weight > MAX_BET:
                raise Problem.from_key("owo.bet")
            if pool.closes and now >= pool.closes:
                raise Problem.from_key("owo.drawing")
            pool.closes = pool.closes or (now // 21600 + 1) * 21600
            pool.entries[str(uid)] = weight
            user.balance -= amt
            record_event(user, "game", now)
            await tx.put(user)
            await tx.put(pool)
            total = sum(pool.entries.values())
            return f"🎟️ {weight:,} / {total:,} MC · {100 * weight / total:.2f}% · <t:{pool.closes}:R>"

        await card(ctx, "owo.lottery", await self.bot.db.mutate(guild, (0, uid), buy))

    @tasks.loop(seconds=30)
    async def draw_lotteries(self):
        now = int(self.bot.ledger.clock())
        for data in await self.bot.db.due(LotteryPool, now):
            pool = LotteryPool(**data)
            winner = int(
                self.bot.ledger.random.choices(
                    list(pool.entries), weights=list(pool.entries.values()), k=1
                )[0]
            )

            async def draw(tx: Transaction, pool=pool, winner=winner):
                live = await tx.get(LotteryPool, pool.guild_id)
                if (
                    not live.closes
                    or live.closes != pool.closes
                    or live.entries != pool.entries
                ):
                    return
                user = await tx.get(UserEconomy, pool.guild_id, winner)
                live.last_winner, live.last_prize = winner, sum(live.entries.values())
                user.balance += live.last_prize
                live.entries.clear()
                live.closes = 0
                await tx.put(live)
                await tx.put(user)

            await self.bot.db.mutate(pool.guild_id, (0, winner), draw)

    @draw_lotteries.before_loop
    async def wait_ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Gambling(bot))
