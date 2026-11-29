from __future__ import annotations

import unittest

from bot.cogs.audit_logs import destination, log_text
from bot.database.models import AuditLogConfig


class AuditLogTests(unittest.TestCase):
    def test_category_route_and_fallback(self) -> None:
        cfg = AuditLogConfig(1, master_log_channel_id=1, message_log_channel_id=2)
        self.assertEqual(destination(cfg, "message"), 2)
        for category in ("member", "voice", "server"):
            self.assertEqual(destination(cfg, category), 1)
        self.assertIsNone(destination(cfg, "other"))

    def test_text_is_bounded_and_mentions_are_escaped(self) -> None:
        self.assertNotIn("@everyone", log_text("@everyone"))
        self.assertLessEqual(len(log_text("a" * 2000)), 1000)
