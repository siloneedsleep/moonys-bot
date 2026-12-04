from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from bot.config import DEFAULT_GEMINI_MODEL, Settings
from bot.main import Moonys
from bot.services.gemini_service import GeminiError, generate
from bot.ui.v2_factory import extract_v2_text


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    async def call_api(self, responses, model="gemini-2.5-flash"):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        calls = []
        for status, body in responses:
            response = MagicMock(status=status)
            response.json = AsyncMock(return_value=body)
            request = MagicMock()
            request.__aenter__ = AsyncMock(return_value=response)
            request.__aexit__ = AsyncMock(return_value=False)
            calls.append(request)
        client.post.side_effect = calls
        with patch(
            "bot.services.gemini_service.aiohttp.ClientSession", return_value=client
        ):
            result = await generate("private-secret", model, "xin chào", [])
        return result, client

    async def test_legacy_404_uses_current_model_and_shows_actual_model(self):
        body = {"candidates": [{"content": {"parts": [{"text": "Xin chào!"}]}}]}
        answer, client = await self.call_api([(404, {}), (200, body)])
        self.assertEqual(answer, "Xin chào!")
        self.assertEqual(answer.model, DEFAULT_GEMINI_MODEL)
        self.assertIn(DEFAULT_GEMINI_MODEL, client.post.call_args_list[-1].args[0])
        self.assertNotIn("private-secret", client.post.call_args_list[-1].args[0])

    async def test_api_errors_blocked_and_empty_responses(self):
        cases = [
            (
                400,
                {"error": {"details": [{"reason": "API_KEY_INVALID"}]}},
                "ask.credentials",
            ),
            (400, {"error": {}}, "ask.bad_request"),
            (403, {}, "ask.credentials"),
            (404, {}, "ask.model_unavailable"),
            (200, {"promptFeedback": {"blockReason": "SAFETY"}}, "ask.blocked"),
            (
                200,
                {"candidates": [{"finishReason": "MAX_TOKENS"}]},
                "ask.empty_response",
            ),
            (200, {"candidates": [{"finishReason": "SAFETY"}]}, "ask.blocked"),
        ]
        for status, body, expected in cases:
            with (
                self.subTest(status=status, expected=expected),
                self.assertRaises(GeminiError) as error,
            ):
                await self.call_api([(status, body)], model="configured-model")
            self.assertEqual(error.exception.key, expected)

    async def test_command_alias_prefix_reply_and_busy(self):
        bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                gemini_api_key="key",
            )
        )
        await bot.__aenter__()
        self.addAsyncCleanup(bot.__aexit__, None, None, None)
        with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
            await bot.setup_hook()
        command = bot.get_command("ask")
        self.assertIsNotNone(command)
        self.assertEqual(command.extras["category"], "UTILITY")
        self.assertLessEqual(len(bot.tree.get_commands()), 100)
        self.assertEqual(bot.get_command("ask").name, "ask")
        ctx = MagicMock(spec=commands.Context)
        ctx.bot, ctx.command = bot, command
        ctx.guild = MagicMock(spec=discord.Guild, id=1)
        ctx.channel = MagicMock(id=2)
        ctx.author = MagicMock(id=3)
        ctx.interaction = None
        ctx.message = MagicMock(spec=discord.Message)
        ctx.message.attachments = []
        ctx.message.reference = None
        ctx.view = StringView("xin chào Moonys")
        await command._parse_arguments(ctx)
        self.assertEqual(ctx.kwargs["question"], "xin chào Moonys")
        self.assertIsNone(ctx.args[-1])
        ctx.typing = AsyncMock()
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=123))
        cog = bot.get_cog("Ask")
        with patch(
            "bot.cogs.ask.generate", AsyncMock(return_value="Chào bạn!")
        ) as call:
            await command.callback(cog, ctx, question="xin chào")
            self.assertIn(
                "Chào bạn!", extract_v2_text(ctx.send.await_args.kwargs["view"])
            )
            cog.last.clear()
            ctx.message.reference = MagicMock(message_id=123)
            await command.callback(cog, ctx, question="tiếp theo")
            self.assertEqual(call.await_args.args[-1], [("xin chào", "Chào bạn!")])
            await command.callback(cog, ctx, question="quá nhanh")
            self.assertEqual(call.await_count, 2)

    async def test_missing_key(self):
        with self.assertRaises(GeminiError) as error:
            await generate(None, "model", "hello", [])
        self.assertEqual(error.exception.key, "ask.missing")

    async def test_normal_clamped(self):
        response = MagicMock(status=200)
        response.json = AsyncMock(
            return_value={
                "candidates": [{"content": {"parts": [{"text": "a" * 4000}]}}]
            }
        )
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock()
        request = MagicMock()
        request.__aenter__ = AsyncMock(return_value=response)
        request.__aexit__ = AsyncMock()
        client.post.return_value = request
        with patch(
            "bot.services.gemini_service.aiohttp.ClientSession", return_value=client
        ):
            result = await generate("secret", "model", "q" * 4000, [("x", "y")] * 5)
        self.assertEqual(len(result), 2600)
        payload = client.post.call_args.kwargs["json"]
        self.assertEqual(len(payload["contents"]), 7)
        self.assertEqual(len(payload["contents"][-1]["parts"][0]["text"]), 2000)
        self.assertNotIn("secret", client.post.call_args.args[0])

    async def test_rate_limit_and_timeout(self):
        for value, expected in ((429, "ask.quota"), (TimeoutError(), "ask.timeout")):
            client = MagicMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            request = MagicMock()
            request.__aenter__ = AsyncMock(
                side_effect=value if isinstance(value, Exception) else None,
                return_value=MagicMock(status=value),
            )
            request.__aexit__ = AsyncMock(return_value=False)
            client.post.return_value = request
            with (
                patch(
                    "bot.services.gemini_service.aiohttp.ClientSession",
                    return_value=client,
                ),
                self.assertRaises(GeminiError) as error,
            ):
                await generate("secret", "model", "q", [])
            self.assertEqual(error.exception.key, expected)


if __name__ == "__main__":
    unittest.main()
