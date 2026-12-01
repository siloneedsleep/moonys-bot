from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.owner import Owner
from bot.config import Settings
from bot.main import Moonys
from bot.services.gemini_service import GeminiError
from bot.ui.gemini_keys_v2 import GeminiKeysPanelView
from bot.ui.v2_factory import extract_v2_text
from bot.utils.discord_io import RankDenied
from bot.utils.gemini_pool import (
    DAILY_RPD_COOLDOWN_SECONDS,
    STANDARD_COOLDOWN_SECONDS,
    GeminiAPIStatusError,
    GeminiKeyPool,
    mask_gemini_key,
    parse_gemini_keys_entries,
)


class _DummyClient:
    def __init__(self, key: str) -> None:
        self.key = key


class GeminiKeyPoolTests(unittest.IsolatedAsyncioTestCase):
    def test_key_file_parsing_comments_blanks_and_env_dedup(self) -> None:
        raw_k1 = "AIzaSyKeyAlpha000000000000000001111"
        raw_k2 = "AIzaSyKeyBravo000000000000000002222"
        raw_k3 = "AIzaSyKeyDelta000000000000000003333"

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "gemini_keys.txt"
            key_file.write_text(
                "\n"
                "# Bình luận đầu tệp\n"
                f"  {raw_k1}  \n"
                "\n"
                f"{raw_k2}   # khóa phụ số 2\n"
                f"{raw_k1}\n",
                encoding="utf-8",
            )
            # Duplicate env key is deduplicated while preserving file order
            entries_dup = parse_gemini_keys_entries(key_file, env_api_key=raw_k2)
            self.assertEqual(entries_dup, [(3, raw_k1), (5, raw_k2)])

            # Distinct env key is appended at the end with source_line=None
            entries_merged = parse_gemini_keys_entries(key_file, env_api_key=raw_k3)
            self.assertEqual(
                entries_merged,
                [(3, raw_k1), (5, raw_k2), (None, raw_k3)],
            )

        self.assertEqual(mask_gemini_key(raw_k1), "AIzaSy...1111")
        self.assertNotIn(raw_k1, mask_gemini_key(raw_k1))

    async def test_round_robin_order_across_multiple_keys(self) -> None:
        keys = [
            "AIzaSyKeyOne00000000000000000001001",
            "AIzaSyKeyTwo00000000000000000002002",
            "AIzaSyKeyThr00000000000000000003003",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "gemini_keys.txt"
            key_file.write_text("\n".join(keys) + "\n", encoding="utf-8")
            pool = GeminiKeyPool(
                keys_file=key_file,
                client_factory=_DummyClient,
            )

            seen_order: list[str] = []

            async def _call(client: _DummyClient, model: str) -> str:
                seen_order.append(client.key)
                return f"ok:{model}"

            for _ in range(6):
                res = await pool.execute(_call, model="gemini-2.5-flash")
                self.assertEqual(res, "ok:gemini-2.5-flash")

            self.assertEqual(seen_order, keys + keys)
            snap = await pool.snapshot()
            self.assertEqual(snap.total_keys, 3)
            self.assertEqual(snap.healthy_count, 3)
            self.assertEqual(snap.total_requests_served, 6)

    async def test_429_cooldown_rotation_daily_rpd_503_backoff_and_fallback_model(
        self,
    ) -> None:
        k1 = "AIzaSyQuotaKey000000000000000000A001"
        k2 = "AIzaSyDailyKey000000000000000000B002"
        k3 = "AIzaSyGoodKey0000000000000000000C003"
        now = 1_000.0
        slept: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            slept.append(sec)

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "gemini_keys.txt"
            key_file.write_text(f"{k1}\n{k2}\n{k3}\n", encoding="utf-8")
            pool = GeminiKeyPool(
                keys_file=key_file,
                client_factory=_DummyClient,
                clock=lambda: now,
                sleep_fn=_fake_sleep,
            )

            # 1) K1 hits standard 429 (65s), K2 hits daily RPD 429 (900s), K3 succeeds immediately
            async def _failover_call(client: _DummyClient, model: str) -> str:
                if client.key == k1:
                    raise GeminiAPIStatusError(
                        429, "Quota exceeded", status_text="RESOURCE_EXHAUSTED"
                    )
                if client.key == k2:
                    raise GeminiAPIStatusError(
                        429,
                        "GenerateRequestsPerDay quota exhausted",
                        status_text="RESOURCE_EXHAUSTED",
                    )
                return f"success:{model}:{mask_gemini_key(client.key)}"

            result = await pool.execute(_failover_call, model="gemini-2.5-flash")
            self.assertEqual(result, "success:gemini-2.5-flash:AIzaSy...C003")

            states = {st.masked_id: st for st in pool.states_snapshot()}
            self.assertAlmostEqual(
                states["AIzaSy...A001"].cooldown_until,
                now + STANDARD_COOLDOWN_SECONDS,
            )
            self.assertEqual(states["AIzaSy...A001"].rate_limit_count, 1)
            self.assertAlmostEqual(
                states["AIzaSy...B002"].cooldown_until,
                now + DAILY_RPD_COOLDOWN_SECONDS,
            )
            self.assertEqual(states["AIzaSy...B002"].rate_limit_count, 1)
            self.assertEqual(states["AIzaSy...C003"].success_count, 1)

            # 2) Transient 503 triggers 0.5s backoff; if primary model is completely 429'd,
            #    execute() cleanly falls back to fallback_model="gemini-2.5-flash-lite"!
            async def _all_primary_429_then_fallback(
                client: _DummyClient, model: str
            ) -> str:
                if model == "gemini-2.5-flash":
                    raise GeminiAPIStatusError(429, "RPM limit reached")
                if client.key == k1:
                    raise GeminiAPIStatusError(503, "Service Unavailable")
                return f"fallback_ok:{model}"

            fb_res = await pool.execute(
                _all_primary_429_then_fallback,
                model="gemini-2.5-flash",
                fallback_model="gemini-2.5-flash-lite",
            )
            self.assertEqual(fb_res, "fallback_ok:gemini-2.5-flash-lite")
            self.assertIn(0.5, slept)

            # After 66s, K1 recovers while K2 (900s daily RPD) stays cooling down
            now += 66.0
            snap = await pool.snapshot()
            self.assertEqual(snap.cooling_count, 1)
            self.assertEqual(snap.cooling_keys[0][1], "AIzaSy...B002")

    async def test_403_marks_dead_and_masks_raw_keys_everywhere(self) -> None:
        bad_key = "AIzaSyRevokedSecretKey999999999DEAD"
        good_key = "AIzaSyHealthySecretKey888888888LIVE"

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "gemini_keys.txt"
            key_file.write_text(f"{bad_key}\n{good_key}\n", encoding="utf-8")
            pool = GeminiKeyPool(
                keys_file=key_file,
                client_factory=_DummyClient,
            )

            async def _call(client: _DummyClient, _model: str) -> str:
                if client.key == bad_key:
                    raise GeminiAPIStatusError(403, "Caller does not have permission")
                return "healthy_response"

            with self.assertLogs("bot.utils.gemini_pool", level="WARNING") as captured:
                out = await pool.execute(_call, model="gemini-2.5-flash")

            self.assertEqual(out, "healthy_response")
            joined_logs = "\n".join(captured.output)
            self.assertIn("AIzaSy...DEAD", joined_logs)
            self.assertNotIn(bad_key, joined_logs)
            self.assertNotIn(good_key, joined_logs)

            snap = await pool.snapshot()
            self.assertEqual(snap.dead_count, 1)
            self.assertEqual(snap.healthy_count, 1)
            self.assertEqual(snap.dead_keys[0][0], "Dòng #1")
            self.assertEqual(snap.dead_keys[0][1], "AIzaSy...DEAD")
            self.assertNotIn(bad_key, repr(snap))

            # If all keys are dead, raises GeminiError("ask.credentials")
            async def _kill_remaining(_client: _DummyClient, _model: str) -> str:
                raise GeminiAPIStatusError(401, "API key invalid")

            with self.assertRaises(GeminiError) as err:
                await pool.execute(_kill_remaining, model="gemini-2.5-flash")
            self.assertEqual(err.exception.key, "ask.credentials")

    async def test_hot_reload_and_owner_geminikeys_v2_panel(self) -> None:
        k1 = "AIzaSyInitialKey000000000000000K111"
        k2 = "AIzaSyHotAddedKey00000000000000K222"

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "gemini_keys.txt"
            key_file.write_text(f"{k1}\n", encoding="utf-8")
            st1 = key_file.stat()

            bot = Moonys(
                Settings(
                    "offline",
                    "m!",
                    "",
                    "test",
                    Path(":memory:"),
                    None,
                    owner_id=1234,
                    gemini_keys_file=key_file,
                )
            )
            await bot.__aenter__()
            self.addAsyncCleanup(bot.__aexit__, None, None, None)
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()

            self.assertEqual(bot.gemini_pool.total_keys, 1)
            self.assertIsNotNone(bot.get_command("geminikeys"))
            self.assertIs(bot.get_command("gkeys"), bot.get_command("geminikeys"))
            self.assertIsNotNone(bot.tree.get_command("geminikeys"))

            # Append second key on host and bump mtime -> automatic hot-reload picks it up!
            key_file.write_text(f"{k1}\n{k2}\n", encoding="utf-8")
            os.utime(key_file, ns=(st1.st_atime_ns, st1.st_mtime_ns + 5_000_000_000))

            snap_auto = await bot.gemini_pool.snapshot()
            self.assertEqual(snap_auto.total_keys, 2)

            # Owner /geminikeys command & interactive buttons ([🔄 Nạp lại] & [♻️ Reset])
            owner_cog = bot.cog(Owner)
            guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
            guild.name = "Moonys HQ"
            guild.icon = None

            outsider = MagicMock(spec=discord.Member, id=55, guild=guild)
            bot.is_owner = AsyncMock(return_value=False)
            denied_ctx = MagicMock(spec=commands.Context)
            denied_ctx.bot = bot
            denied_ctx.guild = guild
            denied_ctx.author = outsider
            denied_ctx.interaction = None
            with self.assertRaises(RankDenied):
                await owner_cog.geminikeys.callback(owner_cog, denied_ctx)

            # Mark K1 dead first so we see it in the card and test [♻️ Reset trạng thái lỗi]
            bot.gemini_pool._states[k1].dead = True
            bot.gemini_pool._states[k1].last_error = "HTTP 403 Thu hồi"

            bot_owner = MagicMock(spec=discord.Member, id=1234, guild=guild)
            ok_ctx = MagicMock(spec=commands.Context)
            ok_ctx.bot = bot
            ok_ctx.guild = guild
            ok_ctx.author = bot_owner
            ok_ctx.interaction = None
            ok_ctx.send = AsyncMock()

            await owner_cog.geminikeys.callback(owner_cog, ok_ctx)
            panel = ok_ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(panel, GeminiKeysPanelView)
            text_before = extract_v2_text(panel)
            self.assertIn("AIzaSy...K111", text_before)
            self.assertIn("Dòng #1", text_before)
            self.assertNotIn(k1, text_before)
            self.assertNotIn(k2, text_before)

            inter = MagicMock(spec=discord.Interaction)
            inter.user = bot_owner
            inter.guild = guild
            inter.response.is_done.return_value = True
            inter.response.defer = AsyncMock()
            inter.edit_original_response = AsyncMock()

            await panel.handle_action(inter, "reset")
            text_after_reset = extract_v2_text(panel)
            self.assertNotIn("AIzaSy...K111", text_after_reset)
            self.assertEqual((await bot.gemini_pool.snapshot()).dead_count, 0)

            await panel.handle_action(inter, "reload")
            self.assertEqual((await bot.gemini_pool.snapshot()).total_keys, 2)
