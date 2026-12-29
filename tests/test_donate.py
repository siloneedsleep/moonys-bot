from __future__ import annotations

import unittest

from bot.cogs.donate import (
    DONATE_CODE_PREFIX,
    build_sepay_qr_url,
    compute_donate_mooncoin_bonus,
    format_vnd,
    generate_donate_code,
    parse_vnd_amount,
    resolve_thank_channel_ids,
)
from bot.utils.discord_io import Problem


class TestDonateHelpers(unittest.TestCase):
    def test_generate_donate_code_format(self) -> None:
        code = generate_donate_code()
        self.assertTrue(code.startswith(DONATE_CODE_PREFIX))
        self.assertEqual(len(code), len(DONATE_CODE_PREFIX) + 6)
        self.assertTrue(code.isalnum())
        self.assertEqual(code, code.upper())

    def test_parse_vnd_amount_variants(self) -> None:
        self.assertIsNone(parse_vnd_amount(None))
        self.assertIsNone(parse_vnd_amount("   "))
        self.assertEqual(parse_vnd_amount("50k"), 50_000)
        self.assertEqual(parse_vnd_amount("100K"), 100_000)
        self.assertEqual(parse_vnd_amount("50.000"), 50_000)
        self.assertEqual(parse_vnd_amount("50,000đ"), 50_000)
        self.assertEqual(parse_vnd_amount("1.5m"), 1_500_000)
        self.assertEqual(parse_vnd_amount("2tr"), 2_000_000)
        with self.assertRaises(Problem):
            parse_vnd_amount("500")
        with self.assertRaises(Problem):
            parse_vnd_amount("abc")

    def test_format_vnd(self) -> None:
        self.assertEqual(format_vnd(50_000), "50.000đ")
        self.assertEqual(format_vnd(1_250_000), "1.250.000đ")

    def test_build_sepay_qr_url(self) -> None:
        url = build_sepay_qr_url(
            bank_code="MB",
            account_number="0123456789",
            code="MDNT7K4P2A",
            amount=50_000,
        )
        self.assertTrue(url.startswith("https://qr.sepay.vn/img?"))
        self.assertIn("acc=0123456789", url)
        self.assertIn("bank=MB", url)
        self.assertIn("des=MDNT7K4P2A", url)
        self.assertIn("amount=50000", url)

        url_no_amount = build_sepay_qr_url(
            bank_code="VCB",
            account_number="999999",
            code="MDNT2A9X4Q",
            amount=None,
        )
        self.assertNotIn("amount=", url_no_amount)

    def test_compute_donate_mooncoin_bonus(self) -> None:
        self.assertEqual(compute_donate_mooncoin_bonus(0), 0)
        self.assertEqual(compute_donate_mooncoin_bonus(49_999), 0)
        self.assertEqual(compute_donate_mooncoin_bonus(50_000), 5_000_000)
        self.assertEqual(compute_donate_mooncoin_bonus(55_000), 5_000_000)
        self.assertEqual(compute_donate_mooncoin_bonus(60_000), 6_000_000)
        self.assertEqual(compute_donate_mooncoin_bonus(100_000), 10_000_000)
        self.assertEqual(compute_donate_mooncoin_bonus(250_000), 25_000_000)

    def test_resolve_thank_channel_ids_deduplicates(self) -> None:
        self.assertEqual(
            resolve_thank_channel_ids(111, 1587496222694973510),
            [111, 1587496222694973510],
        )
        self.assertEqual(
            resolve_thank_channel_ids(1587496222694973510, 1587496222694973510),
            [1587496222694973510],
        )
        self.assertEqual(
            resolve_thank_channel_ids(0, 1587496222694973510),
            [1587496222694973510],
        )


if __name__ == "__main__":
    unittest.main()
