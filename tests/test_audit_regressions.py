from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from bot.cogs.admin import Admin
from bot.cogs.autoresponder import AutoResponder
from bot.cogs.owner import Owner
from bot.config import Settings
from bot.database.models import AutoResponderRule


class AuditRegressionTests(unittest.TestCase):
    def test_settings_repr_hides_database_credentials(self) -> None:
        settings = Settings("token", "m!", "mongodb://user:secret@localhost/db", "db", Path("x"), None)
        self.assertNotIn("secret", repr(settings))
        self.assertNotIn("token", repr(settings))

    def test_regex_timeout_does_not_block_event_loop(self) -> None:
        cog = AutoResponder(SimpleNamespace())
        rule = AutoResponderRule("slow", 1, r"(a+)+$", match_mode="regex")
        with self.assertLogs("bot.cogs.autoresponder", level="WARNING"):
            self.assertFalse(cog._matches_rule(rule, "a" * 5000 + "!"))
        rule.trigger = r"hello\s+world"
        self.assertTrue(cog._matches_rule(rule, "Hello world"))

    def test_autoresponder_cooldown_cache_is_bounded(self) -> None:
        cog = AutoResponder(SimpleNamespace())
        cog._cooldowns = {(1, index, "rule"): float(index) for index in range(5000)}
        cog._prune_cooldowns(5000)
        self.assertLessEqual(len(cog._cooldowns), 4096)
        self.assertNotIn((1, 0, "rule"), cog._cooldowns)

    def test_owner_commands_are_not_hidden_by_discord_admin_permission(self) -> None:
        self.assertIsNone(Owner.presence.default_permissions)
        self.assertIsNone(Owner.sync.app_command.default_permissions)
        self.assertIsNone(Admin.say.default_permissions)
        self.assertTrue(Owner.presence.checks)
        self.assertTrue(Owner.sync.checks)
        self.assertTrue(Admin.say.checks)
