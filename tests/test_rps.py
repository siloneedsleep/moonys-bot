"""Tests for Rock-Paper-Scissors (Kéo Búa Bao) with 1B MoonCoin max wager."""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.gambling import RpsPvpView, Table
from bot.config import Settings
from bot.database.models import UserEconomy
from bot.economy.config import ECON
from bot.economy.engine import parse_amount, parse_wager_amount
from bot.main import Moonys
from bot.services.games import (
    RPS_WIN_PAYOUT_CENTI,
    parse_rps_choice,
    resolve_rps,
    resolve_rps_pvp,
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

    async def test_pvp_challenge_accept_secret_ephemeral_pick_and_settlement(self) -> None:
        self.assertEqual(resolve_rps_pvp("rock", "scissors"), "a")
        self.assertEqual(resolve_rps_pvp("scissors", "rock"), "b")
        self.assertEqual(resolve_rps_pvp("paper", "paper"), "tie")

        guild_id = 1516046884609720350
        user_a_id = 1110001
        user_b_id = 2220002
        await self.bot.db.save(
            UserEconomy(id=user_a_id, guild_id=guild_id, wallet=1_000_000_000, balance=1_000_000_000)
        )
        await self.bot.db.save(
            UserEconomy(id=user_b_id, guild_id=guild_id, wallet=1_000_000_000, balance=1_000_000_000)
        )

        guild = MagicMock(spec=discord.Guild, id=guild_id, owner_id=909)
        member_a = MagicMock(
            spec=discord.Member,
            id=user_a_id,
            bot=False,
            display_name="UserA",
            guild=guild,
            guild_permissions=discord.Permissions.none(),
        )
        member_b = MagicMock(
            spec=discord.Member,
            id=user_b_id,
            bot=False,
            display_name="UserB",
            guild=guild,
            guild_permissions=discord.Permissions.none(),
        )

        view = RpsPvpView(self.bot.ledger, guild_id, member_a, member_b, 1_000_000_000, "vi")
        board_msg = MagicMock(edit=AsyncMock())
        view.message = board_msg

        # Challenge stage: ping opponent + 2 buttons (Chấp nhận / Từ chối)
        challenge_text = extract_v2_text(view)
        self.assertIn(f"<@{user_b_id}>", challenge_text)
        challenge_buttons = [
            c for c in view.walk_children() if isinstance(c, discord.ui.Button)
        ]
        self.assertEqual(len(challenge_buttons), 2)

        def make_interaction(actor: Any) -> Any:
            itx: Any = MagicMock()
            itx.user = actor
            itx.guild = guild
            itx.client = self.bot
            itx.channel = MagicMock(spec=discord.TextChannel, id=12345, guild=guild)
            itx.message = board_msg
            itx.response = MagicMock(
                defer=AsyncMock(),
                send_message=AsyncMock(),
                is_done=MagicMock(return_value=False),
            )
            itx.followup = MagicMock(send=AsyncMock())
            return itx

        # User B accepts -> 3 buttons appear (Kéo, Búa, Bao)
        itx_accept = make_interaction(member_b)
        with patch("bot.ui.v2_factory.ComponentV2Factory.edit_v2", AsyncMock()):
            await view.handle_action(itx_accept, "accept")

        self.assertEqual(view.stage, "playing")
        play_buttons = [
            c for c in view.walk_children() if isinstance(c, discord.ui.Button)
        ]
        self.assertEqual(len(play_buttons), 3)

        # User A picks rock -> ephemeral confirmation + board updated to "UserA đã chọn, chờ UserB"
        itx_a = make_interaction(member_a)
        await view.handle_action(itx_a, "rock")
        itx_a.response.send_message.assert_awaited_once()
        self.assertTrue(itx_a.response.send_message.await_args.kwargs.get("ephemeral"))
        waiting_text = extract_v2_text(view)
        self.assertIn("UserA", waiting_text)
        self.assertIn("UserB", waiting_text)
        self.assertNotIn("✊", waiting_text)

        # User B picks scissors -> ephemeral confirmation + board reveals winner UserA & settles 1B pot
        itx_b = make_interaction(member_b)
        await view.handle_action(itx_b, "scissors")
        itx_b.response.send_message.assert_awaited_once()
        self.assertTrue(itx_b.response.send_message.await_args.kwargs.get("ephemeral"))
        self.assertTrue(view.done)
        final_text = extract_v2_text(view)
        self.assertIn("UserA", final_text)
        self.assertIn("Búa", final_text)
        self.assertIn("Kéo", final_text)

        acc_a = await self.bot.db.get(UserEconomy, guild_id, user_a_id)
        acc_b = await self.bot.db.get(UserEconomy, guild_id, user_b_id)
        self.assertEqual(acc_b.wallet, 0)
        # UserA bet 1B, won 2B gross -> net 1B -> 5% tax on (1B - 500k) = 49,975,000 -> payout 1,950,025,000
        self.assertEqual(acc_a.wallet, 1_950_025_000)

    async def test_pvp_decline_leaves_wallets_untouched(self) -> None:
        guild_id = 1516046884609720350
        user_a_id = 3330001
        user_b_id = 4440002
        await self.bot.db.save(
            UserEconomy(id=user_a_id, guild_id=guild_id, wallet=50_000, balance=50_000)
        )
        await self.bot.db.save(
            UserEconomy(id=user_b_id, guild_id=guild_id, wallet=50_000, balance=50_000)
        )
        guild = MagicMock(spec=discord.Guild, id=guild_id, owner_id=909)
        member_a = MagicMock(spec=discord.Member, id=user_a_id, display_name="UserA", guild=guild)
        member_b = MagicMock(spec=discord.Member, id=user_b_id, display_name="UserB", guild=guild)

        view = RpsPvpView(self.bot.ledger, guild_id, member_a, member_b, 10_000, "vi")
        itx_decline: Any = MagicMock()
        itx_decline.user = member_b
        itx_decline.guild = guild
        itx_decline.client = self.bot
        itx_decline.message = MagicMock(edit=AsyncMock())
        itx_decline.response = MagicMock(defer=AsyncMock(), is_done=MagicMock(return_value=False))

        with patch("bot.ui.v2_factory.ComponentV2Factory.edit_v2", AsyncMock()):
            await view.handle_action(itx_decline, "decline")

        self.assertTrue(view.done)
        self.assertEqual((await self.bot.db.get(UserEconomy, guild_id, user_a_id)).wallet, 50_000)
        self.assertEqual((await self.bot.db.get(UserEconomy, guild_id, user_b_id)).wallet, 50_000)


if __name__ == "__main__":
    unittest.main()
