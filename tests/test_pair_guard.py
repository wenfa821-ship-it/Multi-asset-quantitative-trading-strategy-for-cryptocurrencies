from __future__ import annotations

import unittest
from types import SimpleNamespace

from ta.execution.pair_guard import (
    PairGuardPolicy,
    evaluate_pair_guard,
    mark_pair,
)
from ta.execution.paired import PairLegs, PairedExecutor
from ta.models import AccountState, Fill, Order, OrderRequest


class PairGuardMathTests(unittest.TestCase):
    def test_a_common_price_move_cancels_across_the_two_legs(self) -> None:
        mark = mark_pair(2.0, 100.0, 105.0, 90.0, 90.0)

        self.assertIsNotNone(mark)
        self.assertAlmostEqual(mark.spot_pnl, -20.0)
        self.assertAlmostEqual(mark.perp_pnl, 30.0)
        self.assertAlmostEqual(mark.net_pnl, 10.0)
        self.assertAlmostEqual(mark.net_bps, 500.0)

    def test_basis_blowout_is_a_pair_loss_even_when_prices_fall(self) -> None:
        mark = mark_pair(1.0, 100.0, 105.0, 90.0, 98.0)

        self.assertIsNotNone(mark)
        self.assertAlmostEqual(mark.net_pnl, -3.0)
        self.assertAlmostEqual(mark.net_bps, -300.0)

    def test_unpriceable_pair_is_never_treated_as_zero_pnl(self) -> None:
        self.assertIsNone(mark_pair(1.0, 0.0, 105.0, 90.0, 98.0))


class PairGuardDecisionTests(unittest.TestCase):
    def test_minimum_hold_blocks_every_rule(self) -> None:
        mark = mark_pair(1.0, 100.0, 105.0, 80.0, 110.0)
        policy = PairGuardPolicy(
            enabled=True,
            trail_arm_bps=100.0,
            trail_gap_bps=30.0,
            stop_loss_bps=50.0,
            min_hold_hours=24.0,
        )

        decision = evaluate_pair_guard(
            mark,
            policy,
            opened_ts_ms=1_000_000,
            now_ts_ms=1_000_000 + 3_600_000,
        )

        self.assertFalse(decision.should_close)
        self.assertEqual(decision.reason, "minimum hold not reached")

    def test_loss_guard_closes_the_whole_pair(self) -> None:
        mark = mark_pair(1.0, 100.0, 100.0, 90.0, 98.0)
        policy = PairGuardPolicy(
            enabled=True,
            trail_arm_bps=100.0,
            trail_gap_bps=30.0,
            stop_loss_bps=60.0,
            min_hold_hours=0.0,
        )

        decision = evaluate_pair_guard(
            mark,
            policy,
            opened_ts_ms=1_000_000,
            now_ts_ms=2_000_000,
        )

        self.assertTrue(decision.should_close)
        self.assertEqual(decision.action, "loss_guard")

    def test_profit_lock_trails_after_the_arm_threshold(self) -> None:
        # Current pair edge is +200 bps after a +250 bps high-water mark.
        mark = mark_pair(1.0, 100.0, 105.0, 100.0, 103.0)
        policy = PairGuardPolicy(
            enabled=True,
            trail_arm_bps=100.0,
            trail_gap_bps=30.0,
            stop_loss_bps=100.0,
            min_hold_hours=0.0,
        )

        decision = evaluate_pair_guard(
            mark,
            policy,
            opened_ts_ms=1_000_000,
            now_ts_ms=2_000_000,
            high_water_bps=250.0,
        )

        self.assertTrue(decision.should_close)
        self.assertEqual(decision.action, "trailing_profit_lock")
        self.assertEqual(decision.high_water_bps, 250.0)

    def test_optional_hard_take_profit_is_independent_of_trailing(self) -> None:
        mark = mark_pair(1.0, 100.0, 110.0, 100.0, 100.0)
        policy = PairGuardPolicy(
            enabled=True,
            trail_arm_bps=0.0,
            trail_gap_bps=0.0,
            stop_loss_bps=100.0,
            take_profit_bps=800.0,
            min_hold_hours=0.0,
        )

        decision = evaluate_pair_guard(
            mark,
            policy,
            opened_ts_ms=1_000_000,
            now_ts_ms=2_000_000,
        )

        self.assertTrue(decision.should_close)
        self.assertEqual(decision.action, "hard_take_profit")


