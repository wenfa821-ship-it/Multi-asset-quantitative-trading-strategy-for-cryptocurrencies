from __future__ import annotations

import unittest
from types import SimpleNamespace

from scripts.cleanup_carry_spot_orphans import cleanup_plan
from ta.venues.ccxt_venue import CcxtVenue


class CarrySpotOrphanCleanupTests(unittest.TestCase):
    def test_missing_asset_in_a_successful_balance_read_is_zero_not_unknown(self) -> None:
        venue = object.__new__(CcxtVenue)
        venue.market_type = "spot"
        venue.ex = SimpleNamespace(
            markets={"ETC/USDT": {"base": "ETC"}},
            fetch_balance=lambda params: {"USDT": {"free": 1.0}},
        )

        self.assertEqual(venue._free_base("ETC/USDT"), 0.0)

    def test_successful_empty_position_read_is_flat_and_failure_is_unknown(self) -> None:
        venue = object.__new__(CcxtVenue)
        venue.market_type = "swap"
        venue.ex = SimpleNamespace(
            markets={"BNB/USDT:USDT": {"contractSize": 0.01}},
            fetch_positions=lambda symbols: [],
        )
        self.assertEqual(venue.position_qty("BNB/USDT:USDT"), 0.0)

        def fail(symbols):
            raise RuntimeError("position read failed")

        venue.ex.fetch_positions = fail
        self.assertIsNone(venue.position_qty("BNB/USDT:USDT"))

    def test_only_exact_audited_orphans_with_a_flat_hedge_are_ready(self) -> None:
        expected = {"ETC/USDT": 10.0, "SHIB/USDT": 20.0}
        ready, problems = cleanup_plan(
            {"ETC/USDT": 10.0, "SHIB/USDT": 20.0},
            {},
            set(),
            expected,
        )

        self.assertEqual(ready, [("ETC/USDT", 10.0), ("SHIB/USDT", 20.0)])
        self.assertEqual(problems, [])

    def test_changed_balance_or_live_hedge_is_refused(self) -> None:
        expected = {"ETC/USDT": 10.0, "SHIB/USDT": 20.0}
        ready, problems = cleanup_plan(
            {"ETC/USDT": 11.0, "SHIB/USDT": 20.0},
            {"SHIB/USDT:USDT": -1.0},
            set(),
            expected,
        )

        self.assertEqual(ready, [])
        self.assertEqual(len(problems), 2)

    def test_partial_fill_residual_below_the_audited_ceiling_is_retryable(self) -> None:
        expected = {"ETC/USDT": 10.0}
        ready, problems = cleanup_plan(
            {"ETC/USDT": 7.5},
            {},
            set(),
            expected,
        )

        self.assertEqual(ready, [("ETC/USDT", 7.5)])
        self.assertEqual(problems, [])

    def test_already_clean_symbol_does_not_block_another_symbol(self) -> None:
        expected = {"ETC/USDT": 10.0, "SHIB/USDT": 20.0}
        ready, problems = cleanup_plan(
            {"ETC/USDT": 0.0, "SHIB/USDT": 20.0},
            {},
            set(),
            expected,
        )

        self.assertEqual(ready, [("SHIB/USDT", 20.0)])
        self.assertEqual(problems, [])

    def test_unreadable_balance_and_open_order_are_refused(self) -> None:
        expected = {"ETC/USDT": 10.0, "SHIB/USDT": 20.0}
        ready, problems = cleanup_plan(
            {"ETC/USDT": None, "SHIB/USDT": 20.0},
            {},
            {"SHIB/USDT"},
            expected,
        )

        self.assertEqual(ready, [])
        self.assertEqual(len(problems), 2)

    def test_operator_override_allows_only_an_explicit_perp_dust_budget(self) -> None:
        expected = {"ETC/USDT": 379.314916}
        ready, problems = cleanup_plan(
            {"ETC/USDT": 379.314916},
            {"ETC/USDT:USDT": -0.001},
            set(),
            expected,
            max_perp_contracts=0.001,
        )

        self.assertEqual(ready, [("ETC/USDT", 379.314916)])
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
