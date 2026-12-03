#!/usr/bin/env python3
"""Buy back the audited BNB carry short left after its spot leg was sold.

The 2026-11-14 guard close sold BNB spot after an aggregate position read
silently failed and was misread as flat. This script is deliberately narrow:

  * only BNB-USDT-SWAP is eligible;
  * spot BNB must be flat and there must be no open orders;
  * at most the audited 2.821403713677 base units may be bought back;
  * the buy is reduce-only, declares short, and must fill in full;
  * dry-run is the default.

    python3 scripts/cleanup_carry_orphan_short.py
    python3 scripts/cleanup_carry_orphan_short.py --yes
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from ta.config import Config, load_env_file  # noqa: E402
from ta.execution.oms import OMS  # noqa: E402
from ta.models import OrderRequest  # noqa: E402
from ta.portfolio import Ledger  # noqa: E402
from ta.venues import build_venue  # noqa: E402


SPOT_SYMBOL = "BNB/USDT"
PERP_SYMBOL = "BNB/USDT:USDT"
AUDITED_BASE_CEILING = 2.821403713677


def cleanup_plan(
    perp_base: float | None,
    spot_free: float | None,
    has_open_order: bool,
    *,
    ceiling: float = AUDITED_BASE_CEILING,
) -> tuple[float | None, list[str]]:
    problems: list[str] = []
    if perp_base is None:
        problems.append(f"{PERP_SYMBOL}: position unreadable")
    if spot_free is None:
        problems.append(f"{SPOT_SYMBOL}: balance unreadable")
    if has_open_order:
        problems.append(f"{PERP_SYMBOL}: open order exists")
    if perp_base is not None and abs(perp_base) <= 1e-9:
        return None, problems
    if perp_base is not None and abs(perp_base) > ceiling + 1e-9:
        problems.append(f"{PERP_SYMBOL}: position {abs(perp_base):g} exceeds audited ceiling {ceiling:g}")
    if spot_free is not None and spot_free > 1e-9:
        problems.append(f"{SPOT_SYMBOL}: spot is not flat ({spot_free:g})")
    return (abs(perp_base) if perp_base is not None and not problems else None), problems


def wait_for_full_fill(
    oms: OMS,
    client_order_id: str,
    symbol: str,
    target: float,
    *,
    timeout: float = 20.0,
) -> float:
    seen = 0.0
    deadline = time.time() + timeout
    tolerance = max(1e-9, target * 1e-9)
    while time.time() < deadline:
        fills = oms.sync([symbol])
        seen += sum(float(fill.qty) for fill in fills if fill.client_order_id == client_order_id)
        state = oms.order_state(client_order_id, symbol)
        if state is not None:
            _, filled = state
            seen = max(seen, float(filled or 0.0))
        if seen + tolerance >= target:
            return seen
        time.sleep(0.5)
    return seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--ledger", default="data/ledger.okx_demo.jsonl")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    config = Config.load(args.config_dir)
    load_env_file(PROJECT / ".env")
    spot_venue = build_venue(config, "okx_demo")
    swap_venue = build_venue(config, "okx_demo_swap")
    spot_venue.connect()
    swap_venue.connect()
    perp_base = swap_venue.position_qty(PERP_SYMBOL)
    spot_free = spot_venue._free_base(SPOT_SYMBOL)
    has_open_order = bool(
        spot_venue.fetch_open_orders([SPOT_SYMBOL]) or swap_venue.fetch_open_orders([PERP_SYMBOL])
    )
    qty, problems = cleanup_plan(perp_base, spot_free, has_open_order)
    print("planned orphan-short cleanup:")
    if qty is not None:
        print(f"  {PERP_SYMBOL:<18} buy short {qty:g} base")
    if problems:
        print("\nrefused:")
        for problem in problems:
            print(f"  {problem}")
        spot_venue.close()
        swap_venue.close()
        return 2
    if qty is None:
        print("\nnothing to clean")
        spot_venue.close()
        swap_venue.close()
        return 0
    if not args.yes:
        print("\nDRY RUN - re-run with --yes to clean the orphan short")
        spot_venue.close()
        swap_venue.close()
        return 0

    ledger = Ledger(PROJECT / args.ledger, venue="okx_demo")
    oms = OMS(swap_venue, ledger, dry_run=False)
    order = oms.submit(
        OrderRequest(
            client_order_id=OMS.new_client_order_id(PERP_SYMBOL, "cleanup"),
            symbol=PERP_SYMBOL,
            side="buy",
            qty=qty,
            type="market",
            reduce_only=True,
            position_side="short",
            tag="carry-orphan-short-cleanup",
        )
    )
    if order.status == "rejected":
        print(f"{PERP_SYMBOL}: buy rejected: {order.reason}")
        spot_venue.close()
        swap_venue.close()
        return 3
    filled = wait_for_full_fill(oms, order.client_order_id, PERP_SYMBOL, qty)
    remaining = None
    for _ in range(3):
        remaining = swap_venue.position_qty(PERP_SYMBOL)
        if remaining is not None:
            break
        time.sleep(1.0)
    print(f"{PERP_SYMBOL}: filled={filled:g} remaining={remaining}")
    spot_venue.close()
    swap_venue.close()
    if filled + max(1e-9, qty * 1e-9) < qty:
        return 4
    if remaining is None:
        return 5
    if abs(remaining) > max(1e-9, qty * 1e-9):
        return 6
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
