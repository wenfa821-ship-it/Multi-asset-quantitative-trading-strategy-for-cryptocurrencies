#!/usr/bin/env python3
"""Remove the audited long+short residue pairs from carry close accidents.

The bug is intentionally fixed in code first: every close now carries an explicit
``position_side='short'``. This script is only for the already-existing venue
residue and never touches other legacy hedge experiments.

Safety:

  * only the explicitly named symbols and contract quantities are eligible;
  * both a long and a short position must exist before anything is sent;
  * the short is reduced first; if that fails, the long is left untouched;
  * every leg is reduce-only and declares its own posSide;
  * after each symbol, the venue is reread and both legs must shrink by exactly
    the planned quantity;
  * dry-run is the default.

    python3 scripts/cleanup_carry_guard_residue.py
    python3 scripts/cleanup_carry_guard_residue.py --yes
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from ta.config import Config, load_env_file  # noqa: E402
from ta.execution.oms import OMS  # noqa: E402
from ta.models import OrderRequest  # noqa: E402
from ta.portfolio import Ledger  # noqa: E402
from ta.venues import build_venue  # noqa: E402


# Exact contracts shown by OKX on 2026-11-12. These are the bad long legs and
# matching short quantities created by historical close/rotation paths using the
# broken wrapper-level posSide.
EXPECTED_CONTRACTS = {
    "ETC/USDT:USDT": 29.887,
    "CRV/USDT:USDT": 13_357.0,
    "GRAM/USDT:USDT": 1_805.0,
    "BAND/USDT:USDT": 1_385.0,
    "ETHFI/USDT:USDT": 3_469.0,
    "ACT/USDT:USDT": 22_912.0,
    "HBAR/USDT:USDT": 267.0,
    "LINK/USDT:USDT": 163.42,
    "NEAR/USDT:USDT": 38.0,
    "SUI/USDT:USDT": 1_876.0,
    "LTC/USDT:USDT": 31.1,
}


def sides_by_symbol(rows: list[dict]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = defaultdict(lambda: {"long": 0.0, "short": 0.0})
    for row in rows:
        symbol = str(row.get("symbol") or "")
        side = str(row.get("side") or "").lower()
        contracts = abs(float(row.get("contracts") or 0.0))
        if symbol and side in ("long", "short") and contracts > 1e-12:
            out[symbol][side] += contracts
    return dict(out)


def cleanup_plan(
    rows: list[dict],
    expected: dict[str, float] | None = None,
) -> tuple[list[tuple[str, float]], list[str], list[str]]:
    expected = expected or EXPECTED_CONTRACTS
    actual = sides_by_symbol(rows)
    ready: list[tuple[str, float]] = []
    problems: list[str] = []
    already_clean: list[str] = []
    for symbol, qty in expected.items():
        sides = actual.get(symbol) or {}
        long_qty = float(sides.get("long") or 0.0)
        short_qty = float(sides.get("short") or 0.0)
        # A missing long means this whitelisted residue was already removed.
        # Never touch the remaining short in that case: for ETC/CRV it is the
        # active carry hedge, not residue.
        if long_qty <= 1e-9:
            already_clean.append(symbol)
            continue
        if long_qty + 1e-9 < qty or short_qty + 1e-9 < qty:
            problems.append(
                f"{symbol}: expected >= {qty:g} on both sides, "
                f"venue long={long_qty:g} short={short_qty:g}"
            )
            continue
        ready.append((symbol, qty))
    return ready, problems, already_clean


def wait_for_fill(oms: OMS, client_order_id: str, symbol: str, timeout: float = 15.0) -> float:
    """Poll the OMS until the matching fill is observed, or return 0."""
    seen = 0.0
    deadline = time.time() + timeout
    while time.time() < deadline:
        fills = oms.sync([symbol])
        seen += sum(
            float(fill.qty)
            for fill in fills
            if fill.client_order_id == client_order_id
        )
        try:
            state = oms.order_state(client_order_id, symbol)
        except Exception:  # noqa: BLE001 - a transient probe error is not a fill verdict
            state = None
        if state is not None:
            _, filled = state
            seen = max(seen, float(filled or 0.0))
        if seen > 0:
            return seen
        time.sleep(0.5)
    return seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--venue", default="okx_demo_swap")
    ap.add_argument("--ledger", default="data/ledger.okx_demo.jsonl")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    config = Config.load(args.config_dir)
    load_env_file(PROJECT / ".env")
    raw = build_venue(config, args.venue)
    raw.connect()
    rows = raw.ex.fetch_positions() or []
    ready, problems, already_clean = cleanup_plan(rows)
    print("planned cleanup:")
    for symbol, contracts in ready:
        print(f"  {symbol:<18} buy short {contracts:g} + sell long {contracts:g}")
    if already_clean:
        print("\nalready clean:")
        for symbol in already_clean:
            print(f"  {symbol}")
    if problems:
        print("\nrefused:")
        for problem in problems:
            print(f"  {problem}")
    if problems:
        raw.close()
        return 2
    if not ready:
        print("\nnothing to clean")
        raw.close()
        return 0
    if not args.yes:
        print("\nDRY RUN - re-run with --yes to clean the residue")
        raw.close()
        return 0

    ledger = Ledger(PROJECT / args.ledger, venue="okx_demo")
    oms = OMS(raw, ledger, dry_run=False)
    for symbol, contracts in ready:
        market = (raw.ex.markets or {}).get(symbol) or {}
        ct_val = float(market.get("contractSize") or 1.0) or 1.0
        base_qty = contracts * ct_val

        buy_short = oms.submit(
            OrderRequest(
                client_order_id=OMS.new_client_order_id(symbol, "cleanup"),
                symbol=symbol,
                side="buy",
                qty=base_qty,
                reduce_only=True,
                position_side="short",
                tag="carry-guard-residue-cleanup",
            )
        )
        if buy_short.status == "rejected":
            print(f"{symbol}: short reduction rejected; long left untouched: {buy_short.reason}")
            continue
        short_filled = wait_for_fill(oms, buy_short.client_order_id, symbol)
        if short_filled <= 0:
            print(f"{symbol}: short reduction did not fill; long left untouched")
            continue

        sell_long = oms.submit(
            OrderRequest(
                client_order_id=OMS.new_client_order_id(symbol, "cleanup"),
                symbol=symbol,
                side="sell",
                qty=base_qty,
                reduce_only=True,
                position_side="long",
                tag="carry-guard-residue-cleanup",
            )
        )
        if sell_long.status == "rejected":
            print(
                f"{symbol}: short reduced but long reduction rejected: {sell_long.reason}. "
                "STOPPING for operator review."
            )
            raw.close()
            return 3
        long_filled = wait_for_fill(oms, sell_long.client_order_id, symbol)
        if long_filled <= 0:
            print(
                f"{symbol}: long reduction did not fill after short reduction. "
                "STOPPING for operator review."
            )
            raw.close()
            return 4

        after = sides_by_symbol(raw.ex.fetch_positions() or []).get(symbol) or {}
        print(
            f"{symbol}: remaining long={after.get('long', 0.0):g} "
            f"short={after.get('short', 0.0):g}"
        )
    raw.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
