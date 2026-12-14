from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import discord

from bot.cogs.tet_events import (
    ARG_RANK1_REWARD,
    ARG_RANK_TOP10_REWARD,
    BLIND_BOX_MOONCOIN_PRIZE,
    AuctionSession,
    TetEvents,
)
from bot.config import Settings
from bot.database.adapter import Transaction
from bot.database.models import (
    TetConfig,
    TetSpecialEventState,
    UserEconomy,
    UserLoan,
)
from bot.economy.config import vn_date_str
from bot.main import Moonys
from bot.utils.event_gate import TetEventLockedError, ensure_tet_event_access

GUILD_ID = 1516046884609720350
OWNER_ID = 914831312295165982
GUILD_OWNER_ID = 777000000000000001
MEMBER_A = 111000000000000001
MEMBER_B = 111000000000000002


class FakeUser:
    def __init__(self, uid: int, *, guild: discord.Guild | None = None) -> None:
        self.id = uid
        self.bot = False
        self.display_name = f"User{uid}"
        self.mention = f"<@{uid}>"
        self.guild = guild
        self.roles: list[Any] = []


class TetEventsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "tet_events_test.sqlite3"
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            db_path,
            None,
            owner_id=OWNER_ID,
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda u: getattr(u, "id", None) == OWNER_ID
        )
        self.db = self.bot.db
        self.cog = cast(TetEvents, self.bot.get_cog("TetEvents"))
        self.guild = cast(
            discord.Guild,
            SimpleNamespace(
                id=GUILD_ID,
                owner_id=GUILD_OWNER_ID,
                name="Moonys",
                get_member=lambda _uid: None,
                get_role=lambda _rid: None,
            ),
        )

    async def asyncTearDown(self) -> None:
        await self.bot.__aexit__(None, None, None)
        self.tmp.cleanup()

    async def _unlock_tet(self) -> None:
        async def _tx(tx: Transaction) -> None:
            gate = await tx.get(TetConfig, GUILD_ID, 0)
            gate.enabled = True
            gate.tet_unlock_at = 0.0
            await tx.put(gate)

        await self.db.mutate(GUILD_ID, (0,), _tx)

    async def test_event_gate_blocks_member_allows_owners(self) -> None:
        async def _lock(tx: Transaction) -> None:
            gate = await tx.get(TetConfig, GUILD_ID, 0)
            gate.enabled = False
            gate.tet_unlock_at = time.time() + 86400
            await tx.put(gate)

        await self.db.mutate(GUILD_ID, (0,), _lock)
        normal = cast(discord.abc.User, FakeUser(MEMBER_A, guild=self.guild))
        owner = cast(discord.abc.User, FakeUser(OWNER_ID, guild=self.guild))
        g_owner = cast(discord.abc.User, FakeUser(GUILD_OWNER_ID, guild=self.guild))

        with self.assertRaises(TetEventLockedError):
            await ensure_tet_event_access(self.bot, self.guild, normal)

        await ensure_tet_event_access(self.bot, self.guild, owner)
        await ensure_tet_event_access(self.bot, self.guild, g_owner)

    async def test_dutch_auction_guards_clear_debt_and_blind_box(self) -> None:
        await self._unlock_tet()

        async def _seed(tx: Transaction) -> None:
            w_inf = await tx.get(UserEconomy, GUILD_ID, MEMBER_A)
            w_inf.infinite_balance = True
            w_inf.wallet = 9_999_999
            await tx.put(w_inf)

            w_b = await tx.get(UserEconomy, GUILD_ID, MEMBER_B)
            w_b.wallet = 1_500_000
            await tx.put(w_b)

            loan = UserLoan(
                guild_id=GUILD_ID,
                loan_id="ln1",
                user_id=MEMBER_B,
                principal=500_000,
                remaining=550_000,
                status="overdue",
            )
            await tx.put(loan)

        await self.db.mutate(GUILD_ID, (MEMBER_A, MEMBER_B), _seed)

        session_debt = AuctionSession(
            auction_id="auc1",
            guild_id=GUILD_ID,
            channel_id=1,
            host_id=OWNER_ID,
            preset="clear_debt",
            item_title="Thẻ Xóa Nợ",
            start_price=2_000_000,
            min_price=200_000,
            current_price=1_000_000,
            step_amount=200_000,
            interval_seconds=5,
        )
        ok_inf, msg_inf, _ = await self.cog.claim_auction_by_user(
            session=session_debt, user_id=MEMBER_A
        )
        self.assertFalse(ok_inf)
        self.assertIn("Vô Cực", msg_inf)

        ok_b, _, _ = await self.cog.claim_auction_by_user(
            session=session_debt, user_id=MEMBER_B
        )
        self.assertTrue(ok_b)
        w_b_after = await self.db.get(UserEconomy, GUILD_ID, MEMBER_B)
        loan_after = await self.db.get_active_or_overdue_loan(GUILD_ID, MEMBER_B)
        self.assertEqual(w_b_after.wallet, 500_000)
        self.assertIsNone(loan_after)

        # Sealed blind box claim + unboxing
        session_box = AuctionSession(
            auction_id="box99",
            guild_id=GUILD_ID,
            channel_id=1,
            host_id=OWNER_ID,
            preset="blind_box",
            item_title="Túi Mù",
            start_price=500_000,
            min_price=100_000,
            current_price=200_000,
            step_amount=50_000,
            interval_seconds=5,
        )
        ok_box, _, box = await self.cog.claim_auction_by_user(
            session=session_box, user_id=MEMBER_B
        )
        self.assertTrue(ok_box)
        self.assertIsNotNone(box)

        # Force mooncoin prize deterministically to test payout
        state = await self.db.get_tet_special_event(GUILD_ID)
        state.blind_boxes[-1]["prize_type"] = "mooncoin"
        state.blind_boxes[-1]["prize_amount"] = BLIND_BOX_MOONCOIN_PRIZE
        await self.db.upsert_tet_special_event(state)

        opened_ok, summary = await self.cog.open_blind_box(
            guild=self.guild, box_id="box99"
        )
        self.assertTrue(opened_ok)
        self.assertIn("TRÚNG LỚN", summary)
        w_b_final = await self.db.get(UserEconomy, GUILD_ID, MEMBER_B)
        self.assertEqual(w_b_final.wallet, 500_000 - 200_000 + BLIND_BOX_MOONCOIN_PRIZE)

    async def test_arg_npc_prompt_and_tiered_redeem(self) -> None:
        await self._unlock_tet()
        state = TetSpecialEventState(
            guild_id=GUILD_ID,
            arg_active=True,
            arg_code="GIAOTHUA2027",
            arg_npc_keyword="thien co",
            arg_npc_reply_clue="MA-DAU-2027",
            arg_web_clue="MA-WEB",
        )
        await self.db.upsert_tet_special_event(state)

        prefix_hit = await self.cog.get_arg_npc_prompt_prefix(
            GUILD_ID, "Cho ta hoi thien co nam nay"
        )
        self.assertIn("MA-DAU-2027", prefix_hit)
        prefix_miss = await self.cog.get_arg_npc_prompt_prefix(GUILD_ID, "Hom nay an gi")
        self.assertEqual(prefix_miss, "")

        user_a = cast(discord.abc.User, FakeUser(MEMBER_A, guild=self.guild))
        user_b = cast(discord.abc.User, FakeUser(MEMBER_B, guild=self.guild))

        hit1, rank1, bonus1 = await self.cog.process_arg_redeem(
            self.guild, user_a, "giaothua2027"
        )
        self.assertTrue(hit1)
        self.assertEqual(rank1, 1)
        self.assertEqual(bonus1, ARG_RANK1_REWARD)

        hit2, rank2, bonus2 = await self.cog.process_arg_redeem(
            self.guild, user_b, "GIAOTHUA2027"
        )
        self.assertTrue(hit2)
        self.assertEqual(rank2, 2)
        self.assertEqual(bonus2, ARG_RANK_TOP10_REWARD)

    async def test_xongdat_3_tasks_and_seduyen_uno_2v2(self) -> None:
        await self._unlock_tet()
        now = float(self.bot.ledger.clock())
        state = TetSpecialEventState(
            guild_id=GUILD_ID,
            xongdat_active=True,
            xongdat_started_at=now - 30,
            xongdat_ends_at=now + 600,
            seduyen_free_ring_active=True,
        )
        await self.db.upsert_tet_special_event(state)

        await self.cog.record_xongdat_chat(GUILD_ID, MEMBER_A, now)
        async def _seed_daily(tx: Transaction) -> None:
            w = await tx.get(UserEconomy, GUILD_ID, MEMBER_A)
            w.daily_day_vn = vn_date_str(now)
            await tx.put(w)

        await self.db.mutate(GUILD_ID, (MEMBER_A,), _seed_daily)
        await self.db.upsert_user_game_stats(
            GUILD_ID, MEMBER_A, best_2048=256, connect4_wins=5, connect4_ai_nh_wins=0
        )
        ok_easy, _, rank_easy = await self.cog.check_and_claim_xongdat(
            self.guild, MEMBER_A
        )
        self.assertFalse(ok_easy)
        self.assertIsNone(rank_easy)

        await self.db.upsert_user_game_stats(
            GUILD_ID, MEMBER_A, best_2048=256, connect4_wins=6, connect4_ai_nh_wins=1
        )

        ok, lines, rank = await self.cog.check_and_claim_xongdat(self.guild, MEMBER_A)
        self.assertTrue(ok)
        self.assertEqual(rank, 1)
        self.assertEqual(len(lines), 3)
        self.assertEqual(await self.cog.get_tet_quest_multiplier(GUILD_ID, MEMBER_A), 2)
        self.assertTrue(await self.cog.is_free_wedding_ring_active(GUILD_ID))

        reg_ok, _, updated_state = await self.cog.register_uno_team(
            guild_id=GUILD_ID,
            captain_id=MEMBER_A,
            team_name="Ánh Trăng",
            partner_id_raw=str(MEMBER_B),
        )
        self.assertTrue(reg_ok)
        self.assertEqual(len(updated_state.uno_2v2_teams), 1)
