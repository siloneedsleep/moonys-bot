from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from bot.cogs.silo_zone import (
    SILO_SUB_DAYS_PER_MONTH,
    SILO_SUB_PRICE_PER_MONTH,
    compute_stacked_expiry,
    should_send_expiry_reminder,
)


class SiloZoneSubscriptionTests(unittest.TestCase):
    def test_price_and_stacking(self) -> None:
        self.assertEqual(SILO_SUB_PRICE_PER_MONTH, 20_000_000)
        self.assertEqual(SILO_SUB_DAYS_PER_MONTH, 30)

        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        first = compute_stacked_expiry(None, 1, now=now)
        self.assertEqual(first, now + timedelta(days=30))

        stacked = compute_stacked_expiry(first, 2, now=now + timedelta(hours=1))
        self.assertEqual(stacked, now + timedelta(days=90))

        expired = now - timedelta(days=2)
        renewed = compute_stacked_expiry(expired, 1, now=now)
        self.assertEqual(renewed, now + timedelta(days=30))

    def test_three_day_dm_reminder_deduplication(self) -> None:
        now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
        exp_2d = now + timedelta(days=2)
        exp_5d = now + timedelta(days=5)
        exp_past = now - timedelta(minutes=5)

        self.assertTrue(should_send_expiry_reminder({"expires_at": exp_2d}, now=now))
        self.assertFalse(
            should_send_expiry_reminder(
                {"expires_at": exp_2d, "reminded_for_expires_at": exp_2d},
                now=now,
            )
        )
        self.assertFalse(should_send_expiry_reminder({"expires_at": exp_5d}, now=now))
        self.assertFalse(should_send_expiry_reminder({"expires_at": exp_past}, now=now))


if __name__ == "__main__":
    unittest.main()
