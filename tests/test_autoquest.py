from __future__ import annotations

import hashlib
import json
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.autoquest import (
    AutoQuest,
    AutoQuestKeyView,
    AutoQuestResetDeviceButton,
    AutoQuestRotateKeyButton,
)
from bot.cogs.help import can_view_command, discover_commands
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import MongoRepository
from bot.database.models import (
    AUTOQUEST_KEY_RE,
    AUTOQUEST_PRICE_PER_MONTH,
    AutoQuestAccess,
    UserEconomy,
    format_autoquest_iso_utc,
    generate_autoquest_license_key,
    hash_autoquest_key,
    parse_autoquest_iso_utc,
)
from bot.main import Moonys
from bot.ui.v2_factory import extract_v2_text
from bot.utils.debt_guard import DebtLockedError, enforce_debt_command_lock
from bot.utils.discord_io import RankDenied

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")
PLAINTEXT_KEY_RE = re.compile(r"MNQ-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}")


class _FakeAutoQuestMotorCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    @staticmethod
    def _matches(doc: dict[str, Any], filt: dict[str, Any]) -> bool:
        for key, cond in filt.items():
            if key == "$or":
                if not any(_FakeAutoQuestMotorCollection._matches(doc, sub) for sub in cond):
                    return False
                continue
            val = doc.get(key)
            if isinstance(cond, dict):
                if "$in" in cond and val not in cond["$in"]:
                    return False
                if "$type" in cond and cond["$type"] == "string" and not isinstance(val, str):
                    return False
            else:
                if val != cond:
                    return False
        return True

    async def find_one(self, filt: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if self._matches(doc, filt):
                return dict(doc)
        return None

    async def delete_many(self, filt: dict[str, Any]) -> None:
        self.docs = [doc for doc in self.docs if not self._matches(doc, filt)]

    async def update_one(
        self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False
    ) -> None:
        for idx, doc in enumerate(self.docs):
            if self._matches(doc, filt):
                updated = dict(doc)
                updated.update(update.get("$set", {}))
                self.docs[idx] = updated
                return
        if upsert:
            created = dict(filt)
            created.update(update.get("$set", {}))
            self.docs.append(created)


def _assert_v2_only(tc: unittest.TestCase, kwargs: dict[str, Any]) -> str:
    tc.assertIn("view", kwargs)
    tc.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
    tc.assertNotIn("content", kwargs)
    tc.assertNotIn("embed", kwargs)
    tc.assertNotIn("embeds", kwargs)
    return extract_v2_text(kwargs["view"])


class AutoQuestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot_owner_id = 914_831_312_295_165_982
        self.guild_owner_id = 777_888_999_000_111
        self.admin_id = 555_444_333_222_111
        self.alice_id = 111_222_333_444_555
        self.bob_id = 222_333_444_555_666

        settings = Settings(
            "offline",
            "m!",
            "",
            "moonys",
            Path(":memory:"),
            None,
            owner_id=self.bot_owner_id,
        )
        self.bot = Moonys(settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(
            side_effect=lambda u: getattr(u, "id", None) == self.bot_owner_id
        )

        self.cog = self.bot.cog(AutoQuest)
        self.now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
        self.cog._now_utc = lambda: self.now  # type: ignore[method-assign]

        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = ALLOWED_GUILD_ID
        self.guild.name = "Moonys Official"
        self.guild.owner_id = self.guild_owner_id

        self.channel = MagicMock(spec=discord.TextChannel, id=901, guild=self.guild)
        self.channel.send = AsyncMock()

        self.alice = self._make_member(self.alice_id, "Alice")
        self.bob = self._make_member(self.bob_id, "Bob")
        self.admin = self._make_member(self.admin_id, "Admin", is_admin=True)
        self.guild_owner = self._make_member(self.guild_owner_id, "GuildOwner")
        self.bot_owner = self._make_member(self.bot_owner_id, "BotOwner")

    def _make_member(
        self, uid: int, name: str, *, is_admin: bool = False
    ) -> MagicMock:
        member = MagicMock(spec=discord.Member, id=uid, bot=False)
        member.display_name = name
        member.mention = f"<@{uid}>"
        member.guild = self.guild
        member.roles = []
        member.guild_permissions = (
            discord.Permissions(administrator=True)
            if is_admin
            else discord.Permissions.none()
        )
        member.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        return member

    def _make_ctx(self, author: MagicMock, *, slash: bool = False) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        sent_msg = MagicMock(spec=discord.Message, edit=AsyncMock())
        ctx.send = AsyncMock(return_value=sent_msg)
        if slash:
            inter = MagicMock(spec=discord.Interaction)
            inter.client = self.bot
            inter.guild = self.guild
            inter.channel = self.channel
            inter.user = author
            inter.response.is_done.return_value = False
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            ctx.interaction = inter
        else:
            ctx.interaction = None
        return ctx

    @staticmethod
    def _make_interaction(user: MagicMock) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = user
        inter.response.is_done.return_value = False
        inter.response.edit_message = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_buyauto_atomic_purchase_stacking_debt_and_infinite(self) -> None:
        self.assertEqual(AUTOQUEST_PRICE_PER_MONTH, 10_000_000)

        # Insufficient wallet rejected without creating record
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=self.alice.id, wallet=9_999_999)
        )
        ins_ctx = self._make_ctx(self.alice, slash=True)
        await self.cog.buyauto.callback(self.cog, ins_ctx, months=1)
        ins_text = _assert_v2_only(self, ins_ctx.send.await_args.kwargs)
        self.assertTrue(ins_ctx.send.await_args.kwargs["ephemeral"])
        self.assertIn("10,000,000", ins_text)
        self.assertIsNone(
            await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        )

        # Invalid months rejected
        bad_ctx = self._make_ctx(self.alice, slash=True)
        await self.cog.buyauto.callback(self.cog, bad_ctx, months=13)
        _assert_v2_only(self, bad_ctx.send.await_args.kwargs)
        bad_ctx_zero = self._make_ctx(self.alice, slash=True)
        await self.cog.buyauto.callback(self.cog, bad_ctx_zero, months=0)
        _assert_v2_only(self, bad_ctx_zero.send.await_args.kwargs)

        # Debt guard rejects wallet < 0 both in middleware and directly in callback
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=self.alice.id, wallet=-5_000)
        )
        debt_inter = self._make_interaction(self.alice)
        debt_inter.client = self.bot
        debt_inter.guild = self.guild
        debt_inter.command = self.bot.tree.get_command("buyauto")
        with self.assertRaises(DebtLockedError):
            await enforce_debt_command_lock(debt_inter)

        debt_ctx = self._make_ctx(self.alice, slash=True)
        with self.assertRaises(DebtLockedError):
            await self.cog.buyauto.callback(self.cog, debt_ctx, months=1)
        _assert_v2_only(self, debt_ctx.send.await_args.kwargs)

        # Fresh 1-month purchase (10,000,000 MC -> +30 days)
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=self.alice.id, wallet=50_000_000)
        )
        buy1_ctx = self._make_ctx(self.alice, slash=True)
        await self.cog.buyauto.callback(self.cog, buy1_ctx, months=1)
        buy1_text = _assert_v2_only(self, buy1_ctx.send.await_args.kwargs)
        self.assertTrue(buy1_ctx.send.await_args.kwargs["ephemeral"])
        key_match = PLAINTEXT_KEY_RE.search(buy1_text)
        self.assertIsNotNone(key_match)
        assert key_match is not None
        first_key = key_match.group(0)
        self.assertRegex(first_key, AUTOQUEST_KEY_RE)

        eco_after_1 = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(eco_after_1.wallet, 40_000_000)
        rec1 = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert rec1 is not None
        self.assertEqual(rec1.status, "active")
        self.assertEqual(
            rec1.license_key_hash,
            hashlib.sha256(first_key.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(rec1.license_key_prefix, "-".join(first_key.split("-")[:2]))
        self.assertEqual(rec1.total_months_bought, 1)
        exp1 = parse_autoquest_iso_utc(rec1.expires_at)
        assert exp1 is not None
        self.assertEqual(exp1, self.now + timedelta(days=30))

        # Bind a device to confirm renewal keeps both key AND device_id
        rec1.device_id = "device-uuid-1234"
        await self.bot.db.upsert_autoquest_access(self.guild.id, self.alice.id, rec1)

        # Multi-month stacking renewal (+3 months = 30,000,000 MC -> +90 days = 120 days total)
        buy3_ctx = self._make_ctx(self.alice, slash=True)
        await self.cog.buyauto.callback(self.cog, buy3_ctx, months=3)
        buy3_text = _assert_v2_only(self, buy3_ctx.send.await_args.kwargs)
        self.assertIsNone(PLAINTEXT_KEY_RE.search(buy3_text))
        eco_after_2 = await self.bot.db.get(UserEconomy, self.guild.id, self.alice.id)
        self.assertEqual(eco_after_2.wallet, 10_000_000)
        rec2 = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert rec2 is not None
        self.assertEqual(rec2.license_key_hash, rec1.license_key_hash)
        self.assertEqual(rec2.license_key_prefix, rec1.license_key_prefix)
        self.assertEqual(rec2.device_id, "device-uuid-1234")
        self.assertEqual(rec2.total_months_bought, 4)
        self.assertEqual(parse_autoquest_iso_utc(rec2.expires_at), exp1 + timedelta(days=90))

        # Infinite balance account pays 0
        await self.bot.db.save(
            UserEconomy(
                guild_id=self.guild.id,
                id=self.bot_owner.id,
                wallet=500,
                infinite_balance=True,
            )
        )
        inf_ctx = self._make_ctx(self.bot_owner, slash=True)
        await self.cog.buyauto.callback(self.cog, inf_ctx, months=1)
        _assert_v2_only(self, inf_ctx.send.await_args.kwargs)
        owner_eco = await self.bot.db.get(UserEconomy, self.guild.id, self.bot_owner.id)
        self.assertEqual(owner_eco.wallet, 500)
        self.assertIsNotNone(
            await self.bot.db.get_autoquest_access(self.guild.id, self.bot_owner.id)
        )

    async def test_key_rotation_after_expiry_or_revocation_and_permanent_skip_charge(
        self,
    ) -> None:
        # Expired record -> fresh key & cleared device_id on re-purchase
        old_key, old_hash, old_prefix = generate_autoquest_license_key()
        await self.bot.db.upsert_autoquest_access(
            self.guild.id,
            self.bob.id,
            AutoQuestAccess(
                guild_id=self.guild.id,
                user_id=self.bob.id,
                status="active",
                license_key_hash=old_hash,
                license_key_prefix=old_prefix,
                expires_at=format_autoquest_iso_utc(self.now - timedelta(hours=1)),
                device_id="stale-device",
                total_months_bought=1,
            ),
        )
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=self.bob.id, wallet=25_000_000)
        )
        ctx_exp = self._make_ctx(self.bob, slash=True)
        await self.cog.buyauto.callback(self.cog, ctx_exp, months=1)
        txt_exp = _assert_v2_only(self, ctx_exp.send.await_args.kwargs)
        new_match = PLAINTEXT_KEY_RE.search(txt_exp)
        self.assertIsNotNone(new_match)
        assert new_match is not None
        self.assertNotEqual(new_match.group(0), old_key)
        after_exp = await self.bot.db.get_autoquest_access(self.guild.id, self.bob.id)
        assert after_exp is not None
        self.assertIsNone(after_exp.device_id)
        self.assertNotEqual(after_exp.license_key_hash, old_hash)

        # Revoked record -> fresh key on re-purchase
        await self.bot.db.revoke_autoquest_access(self.guild.id, self.bob.id)
        revoked = await self.bot.db.get_autoquest_access(self.guild.id, self.bob.id)
        assert revoked is not None
        self.assertEqual(revoked.status, "revoked")
        self.assertEqual(revoked.license_key_hash, "")
        ctx_rev = self._make_ctx(self.bob, slash=True)
        await self.cog.buyauto.callback(self.cog, ctx_rev, months=1)
        txt_rev = _assert_v2_only(self, ctx_rev.send.await_args.kwargs)
        rev_match = PLAINTEXT_KEY_RE.search(txt_rev)
        self.assertIsNotNone(rev_match)
        assert rev_match is not None
        self.assertNotEqual(rev_match.group(0), new_match.group(0))

        # Permanent access -> NOT charged MoonCoin
        perm_ctx = self._make_ctx(self.guild_owner, slash=True)
        await self.cog.addauto.callback(self.cog, perm_ctx, self.bob, days=0)
        bal_before = (
            await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)
        ).wallet
        no_charge_ctx = self._make_ctx(self.bob, slash=True)
        await self.cog.buyauto.callback(self.cog, no_charge_ctx, months=2)
        _assert_v2_only(self, no_charge_ctx.send.await_args.kwargs)
        bal_after = (
            await self.bot.db.get(UserEconomy, self.guild.id, self.bob.id)
        ).wallet
        self.assertEqual(bal_after, bal_before)

    async def test_addauto_and_removeauto_owner_only_and_permanent_grant(self) -> None:
        # Regular member and non-owner Admin denied
        for denied in (self.alice, self.admin):
            with self.assertRaises(RankDenied):
                await self.cog.addauto.callback(
                    self.cog, self._make_ctx(denied, slash=True), self.bob, days=30
                )
            with self.assertRaises(RankDenied):
                await self.cog.removeauto.callback(
                    self.cog, self._make_ctx(denied, slash=True), self.bob
                )

        # Guild Owner grants 30 days (slash shows owner key ephemerally & DMs member)
        g_ctx = self._make_ctx(self.guild_owner, slash=True)
        await self.cog.addauto.callback(self.cog, g_ctx, self.bob, days=30)
        owner_text = _assert_v2_only(self, g_ctx.send.await_args.kwargs)
        self.assertTrue(g_ctx.send.await_args.kwargs["ephemeral"])
        key_match = PLAINTEXT_KEY_RE.search(owner_text)
        self.assertIsNotNone(key_match)
        assert key_match is not None
        dm_text = _assert_v2_only(self, self.bob.send.await_args.kwargs)
        self.assertIn(key_match.group(0), dm_text)

        # Prefix addauto (+30 stacked) keeps existing key & NEVER leaks key in channel
        p_ctx = self._make_ctx(self.bot_owner, slash=False)
        await self.cog.addauto.callback(self.cog, p_ctx, self.bob, days=30)
        pub_text = _assert_v2_only(self, p_ctx.send.await_args.kwargs)
        self.assertIsNone(PLAINTEXT_KEY_RE.search(pub_text))
        rec_stacked = await self.bot.db.get_autoquest_access(self.guild.id, self.bob.id)
        assert rec_stacked is not None
        self.assertEqual(
            parse_autoquest_iso_utc(rec_stacked.expires_at),
            self.now + timedelta(days=60),
        )
        self.assertEqual(
            rec_stacked.license_key_hash, hash_autoquest_key(key_match.group(0))
        )

        # Grant days=0 -> permanent (expires_at is None)
        perm_ctx = self._make_ctx(self.bot_owner, slash=False)
        await self.cog.addauto.callback(self.cog, perm_ctx, self.bob, days=0)
        perm_text = _assert_v2_only(self, perm_ctx.send.await_args.kwargs)
        self.assertIsNone(PLAINTEXT_KEY_RE.search(perm_text))
        rec_perm = await self.bot.db.get_autoquest_access(self.guild.id, self.bob.id)
        assert rec_perm is not None
        self.assertIsNone(rec_perm.expires_at)

        # Revoke immediately
        rem_ctx = self._make_ctx(self.guild_owner, slash=True)
        await self.cog.removeauto.callback(self.cog, rem_ctx, self.bob)
        _assert_v2_only(self, rem_ctx.send.await_args.kwargs)
        rec_rev = await self.bot.db.get_autoquest_access(self.guild.id, self.bob.id)
        assert rec_rev is not None
        self.assertEqual(rec_rev.status, "revoked")
        self.assertIsNone(rec_rev.device_id)
        self.assertEqual(rec_rev.license_key_hash, "")

    async def test_autokey_self_service_buttons_and_12h_cooldowns(self) -> None:
        orig_key, orig_hash, orig_prefix = generate_autoquest_license_key()
        await self.bot.db.upsert_autoquest_access(
            self.guild.id,
            self.alice.id,
            AutoQuestAccess(
                guild_id=self.guild.id,
                user_id=self.alice.id,
                status="active",
                license_key_hash=orig_hash,
                license_key_prefix=orig_prefix,
                expires_at=format_autoquest_iso_utc(self.now + timedelta(days=30)),
                device_id="pc-alpha",
            ),
        )

        # Prefix autokey shows ONLY masked prefix, never plaintext key
        p_ctx = self._make_ctx(self.alice, slash=False)
        await self.cog.autokey.callback(self.cog, p_ctx)
        panel_text = _assert_v2_only(self, p_ctx.send.await_args.kwargs)
        self.assertIsNone(PLAINTEXT_KEY_RE.search(panel_text))
        self.assertIn(f"{orig_prefix}-••••-••••", panel_text)
        view = p_ctx.send.await_args.kwargs["view"]
        self.assertEqual(type(view).__name__, AutoQuestKeyView.__name__)

        # Non-author click rejected with ephemeral V2 card
        intruder_inter = self._make_interaction(self.bob)
        self.assertFalse(await view.interaction_check(intruder_inter))
        _assert_v2_only(self, intruder_inter.response.send_message.await_args.kwargs)
        self.assertTrue(
            intruder_inter.response.send_message.await_args.kwargs["ephemeral"]
        )

        def _buttons(v: AutoQuestKeyView) -> tuple[Any, Any]:
            rot = next(
                c
                for c in v.walk_children()
                if type(c).__name__ == AutoQuestRotateKeyButton.__name__
            )
            rst = next(
                c
                for c in v.walk_children()
                if type(c).__name__ == AutoQuestResetDeviceButton.__name__
            )
            return rot, rst

        # 1. Reset device succeeds and sets device_reset_at
        _, rst_btn = _buttons(view)
        rst_inter = self._make_interaction(self.alice)
        await rst_btn.callback(rst_inter)
        rst_inter.response.edit_message.assert_awaited_once()
        self.assertTrue(rst_inter.followup.send.await_args.kwargs["ephemeral"])
        after_rst = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert after_rst is not None
        self.assertIsNone(after_rst.device_id)
        self.assertIsNotNone(after_rst.device_reset_at)

        # Re-bind device and verify 12h cooldown blocks immediate second reset
        after_rst.device_id = "pc-beta"
        await self.bot.db.upsert_autoquest_access(
            self.guild.id, self.alice.id, after_rst
        )
        _, rst_btn2 = _buttons(view)
        rst_cd_inter = self._make_interaction(self.alice)
        await rst_btn2.callback(rst_cd_inter)
        cd_text = _assert_v2_only(
            self, rst_cd_inter.response.send_message.await_args.kwargs
        )
        self.assertTrue(rst_cd_inter.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIn("12", cd_text)
        still_bound = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert still_bound is not None
        self.assertEqual(still_bound.device_id, "pc-beta")

        # 2. Rotate key succeeds, clears device, sends new key ephemerally
        rot_btn, _ = _buttons(view)
        rot_inter = self._make_interaction(self.alice)
        await rot_btn.callback(rot_inter)
        rot_inter.response.edit_message.assert_awaited_once()
        rot_text = _assert_v2_only(self, rot_inter.followup.send.await_args.kwargs)
        self.assertTrue(rot_inter.followup.send.await_args.kwargs["ephemeral"])
        rot_match = PLAINTEXT_KEY_RE.search(rot_text)
        self.assertIsNotNone(rot_match)
        assert rot_match is not None
        self.assertNotEqual(rot_match.group(0), orig_key)
        after_rot = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert after_rot is not None
        self.assertIsNone(after_rot.device_id)
        self.assertEqual(
            after_rot.license_key_hash,
            hashlib.sha256(rot_match.group(0).encode("utf-8")).hexdigest(),
        )

        # Immediate second rotation blocked by 12h cooldown
        rot_btn2, _ = _buttons(view)
        rot_cd_inter = self._make_interaction(self.alice)
        await rot_btn2.callback(rot_cd_inter)
        self.assertTrue(rot_cd_inter.response.send_message.await_args.kwargs["ephemeral"])
        after_cd = await self.bot.db.get_autoquest_access(self.guild.id, self.alice.id)
        assert after_cd is not None
        self.assertEqual(after_cd.license_key_hash, after_rot.license_key_hash)

        # Advance clock past 12h -> both reset and rotate unlock
        self.now = self.now + timedelta(hours=12, seconds=1)
        rot_btn3, _ = _buttons(view)
        rot_ok_inter = self._make_interaction(self.alice)
        await rot_btn3.callback(rot_ok_inter)
        rot_ok_text = _assert_v2_only(self, rot_ok_inter.followup.send.await_args.kwargs)
        self.assertIsNotNone(PLAINTEXT_KEY_RE.search(rot_ok_text))

    async def test_prefix_zero_leakage_mongodb_parity_slash_budget_and_locales(
        self,
    ) -> None:
        # 1. Prefix mbuyauto never leaks plaintext key in public channel (sent via DM)
        await self.bot.db.save(
            UserEconomy(guild_id=self.guild.id, id=self.alice.id, wallet=20_000_000)
        )
        p_buy_ctx = self._make_ctx(self.alice, slash=False)
        await self.cog.buyauto.callback(self.cog, p_buy_ctx, months=1)
        public_txt = _assert_v2_only(self, p_buy_ctx.send.await_args.kwargs)
        self.assertIsNone(PLAINTEXT_KEY_RE.search(public_txt))
        dm_txt = _assert_v2_only(self, self.alice.send.await_args.kwargs)
        self.assertIsNotNone(PLAINTEXT_KEY_RE.search(dm_txt))

        # 2. MongoRepository CRUD + mixed string/int64 compatibility + dedupe cleanup
        fake_col = _FakeAutoQuestMotorCollection()
        mongo_repo = MongoRepository.__new__(MongoRepository)
        mongo_repo.database = {"moonys_autoquest_access": fake_col}  # type: ignore[assignment]
        mongo_repo.client = MagicMock()

        key, key_hash, key_prefix = generate_autoquest_license_key()
        fake_col.docs.append(
            {
                "guild_id": str(ALLOWED_GUILD_ID),
                "user_id": str(self.alice_id),
                "status": "active",
                "license_key_hash": key_hash,
                "license_key_prefix": key_prefix,
                "expires_at": format_autoquest_iso_utc(self.now + timedelta(days=30)),
                "device_id": "legacy-dev",
                "source": "purchase",
                "granted_by": None,
                "total_months_bought": 1,
                "device_reset_at": None,
                "key_rotated_at": None,
                "updated_at": format_autoquest_iso_utc(self.now),
            }
        )
        loaded_legacy = await mongo_repo.get_autoquest_access(
            ALLOWED_GUILD_ID, self.alice_id
        )
        assert loaded_legacy is not None
        self.assertEqual(loaded_legacy.guild_id, ALLOWED_GUILD_ID)
        self.assertEqual(loaded_legacy.user_id, self.alice_id)
        self.assertEqual(
            loaded_legacy.license_key_hash,
            hashlib.sha256(key.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(loaded_legacy.device_id, "legacy-dev")

        # Upsert replaces legacy string-typed doc with canonical int64 doc (zero duplicates)
        loaded_legacy.total_months_bought = 2
        await mongo_repo.upsert_autoquest_access(
            ALLOWED_GUILD_ID, self.alice_id, loaded_legacy
        )
        self.assertEqual(len(fake_col.docs), 1)
        self.assertIsInstance(fake_col.docs[0]["guild_id"], int)
        self.assertIsInstance(fake_col.docs[0]["user_id"], int)
        self.assertEqual(fake_col.docs[0]["total_months_bought"], 2)

        # Revoke clears key hash, prefix, and device_id
        revoked = await mongo_repo.revoke_autoquest_access(
            ALLOWED_GUILD_ID, self.alice_id
        )
        self.assertEqual(revoked.status, "revoked")
        self.assertEqual(revoked.license_key_hash, "")
        self.assertIsNone(revoked.device_id)
        self.assertEqual(revoked.total_months_bought, 2)

        # 3. Slash command cap <= 100, zero alias collisions, Help visibility, locale parity
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        for name in ("buyauto", "addauto", "removeauto", "autokey"):
            app_cmd = self.bot.tree.get_command(name)
            self.assertIsNotNone(app_cmd)
            assert app_cmd is not None
            self.assertTrue(getattr(app_cmd, "guild_only", False))

        self.assertIs(self.bot.get_command("muaauto"), self.bot.get_command("buyauto"))
        self.assertIs(self.bot.get_command("buyquest"), self.bot.get_command("buyauto"))
        self.assertIs(self.bot.get_command("grantauto"), self.bot.get_command("addauto"))
        self.assertIs(self.bot.get_command("themauto"), self.bot.get_command("addauto"))
        self.assertIs(self.bot.get_command("delauto"), self.bot.get_command("removeauto"))
        self.assertIs(self.bot.get_command("xoaauto"), self.bot.get_command("removeauto"))
        self.assertIs(self.bot.get_command("revokeauto"), self.bot.get_command("removeauto"))
        self.assertIs(self.bot.get_command("keyauto"), self.bot.get_command("autokey"))

        all_tokens = [
            tok.lower()
            for cmd in self.bot.commands
            for tok in (cmd.name, *cmd.aliases)
        ]
        self.assertEqual(len(all_tokens), len(set(all_tokens)))

        infos = discover_commands(self.bot)
        for name in ("buyauto", "autokey"):
            self.assertTrue(await can_view_command(self.bot, infos[name], self.alice))
        for owner_cmd in ("addauto", "removeauto"):
            self.assertFalse(
                await can_view_command(self.bot, infos[owner_cmd], self.alice)
            )
            self.assertTrue(
                await can_view_command(self.bot, infos[owner_cmd], self.guild_owner)
            )
            self.assertTrue(
                await can_view_command(self.bot, infos[owner_cmd], self.bot_owner)
            )

        locales_dir = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi_map = json.loads((locales_dir / "vi.json").read_text(encoding="utf-8"))
        en_map = json.loads((locales_dir / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi_map.keys()), set(en_map.keys()))
        for k, vi_val in vi_map.items():
            self.assertEqual(
                set(PLACEHOLDER_RE.findall(vi_val)),
                set(PLACEHOLDER_RE.findall(en_map[k])),
                f"Placeholder mismatch in {k}",
            )


if __name__ == "__main__":
    unittest.main()
