from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from bot.database.models import BotSettings
from bot.utils.checks import is_owner_equivalent


class _Db:
    def __init__(self, settings: BotSettings) -> None:
        self.settings = settings

    async def get(self, model: Any, key: int) -> BotSettings:
        return self.settings


class OwnerDeputyTests(unittest.IsolatedAsyncioTestCase):
    def _bot(self, settings: BotSettings) -> Any:
        return SimpleNamespace(db=_Db(settings), settings=None, owner_id=1, owner_ids=())

    async def test_deputy_has_owner_access(self) -> None:
        bot = self._bot(BotSettings(0, deputy_owner_ids=[77]))
        self.assertTrue(await is_owner_equivalent(bot, None, 77))
        self.assertFalse(await is_owner_equivalent(bot, None, 78))

    async def test_resign_strips_everyone(self) -> None:
        bot = self._bot(BotSettings(0, deputy_owner_ids=[77], owners_resigned=True))
        self.assertFalse(await is_owner_equivalent(bot, None, 77))
        self.assertFalse(await is_owner_equivalent(bot, None, 1))

    async def test_restore_returns_access(self) -> None:
        bot = self._bot(BotSettings(0, deputy_owner_ids=[77]))
        self.assertTrue(await is_owner_equivalent(bot, None, 1))


if __name__ == "__main__":
    unittest.main()
