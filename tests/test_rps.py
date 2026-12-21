"""Tests for Rock-Paper-Scissors (Kéo Búa Bao) with 1B MoonCoin max wager."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.gambling import Table
from bot.config import Settings
from bot.database.models import UserEconomy
from bot.economy.config import ECON
from bot.economy.engine import parse_amount, parse_wager_amount
from bot.main import Moonys
from bot.services.games import (
    RPS_WIN_PAYOUT_CENTI,
    parse_rps_choice,
    resolve_rps,
    rps_payout,
)
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import Problem


class RpsMathTests(unittest.TestCase):
    def test_parse_amount_supports_billion_suffix_and_1b_wager_cap(self) -> None:
        self.assertEqual(ECON.RPS_MAX_ENTRY, 1_000_000_000)
        self.assertEqual(parse_amount("1b"), 1_000_000_000)
        self.assertEqual(parse_amount("0.5b"), 500_000_000)
        self.assertEqual(parse_amount("1,000,000,000"), 1_000_000_000)
        self.assertEqual(
            parse_wager_amount("1b", 2_000_000_000, max_entry=ECON.RPS_MAX_ENTRY),
            1_000_000_000,
        )
        self.assertEqual(
            parse_wager_amount("all", 2_000_000_000, max_entry=ECON.RPS_MAX_ENTRY),
            1_000_000_000,
        )
        with self.assertRaises(ValueError):
            parse_wager_amount(
                "1000000001", 2_000_000_000, max_entry=ECON.RPS_MAX_ENTRY
            )
        with self.assertRaises(ValueError):
            parse_wager_amount("1.1b", 2_000_000_000, max_entry=ECON.RPS_MAX_ENTRY)

    def test_parse_rps_choice_aliases(self) -> None:
        self.assertEqual(parse_rps_choice("keo"), "scissors")
        self.assertEqual(parse_rps_choice("Kéo"), "scissors")
        self.assertEqual(parse_rps_choice("k"), "scissors")
        self.assertEqual(parse_rps_choice("bua"), "rock")
        self.assertEqual(parse_rps_choice("Búa"), "rock")
        self.assertEqual(parse_rps_choice("bao"), "paper")
        self.assertEqual(parse_rps_choice("paper"), "paper")
        self.assertIsNone(parse_rps_choice("invalid"))
        self.assertIsNone(parse_rps_choice(None))

    def test_rps_payout_and_resolution(self) -> None:
        self.assertEqual(RPS_WIN_PAYOUT_CENTI, 195)
        self.assertEqual(rps_payout(1_000_000_000, "win"), 1_950_000_000)
        self.assertEqual(rps_payout(1_000_000_000, "tie"), 1_000_000_000)
        self.assertEqual(rps_payout(1_000_000_000, "loss"), 0)

        rng = random.Random(42)
        seen_outcomes: set[str] = set()
        for _ in range(50):
            bot_move, outcome, credit = resolve_rps(rng, "rock", 10_000)
            self.assertIn(bot_move, ("rock", "paper", "scissors"))
            seen_outcomes.add(outcome)
            if outcome == "win":
                self.assertEqual(bot_move, "scissors")
                self.assertEqual(credit, 19_500)
            elif outcome == "tie":
                self.assertEqual(bot_move, "rock")
                self.assertEqual(credit, 10_000)
            else:
                self.assertEqual(bot_move, "paper")
                self.assertEqual(credit, 0)
        self.assertEqual(seen_outcomes, {"win", "tie", "loss"})


class RpsDiscordFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        settings = Settings(
            token="test-token",
            prefix="m!",
            sqlite_path=Path(self._tmp.name) / "rps.sqlite3",
            mongo_uri=None,
            database="moonys",
            dev_guild=None,
        )
        self.bot = Moonys(settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()

    async def test_rps_command_preserves_slash_limit_and_interactive_1b_bet(self) -> None:
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        cmd = self.bot.get_command("rps")
        self.assertIsNotNone(cmd)
        self.assertIs(self.bot.get_command("kbb"), cmd)
        self.assertIs(self.bot.get_command("keobuabao"), cmd)

        guild_id = 1516046884609720350
        user_id = 999000111
        await self.bot.db.save(
            UserEconomy(id=user_id, guild_id=guild_id, wallet=1_500_000_000, balance=1_500_000_000)
        )

        # Reject > 1B bet
        with self.assertRaises(Problem) as err_ctx:
            await self.bot.ledger.games.begin(
                guild_id,
                user_id,
                "1000000001",
                kind="rps",
                max_entry=ECON.RPS_MAX_ENTRY,
            )
        self.assertEqual(err_ctx.exception.key, "owo.rps_bet")

        # Interactive 1B bet round
        game = await self.bot.ledger.games.begin(
            guild_id,
            user_id,
            "1b",
            kind="rps",
            max_entry=ECON.RPS_MAX_ENTRY,
        )
        self.assertEqual(game.wager, 1_000_000_000)
        self.assertEqual(game.max_entry, 1_000_000_000)

        view = Table(self.bot.ledger, game, "rps", "vi", 3, "Tester")
        buttons = [
            child
            for child in view.walk_children()
            if isinstance(child, discord.ui.Button)
        ]
        self.assertEqual(len(buttons), 3)

        guild = MagicMock(spec=discord.Guild, id=guild_id, owner_id=909)
        member = MagicMock(
            spec=discord.Member,
            id=user_id,
            bot=False,
            display_name="Tester",
            guild=guild,
            guild_permissions=discord.Permissions.none(),
        )
        interaction: Any = MagicMock()
        interaction.user = member
        interaction.guild = guild
        interaction.client = self.bot
        interaction.channel = MagicMock(spec=discord.TextChannel, id=12345, guild=guild)
        interaction.message = MagicMock()
        interaction.response = MagicMock(
            defer=AsyncMock(), is_done=MagicMock(return_value=True)
        )
        interaction.edit_original_response = AsyncMock()
        interaction.message.edit = AsyncMock()

        with (
            patch.object(self.bot.ledger.random, "choice", return_value="scissors"),
            patch("bot.ui.v2_factory.ComponentV2Factory.edit_v2", AsyncMock()),
        ):
            await view.play(interaction, "rock")

        self.assertTrue(view.done)
        self.assertEqual(view.rps_player, "rock")
        self.assertEqual(view.rps_bot, "scissors")
        rendered = extract_v2_text(view)
        self.assertIn("Kéo Búa Bao", rendered)
        self.assertIn("1,000,000,000", rendered)

        acc = await self.bot.db.get(UserEconomy, guild_id, user_id)
        # Started with 1.5B, bet 1B -> 0.5B; won 1.95B gross -> net 950M -> 5% tax on (950M - 500k) = 47,475,000 -> payout 1,902,525,000
        self.assertEqual(acc.wallet, 500_000_000 + 1_902_525_000)


if __name__ == "__main__":
    unittest.main()
