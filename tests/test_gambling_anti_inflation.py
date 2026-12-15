"""Analytical & Monte-Carlo anti-inflation RTP verification suite for Moonys gambling."""

from __future__ import annotations

import itertools
import math
import random
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.gambling import Table
from bot.config import Settings
from bot.database.models import UserEconomy
from bot.economy.config import ECON
from bot.main import Moonys
from bot.services.games import (
    BLACKJACK_DECKS,
    COINFLIP_PAYOUT_CENTI,
    COINFLIP_WIN_CHANCE_PCT,
    HIGHLOW_HINT_MAX,
    HIGHLOW_HINT_MIN,
    MINES_MAX_COUNT,
    MINES_TOTAL_TILES,
    SYMBOLS,
    WEIGHTS,
    apply_big_win_wealth_tax,
    blackjack_payout,
    create_deck,
    dealer_should_hit,
    hand_value,
    highlow_multiplier,
    highlow_payout,
    lottery_payout_from_pool,
    mines_multiplier,
    mines_payout,
    resolve_blackjack_hands,
    resolve_coinflip,
    slots_payout,
    snail_race_payout,
)
from bot.utils.discord_io import Problem


class GamblingAntiInflationMathTests(unittest.TestCase):
    def test_mines_3x3_exact_multipliers_bounds_and_analytical_rtp(self) -> None:
        self.assertEqual(MINES_TOTAL_TILES, 9)
        self.assertEqual(MINES_MAX_COUNT, 8)

        # Exact 3-mine 3x3 ladder required by spec
        expected_3_mines = {
            1: 1.29,
            2: 2.06,
            3: 3.61,
            4: 7.22,
            5: 18.06,
            6: 25.00,
        }
        for safe_count, expected_mult in expected_3_mines.items():
            self.assertEqual(mines_multiplier(3, safe_count), expected_mult)
            self.assertEqual(
                mines_payout(10_000, 3, safe_count),
                round(10_000 * expected_mult),
            )

        # Zero revealed safe tiles pays 0
        self.assertEqual(mines_multiplier(3, 0), 0.0)
        self.assertEqual(mines_payout(10_000, 3, 0), 0)

        # Invalid mine counts (< 1 or > 8) and impossible safe counts rejected
        for bad_mines in (-1, 0, 9, 15, 16):
            with self.assertRaises(ValueError):
                mines_multiplier(bad_mines, 1)
            with self.assertRaises(ValueError):
                mines_payout(1_000, bad_mines, 1)
        with self.assertRaises(ValueError):
            mines_payout(1_000, 3, 7)

        # Analytical RTP for every (mines=1..8, safe=1..9-m) is strictly <= 86.0% (< 88%)
        for mines in range(1, 9):
            for safe in range(1, 10 - mines):
                survive_prob = math.comb(9 - mines, safe) / math.comb(9, safe)
                rtp = survive_prob * mines_multiplier(mines, safe)
                self.assertLessEqual(rtp, 0.8601)
                self.assertLess(rtp, 0.88)

    def test_coinflip_analytical_and_monte_carlo_rtp_below_88_percent(self) -> None:
        analytical_rtp = (COINFLIP_WIN_CHANCE_PCT / 100.0) * (
            COINFLIP_PAYOUT_CENTI / 100.0
        )
        self.assertAlmostEqual(analytical_rtp, 0.819, places=4)
        self.assertLess(analytical_rtp, 0.88)

        rng = random.Random(20261215)
        trials = 40_000
        bet = 1_000
        total_wagered = trials * bet
        total_returned = 0
        for idx in range(trials):
            side = "heads" if idx % 2 == 0 else "tails"
            _, payout = resolve_coinflip(rng, side, bet)  # type: ignore[arg-type]
            total_returned += payout

        sim_rtp = total_returned / total_wagered
        self.assertGreater(sim_rtp, 0.79)
        self.assertLess(sim_rtp, 0.88)

    def test_slots_exact_analytical_rtp_jackpot_rate_and_no_2match_profit(self) -> None:
        total_w = sum(WEIGHTS)
        probs = [w / total_w for w in WEIGHTS]

        # Common 2-match returns 0x; rare 2-match returns 0.6x (< 1.0x, strictly non-profitable)
        self.assertEqual(slots_payout(["🍒", "🍒", "🍋"], 1_000), 0)
        self.assertEqual(slots_payout(["🍋", "🍋", "🍒"], 1_000), 0)
        self.assertEqual(slots_payout(["🍇", "🍇", "🍒"], 1_000), 0)
        self.assertEqual(slots_payout(["💎", "💎", "🍒"], 1_000), 600)
        self.assertEqual(slots_payout(["🌙", "🍒", "🌙"], 1_000), 600)
        self.assertEqual(slots_payout(["🔔", "🔔", "🍒"], 1_000), 600)

        # Combined Jackpot (💎💎💎 + 🌙🌙🌙) hit rate strictly < 0.4%
        p_diamond = probs[SYMBOLS.index("💎")] ** 3
        p_moon = probs[SYMBOLS.index("🌙")] ** 3
        self.assertLess(p_diamond + p_moon, 0.004)

        # Exact analytical RTP across all 216 3-reel combinations
        bet = 10_000
        expected_return = 0.0
        for i, j, k in itertools.product(range(len(SYMBOLS)), repeat=3):
            p = probs[i] * probs[j] * probs[k]
            reels = [SYMBOLS[i], SYMBOLS[j], SYMBOLS[k]]
            expected_return += p * (slots_payout(reels, bet) / bet)

        self.assertGreaterEqual(expected_return, 0.80)
        self.assertLessEqual(expected_return, 0.87)
        self.assertLess(expected_return, 0.88)

    def test_highlow_bounds_dynamic_odds_and_exact_analytical_rtp(self) -> None:
        self.assertEqual((HIGHLOW_HINT_MIN, HIGHLOW_HINT_MAX), (15, 85))

        # Exact match loses unless player explicitly picked "equal" (8.0x)
        self.assertEqual(highlow_payout(1_000, 40, 40, "up"), 0)
        self.assertEqual(highlow_payout(1_000, 40, 40, "down"), 0)
        self.assertEqual(highlow_payout(1_000, 40, 40, "equal"), 8_000)

        # Analytical RTP across all hint in 15..85 and hidden in 1..100,
        # even when player ALWAYS chooses the mathematically optimal side!
        bet = 10_000
        total_cases = 0
        optimal_return = 0
        for hint in range(HIGHLOW_HINT_MIN, HIGHLOW_HINT_MAX + 1):
            ev_up = ((100 - hint) / 100.0) * highlow_multiplier(hint, "up")
            ev_down = ((hint - 1) / 100.0) * highlow_multiplier(hint, "down")
            best_choice = "up" if ev_up >= ev_down else "down"
            for hidden in range(1, 101):
                total_cases += 1
                optimal_return += highlow_payout(bet, hint, hidden, best_choice)

        optimal_rtp = optimal_return / (total_cases * bet)
        self.assertGreater(optimal_rtp, 0.80)
        self.assertLess(optimal_rtp, 0.88)

    def test_snail_race_and_lottery_exact_85_percent_rtp(self) -> None:
        # 4 snails: 1/4 win chance * 3.40x = 85.0% RTP
        self.assertEqual(snail_race_payout(1_000, True, num_snails=4), 3_400)
        self.assertEqual(snail_race_payout(1_000, False, num_snails=4), 0)
        # 5 snails: 1/5 win chance * 4.25x = 85.0% RTP
        self.assertEqual(snail_race_payout(1_000, True, num_snails=5), 4_250)

        rtp_4 = 0.25 * (snail_race_payout(10_000, True, 4) / 10_000)
        rtp_5 = 0.20 * (snail_race_payout(10_000, True, 5) / 10_000)
        self.assertAlmostEqual(rtp_4, 0.85, places=4)
        self.assertAlmostEqual(rtp_5, 0.85, places=4)

        # Lottery burns 15% of total pool permanently -> 85.0% RTP
        prize, burned = lottery_payout_from_pool(200_000)
        self.assertEqual((prize, burned), (170_000, 30_000))
        self.assertLess(prize / 200_000, 0.88)

    def test_blackjack_6_deck_h17_rake_and_monte_carlo_rtp(self) -> None:
        rng = random.Random(999)
        shoe = create_deck(rng)
        self.assertEqual(BLACKJACK_DECKS, 6)
        self.assertEqual(len(shoe), 312)

        # Soft 17 hits; Hard 17 stands
        self.assertTrue(dealer_should_hit([1, 6]))
        self.assertTrue(dealer_should_hit([1, 2, 4]))
        self.assertFalse(dealer_should_hit([10, 7]))
        self.assertFalse(dealer_should_hit([1, 6, 10]))

        # Natural BJ 2.25x gross minus 5% table rake; regular win 2.0x minus 5% rake
        self.assertEqual(blackjack_payout(1_000, "natural"), 2_137)
        self.assertEqual(blackjack_payout(1_000, "win"), 1_900)
        self.assertEqual(blackjack_payout(1_000, "push"), 1_000)
        self.assertEqual(blackjack_payout(1_000, "loss"), 0)

        # Monte-Carlo 15,000 hands (standard player hits < 17)
        trials = 15_000
        bet = 1_000
        returned = 0
        for _ in range(trials):
            deck = create_deck(rng)
            p_hand = [deck.pop()[0], deck.pop()[0]]
            d_hand = [deck.pop()[0], deck.pop()[0]]
            p_bj = hand_value(p_hand) == 21
            d_bj = hand_value(d_hand) == 21
            if p_bj or d_bj:
                if p_bj and d_bj:
                    returned += blackjack_payout(bet, "push")
                elif p_bj:
                    returned += blackjack_payout(bet, "natural")
                continue

            while hand_value(p_hand) < 17:
                p_hand.append(deck.pop()[0])
            p_val = hand_value(p_hand)
            if p_val > 21:
                continue

            while dealer_should_hit(d_hand):
                d_hand.append(deck.pop()[0])
            d_val = hand_value(d_hand)
            returned += resolve_blackjack_hands(bet, p_val, d_val)

        bj_rtp = returned / (trials * bet)
        self.assertGreater(bj_rtp, 0.80)
        self.assertLess(bj_rtp, 0.88)

    def test_big_win_wealth_tax_5_percent_above_500k_net(self) -> None:
        # Net profit <= 500,000 -> 0 tax
        self.assertEqual(apply_big_win_wealth_tax(100_000, 600_000), (600_000, 0))

        # Net profit = 2,400,000 (100k bet * 25.0x = 2,500,000) -> excess 1,900,000 * 5% = 95,000 burned
        final_payout, tax = apply_big_win_wealth_tax(100_000, 2_500_000)
        self.assertEqual(tax, 95_000)
        self.assertEqual(final_payout, 2_405_000)


class GamblingGuardrailsIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test_anti_inf",
                Path(":memory:"),
                None,
                owner_id=1234,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.now = 2_100_000_000
        self.bot.ledger.clock = lambda: self.now
        self.guild = MagicMock(spec=discord.Guild, id=99, owner_id=909)
        self.guild.get_channel.return_value = None
        self.member = MagicMock(
            spec=discord.Member, id=101, bot=False, display_name="Player"
        )
        self.member.guild = self.guild
        self.member.guild_permissions = discord.Permissions.none()
        self.ctx = MagicMock(spec=commands.Context)
        self.ctx.guild = self.guild
        self.ctx.author = self.member
        self.ctx.bot = self.bot
        self.ctx.interaction = None
        self.ctx.message = MagicMock(spec=discord.Message)
        self.ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

    async def test_max_bet_100k_cooldown_5s_debt_block_and_wealth_tax_settlement(
        self,
    ) -> None:
        self.assertEqual((ECON.MIN_ARCADE_ENTRY, ECON.MAX_ARCADE_ENTRY), (50, 100_000))

        # 1) Debt wallet (< 0) strictly blocked
        await self.bot.db.save(UserEconomy(99, 101, wallet=-500))
        with self.assertRaises(Problem):
            await self.bot.ledger.games.begin(99, 101, "50")

        # 2) Infinite balance blocked from polluting shared LotteryPool
        await self.bot.db.save(
            UserEconomy(99, 101, wallet=0, infinite_balance=True)
        )
        gambling = self.bot.get_cog("Gambling")
        assert gambling is not None
        with self.assertRaises(Problem) as inf_err:
            await gambling.lottery.callback(gambling, self.ctx, "1000")  # type: ignore[attr-defined]
        self.assertEqual(inf_err.exception.key, "owo.lottery_infinite_blocked")

        # 3) Configurable guild gambling_max_bet + 5s cooldown + 5% wealth tax on 3x3 Mines 25x win
        await self.bot.db.save(UserEconomy(99, 101, wallet=500_000))
        with self.assertRaises(Problem):
            await self.bot.ledger.games.begin(99, 101, "100001")

        game = await self.bot.ledger.games.begin(99, 101, "100k", kind="mines")
        self.assertEqual(game.wager, 100_000)

        # Reject invalid 9 mines on 3x3 Table
        with self.assertRaises(Problem):
            Table(self.bot.ledger, game, "mines", "vi", 9, "Player")

        # Settle 25.00x (2,500,000 gross) -> net 2,400,000 -> excess 1,900,000 -> 95,000 burned
        credited = await self.bot.ledger.games.finish(game, 2_500_000)
        self.assertEqual(credited, 2_405_000)
        wallet_after = await self.bot.db.get(UserEconomy, 99, 101)
        self.assertEqual(wallet_after.wallet, 500_000 - 100_000 + 2_405_000)

        # Immediate next round (< 5s) blocked by cooldown
        self.now += 3
        with self.assertRaises(Problem) as cd_err:
            await self.bot.ledger.games.begin(99, 101, "50")
        self.assertEqual(cd_err.exception.key, "owo.wait")

        # Custom DB gambling_max_bet override respected
        self.now += 5
        await self.bot.db.configure(99, gambling_max_bet=50_000)
        capped_game = await self.bot.ledger.games.begin(99, 101, "all")
        self.assertEqual(capped_game.wager, 50_000)
        await self.bot.ledger.games.finish(capped_game, 50_000, played=False)
