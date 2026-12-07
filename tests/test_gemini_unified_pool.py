from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.ask import Ask
from bot.cogs.owner import Owner
from bot.cogs.status_update import StatusUpdate
from bot.cogs.tet import Tet
from bot.cogs.update_tracker import UpdateTracker
from bot.cogs.voice_ai import VoiceAI
from bot.config import Settings
from bot.database.models import VoiceAIConfig
from bot.main import Moonys
from bot.ui.update_tracker_v2 import UpdateDraftModal, UpdatePreview
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.gemini_pool import GeminiAPIStatusError, GeminiKeyClient
from bot.utils.voice_ai_brain import analyze_voice_utterance, ask_voice_ai_text

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = REPO_ROOT / "bot"


class GeminiUnifiedPoolGuardrailTests(unittest.IsolatedAsyncioTestCase):
    def test_ast_guardrail_zero_standalone_clients_or_single_key_guards(self) -> None:
        pool_file = (BOT_DIR / "utils" / "gemini_pool.py").resolve()
        allowed_env_key_files = {
            pool_file,
            (BOT_DIR / "config.py").resolve(),
            (BOT_DIR / "main.py").resolve(),
        }

        client_violations: list[str] = []
        endpoint_violations: list[str] = []
        single_key_violations: list[str] = []

        for py_file in sorted(BOT_DIR.rglob("*.py")):
            resolved = py_file.resolve()
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)

            if "genai.Client(" in source:
                client_violations.append(f"{rel}: contains genai.Client(")

            if resolved != pool_file and "generativelanguage.googleapis.com" in source:
                endpoint_violations.append(
                    f"{rel}: direct generativelanguage.googleapis.com reference"
                )

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in {"google.genai", "google.generativeai"}:
                            client_violations.append(f"{rel}: imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod.startswith(("google.genai", "google.generativeai")):
                        client_violations.append(f"{rel}: imports from {mod}")
                elif isinstance(node, ast.Call):
                    func = node.func
                    if (
                        isinstance(func, ast.Attribute)
                        and func.attr == "Client"
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "genai"
                    ):
                        client_violations.append(f"{rel}: calls genai.Client()")
                elif (
                    isinstance(node, ast.Attribute)
                    and node.attr == "gemini_api_key"
                    and resolved not in allowed_env_key_files
                ):
                    single_key_violations.append(
                        f"{rel}:{node.lineno}: accesses .gemini_api_key"
                    )
                elif (
                    isinstance(node, ast.Constant)
                    and node.value == "GEMINI_API_KEY"
                    and resolved not in allowed_env_key_files
                ):
                    single_key_violations.append(
                        f"{rel}:{node.lineno}: reads GEMINI_API_KEY"
                    )

        self.assertEqual(client_violations, [])
        self.assertEqual(endpoint_violations, [])
        self.assertEqual(single_key_violations, [])

    async def test_all_ai_commands_succeed_from_keys_file_with_empty_env_and_429_rotate(
        self,
    ) -> None:
        key_1 = "AIzaSyUnifiedPoolKeyOne000000000K001"
        key_2 = "AIzaSyUnifiedPoolKeyTwo000000000K002"

        with tempfile.TemporaryDirectory() as tmp:
            keys_path = Path(tmp) / "gemini_keys.txt"
            keys_path.write_text(f"{key_1}\n{key_2}\n", encoding="utf-8")

            settings = Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=1234,
                gemini_api_key=None,
                gemini_keys_file=keys_path,
            )
            bot = Moonys(settings)
            await bot.__aenter__()
            self.addAsyncCleanup(bot.__aexit__, None, None, None)
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()

            self.assertIsNone(bot.settings.gemini_api_key)
            self.assertTrue(bot.gemini_pool.has_available_keys)
            self.assertEqual(bot.gemini_pool.total_keys, 2)

            pool_execute_spy = AsyncMock(wraps=bot.gemini_pool.execute)

            async def _fake_generate_content(
                client_self: GeminiKeyClient,
                model: str,
                *,
                contents: list[dict],
                system_instruction: str | None = None,
                generation_config: dict | None = None,
                timeout: float = 25.0,
            ) -> dict:
                if client_self._api_key == key_1:
                    raise GeminiAPIStatusError(
                        429,
                        "Quota exceeded for key 1",
                        status_text="RESOURCE_EXHAUSTED",
                    )

                prompt_blob = json.dumps(contents, ensure_ascii=False)
                mime_mode = (generation_config or {}).get("responseMimeType")
                if mime_mode == "application/json":
                    if "wake_detected" in json.dumps(
                        (generation_config or {}).get("responseSchema", {})
                    ):
                        payload_text = json.dumps(
                            {
                                "wake_detected": True,
                                "transcript": "Moonys ơi kiểm tra pool",
                                "intent": "chat",
                                "intent_arg": "",
                                "reply_text": "Hệ thống xoay khóa Key 2 hoạt động mượt mà.",
                            },
                            ensure_ascii=False,
                        )
                    elif "tai_loc" in prompt_blob:
                        payload_text = json.dumps(
                            {
                                "tai_loc": "Phát tài đầu xuân nhờ Key 2.",
                                "tinh_duyen": "Sum vầy ấm áp.",
                                "loi_khuyen": "Vững bước tiến lên.",
                            },
                            ensure_ascii=False,
                        )
                    elif "release_name" in prompt_blob:
                        payload_text = json.dumps(
                            {
                                "release_name": "🌙 Moonys v3.2 AI Pool",
                                "tagline": "Đồng bộ 100% lệnh AI qua GeminiKeyPool.",
                                "new_features": ["Tự động xoay vòng khi gặp lỗi 429"],
                                "improvements": ["Hỗ trợ đọc trực tiếp gemini_keys.txt"],
                                "bug_fixes": [],
                                "footer_note": "Moonys Release Engine",
                            },
                            ensure_ascii=False,
                        )
                    else:
                        payload_text = json.dumps(
                            {
                                "title": "🚀 CẬP NHẬT HỆ THỐNG POOL",
                                "subtitle": f"Model {model}",
                                "body": "• Tự động chuyển sang Key #2 khi Key #1 chạm 429.",
                                "footer": "Moonys Community",
                                "ping_placement": "bottom",
                            },
                            ensure_ascii=False,
                        )
                else:
                    has_image = any(
                        "inlineData" in part
                        for item in contents
                        for part in item.get("parts", [])
                        if isinstance(part, dict)
                    )
                    suffix = " (đã nhận ảnh đính kèm)" if has_image else ""
                    payload_text = f"Phản hồi từ Key #2 trên {model}{suffix}!"

                return {
                    "candidates": [
                        {"content": {"parts": [{"text": payload_text}]}}
                    ]
                }

            guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
            guild.name = "Moonys Server"
            guild.icon = None
            guild.roles = []
            guild.get_role.return_value = None

            channel = MagicMock(spec=discord.TextChannel, id=201)
            channel.guild = guild
            channel.mention = "<#201>"
            guild.get_channel.return_value = channel

            with (
                patch.object(
                    GeminiKeyClient, "generate_content", _fake_generate_content
                ),
                patch.object(bot.gemini_pool, "execute", pool_execute_spy),
            ):
                # 1) /ask (with image vision attachment!) rotates K1 (429) -> K2 (200)
                ask_cog = bot.cog(Ask)
                img_att = MagicMock(spec=discord.Attachment)
                img_att.content_type = "image/png"
                img_att.filename = "test.png"
                img_att.size = 16
                img_att.read = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n12345678")

                ask_ctx = MagicMock(spec=commands.Context)
                ask_ctx.bot = bot
                ask_ctx.guild = guild
                ask_ctx.channel = channel
                ask_ctx.author = MagicMock(spec=discord.Member, id=501, guild=guild)
                ask_ctx.interaction = None
                ask_ctx.typing = AsyncMock()
                ask_ctx.send = AsyncMock(
                    return_value=MagicMock(spec=discord.Message, id=801)
                )
                ask_ctx.message = MagicMock(spec=discord.Message)
                ask_ctx.message.attachments = [img_att]
                ask_ctx.message.reference = None

                await ask_cog.ask.callback(
                    ask_cog, ask_ctx, question="Trong ảnh có gì?"
                )
                ask_card_text = extract_v2_text(ask_ctx.send.await_args.kwargs["view"])
                self.assertIn("Phản hồi từ Key #2", ask_card_text)
                self.assertIn("đã nhận ảnh đính kèm", ask_card_text)
                self.assertEqual(pool_execute_spy.await_count, 1)

                # Reset cooldown on K1 so we explicitly test 429->K2 rotation on /update too!
                await bot.gemini_pool.reset_errors()

                # 2) /update (UpdateDraftModal AI changelog & version title generator)
                upd_cog = bot.cog(UpdateTracker)
                modal = UpdateDraftModal(upd_cog, 1234, 201, None, None, 60)
                modal.version._value = ""
                modal.notes._value = "- Gom toàn bộ lệnh AI qua GeminiKeyPool"
                modal.impact._value = "Không cần GEMINI_API_KEY trong .env"
                modal.when._value = ""

                upd_inter = MagicMock(spec=discord.Interaction)
                upd_inter.guild = guild
                upd_inter.guild_id = guild.id
                upd_inter.channel_id = 201
                upd_inter.user = MagicMock(spec=discord.Member, id=1234, guild=guild)
                upd_inter.response.defer = AsyncMock()
                upd_inter.followup.send = AsyncMock(
                    return_value=MagicMock(spec=discord.Message, id=802)
                )

                await modal.on_submit(upd_inter)
                preview_view = upd_inter.followup.send.await_args.kwargs["view"]
                self.assertIsInstance(preview_view, UpdatePreview)
                preview_text = extract_v2_text(preview_view)
                self.assertIn("Moonys v3.2 AI Pool", preview_text)
                self.assertIn("Tự động xoay vòng khi gặp lỗi 429", preview_text)
                self.assertEqual(pool_execute_spy.await_count, 2)
                self.assertEqual(
                    pool_execute_spy.await_args.kwargs["primary_model"],
                    bot.settings.gemini_status_model,
                )
                self.assertEqual(
                    pool_execute_spy.await_args.kwargs["fallback_model"],
                    bot.settings.voice_ai_fallback_model,
                )

                # Also verify /upstatus uses bot.gemini_pool with K1 (429) -> K2 failover
                await bot.gemini_pool.reset_errors()
                status_cog = bot.cog(StatusUpdate)
                st_msg = MagicMock(spec=discord.Message, id=803)
                st_msg.edit = AsyncMock()
                st_ctx = MagicMock(spec=commands.Context)
                st_ctx.bot = bot
                st_ctx.guild = guild
                st_ctx.channel = channel
                st_ctx.author = MagicMock(spec=discord.Member, id=1234, guild=guild)
                st_ctx.interaction = None
                st_ctx.send = AsyncMock(return_value=st_msg)
                await status_cog.upstatus.callback(
                    status_cog, st_ctx, notes="Đồng bộ GeminiKeyPool"
                )
                st_text = extract_v2_text(st_msg.edit.await_args.kwargs["view"])
                self.assertIn("CẬP NHẬT HỆ THỐNG POOL", st_text)
                self.assertEqual(pool_execute_spy.await_count, 3)

                # 3) Moonys Voice AI (both audio utterance & text askvoice) rotates K1 (429) -> K2
                await bot.gemini_pool.reset_errors()
                voice_cog = bot.cog(VoiceAI)
                self.assertIsNotNone(voice_cog)
                v_cfg = VoiceAIConfig(guild_id=guild.id)
                audio_res = await analyze_voice_utterance(
                    b"RIFF_FAKE_WAV",
                    "Silo",
                    v_cfg,
                    [],
                    model=bot.settings.voice_ai_model,
                    pool=bot.gemini_pool,
                    fallback_model=bot.settings.voice_ai_fallback_model,
                )
                self.assertTrue(audio_res.wake_detected)
                self.assertIn("Key 2", audio_res.reply_text)
                self.assertEqual(pool_execute_spy.await_count, 4)

                await bot.gemini_pool.reset_errors()
                text_res = await ask_voice_ai_text(
                    "Kiểm tra xoay khóa giọng nói",
                    "Silo",
                    v_cfg,
                    [],
                    model=bot.settings.voice_ai_model,
                    pool=bot.gemini_pool,
                    fallback_model=bot.settings.voice_ai_fallback_model,
                )
                self.assertIn("Key 2", text_res.reply_text)
                self.assertEqual(pool_execute_spy.await_count, 5)

                # 4) /gieoque AI fortune generation rotates K1 (429) -> K2
                await bot.gemini_pool.reset_errors()
                tet_cog = bot.cog(Tet)
                tai_loc, _td, _lk, is_ai = await tet_cog._generate_ai_fortune(
                    tier_key="dai_cat",
                    tier_label="ĐẠI CÁT",
                    user_name="Silo",
                    lang="vi",
                )
                self.assertTrue(is_ai)
                self.assertIn("Key 2", tai_loc)
                self.assertEqual(pool_execute_spy.await_count, 6)

            # 5) /geminikeys (mgkeys) displays pool counts & active models without leaking raw keys
            owner_cog = bot.cog(Owner)
            owner_ctx = MagicMock(spec=commands.Context)
            owner_ctx.bot = bot
            owner_ctx.guild = guild
            owner_ctx.author = MagicMock(spec=discord.Member, id=1234, guild=guild)
            owner_ctx.interaction = None
            owner_ctx.send = AsyncMock()
            await owner_cog.geminikeys.callback(owner_cog, owner_ctx)
            gkeys_text = extract_v2_text(owner_ctx.send.await_args.kwargs["view"])
            self.assertIn(bot.settings.voice_ai_model, gkeys_text)
            self.assertIn(bot.settings.voice_ai_fallback_model, gkeys_text)
            self.assertIn(bot.settings.gemini_status_model, gkeys_text)
            self.assertNotIn(key_1, gkeys_text)
            self.assertNotIn(key_2, gkeys_text)

    async def test_three_tier_model_fallback_and_zero_keys_warning_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_keys_path = Path(tmp) / "empty_gemini_keys.txt"
            empty_keys_path.write_text("", encoding="utf-8")

            bot = Moonys(
                Settings(
                    "offline",
                    "m!",
                    "",
                    "test",
                    Path(":memory:"),
                    None,
                    owner_id=1234,
                    gemini_api_key=None,
                    gemini_keys_file=empty_keys_path,
                )
            )
            await bot.__aenter__()
            self.addAsyncCleanup(bot.__aexit__, None, None, None)
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()

            self.assertFalse(bot.gemini_pool.has_available_keys)

            # Zero keys configured -> /ask replies with WARNING V2 card instructing Owner to add keys
            ask_cog = bot.cog(Ask)
            guild = MagicMock(spec=discord.Guild, id=100)
            ctx = MagicMock(spec=commands.Context)
            ctx.bot = bot
            ctx.guild = guild
            ctx.channel = MagicMock(id=201)
            ctx.author = MagicMock(id=501)
            ctx.interaction = None
            ctx.message = MagicMock(spec=discord.Message, attachments=[], reference=None)
            ctx.send = AsyncMock()

            await ask_cog.ask.callback(ctx.bot.cog(Ask), ctx, question="Xin chào?")
            sent_view = ctx.send.await_args.kwargs["view"]
            warn_text = extract_v2_text(sent_view)
            self.assertIn("gemini_keys.txt", warn_text)
            self.assertIn(".env", warn_text)
            containers = [
                c for c in sent_view.children if isinstance(c, discord.ui.Container)
            ]
            self.assertEqual(
                containers[0].accent_colour,
                int(V2Palette.WARNING),
            )

            # Hot-add a key to gemini_keys.txt and verify 3-tier model chain:
            # gemini-3.1-pro-preview (404) -> gemini-2.5-flash (429) -> gemini-2.5-flash-lite (200)
            st_before = empty_keys_path.stat()
            empty_keys_path.write_text(
                "AIzaSyHotReloadChainKey0000000009999\n", encoding="utf-8"
            )
            os.utime(
                empty_keys_path,
                ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 5_000_000_000),
            )
            self.assertTrue(bot.gemini_pool.has_available_keys)

            seen_models: list[str] = []

            async def _chain_call(_client: GeminiKeyClient, active_model: str) -> str:
                seen_models.append(active_model)
                if active_model == "gemini-3.1-pro-preview":
                    raise GeminiAPIStatusError(404, "Model preview unavailable")
                if active_model == "gemini-2.5-flash":
                    raise GeminiAPIStatusError(429, "Primary flash RPM exhausted")
                return f"ok:{active_model}"

            out = await bot.gemini_pool.execute(
                _chain_call,
                primary_model=bot.settings.gemini_status_model,
                fallback_model=bot.settings.voice_ai_fallback_model,
            )
            self.assertEqual(out, "ok:gemini-2.5-flash-lite")
            self.assertEqual(
                seen_models,
                [
                    "gemini-3.1-pro-preview",
                    "gemini-2.5-flash",
                    "gemini-2.5-flash-lite",
                ],
            )


if __name__ == "__main__":
    unittest.main()
