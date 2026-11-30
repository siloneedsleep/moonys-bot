from __future__ import annotations

import unittest

from bot.cogs.economy import parse_bet_amount
from bot.database.models import BotSettings, UserEconomy


class BetParsingTests(unittest.TestCase):
    def test_integers(self):
        self.assertEqual(parse_bet_amount("100", 1000), 100)

    def test_k_suffix(self):
        self.assertEqual(parse_bet_amount("5k", 10000), 5000)

    def test_m_suffix(self):
        self.assertEqual(parse_bet_amount("200k", 300000), 200000)

    def test_all_max_half(self):
        self.assertEqual(parse_bet_amount("all", 500), 500)
        self.assertEqual(parse_bet_amount("max", 500), 500)
        self.assertEqual(parse_bet_amount("half", 500), 250)

    def test_min_bet(self):
        with self.assertRaises(ValueError):
            parse_bet_amount("10", 1000)

    def test_all_caps_at_wallet_or_round_limit(self):
        for token in ("all", "max", " ALL "):
            for wallet, expected in ((50, 50), (120000, 120000), (250000, 250000), (1000000, 250000)):
                self.assertEqual(parse_bet_amount(token, wallet), expected)
            for wallet in (0, 49):
                with self.assertRaises(ValueError):
                    parse_bet_amount(token, wallet, bank=1000000)
            with self.assertRaises(ValueError):
                parse_bet_amount(token, 1000000, bank_bet=True)

    def test_max_bet(self):
        with self.assertRaises(ValueError):
            parse_bet_amount("300000", 1000000)

    def test_bank_bet_rejection(self):
        with self.assertRaises(ValueError):
            parse_bet_amount("100", 1000, bank_bet=True)

    def test_insufficient(self):
        with self.assertRaises(ValueError):
            parse_bet_amount("2000", 1000)


class ModelTests(unittest.TestCase):
    def test_no_negative(self):
        u = UserEconomy(1, 1, balance=-5, wallet=-5, bank=-1, xp=-1, level=0, work_xp=-1, work_level=0, daily_streak=-1, luck_points=-1, streak=-1)
        self.assertGreaterEqual(u.balance, 0)
        self.assertGreaterEqual(u.wallet, 0)
        self.assertGreaterEqual(u.bank, 0)
        self.assertGreaterEqual(u.xp, 0)
        self.assertGreaterEqual(u.level, 1)
        self.assertGreaterEqual(u.work_xp, 0)
        self.assertGreaterEqual(u.work_level, 1)
        self.assertGreaterEqual(u.daily_streak, 0)
        self.assertGreaterEqual(u.luck_points, 0)
        self.assertGreaterEqual(u.streak, 0)

    def test_level_formula(self):
        from bot.services.progression import gain

        u = UserEconomy(1, 1)
        gain(u, 400)
        self.assertEqual((u.level, u.xp), (3, 25))

    def test_bot_settings(self):
        s = BotSettings(0, bot_admin_ids=[1, 1, 2])
        self.assertEqual(s.bot_admin_ids, [1, 2])


class LocaleParityTests(unittest.TestCase):
    def test_keys_parity(self):
        import json
        import os
        base = os.path.join(os.path.dirname(__file__), "..", "bot", "locales")
        with open(os.path.join(base, "vi.json"), encoding="utf-8") as f:
            vi = json.load(f)
        with open(os.path.join(base, "en.json"), encoding="utf-8") as f:
            en = json.load(f)
        self.assertEqual(set(vi.keys()), set(en.keys()))


if __name__ == "__main__":
    unittest.main()
