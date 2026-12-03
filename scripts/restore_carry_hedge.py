#!/usr/bin/env python3
"""Restore a missing or undersized perp short for an audited carry spot leg.

It verifies that the spot leg exists, the perp is missing or smaller, no order
is open, and the opening impact is acceptable before placing a normal short.
Dry-run is the default.

    python3 scripts/restore_carry_hedge.py
    python3 scripts/restore_carry_hedge.py --symbol ETHFI/USDT --spot-ceiling 4360.1664
    python3 scripts/restore_carry_hedge.py --yes
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from ta.config import Config, load_env_file  # noqa: E402
from ta.execution.oms import OMS  # noqa: E402
from ta.models import OrderRequest  # noqa: E402
from ta.portfolio import Ledger  # noqa: E402
from ta.venues import build_venue  # noqa: E402


SPOT_SYMBOL = "AUCTION/USDT"
PERP_SYMBOL = "AUCTION/USDT:USDT"
AUDITED_SPOT_CEILINGS = {
    "AUCTION/USDT": 783.97978,
}
MAX_OPEN_IMPACT_BPS = 500.0


def hedge_plan(
    spot_base: float | None,
    short_base: float | None,
    *,
    has_open_order: bool,
    ceiling: float | None = None,
    symbol: str = SPOT_SYMBOL,
) -> tuple[float | None, list[str]]:
    perp = f"{symbol.partition('/')[0]}/{symbol.partition('/')[2]}:USDT"
    ceiling = AUDITED_SPOT_CEILINGS.get(symbol) if ceiling is None else ceiling
    problems: list[str] = []
    if ceiling is None:
        problems.append(f"{symbol}: audited spot ceiling is required")
    if spot_base is None:
        problems.append(f"{symbol}: spot unreadable")
    elif spot_base <= 0:
        problems.append(f"{symbol}: spot is flat")
    elif ceiling is not None and spot_base > ceiling + 1e-9:
        problems.append(f"{symbol}: spot {spot_base:g} exceeds audited ceiling {ceiling:g}")
    if short_base is None:
        problems.append(f"{perp}: position unreadable")
    if has_open_order:
        problems.append(f"{perp}: open order exists")
    if spot_base is not None and short_base is not None:
        held_short = abs(float(short_base))
        if held_short > spot_base * (1.0 + 1e-4):
            problems.append(f"{perp}: existing short {held_short:g} exceeds spot {spot_base:g}")
    if problems:
        return None, problems

    assert spot_base is not None
    assert short_base is not None
    held_short = abs(float(short_base))
    needed = spot_base - held_short
    if needed <= max(1e-9, spot_base * 1e-6):
        return None, []
    return needed, []


def wait_for_fill(
    oms: OMS,
    client_order_id: str,
    symbol: str,
    target_contracts: float,
    *,
    timeout: float = 20.0,
) -> float:
    seen = 0.0
    deadline = time.time() + timeout
    tolerance = max(1e-9, target_contracts * 1e-9)
    while time.time() < deadline:
        fills = oms.sync([symbol])
        seen += sum(float(fill.qty) for fill in fills if fill.client_order_id == client_order_id)
        state = oms.order_state(client_order_id, symbol)
        if state is not None:
            _, filled = state
            seen = max(seen, float(filled or 0.0))
        if seen + tolerance >= target_contracts:
            return seen
        time.sleep(0.5)
    return seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--ledger", default="data/ledger.okx_demo.jsonl")
    ap.add_argument("--pairs", default="data/carry/pairs.json")
    ap.add_argument("--symbol", default=SPOT_SYMBOL)
    ap.add_argument("--spot-ceiling", type=float)
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    config = Config.load(args.config_dir)
    load_env_file(PROJECT / ".env")
    symbol = args.symbol
    base, _, quote = symbol.partition("/")
    if not base or not quote or ":" in quote:
        ap.error("--symbol must look like BASE/USDT")
    perp_symbol = f"{base}/{quote}:USDT"
    spot_venue = build_venue(config, "okx_demo")
    swap_venue = build_venue(config, "okx_demo_swap")
    spot_venue.connect()
    swap_venue.connect()
    spot_base = spot_venue._free_base(symbol)
    short_base = swap_venue.position_qty(perp_symbol)
    has_open_order = bool(
        spot_venue.fetch_open_orders([symbol]) or swap_venue.fetch_open_orders([perp_symbol])
    )
    needed, problems = hedge_plan(
        spot_base,
        short_base,
        has_open_order=has_open_order,
        ceiling=args.spot_ceiling,
        symbol=symbol,
    )
    impact = None
    if needed is not None and not problems:
        impact = swap_venue.entry_impact_bps(perp_symbol, needed, "sell")
        if impact is None:
            problems.append(f"{perp_symbol}: opening depth unreadable")
        elif impact > MAX_OPEN_IMPACT_BPS:
            problems.append(
                f"{perp_symbol}: opening impact {impact:.1f} bps exceeds {MAX_OPEN_IMPACT_BPS:.1f} bps"
            )

    print(f"spot={spot_base} short={short_base} missing={needed} impact_bps={impact}")
    if problems:
        print("refused:")
        for problem in problems:
            print(f"  {problem}")
        spot_venue.close()
        swap_venue.close()
        return 2
    if needed is None:
        print("nothing to do: hedge already matches spot")
        spot_venue.close()
        swap_venue.close()
        return 0
    if not args.yes:
        print(f"DRY RUN - re-run with --yes to restore the {symbol} hedge")
        spot_venue.close()
        swap_venue.close()
        return 0

    ledger = Ledger(PROJECT / args.ledger, venue="okx_demo")
    oms = OMS(swap_venue, ledger, dry_run=False)
    order = oms.submit(
        OrderRequest(
            client_order_id=OMS.new_client_order_id(perp_symbol, "hedge"),
            symbol=perp_symbol,
            side="sell",
            qty=needed,
            type="market",
            position_side="short",
            tag="carry-hedge-repair",
        )
    )
    if order.status == "rejected":
        print(f"{perp_symbol}: hedge rejected: {order.reason}")
        spot_venue.close()
        swap_venue.close()
        return 3

    ct_val = swap_venue.contract_size(perp_symbol)
    target_contracts = needed / ct_val
    filled_contracts = wait_for_fill(oms, order.client_order_id, perp_symbol, target_contracts)
    after_short = swap_venue.position_qty(perp_symbol)
    after_spot = spot_venue._free_base(symbol)
    print(f"filled_contracts={filled_contracts} after_spot={after_spot} after_short={after_short}")
    spot_venue.close()
    swap_venue.close()
    if after_short is None or after_spot is None:
        return 4
    tolerance = max(1e-9, after_spot * 2e-3)
    if abs(abs(after_short) - after_spot) > tolerance:
        return 5

    pairs_path = PROJECT / args.pairs
    data = json.loads(pairs_path.read_text(encoding="utf-8"))
    row = data.get(symbol)
    if not isinstance(row, dict):
        return 6
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = base.lower()
    archive = PROJECT / "archive" / f"pairs.before-{slug}-rehedge-{stamp}.json"
    archive.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(pairs_path, archive)
    row["base_qty"] = min(after_spot, abs(after_short))
    # A fresh hedge starts a fresh protection clock; its entry must be the new
    # venue fill, not the removed short's historical entry.
    matched = [fill for fill in ledger.fills if fill.client_order_id == order.client_order_id]
    if not matched:
        print(f"{perp_symbol}: fill was not found in the ledger; pair state unchanged")
        return 7
    notional = sum(float(f.qty) * float(f.price) for f in matched)
    qty = sum(float(f.qty) for f in matched)
    row["perp_entry"] = notional / qty if qty else row.get("perp_entry", 0.0)
    row["opened_ts"] = int(time.time() * 1000)
    row["guard_high_water_bps"] = 0.0
    tmp = pairs_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, pairs_path)
    print(f"updated pair state; backup={archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
