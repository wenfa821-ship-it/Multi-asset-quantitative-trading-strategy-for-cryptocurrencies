from __future__ import annotations

import unittest

from scripts.restore_carry_hedge import hedge_plan


class RestoreCarryHedgeTests(unittest.TestCase):
    def test_missing_short_uses_the_full_spot_balance(self) -> None:
        needed, problems = hedge_plan(783.16626, 0.0, has_open_order=False)

        self.assertAlmostEqual(needed or 0.0, 783.16626)
        self.assertEqual(problems, [])

    def test_partial_short_only_adds_the_missing_amount(self) -> None:
        needed, problems = hedge_plan(783.16626, -500.0, has_open_order=False)

        self.assertAlmostEqual(needed or 0.0, 283.16626)
        self.assertEqual(problems, [])

    def test_custom_symbol_uses_its_explicit_ceiling(self) -> None:
        needed, problems = hedge_plan(
            4348.5514,
            -3389.0,
            has_open_order=False,
            ceiling=4360.1664,
            symbol="ETHFI/USDT",
        )

        self.assertAlmostEqual(needed or 0.0, 959.5514)
        self.assertEqual(problems, [])

    def test_overhedged_or_open_order_is_refused(self) -> None:
        needed, problems = hedge_plan(783.16626, -800.0, has_open_order=True)

        self.assertIsNone(needed)
        self.assertEqual(len(problems), 2)

    def test_unreadable_position_or_oversized_spot_is_refused(self) -> None:
        needed, problems = hedge_plan(900.0, None, has_open_order=False)

        self.assertIsNone(needed)
        self.assertEqual(len(problems), 2)


if __name__ == "__main__":
    unittest.main()
