from __future__ import annotations

import unittest

from scripts.cleanup_carry_orphan_short import cleanup_plan


class CarryOrphanShortCleanupTests(unittest.TestCase):
    def test_exact_short_with_flat_spot_is_ready(self) -> None:
        qty, problems = cleanup_plan(-2.821403713677, 0.0, False)

        self.assertAlmostEqual(qty or 0.0, 2.821403713677)
        self.assertEqual(problems, [])

    def test_partial_remaining_short_below_ceiling_is_retryable(self) -> None:
        qty, problems = cleanup_plan(-1.5, 0.0, False)

        self.assertEqual(qty, 1.5)
        self.assertEqual(problems, [])

    def test_spot_or_open_order_refuses_cleanup(self) -> None:
        qty, problems = cleanup_plan(-2.821403713677, 1.0, True)

        self.assertIsNone(qty)
        self.assertEqual(len(problems), 2)

    def test_unreadable_position_is_not_treated_as_flat(self) -> None:
        qty, problems = cleanup_plan(None, 0.0, False)

        self.assertIsNone(qty)
        self.assertEqual(len(problems), 1)


if __name__ == "__main__":
    unittest.main()
