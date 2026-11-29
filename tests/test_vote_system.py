from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.vote import Vote
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import VotePollRecord
from bot.services.vote import (
    count_votes,
    parse_vote_options,
    public_voters,
    toggle_ballot,
    winning_options,
)
from bot.ui.v2_factory import extract_v2_text
from bot.ui.vote_v2 import (
    VoteCreateModal,
    VoteEndButton,
    VoteOptionButton,
    VoteVotersButton,
    poll_card,
)
from bot.utils.security_helpers import Locks


class VoteMathTests(unittest.TestCase):
    def test_options_and_emoji(self) -> None:
        options = parse_vote_options("🔥 Tính năng\n\nSửa lỗi\n<:moon:123456789012345678> Khác")
        self.assertEqual([item["emoji"] for item in options], ["🔥", "2️⃣", "<:moon:123456789012345678>"])
        self.assertEqual(options[0]["label"], "Tính năng")
        for raw in ("", "Một", "\n".join(str(x) for x in range(11)), "a" * 121 + "\nB"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_vote_options(raw)

    def test_single_multi_and_ties(self) -> None:
        poll = VotePollRecord(1, 7, options=parse_vote_options("A\nB"))
        self.assertTrue(toggle_ballot(poll, 10, 0))
        self.assertTrue(toggle_ballot(poll, 10, 1))
        self.assertEqual(poll.votes, {"10": [1]})
        self.assertFalse(toggle_ballot(poll, 10, 1))
        self.assertEqual(poll.votes, {})
        poll.multiple = True
        toggle_ballot(poll, 10, 0)
        toggle_ballot(poll, 10, 1)
        self.assertEqual(poll.votes, {"10": [0, 1]})
        self.assertEqual(count_votes(poll), [1, 1])
        self.assertEqual(winning_options(poll), {0, 1})
        self.assertEqual(public_voters(poll), [[10], [10]])
        poll.anonymous = True
        with self.assertRaises(PermissionError):
            public_voters(poll)
        poll.votes.clear()
        self.assertEqual(winning_options(poll), set())

    def test_anonymous_ballots_do_not_store_user_ids(self) -> None:
        poll = VotePollRecord(1, 22, options=parse_vote_options("A\nB"), anonymous=True)
        self.assertTrue(toggle_ballot(poll, 914831312295165982, 0, secret="test-secret"))
        self.assertNotIn("914831312295165982", str(poll.votes))
        self.assertFalse(toggle_ballot(poll, 914831312295165982, 0, secret="test-secret"))
        self.assertEqual(poll.votes, {})
        with self.assertRaises(ValueError):
            toggle_ballot(poll, 123, 0)

    def test_locales_match(self) -> None:
        files = [json.loads(Path(f"bot/locales/{language}.json").read_text(encoding="utf-8")) for language in ("vi", "en")]
        self.assertEqual(files[0].keys(), files[1].keys())
        for key in files[0]:
            self.assertEqual(set(re.findall(r"{([\w]+)(?:[^}]*)}", files[0][key])), set(re.findall(r"{([\w]+)(?:[^}]*)}", files[1][key])), key)


class VoteFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = Settings("offline", "m!", "", "test", Path(self.tmp.name) / "test.db", None, owner_id=1234)
        self.repo = await open_repository(settings)
        self.addAsyncCleanup(self.repo.close)
        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.message = MagicMock(spec=discord.Message, id=301)
        self.message.edit = AsyncMock()
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909, icon=None)
        self.guild.get_channel.return_value = self.channel
        self.bot = SimpleNamespace(db=self.repo, settings=settings, locks=Locks(), get_guild=lambda _: self.guild, is_owner=AsyncMock(return_value=False))
        self.cog = Vote(self.bot)
        self.cog.clock = lambda: 200.0

    async def test_parallel_ballots_and_sqlite_roundtrip(self) -> None:
        poll = VotePollRecord(100, 123, channel_id=201, message_id=301, options=parse_vote_options("A\nB"), created_at=100)
        await self.repo.create_vote_poll(poll)
        await asyncio.gather(*(self.cog.mutate_ballot(100, poll.poll_id, user, user % 2) for user in range(1, 31)))
        saved = await self.repo.get_vote_poll(100, poll.poll_id)
        self.assertEqual(len(saved.votes), 30)
        self.assertEqual(count_votes(saved), [15, 15])
        self.assertTrue(saved.render_pending)
        await asyncio.gather(self.cog.mutate_ballot(100, poll.poll_id, 1, 1), self.cog.mutate_ballot(100, poll.poll_id, 1, 1))
        saved = await self.repo.get_vote_poll(100, poll.poll_id)
        self.assertEqual(saved.votes["1"], [1])

    async def test_auto_expiry_and_message_edit(self) -> None:
        poll = VotePollRecord(100, 456, channel_id=201, message_id=301, options=parse_vote_options("A\nB"), end_at=150, created_at=100)
        poll.votes = {"1": [0], "2": [1]}
        await self.repo.create_vote_poll(poll)
        await self.cog.process_due()
        closed = await self.repo.get_vote_poll(100, poll.poll_id)
        self.assertTrue(closed.closed)
        self.assertFalse(closed.render_pending)
        view = self.message.edit.await_args.kwargs["view"]
        self.assertEqual(extract_v2_text(view).count("🏆"), 2)
        self.assertNotIn("content", self.message.edit.await_args.kwargs)
        with self.assertRaises(ValueError):
            await self.cog.mutate_ballot(100, poll.poll_id, 3, 0)

    async def test_create_posts_v2_and_persists_record(self) -> None:
        self.channel.send = AsyncMock(return_value=self.message)
        poll, sent = await self.cog.create_poll(self.guild, 1234, 201, None, 60, False, True, None, "Câu hỏi", "", parse_vote_options("A\nB"))
        self.assertEqual(sent.id, 301)
        saved = await self.repo.get_vote_poll(100, poll.poll_id)
        self.assertEqual(saved.message_id, 301)
        self.assertTrue(saved.anonymous)
        self.assertIsInstance(self.channel.send.await_args.kwargs["view"], discord.ui.LayoutView)
        self.assertNotIn("content", self.channel.send.await_args.kwargs)

    async def test_create_modal_rejects_nonowner(self) -> None:
        modal = VoteCreateModal(self.cog, 55, 201, None, None, False, False, None)
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = self.guild
        interaction.user = MagicMock(spec=discord.Member, id=55)
        with patch("bot.ui.vote_v2.notice", AsyncMock()) as notify:
            await modal.on_submit(interaction)
        self.assertIn("chủ server", notify.await_args.args[1])

    async def test_layout_privacy_and_persistent_patterns(self) -> None:
        options = parse_vote_options("\n".join(f"Lựa chọn {index}" for index in range(10)))
        poll = VotePollRecord(100, 777, question="Câu hỏi", options=options, anonymous=True)
        poll.votes = {"914831312295165982": [0]}
        view = poll_card(poll, self.guild)
        payload = str(view.to_components())
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertIsNone(view.timeout)
        self.assertLessEqual(view.total_children_count, 40)
        self.assertNotIn("914831312295165982", payload)
        self.assertIsNotNone(VoteOptionButton.__discord_ui_compiled_template__.fullmatch(f"moonys:vote:opt:{poll.poll_id}:9"))
        self.assertIsNotNone(VoteVotersButton.__discord_ui_compiled_template__.fullmatch(f"moonys:vote:voters:{poll.poll_id}"))
        self.assertIsNotNone(VoteEndButton.__discord_ui_compiled_template__.fullmatch(f"moonys:vote:end:{poll.poll_id}"))

    async def test_anonymous_list_denied_even_to_owner(self) -> None:
        poll = VotePollRecord(100, 333, channel_id=201, message_id=301, options=parse_vote_options("A\nB"), anonymous=True)
        poll.votes = {"1234": [0]}
        await self.repo.create_vote_poll(poll)
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = self.guild
        interaction.response.defer = AsyncMock()
        interaction.guild_id, interaction.channel_id = 100, 201
        interaction.message = self.message
        interaction.user = MagicMock(spec=discord.Member, id=1234)
        interaction.response.is_done.return_value = True
        interaction.followup.send = AsyncMock()
        await self.cog.show_voters(interaction, poll.poll_id)
        message_view = interaction.followup.send.await_args.kwargs["view"]
        self.assertIn("ẩn danh", extract_v2_text(message_view))


if __name__ == "__main__":
    unittest.main()
