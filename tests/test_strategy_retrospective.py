from __future__ import annotations

from scripts.strategy_retrospective import analyse


def test_strategy_attribution_uses_the_entry_order_tag() -> None:
    rows = [
        {
            "ts": 1,
            "kind": "order",
            "client_order_id": "open",
            "symbol": "BTC/USDT",
            "qty": 1.0,
            "request": {"tag": "trend_breakout"},
        },
        {
            "ts": 2,
            "kind": "fill",
            "client_order_id": "open",
            "symbol": "BTC/USDT",
            "side": "buy",
            "qty": 1.0,
            "price": 100.0,
            "fee": 0.1,
        },
        {
            "ts": 3,
            "kind": "order",
            "client_order_id": "close",
            "symbol": "BTC/USDT",
            "qty": 1.0,
            "request": {"tag": "stop"},
        },
        {
            "ts": 4,
            "kind": "fill",
            "client_order_id": "close",
            "symbol": "BTC/USDT",
            "side": "sell",
            "qty": 1.0,
            "price": 112.0,
            "fee": 0.12,
        },
        {"ts": 1, "kind": "equity", "equity": 100.0, "marks": {}},
        {"ts": 5, "kind": "equity", "equity": 111.78, "marks": {}},
    ]

    report = analyse(rows)
    row = next(item for item in report["attribution"]["rows"] if item["strategy"] == "trend_breakout")

    assert row["closed_trades"] == 1
    assert row["wins"] == 1
    assert row["realized_gross"] == 12.0
    assert row["fees"] == 0.22
    assert row["total"] == 11.78


def test_funding_is_attributed_to_the_open_carry_leg() -> None:
    rows = [
        {
            "ts": 1,
            "kind": "order",
            "client_order_id": "open",
            "symbol": "SOL/USDT:USDT",
            "qty": 100.0,
            "request": {"tag": "carry"},
        },
        {
            "ts": 2,
            "kind": "fill",
            "client_order_id": "open",
            "symbol": "SOL/USDT:USDT",
            "side": "sell",
            "qty": 1.0,
            "price": 100.0,
            "fee": 0.1,
        },
        {
            "ts": 3,
            "kind": "funding",
            "symbol": "SOL/USDT:USDT",
            "amount": 5.0,
            "bill_ts": 3,
        },
        {"ts": 1, "kind": "equity", "equity": 100.0, "marks": {}},
        {"ts": 4, "kind": "equity", "equity": 100.0, "marks": {"SOL/USDT": 100.0}},
    ]

    report = analyse(rows)
    row = next(item for item in report["attribution"]["rows"] if item["strategy"] == "carry_funding")

    assert row["funding"] == 5.0
    assert row["total"] == 4.9
    assert row["closed_trades"] == 0


def test_account_other_flow_is_not_credited_to_a_strategy() -> None:
    rows = [
        {"ts": 1, "kind": "equity", "equity": 100.0, "marks": {}},
        {"ts": 2, "kind": "equity", "equity": 107.0, "marks": {}},
    ]

    report = analyse(rows)

    assert report["attribution"]["total"] == 0.0
    assert report["attribution"]["other"] == 7.0


def test_phase_window_uses_the_actual_last_day() -> None:
    rows = [
        {"ts": 1790755200000, "kind": "equity", "equity": 100.0, "marks": {}},
        {"ts": 1794922670306, "kind": "equity", "equity": 110.0, "marks": {}},
    ]

    report = analyse(rows)

    assert report["phases"][-1]["end"] == "2026-11-17"
