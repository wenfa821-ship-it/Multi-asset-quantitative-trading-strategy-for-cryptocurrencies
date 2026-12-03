#!/usr/bin/env python3
"""Sell audited spot longs whose matching carry short was already closed.

This handles the 2026-11-13 residue while the pair guard is paused. It is
deliberately narrower than a general position manager:

  * only exact, audited spot balances are eligible;
  * the matching perp must be flat and there must be no open orders;
  * a whole balance must fill, otherwise execution stops for review;
  * dry-run is the default.

    python3 scripts/cleanup_carry_spot_orphans.py
    python3 scripts/cleanup_carry_spot_orphans.py --yes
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


AUDITED_ORPHANS = {
    "ETC/USDT": 319.607022,
    "SHIB/USDT": 35_834_831.0,
}
PERP_FOR = {"ETC/USDT": "ETC/USDT:USDT", "SHIB/USDT": "SHIB/USDT:USDT"}


def cleanup_plan(
    balances: dict[str, float | None],
    perp_positions: dict[str, float],
    open_orders: set[str],
    expected: dict[str, float] | None = None,
    *,
    max_perp_contracts: float = 0.0,
) -> tuple[list[tuple[str, float]], list[str]]:
    expected = expected or AUDITED_ORPHANS
    ready: list[tuple[str, float]] = []
    problems: list[str] = []
    for symbol, audited_qty in expected.items():
        balance = balances.get(symbol)
        perp_symbol = PERP_FOR.get(symbol, f"{symbol}:USDT")
        perp_qty = abs(float(perp_positions.get(perp_symbol) or 0.0))
        if balance is None:
            problems.append(f"{symbol}: free balance unreadable")
            continue
        if balance <= max(1e-9, audited_qty * 1e-9):
            continue
        if float(balance) > audited_qty + max(1e-9, audited_qty * 1e-8):
            problems.append(f"{symbol}: balance {float(balance):g} exceeds audited ceiling {audited_qty:g}")
            continue
        if perp_qty > max(1e-9, float(max_perp_contracts)):
            problems.append(
                f"{symbol}: matching perp exceeds allowed dust "
                f"({perp_qty:g} > {max_perp_contracts:g} contracts)"
            )
            continue
        if symbol in open_orders or perp_symbol in open_orders:
            problems.append(f"{symbol}: open order exists")
            continue
        ready.append((symbol, float(balance)))
    return ready, problems


def wait_for_full_fill(
    oms: OMS,
    client_order_id: str,
    symbol: str,
    target: float,
    *,
    timeout: float = 20.0,
) -> float:
    """Wait until the venue reports at least the requested base quantity."""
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
    ap.add_argument("--venue", default="okx_demo")
    ap.add_argument("--hedge-venue", default="okx_demo_swap")
    ap.add_argument("--ledger", default="data/ledger.okx_demo.jsonl")
    ap.add_argument("--symbol", default="")
    ap.add_argument("--spot-ceiling", type=float)
    ap.add_argument("--max-perp-contracts", type=float, default=0.0)
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    config = Config.load(args.config_dir)
    load_env_file(PROJECT / ".env")
    if bool(args.symbol) != (args.spot_ceiling is not None):
        ap.error("--symbol and --spot-ceiling must be provided together")
    expected = (
        {args.symbol: float(args.spot_ceiling)}
        if args.symbol
        else dict(AUDITED_ORPHANS)
    )
    carry_symbols = set(config.universe.symbols_by_tier.get("carry") or [])
    unknown = sorted(set(expected) - carry_symbols)
    if unknown:
        raise SystemExit(f"refusing non-carry symbol(s): {', '.join(unknown)}")

    venue = build_venue(config, args.venue)
    hedge = build_venue(config, args.hedge_venue)
    venue.connect()
    hedge.connect()
    balances = {symbol: venue._free_base(symbol) for symbol in expected}
    account = venue.get_account()
    perp_positions = {symbol: float(position.qty) for symbol, position in account.positions.items()}
    open_orders = {order.symbol for order in venue.fetch_open_orders(list(expected))}
    perp_symbols = [PERP_FOR.get(symbol, f"{symbol}:USDT") for symbol in expected]
    open_orders |= {order.symbol for order in hedge.fetch_open_orders(perp_symbols)}
    ready, problems = cleanup_plan(
        balances,
        perp_positions,
        open_orders,
        expected,
        max_perp_contracts=args.max_perp_contracts,
    )

    print("planned spot orphan cleanup:")
    for symbol, qty in ready:
        print(f"  {symbol:<12} sell {qty:g}")
    if problems:
        print("\nrefused:")
        for problem in problems:
            print(f"  {problem}")
        venue.close()
        hedge.close()
        return 2
    if not ready:
        print("\nnothing to clean")
        venue.close()
        hedge.close()
        return 0
    if not args.yes:
        print("\nDRY RUN - re-run with --yes to clean the residue")
        venue.close()
        hedge.close()
        return 0

    ledger = Ledger(PROJECT / args.ledger, venue="okx_demo")
    oms = OMS(venue, ledger, dry_run=False)
    for symbol, _ in ready:
        audited_qty = expected[symbol]
        for attempt in range(1, 6):
            current = venue._free_base(symbol)
            if current is None:
                print(f"{symbol}: free balance became unreadable; STOPPING")
                venue.close()
                hedge.close()
                return 3
            if current <= max(1e-9, audited_qty * 1e-9):
                print(f"{symbol}: cleaned")
                break
            qty = min(float(current), audited_qty)
            order = oms.submit(
                OrderRequest(
                    client_order_id=OMS.new_client_order_id(symbol, "cleanup"),
                    symbol=symbol,
                    side="sell",
                    qty=qty,
                    type="market",
                    tag="carry-spot-orphan-cleanup",
                )
            )
            if order.status == "rejected":
                print(f"{symbol}: sell rejected: {order.reason}")
                venue.close()
                hedge.close()
                return 4
            filled = wait_for_full_fill(oms, order.client_order_id, symbol, qty)
            remaining = None
            for _ in range(3):
                remaining = venue._free_base(symbol)
                if remaining is not None:
                    break
                time.sleep(1.0)
            print(f"{symbol}: attempt {attempt} filled={filled:g} remaining={remaining}")
            if remaining is None:
                print(f"{symbol}: remaining balance unreadable; STOPPING")
                venue.close()
                hedge.close()
                return 5
            if remaining <= max(1e-9, audited_qty * 1e-9):
                print(f"{symbol}: cleaned")
                break
            if venue.fetch_open_orders([symbol]):
                print(f"{symbol}: sell order still open; STOPPING to avoid a double sell")
                venue.close()
                hedge.close()
                return 6
            if filled <= 0:
                print(f"{symbol}: no fill; STOPPING for operator review")
                venue.close()
                hedge.close()
                return 7
        else:
            print(f"{symbol}: residual remains after 5 partial-fill attempts; STOPPING")
            venue.close()
            hedge.close()
            return 8
    venue.close()
    hedge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