class PairGuardStateTests(unittest.TestCase):
    def test_async_fill_price_is_kept_for_pair_entry(self) -> None:
        class AsyncSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self._orders: dict[str, Order] = {}

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                order = Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="open",
                )
                self._orders[request.client_order_id] = order
                return order

            def sync(self, symbols):
                out = []
                for order in self._orders.values():
                    if order.filled_qty:
                        continue
                    order.filled_qty = order.qty
                    order.status = "filled"
                    out.append(
                        Fill(
                            client_order_id=order.client_order_id,
                            symbol=order.symbol,
                            side=order.side,
                            qty=order.qty,
                            price=12.5,
                        )
                    )
                return out

        spot, perp = AsyncSink(), AsyncSink()
        pair = PairedExecutor(spot, perp, stamp=lambda: 1_800_000).open_pair("SOL/USDT", 2.0)

        self.assertAlmostEqual(pair.spot_entry, 12.5)
        self.assertAlmostEqual(pair.perp_entry, 12.5)
        self.assertEqual(pair.opened_ts, 1_800_000)

    def test_close_uses_the_venue_spot_balance_not_a_stale_entry_fill(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=1.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(spot.requests[-1].qty, 10.0)
        self.assertEqual(spot.balance, 0.0)

    def test_close_compares_contract_fills_to_a_base_quantity(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 100.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(
                    position_qty=lambda symbol: -100.0,
                    ex=SimpleNamespace(
                        markets={
                            "SOL/USDT:USDT": {"info": {"ctVal": "10"}},
                        }
                    ),
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                # The venue converts 100 base units to 10 contracts on submit and
                # reports the fill in contracts.
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=10.0,
                    status="filled",
                    filled_qty=10.0,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=100.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                100.0,
                status="filled",
                filled_qty=100.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            contract_ct_val=10.0,
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(perp.requests[-1].qty, 100.0)
        self.assertEqual(spot.requests[-1].qty, 100.0)
        self.assertEqual(spot.balance, 0.0)

    def test_close_uses_lot_size_not_the_whole_contract_value(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 5.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.position = 5.0
                self.venue = SimpleNamespace(
                    position_qty=lambda symbol: -self.position,
                    ex=SimpleNamespace(
                        markets={
                            "NEAR/USDT:USDT": {
                                "info": {"ctVal": "10", "lotSz": "0.1"},
                            }
                        }
                    ),
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.position -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty / 10.0,
                    status="filled",
                    filled_qty=request.qty / 10.0,
                    avg_price=2.0,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="NEAR/USDT",
            base_qty=5.0,
            spot_order=Order(
                "PAIR1Os",
                "NEAR/USDT",
                "buy",
                5.0,
                status="filled",
                filled_qty=5.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "NEAR/USDT:USDT",
                "sell",
                0.5,
                status="filled",
                filled_qty=0.5,
            ),
            contract_ct_val=10.0,
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(spot.requests[-1].qty, 5.0)
        self.assertEqual(perp.requests[-1].qty, 5.0)
        self.assertAlmostEqual(spot.balance, 0.0)

    def test_terminal_dust_probe_is_non_mutating_and_uses_live_limits(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.submitted = False
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: 0.06,
                    min_qty=lambda symbol: 0.1,
                )

            def submit(self, request: OrderRequest) -> Order:
                self.submitted = True
                raise AssertionError("dust probe must be read-only")

        class PerpSink:
            def __init__(self) -> None:
                self.submitted = False
                self.venue = SimpleNamespace(position_qty=lambda symbol: -0.06)

            def submit(self, request: OrderRequest) -> Order:
                self.submitted = True
                raise AssertionError("dust probe must be read-only")

        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="AUCTION/USDT",
            base_qty=0.06,
            spot_order=Order(
                "PAIR1Os",
                "AUCTION/USDT",
                "buy",
                0.06,
                status="filled",
                filled_qty=0.06,
            ),
            perp_order=Order(
                "PAIR1Op",
                "AUCTION/USDT:USDT",
                "sell",
                0.06,
                status="filled",
                filled_qty=0.06,
            ),
            contract_ct_val=0.1,
        )
        spot, perp = SpotSink(), PerpSink()

        self.assertTrue(PairedExecutor(spot, perp).is_terminal_dust(pair))
        self.assertFalse(spot.submitted)
        self.assertFalse(perp.submitted)

    def test_close_settles_a_pair_when_both_legs_are_below_one_lot(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(_free_base=lambda symbol: 0.05)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("sub-lot pair must settle without an order")

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(position_qty=lambda symbol: -0.04)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("sub-lot pair must settle without an order")

        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="AUCTION/USDT",
            base_qty=0.05,
            spot_order=Order(
                "PAIR1Os",
                "AUCTION/USDT",
                "buy",
                0.05,
                status="filled",
                filled_qty=0.05,
            ),
            perp_order=Order(
                "PAIR1Op",
                "AUCTION/USDT:USDT",
                "sell",
                0.04,
                status="filled",
                filled_qty=0.04,
            ),
            contract_ct_val=0.1,
        )
        spot, perp = SpotSink(), PerpSink()
        executor = PairedExecutor(spot, perp)

        executor.close_pair(pair)

        self.assertTrue(executor.last_close_was_dust)
        self.assertEqual(spot.requests, [])
        self.assertEqual(perp.requests, [])

    def test_close_settles_a_pair_below_the_spot_order_minimum(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: 0.06,
                    min_qty=lambda symbol: 0.1,
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("sub-minimum spot leg must settle as dust")

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(position_qty=lambda symbol: -0.06)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("sub-minimum pair must settle as dust")

        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="AUCTION/USDT",
            base_qty=0.06,
            spot_order=Order(
                "PAIR1Os",
                "AUCTION/USDT",
                "buy",
                0.06,
                status="filled",
                filled_qty=0.06,
            ),
            perp_order=Order(
                "PAIR1Op",
                "AUCTION/USDT:USDT",
                "sell",
                0.06,
                status="filled",
                filled_qty=0.06,
            ),
            contract_ct_val=0.1,
        )
        spot, perp = SpotSink(), PerpSink()
        executor = PairedExecutor(spot, perp)

        executor.close_pair(pair)

        self.assertTrue(executor.last_close_was_dust)
        self.assertEqual(spot.requests, [])
        self.assertEqual(perp.requests, [])

    def test_close_retains_pair_when_spot_only_partially_fills(self) -> None:
        from ta.execution.paired import PairExecutionError

        class PartialSpot:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= 2.0
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="open",
                    filled_qty=2.0,
                    avg_price=2.0,
                )

            def sync(self, symbols):
                return []

        class PerpSink:
            def submit(self, request: OrderRequest) -> Order:
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        spot = PartialSpot()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )
        executor = PairedExecutor(spot, PerpSink())
        executor.fill_timeout_seconds = 0.01

        with self.assertRaisesRegex(PairExecutionError, "did not reach a terminal state"):
            executor.close_pair(pair)
        self.assertEqual(spot.balance, 8.0)

    def test_close_can_finish_spot_after_the_short_is_already_flat(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 3.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        class FlatPerp:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(account_snapshot=lambda: {"positions": {}})

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("already-flat perp must not be submitted again")

        spot, perp = SpotSink(), FlatPerp()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=3.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                3.0,
                status="filled",
                filled_qty=0.1,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                3.0,
                status="filled",
                filled_qty=3.0,
            ),
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(len(perp.requests), 0)
        self.assertEqual(spot.requests[-1].qty, 3.0)
        self.assertAlmostEqual(spot.balance, 0.0)

    def test_close_refuses_mismatched_live_legs_before_sending_an_order(self) -> None:
        from ta.execution.paired import PairExecutionError

        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(_free_base=lambda symbol: 10.0)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("mismatched legs must not be traded")

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(account_snapshot=lambda: {"positions": {"SOL/USDT:USDT": -5.0}})

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("mismatched legs must not be traded")

        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        with self.assertRaisesRegex(PairExecutionError, "leg size mismatch"):
            PairedExecutor(SpotSink(), PerpSink()).close_pair(pair)

    def test_direct_position_probe_wins_over_an_empty_account_snapshot(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(
                    # The aggregate account view can silently omit positions after
                    # a transient fetch failure. The direct probe must win.
                    account_snapshot=lambda: {"positions": {}},
                    position_qty=lambda symbol: -10.0,
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(perp.requests[-1].side, "buy")
        self.assertEqual(perp.requests[-1].qty, 10.0)
        self.assertEqual(spot.requests[-1].qty, 10.0)

    def test_position_probe_failure_falls_back_to_the_audited_pair_size(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(position_qty=lambda symbol: None)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(perp.requests[-1].qty, 10.0)
        self.assertEqual(spot.balance, 0.0)

    def test_direct_position_failure_falls_back_to_account_snapshot(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(_free_base=lambda symbol: self.balance)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(
                    position_qty=lambda symbol: None,
                    account_snapshot=lambda: {"positions": {"SOL/USDT:USDT": -10.0}},
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(perp.requests[-1].qty, 10.0)
        self.assertEqual(spot.balance, 0.0)

    def test_close_refuses_to_remove_the_hedge_when_spot_depth_is_too_thin(self) -> None:
        from ta.execution.paired import PairExecutionError

        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: 10.0,
                    entry_impact_bps=lambda symbol, qty, side: 900.0,
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("thin spot exit must be refused before any order")

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                raise AssertionError("hedge must remain intact when spot cannot exit")

        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )
        executor = PairedExecutor(SpotSink(), PerpSink())

        with self.assertRaisesRegex(PairExecutionError, "impact 900.0 bps"):
            executor.close_pair(pair)

    def test_close_reduces_both_legs_in_safe_stages_when_full_depth_is_too_thin(self) -> None:
        class SpotSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: self.balance,
                    max_exit_order=lambda symbol, qty, side, max_impact_bps: (
                        min(4.0, float(qty)),
                        40.0,
                        1.99,
                    ),
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.position = 10.0
                self.venue = SimpleNamespace(position_qty=lambda symbol: -self.position)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                if request.side == "buy":
                    self.position -= request.qty
                else:
                    self.position += request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        spot, perp = SpotSink(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )
        executor = PairedExecutor(spot, perp)
        executor.close_stage_delay_seconds = 0.0

        spot_total, perp_total = executor.close_pair(pair)

        self.assertEqual([request.qty for request in spot.requests], [4.0, 4.0, 2.0])
        self.assertTrue(all(request.type == "limit" and request.ioc for request in spot.requests))
        self.assertTrue(all(request.price == 1.99 for request in spot.requests))
        self.assertEqual([request.qty for request in perp.requests], [4.0, 4.0, 2.0])
        self.assertAlmostEqual(spot.balance, 0.0)
        self.assertAlmostEqual(perp.position, 0.0)
        self.assertAlmostEqual(spot_total.filled_qty, 10.0)
        self.assertAlmostEqual(perp_total.filled_qty, 10.0)

    def test_partial_spot_stage_rehedges_the_unsold_shortfall(self) -> None:
        from ta.execution.paired import PairExecutionError
        from ta.models import Fill

        class PartialSpot:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self._orders: dict[str, Order] = {}
                self.synced = False
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: self.balance,
                    entry_impact_bps=lambda symbol, qty, side: (
                        40.0 if qty <= 4.0 + 1e-9 else 900.0
                    ),
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                self.balance -= 2.0
                order = Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="open",
                    filled_qty=0.0,
                )
                self._orders[request.client_order_id] = order
                return order

            def sync(self, symbols):
                if self.synced:
                    return []
                self.synced = True
                return [
                    Fill(
                        client_order_id=self.requests[-1].client_order_id,
                        symbol=self.requests[-1].symbol,
                        side="sell",
                        qty=2.0,
                        price=2.0,
                    )
                ]

            def order_state(self, client_order_id: str, symbol: str):
                return "canceled", 2.0

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.position = 10.0
                self.venue = SimpleNamespace(position_qty=lambda symbol: -self.position)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                if request.side == "buy":
                    self.position -= request.qty
                else:
                    self.position += request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        spot, perp = PartialSpot(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )
        executor = PairedExecutor(spot, perp)
        executor.fill_timeout_seconds = 0.01
        executor.close_stage_delay_seconds = 0.0

        with self.assertRaisesRegex(PairExecutionError, "re-hedged 2"):
            executor.close_pair(pair)

        self.assertEqual(spot.requests[0].qty, 4.0)
        self.assertEqual(perp.requests[0].qty, 4.0)
        self.assertEqual(perp.requests[1].side, "sell")
        self.assertEqual(perp.requests[1].qty, 2.0)
        self.assertAlmostEqual(spot.balance, 8.0)
        self.assertAlmostEqual(perp.position, 8.0)

    def test_rejected_spot_stage_rehedges_without_waiting_for_an_order_state(self) -> None:
        from ta.execution.paired import PairExecutionError

        class RejectedSpot:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.balance = 10.0
                self.venue = SimpleNamespace(
                    _free_base=lambda symbol: self.balance,
                    max_exit_order=lambda symbol, qty, side, max_impact_bps: (
                        min(4.0, float(qty)),
                        40.0,
                        1.99,
                    ),
                )

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="rejected",
                    filled_qty=0.0,
                    reason="IOC price outside venue limit",
                )

        class PerpSink:
            def __init__(self) -> None:
                self.requests: list[OrderRequest] = []
                self.position = 10.0
                self.venue = SimpleNamespace(position_qty=lambda symbol: -self.position)

            def submit(self, request: OrderRequest) -> Order:
                self.requests.append(request)
                if request.side == "buy":
                    self.position -= request.qty
                else:
                    self.position += request.qty
                return Order(
                    client_order_id=request.client_order_id,
                    symbol=request.symbol,
                    side=request.side,
                    qty=request.qty,
                    status="filled",
                    filled_qty=request.qty,
                    avg_price=2.0,
                )

        spot, perp = RejectedSpot(), PerpSink()
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=10.0,
            spot_order=Order(
                "PAIR1Os",
                "SOL/USDT",
                "buy",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
            perp_order=Order(
                "PAIR1Op",
                "SOL/USDT:USDT",
                "sell",
                10.0,
                status="filled",
                filled_qty=10.0,
            ),
        )

        with self.assertRaisesRegex(PairExecutionError, "re-hedged 4"):
            PairedExecutor(spot, perp).close_pair(pair)

        self.assertEqual(perp.requests[0].side, "buy")
        self.assertEqual(perp.requests[1].side, "sell")
        self.assertEqual(perp.requests[1].qty, 4.0)
        self.assertAlmostEqual(spot.balance, 10.0)
        self.assertAlmostEqual(perp.position, 10.0)

    def test_legacy_pair_entries_are_recovered_from_ledger_fills(self) -> None:
        from ta.runner import TradingRunner

        runner = TradingRunner.__new__(TradingRunner)
        runner.ledger = SimpleNamespace(
            events=[
                {
                    "kind": "fill",
                    "client_order_id": "PAIR1Os",
                    "qty": "2",
                    "price": "100",
                    "ts": 1000,
                },
                {
                    "kind": "fill",
                    "client_order_id": "PAIR1Op",
                    "qty": "2",
                    "price": "103",
                    "ts": 1001,
                },
                {
                    "kind": "fill",
                    "client_order_id": "PAIR1Os",
                    "qty": "1",
                    "price": "106",
                    "ts": 999,
                },
            ]
        )

        recovered = runner._recover_carry_pair_entries("PAIR1O", "SOL/USDT")

        self.assertAlmostEqual(recovered["spot_entry"], 102.0)
        self.assertAlmostEqual(recovered["perp_entry"], 103.0)
        self.assertEqual(recovered["opened_ts"], 999)


class PairGuardRunnerTests(unittest.TestCase):
    def test_runner_closes_only_when_pair_policy_fires(self) -> None:
        from ta.monitoring import Metrics
        from ta.runner import TradingRunner

        runner = TradingRunner.__new__(TradingRunner)
        runner.config = SimpleNamespace(
            strategy=lambda name: SimpleNamespace(
                params={
                    "pair_guard_enabled": True,
                    "pair_guard_trail_arm_bps": 100.0,
                    "pair_guard_trail_gap_bps": 30.0,
                    "pair_guard_stop_loss_bps": 100.0,
                    "pair_guard_take_profit_bps": 0.0,
                    "pair_guard_min_hold_hours": 24.0,
                }
            )
        )
        runner.hedge_venue = SimpleNamespace(refresh_marks=lambda symbols: {"SOL/USDT:USDT": 103.0})
        runner.metrics = Metrics()
        runner.log = SimpleNamespace(warning=lambda *args, **kwargs: None)
        runner.ledger = SimpleNamespace(record_risk=lambda *args, **kwargs: None)
        runner._alert = lambda *args, **kwargs: None
        runner._save_carry_pairs = lambda: None
        runner._now_ms = lambda: 26 * 3_600_000
        closed: list[tuple[str, str]] = []
        runner._close_carry_pair = lambda symbol, pair, tag="carry-exit": (
            closed.append((symbol, tag)) or True
        )
        pair = PairLegs(
            pair_id="PAIR1O",
            symbol="SOL/USDT",
            base_qty=1.0,
            spot_order=Order(
                "s",
                "SOL/USDT",
                "buy",
                1.0,
                status="filled",
                filled_qty=1.0,
                avg_price=100.0,
            ),
            perp_order=Order(
                "p",
                "SOL/USDT:USDT",
                "sell",
                1.0,
                status="filled",
                filled_qty=1.0,
                avg_price=105.0,
            ),
            spot_entry=100.0,
            perp_entry=105.0,
            opened_ts=1_000,
            guard_high_water_bps=250.0,
        )
        runner._carry_pairs = {"SOL/USDT": pair}
        runner._carry_cooldowns = SimpleNamespace(
            active_until=lambda symbol, now: 0,
            record_loss_guard=lambda symbol, now: now + 2 * 3_600_000,
        )
        account = AccountState(venue="paper", cash=10_000.0, equity=10_000.0)

        runner._check_carry_pair_guard(account, {"SOL/USDT": 100.0})

        self.assertEqual(closed, [("SOL/USDT", "carry-trailing_profit_lock")])

    def test_loss_guard_exit_records_cooldown_metadata(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from ta.execution.carry_cooldown import (
            LOSS_GUARD_COOLDOWN_MS,
            CarryGuardCooldownStore,
        )
        from ta.monitoring import Metrics
        from ta.runner import TradingRunner

        with TemporaryDirectory() as tmp:
            now = 26 * 3_600_000
            runner = TradingRunner.__new__(TradingRunner)
            runner.config = SimpleNamespace(
                strategy=lambda name: SimpleNamespace(
                    params={
                        "pair_guard_enabled": True,
                        "pair_guard_trail_arm_bps": 0.0,
                        "pair_guard_trail_gap_bps": 0.0,
                        "pair_guard_stop_loss_bps": 100.0,
                        "pair_guard_take_profit_bps": 0.0,
                        "pair_guard_min_hold_hours": 0.0,
                    }
                )
            )
            runner.hedge_venue = SimpleNamespace(
                refresh_marks=lambda symbols: {"SOL/USDT:USDT": 98.0}
            )
            runner.metrics = Metrics()
            runner.log = SimpleNamespace(warning=lambda *args, **kwargs: None)
            risks: list[tuple[tuple, dict]] = []
            runner.ledger = SimpleNamespace(
                record_risk=lambda *args, **kwargs: risks.append((args, kwargs))
            )
            runner._alert = lambda *args, **kwargs: None
            runner._save_carry_pairs = lambda: None
            runner._now_ms = lambda: now
            runner._carry_cooldowns = CarryGuardCooldownStore(
                Path(tmp) / "loss_guard_cooldowns.json"
            )
            runner._close_carry_pair = lambda symbol, pair, tag="carry-exit": True
            runner._carry_pairs = {
                "SOL/USDT": PairLegs(
                    pair_id="PAIR1O",
                    symbol="SOL/USDT",
                    base_qty=1.0,
                    spot_order=Order(
                        "s", "SOL/USDT", "buy", 1.0, status="filled",
                        filled_qty=1.0, avg_price=100.0,
                    ),
                    perp_order=Order(
                        "p", "SOL/USDT:USDT", "sell", 1.0, status="filled",
                        filled_qty=1.0, avg_price=105.0,
                    ),
                    spot_entry=100.0,
                    perp_entry=105.0,
                    opened_ts=1_000,
                )
            }
            account = AccountState(venue="paper", cash=10_000.0, equity=10_000.0)

            runner._check_carry_pair_guard(account, {"SOL/USDT": 90.0})

        self.assertEqual(risks[0][1]["cooldown_until_ts"], now + LOSS_GUARD_COOLDOWN_MS)
        self.assertEqual(
            runner._carry_cooldowns.active_until("SOL/USDT", now),
            now + LOSS_GUARD_COOLDOWN_MS,
        )

    def test_loss_guard_records_a_two_hour_persistent_cooldown(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from ta.execution.carry_cooldown import (
            LOSS_GUARD_COOLDOWN_MS,
            CarryGuardCooldownStore,
        )

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "loss_guard_cooldowns.json"
            now = 1_800_000
            store = CarryGuardCooldownStore(path)

            until = store.record_loss_guard("COMP/USDT", now)

            self.assertEqual(until, now + LOSS_GUARD_COOLDOWN_MS)
            self.assertEqual(store.remaining_ms("COMP/USDT", now), 2 * 60 * 60 * 1000)
            self.assertEqual(store.active_until("COMP/USDT", until), 0)

            restored = CarryGuardCooldownStore(path)
            restored.load(now + 1)
            self.assertEqual(
                restored.remaining_ms("COMP/USDT", now + 1),
                LOSS_GUARD_COOLDOWN_MS - 1,
            )

    def test_active_loss_guard_cooldown_blocks_carry_reentry(self) -> None:
        from ta.models import Signal
        from ta.monitoring import Metrics
        from ta.runner import TradingRunner

        runner = TradingRunner.__new__(TradingRunner)
        now = 1_800_000
        runner._now_ms = lambda: now
        runner.hedge_oms = SimpleNamespace()
        runner.metrics = Metrics()
        logged: list[str] = []
        runner.log = SimpleNamespace(
            warning=lambda message, **kwargs: logged.append(message)
        )
        runner._carry_pairs = {}
        runner._carry_cooldowns = SimpleNamespace(
            active_until=lambda symbol, ts: now + 60_000
        )
        strategy = SimpleNamespace(
            timeframe="15m",
            name="carry_funding",
            param=lambda name, default: default,
        )
        view = SimpleNamespace(bars=lambda timeframe: [SimpleNamespace(close=100.0)])
        signal = Signal(
            symbol="COMP/USDT",
            side="buy",
            reason="test carry re-entry",
            tag="carry",
            stop_price=90.0,
        )
        account = AccountState(venue="paper", cash=10_000.0, equity=10_000.0)

        entered = runner._handle_signal(
            strategy,
            signal,
            account,
            {"COMP/USDT": 100.0},
            view,
        )

        self.assertFalse(entered)
        self.assertEqual(runner.metrics.counters["ta_carry_cooldown_blocked_total"], 1)
        self.assertEqual(logged, ["carry entry blocked by loss-guard cooldown"])


class CarryGuardResidueCleanupTests(unittest.TestCase):
    def test_cleanup_requires_both_sides_before_acting(self) -> None:
        from scripts.cleanup_carry_guard_residue import cleanup_plan

        ready, problems, already_clean = cleanup_plan(
            [
                {"symbol": "CRV/USDT:USDT", "side": "long", "contracts": 13_357},
                {"symbol": "CRV/USDT:USDT", "side": "short", "contracts": 22_003},
                {"symbol": "GRAM/USDT:USDT", "side": "long", "contracts": 1_805},
            ],
            {"CRV/USDT:USDT": 13_357, "GRAM/USDT:USDT": 1_805},
        )

        self.assertEqual(ready, [("CRV/USDT:USDT", 13_357.0)])
        self.assertEqual(len(problems), 1)
        self.assertIn("GRAM/USDT:USDT", problems[0])
        self.assertEqual(already_clean, [])

    def test_missing_long_is_already_clean_and_preserves_the_short(self) -> None:
        from scripts.cleanup_carry_guard_residue import cleanup_plan

        ready, problems, already_clean = cleanup_plan(
            [{"symbol": "ETC/USDT:USDT", "side": "short", "contracts": 32.126}],
            {"ETC/USDT:USDT": 29.887},
        )

        self.assertEqual(ready, [])
        self.assertEqual(problems, [])
        self.assertEqual(already_clean, ["ETC/USDT:USDT"])

    def test_cleanup_refuses_an_unexpected_size_mismatch(self) -> None:
        from scripts.cleanup_carry_guard_residue import cleanup_plan

        ready, problems, already_clean = cleanup_plan(
            [{"symbol": "BAND/USDT:USDT", "side": "long", "contracts": 1_300}],
            {"BAND/USDT:USDT": 1_385},
        )

        self.assertEqual(ready, [])
        self.assertIn("expected >= 1385", problems[0])
        self.assertEqual(already_clean, [])


if __name__ == "__main__":
    unittest.main()
