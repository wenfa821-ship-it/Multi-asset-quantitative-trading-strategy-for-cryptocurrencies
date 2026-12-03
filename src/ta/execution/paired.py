"""Execute a two-leg pair: spot long + perp short, on two venues.

Why this module exists
---------------------
Everything the runner does today is one leg on one venue. Carry is the one
surviving non-directional idea (README 26/27) and it is *structurally* two legs:
a spot long whose price cancels the perp short, leaving only the funding. The
strategy interface is spot-shaped (`side="buy"` means "go long"), so a strategy
cannot express "also short the perp" - and trading only the short leg is a naked
short, which README 26 explicitly refuses to call carry.

So the pairing lives here, below the strategies and beside the OMS, and it is
dependent only on the OMS *interface* (`submit(OrderRequest) -> Order`), not on
venues or ledgers. That keeps it unit-testable with fakes and keeps the runner's
loop untouched until the config actually asks for a hedge venue.

The invariants that matter
--------------------------
These are the whole reason a book can run carry without waking up net long or
net short, and each one is a test:

  1. BOTH legs carry the same base quantity, so the pair is delta-neutral to
     within the spot fee that is charged in the base asset.
  2. If the SPOT leg fails, nothing else is sent. A short with no long is a
     directional bet, not a carry.
  3. If the PERP leg fails after the spot leg filled, the spot leg is unwound
     IMMEDIATELY. A long with no short is the same directional bet with the
     opposite sign, and it is the failure mode that costs money quietly.
  4. Closing sends `reduce_only=True` on the perp leg, so a stop-out can never
     flip the pair into a brand-new long.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import time
from typing import Any, Protocol

from ..models import Order, OrderRequest


class PairExecutionError(RuntimeError):
    """The pair could not be established (and any partial leg was unwound)."""


class OrderSink(Protocol):
    """The slice of OMS this module needs - nothing else."""

    def submit(self, request: OrderRequest) -> Order: ...


@dataclass(slots=True)
class PairLegs:
    pair_id: str
    symbol: str
    base_qty: float
    spot_order: Order
    perp_order: Order
    # One perp contract is worth `contract_ct_val` of the base currency (SOL 1,
    # DOGE 1000, BTC 0.01). Fills come back in CONTRACTS, everything else in this
    # module speaks BASE units, and conflating the two is what produced a fake
    # residual of +1688 and a rejected close on 2026-10-08.
    contract_ct_val: float = 1.0
    # Entry prices and the pair clock are persisted with the pair so a restart
    # can evaluate pair-level protection. Older state files are migrated from
    # the ledger by the runner when these fields are absent.
    spot_entry: float = 0.0
    perp_entry: float = 0.0
    opened_ts: int = 0
    guard_high_water_bps: float = 0.0

    @property
    def spot_filled(self) -> float:
        return float(self.spot_order.filled_qty or 0.0)

    @property
    def perp_filled(self) -> float:
        """Base units the hedge holds, converted from the venue's contract count."""
        return float(self.perp_order.filled_qty or 0.0) * self.contract_ct_val

    @property
    def perp_contracts(self) -> float:
        """The raw number the venue reports (contracts, not coin)."""
        return float(self.perp_order.filled_qty or 0.0)

    def residual(self) -> float:
        """Unhedged BASE quantity: spot fill minus the hedge, both in base units."""
        return self.spot_filled - self.perp_filled


def perp_symbol(spot_symbol: str) -> str:
    """`SOL/USDT` -> `SOL/USDT:USDT` (the settlement-suffixed swap)."""
    base, _, quote = spot_symbol.partition("/")
    return f"{base}/{quote}:{quote}"


class PairedExecutor:
    """Open and close spot-long / perp-short pairs across two order sinks."""

    def __init__(self, spot: OrderSink, perp: OrderSink, *, stamp: Any = None) -> None:
        self.spot = spot
        self.perp = perp
        # A monotonic counter is enough to keep pair ids unique across restarts
        # because the venue-side client order ids carry the caller's own prefix.
        self._seq = 0
        self._stamp = stamp or (lambda: 0)
        self.fill_timeout_seconds = 15.0
        self.close_max_impact_bps = 500.0
        # The 500 bps value is a hard ceiling. Each automatic slice stays well
        # below it so OKX's own 5% price-protection cancellation cannot cut a
        # slice in half merely because the book moved during submission.
        self.close_stage_target_impact_bps = 50.0
        self.close_max_stages = 4
        self.close_stage_delay_seconds = 0.5
        self.last_close_was_dust = False

    def _await_fill(
        self,
        sink: Any,
        order: Order,
        symbol: str,
        *,
        target_qty: float | None = None,
        fill_qty_scale: float = 1.0,
    ) -> Order:
        """Wait for the fill instead of believing the submit response.

        OKX answers a market order with `status=open, filled=0` and fills a beat
        later. Reading that as "not filled" is what left a $2,969 NAKED LONG on
        ACT/USDT on 2026-10-08: `open_pair` raised "spot leg not filled", the
        runner logged and returned, and the order filled a moment afterwards -
        with the hedge never sent and no unwind, because the spot-leg failure
        path assumed no long existed.

        So poll the sink (which is what drains the venue) until the fill shows up
        or the timeout expires, and let the CALLER decide based on the real
        fill rather than the initial ack.
        """

        scale = float(fill_qty_scale or 1.0)

        def complete(qty: float) -> bool:
            if target_qty is None:
                return qty > 0
            tolerance = max(1e-9, abs(float(target_qty)) * 1e-9)
            return qty * scale + tolerance >= float(target_qty)

        filled_qty = float(order.filled_qty or 0.0)
        filled_notional = filled_qty * float(order.avg_price or 0.0)
        if complete(filled_qty):
            return order
        deadline = time.time() + self.fill_timeout_seconds
        while time.time() < deadline:
            fills: list = []
            try:
                fills = sink.sync([symbol]) or []
            except Exception:  # noqa: BLE001 - a venue hiccup is not a verdict
                pass
            # The OMS records an order once at submit time and does NOT raise its
            # filled_qty afterwards - the fill arrives separately, through sync().
            # Watching only the order record is why the first fix still failed on
            # a real venue (2026-10-08: DOGE filled 1691 in full, the wait saw
            # "still open", and the pair was abandoned).
            matched = [f for f in fills if getattr(f, "client_order_id", "") == order.client_order_id]
            seen = sum(float(getattr(f, "qty", 0.0) or 0.0) for f in matched)
            filled_qty += seen
            filled_notional += sum(
                float(getattr(f, "qty", 0.0) or 0.0) * float(getattr(f, "price", 0.0) or 0.0) for f in matched
            )
            current = getattr(sink, "_orders", {}).get(order.client_order_id, order)
            observed = max(filled_qty, float(getattr(current, "filled_qty", 0.0) or 0.0))
            state_rec = None
            probe_state = getattr(sink, "order_state", None)
            if callable(probe_state):
                try:
                    state_rec = probe_state(order.client_order_id, symbol)
                except Exception:  # noqa: BLE001 - the next poll may recover
                    state_rec = None
            if state_rec is not None:
                state, state_qty = state_rec
                observed = max(observed, float(state_qty or 0.0))
                if complete(observed):
                    avg_price = filled_notional / filled_qty if filled_qty > 0 else order.avg_price
                    return replace(
                        order,
                        filled_qty=observed,
                        avg_price=avg_price or order.avg_price,
                        status="filled",
                    )
                if state in ("canceled", "rejected"):
                    return replace(order, filled_qty=observed, status=state)
            if seen > 0 and complete(observed):
                avg_price = filled_notional / filled_qty if filled_qty > 0 else order.avg_price
                return replace(
                    order,
                    filled_qty=observed,
                    avg_price=avg_price or order.avg_price,
                    status="filled",
                )
            if target_qty is None and seen > 0:
                return replace(order, filled_qty=observed, status="filled")
            if complete(float(current.filled_qty or 0.0)):
                return current
            time.sleep(0.5)
        current = getattr(sink, "_orders", {}).get(order.client_order_id, order)
        observed = max(filled_qty, float(getattr(current, "filled_qty", 0.0) or 0.0))
        if observed > 0:
            avg_price = filled_notional / filled_qty if filled_qty > 0 else order.avg_price
            return replace(
                order,
                filled_qty=observed,
                avg_price=avg_price or order.avg_price,
                status="partially_filled",
            )
        return current

    def _next_id(self, tag: str) -> str:
        self._seq += 1
        return f"PAIR{self._stamp()}{self._seq:04d}{tag}"

    def _passive_spot(
        self,
        pair_id: str,
        symbol: str,
        base_qty: float,
        price: float,
        wait_seconds: float,
        tag: str,
    ) -> tuple[Order, str]:
        """Rest a post-only buy at `price`, wait briefly, then cancel it.

        Returns (order, outcome) with outcome in {"filled", "cancelled", "unknown"}.

        "unknown" must NOT be followed by a market fallback: an order whose final
        state cannot be confirmed may still fill, and buying at market on top of
        it doubles the spot leg while the hedge stays single-size - the exact
        state the pair invariants exist to prevent. The caller aborts instead.

        The submit acknowledgement is never used as evidence. Verified against the
        real venue 2026-10-09: a post-only order that would take liquidity comes
        back `status=open` and is killed by the exchange a moment later
        (`cancelSource=31`). So "is it still live?" is answered by the open-order
        list and "did it fill?" by the fills the sink drains.
        """
        client_order_id = f"{pair_id}s"
        order = self.spot.submit(
            OrderRequest(
                client_order_id=client_order_id,
                symbol=symbol,
                side="buy",
                qty=base_qty,
                type="limit",
                price=price,
                post_only=True,
                tag=tag,
            )
        )
        if order.status == "rejected":
            # Nothing was accepted, so nothing can be resting or fill later.
            return order, "cancelled"

        filled = 0.0
        status = "unknown"

        def probe() -> str:
            """Refresh fills + resting state. Returns the order's status."""
            nonlocal filled, status
            # 1) Fills drained through the sink (cumulative deltas, so summing them
            #    across polls is safe - the OMS hands each fill out exactly once).
            try:
                for fill in self.spot.sync([symbol]) or []:
                    if getattr(fill, "client_order_id", "") == client_order_id:
                        filled += float(getattr(fill, "qty", 0.0) or 0.0)
            except Exception:  # noqa: BLE001 - a hiccup is not a verdict
                pass
            # 2) The venue's OWN record for this order. This is the only source
            #    that can tell "cancelled" from "filled" - both leave the
            #    open-order list. Measured 2026-10-10 (LTC): the passive buy filled
            #    at +3.6s, the open list already looked empty, the old code called
            #    it cancelled and sent the market fallback, and the spot leg came
            #    out at 2x the hedge (~$2k unhedged). Reading absence as a verdict
            #    is the bug this replaces.
            record = None
            probe_state = getattr(self.spot, "order_state", None)
            if callable(probe_state):
                try:
                    record = probe_state(client_order_id, symbol)
                except Exception:  # noqa: BLE001
                    record = None
            if record is not None:
                state, qty = record
                filled = max(filled, float(qty or 0.0))
                if filled > 0 or state == "filled":
                    status = "filled"
                    return "filled"
                if state in ("canceled", "rejected"):
                    status = state
                    return state
                status = "open"
                return "open"
            # 3) Sinks that only keep their own order dict (the test doubles).
            order_record = getattr(self.spot, "_orders", {}).get(client_order_id)
            if order_record is not None:
                filled = max(filled, float(getattr(order_record, "filled_qty", 0.0) or 0.0))
                status = str(getattr(order_record, "status", "unknown"))
                if status in ("filled", "canceled", "rejected"):
                    return status
                return status
            status = "unknown"
            return status

        # Leave it resting for the whole window: the goal is the maker fill, and
        # a partial fill that completes inside the window is still a maker fill.
        deadline = time.time() + max(0.0, wait_seconds)
        state = probe()
        while time.time() < deadline and state not in ("canceled", "rejected", "filled"):
            time.sleep(0.5)
            state = probe()
        if state == "filled" and filled > 0:
            return replace(order, filled_qty=filled, status="filled"), "filled"
        if state in ("canceled", "rejected"):
            # Already definitively gone (a killed post-only order, or a rejection):
            # there is nothing to pull, so skip the cancel attempt entirely.
            return order, "cancelled"

        # Out of time (or killed): pull whatever is still resting and CONFIRM it
        # is gone. The market fallback is gated on that confirmation, never on a
        # failed cancel - and this loop is what the whole design hangs on.
        cancel = getattr(self.spot, "cancel", None)
        for _ in range(3):
            if callable(cancel):
                try:
                    cancel(client_order_id, symbol)
                except Exception:  # noqa: BLE001 - re-read the state below
                    pass
            time.sleep(0.5)
            state = probe()
            if state in ("canceled", "rejected"):
                break

        if filled > 0:
            # A partial fill is a real long. Hedging what exists leaves the book
            # closer to neutral than abandoning it would, and the remainder has
            # just been cancelled above rather than left to chance.
            return replace(order, filled_qty=filled, status="filled"), "filled"
        if state in ("canceled", "rejected"):
            return order, "cancelled"
        return order, "unknown"

    def open_pair(
        self,
        symbol: str,
        base_qty: float,
        *,
        tag: str = "carry",
        spot_price: float | None = None,
        passive_price: float | None = None,
        passive_wait_seconds: float = 6.0,
    ) -> PairLegs:
        """Buy `base_qty` on spot, then short the same quantity on the perp.

        With `passive_price` set, the spot leg first tries to be a MAKER: rest a
        post-only buy at that price, wait `passive_wait_seconds`, cancel it, and
        only then buy at market. That ordering is the whole point - the entry
        spread is the largest single cost carry has (measured 12.6-72.6 bps per
        leg against ~2 bps/day of funding), and a maker entry pays none of it.
        """
        if base_qty <= 0:
            raise PairExecutionError(f"non-positive pair size {base_qty}")
        pair_id = self._next_id("O")

        spot_order: Order | None = None
        if passive_price and float(passive_price) > 0:
            spot_order, outcome = self._passive_spot(
                pair_id,
                symbol,
                base_qty,
                float(passive_price),
                float(passive_wait_seconds),
                tag,
            )
            if outcome == "unknown":
                raise PairExecutionError(
                    "passive spot order could not be confirmed cancelled - market "
                    "fallback refused (it could double the spot leg), no hedge sent"
                )
            if outcome == "cancelled":
                spot_order = None  # confirmed gone; the market path below is safe
        if spot_order is None:
            spot_order = self.spot.submit(
                OrderRequest(
                    # NOT `{pair_id}s`: the OMS is idempotent per client order id
                    # and the passive attempt already claimed that one, so a
                    # fallback reusing it comes back "duplicate_client_order_id"
                    # and the entry silently never happens. (The first version of
                    # this change did exactly that; the fake-sink test that keeps
                    # both orders in one dict is what caught it.)
                    client_order_id=f"{pair_id}m",
                    symbol=symbol,
                    side="buy",
                    qty=base_qty,
                    type="market",
                    tag=tag,
                )
            )
            spot_order = self._await_fill(self.spot, spot_order, symbol)
        if spot_order.status == "rejected" or spot_order.filled_qty <= 0:
            # Invariant 2, with the async case handled: a "rejected" spot leg has
            # no long, so it is safe to stop here. An "open but unfilled" one is
            # NOT safe - it may still fill - so we unwind whatever did land.
            landed = self._filled_base(symbol, float(spot_order.filled_qty or 0.0))
            if landed > 0:
                self.spot.submit(
                    OrderRequest(
                        client_order_id=f"{pair_id}u",
                        symbol=symbol,
                        side="sell",
                        qty=landed,
                        type="market",
                        tag=f"{tag}-unwind",
                    )
                )
            raise PairExecutionError(
                f"spot leg not filled ({spot_order.status}: {spot_order.reason}); "
                f"hedge not sent, {landed} unwound"
            )

        filled = float(spot_order.filled_qty)
        perp_order = self.perp.submit(
            OrderRequest(
                client_order_id=f"{pair_id}p",
                symbol=perp_symbol(symbol),
                side="sell",
                qty=filled,  # invariant 1: the hedge matches what filled
                type="market",
                tag=tag,
            )
        )
        perp_order = self._await_fill(self.perp, perp_order, perp_symbol(symbol))
        if perp_order.status == "rejected" or perp_order.filled_qty <= 0:
            # Invariant 3: unwind the naked long immediately, then fail loudly.
            unwind = self.spot.submit(
                OrderRequest(
                    client_order_id=f"{pair_id}u",
                    symbol=symbol,
                    side="sell",
                    qty=filled,
                    type="market",
                    tag=f"{tag}-unwind",
                )
            )
            raise PairExecutionError(
                f"perp leg not filled ({perp_order.status}: {perp_order.reason}); "
                f"spot unwound ({unwind.status}, {unwind.filled_qty} filled)"
            )

        return PairLegs(
            pair_id=pair_id,
            symbol=symbol,
            base_qty=filled,
            spot_order=spot_order,
            perp_order=perp_order,
            contract_ct_val=self._ct_val(perp_symbol(symbol)),
            spot_entry=float(spot_order.avg_price or spot_price or passive_price or 0.0),
            perp_entry=float(perp_order.avg_price or 0.0),
            opened_ts=int(self._stamp() or 0),
        )

    def _ct_val(self, symbol: str) -> float:
        """Base-currency value of one contract, straight from the venue's market.

        Returns 1.0 when it cannot be read: that is the identity for venues whose
        contract already IS one unit (or for the fake sinks in tests), and an
        unreadable spec must not silently rescale a hedge.
        """
        venue = getattr(self.perp, "venue", None)
        markets = getattr(venue, "ex", None)
        info = ((getattr(markets, "markets", None) or {}).get(symbol) or {}).get("info") or {}
        try:
            value = float(info.get("ctVal") or 0.0)
        except (TypeError, ValueError):
            return 1.0
        return value if value > 0 else 1.0

    def _contract_step(self, symbol: str) -> float:
        """Smallest tradable base-unit step: OKX lot size times contract value."""
        ct_val = self._ct_val(symbol)
        venue = getattr(self.perp, "venue", None)
        markets = getattr(venue, "ex", None)
        market = ((getattr(markets, "markets", None) or {}).get(symbol) or {})
        info = market.get("info") or {}
        raw_lot = info.get("lotSz")
        if raw_lot in (None, ""):
            raw_lot = ((market.get("limits") or {}).get("amount") or {}).get("min")
        if raw_lot in (None, ""):
            raw_lot = (market.get("precision") or {}).get("amount")
        try:
            lot = float(raw_lot or 1.0)
        except (TypeError, ValueError):
            lot = 1.0
        return max(1e-12, ct_val * (lot if lot > 0 else 1.0))

    def _spot_min_qty(self, symbol: str) -> float:
        venue = getattr(self.spot, "venue", None)
        reader = getattr(venue, "min_qty", None)
        if not callable(reader):
            return 0.0
        try:
            return max(0.0, float(reader(symbol) or 0.0))
        except Exception:  # noqa: BLE001 - contract-step dust remains available
            return 0.0

    def is_terminal_dust(self, pair: PairLegs) -> bool:
        """Whether both live legs are too small to trade as a pair any more."""
        spot = self._free_spot_base(pair.symbol, 0.0)
        perp = self._perp_base_held(perp_symbol(pair.symbol))
        if perp is None:
            return False
        threshold = max(
            self._contract_step(perp_symbol(pair.symbol)),
            self._spot_min_qty(pair.symbol),
        )
        return spot < threshold and float(perp) < threshold

    def _filled_base(self, symbol: str, known: float) -> float:
        """How much of `symbol` we actually hold - the honest answer to 'did it fill'.

        Asking the VENUE, not our own order record: after an async fill the record
        can still say 0 while the balance says otherwise, and the balance is what
        determines whether a naked long exists.
        """
        venue = getattr(self.spot, "venue", None)
        reader = getattr(venue, "_free_base", None) or getattr(self.spot, "position_qty", None)
        if callable(reader):
            try:
                return max(known, float(reader(symbol) or 0.0))
            except Exception:  # noqa: BLE001
                return known
        return known

    def _free_spot_base(self, symbol: str, fallback: float) -> float:
        """Return the sellable spot balance, falling back only when unreadable.

        A pair's stored ``spot_order.filled_qty`` is an entry-order snapshot, not
        a durable statement about today's balance. On 2026-11-13 it caused ETC
        and SHIB closes to request a fraction of the held long, while the perp
        leg was reduced in full.
        """
        venue = getattr(self.spot, "venue", None)
        reader = getattr(venue, "_free_base", None)
        if callable(reader):
            try:
                free = reader(symbol)
            except Exception:  # noqa: BLE001 - fall back to the pair record
                free = None
            if free is not None:
                return max(0.0, float(free))
        return max(0.0, float(fallback or 0.0))

    def _perp_base_held(self, symbol: str) -> float | None:
        """Read the venue's perp position in BASE units, if it can be verified."""
        venue = getattr(self.perp, "venue", None)
        direct = getattr(venue, "position_qty", None)
        if callable(direct):
            try:
                qty = direct(symbol)
            except Exception:  # noqa: BLE001 - unknown is safer than assuming flat
                qty = None
            if qty is not None:
                return abs(float(qty))
            # The direct endpoint may fail independently from the account
            # snapshot. Fall through to the snapshot before treating the hedge
            # as unknown; otherwise a dust pair retries forever on a transient
            # positions call.
        snapshot = getattr(venue, "account_snapshot", None)
        if not callable(snapshot):
            return None
        try:
            account = snapshot()
            if isinstance(account, dict):
                raw_position = (account.get("positions") or {}).get(symbol)
                if raw_position is None:
                    return 0.0
                return abs(float(raw_position)) * self._ct_val(symbol)
            position = (getattr(account, "positions", {}) or {}).get(symbol)
        except Exception:  # noqa: BLE001 - caller keeps the pair if it cannot verify
            return None
        if position is None:
            return 0.0
        contracts = abs(float(getattr(position, "qty", 0.0) or 0.0))
        ct_val = float(getattr(position, "ct_val", 0.0) or self._ct_val(symbol))
        return contracts * ct_val

    def close_pair(self, pair: PairLegs, *, tag: str = "carry-exit") -> tuple[Order, Order]:
        """Buy back the perp (reduceOnly) then sell the spot.

        Perp first: if the buy-back fails, the long is still hedged and the money
        is still (approximately) flat. Selling spot first would leave a naked
        short, which is the more dangerous of the two half-states. When the full
        spot balance will not fit inside ``close_max_impact_bps``, only the safe
        prefix is reduced on each pass; every stage re-reads both legs and the
        spot book before sending anything.
        """
        base_qty = max(float(pair.base_qty or 0.0), float(pair.spot_filled or 0.0))
        if base_qty <= 0:
            raise PairExecutionError("pair has no positive base size to close")
        self.last_close_was_dust = False

        # A stored entry-order filled_qty is not a durable statement about the
        # current balance. Read the sellable venue balance and cap it at the
        # audited pair size; this also makes a retry after a partial close work.
        spot_qty = min(base_qty, self._free_spot_base(pair.symbol, base_qty))

        perp_name = perp_symbol(pair.symbol)
        venue_perp_qty = self._perp_base_held(perp_name)
        perp_remaining = pair.perp_filled or base_qty
        contract_ct_val = self._ct_val(perp_name)
        contract_step = self._contract_step(perp_name)
        dust_threshold = max(contract_step, self._spot_min_qty(pair.symbol))
        if (
            venue_perp_qty is not None
            and spot_qty < dust_threshold
            and float(venue_perp_qty) < dust_threshold
        ):
            self.last_close_was_dust = True
            return (
                self._merge_stage_orders([], pair.symbol, "sell"),
                self._merge_stage_orders([], perp_name, "buy"),
            )
        if spot_qty <= 0:
            raise PairExecutionError(f"{pair.symbol} spot leg is already flat")
        # A venue can only hedge whole contracts, so one full contract of
        # unpaired spot is expected; allow two for fee/rounding residue.
        mismatch_tolerance = max(1e-9, spot_qty * 1e-3, contract_step * 2.0)
        if venue_perp_qty is not None:
            if venue_perp_qty > 0 and abs(float(venue_perp_qty) - spot_qty) > mismatch_tolerance:
                raise PairExecutionError(
                    f"leg size mismatch: spot={spot_qty:g} perp={venue_perp_qty:g}; "
                    "refusing to close either side"
                )
            perp_remaining = float(venue_perp_qty)

        tolerance = max(1e-9, spot_qty * 1e-9)
        spot_orders: list[Order] = []
        perp_orders: list[Order] = []
        tracked_spot = spot_qty
        for stage_no in range(1, self.close_max_stages + 1):
            spot_remaining = min(
                base_qty,
                self._free_spot_base(pair.symbol, tracked_spot),
            )
            if spot_remaining <= tolerance:
                if perp_remaining > mismatch_tolerance:
                    raise PairExecutionError(
                        f"spot leg is flat but perp still holds {perp_remaining:g} {perp_name}; "
                        "refusing to leave a naked short"
                    )
                break

            latest_perp = self._perp_base_held(perp_name)
            if latest_perp is not None:
                perp_remaining = float(latest_perp)
            if (
                spot_remaining < dust_threshold
                and perp_remaining < dust_threshold
            ):
                self.last_close_was_dust = True
                break

            common = min(spot_remaining, perp_remaining)
            if common > tolerance:
                allowed, _impact, limit_price = self._spot_exit_capacity(pair.symbol, common)
                stage_qty = self._floor_to_contract_step(allowed, contract_step)
                if stage_qty <= 0:
                    raise PairExecutionError(
                        f"safe spot batch {allowed:g} is smaller than one perp contract "
                        f"({contract_step:g} base); hedge left intact"
                    )

                stage_id = self._next_id("C")
                perp_order = self._close_perp(stage_id, perp_name, stage_qty, tag)
                perp_order = self._await_fill(
                    self.perp,
                    perp_order,
                    perp_name,
                    target_qty=stage_qty,
                    fill_qty_scale=contract_ct_val,
                )
                perp_filled_base = float(perp_order.filled_qty or 0.0) * contract_ct_val
                stage_tolerance = max(1e-9, stage_qty * 1e-9)
                if perp_filled_base + stage_tolerance < stage_qty:
                    raise PairExecutionError(
                        f"perp close incomplete ({perp_filled_base} of {stage_qty} base) "
                        f"in stage {stage_no}; spot left unchanged"
                    )
                perp_remaining = max(0.0, perp_remaining - perp_filled_base)
                perp_orders.append(perp_order)

                spot_order = self._sell_spot_stage(
                    stage_id,
                    pair.symbol,
                    stage_qty,
                    tag,
                    stage_no,
                    spot_remaining,
                    contract_step,
                    limit_price,
                    contract_ct_val,
                )
                spot_orders.append(spot_order)
                tracked_spot = max(
                    0.0,
                    tracked_spot - float(spot_order.filled_qty or 0.0),
                )
            else:
                # A retry can legitimately find the hedge already flat while a
                # spot residual remains from an earlier interrupted close.
                allowed, _impact, limit_price = self._spot_exit_capacity(
                    pair.symbol,
                    spot_remaining,
                )
                stage_id = self._next_id("C")
                spot_order = self._sell_spot_stage(
                    stage_id,
                    pair.symbol,
                    allowed,
                    tag,
                    stage_no,
                    spot_remaining,
                    contract_step,
                    limit_price,
                    contract_ct_val,
                )
                spot_orders.append(spot_order)
                tracked_spot = max(
                    0.0,
                    tracked_spot - float(spot_order.filled_qty or 0.0),
                )

            if self.close_stage_delay_seconds > 0:
                time.sleep(self.close_stage_delay_seconds)
        else:
            raise PairExecutionError(
                f"staged close exceeded {self.close_max_stages} stages; "
                "pair state retained for the next retry"
            )

        remaining = self._free_spot_base(pair.symbol, 0.0)
        if remaining >= contract_step:
            raise PairExecutionError(
                f"spot close left {remaining:g} {pair.symbol}; pair state retained for retry"
            )
        if perp_remaining >= contract_step:
            raise PairExecutionError(
                f"spot is flat but perp still holds {perp_remaining:g} {perp_name}; "
                "pair state retained"
            )
        if remaining > tolerance or perp_remaining > tolerance:
            self.last_close_was_dust = True
        spot_total = self._merge_stage_orders(spot_orders, pair.symbol, "sell")
        perp_total = self._merge_stage_orders(perp_orders, perp_name, "buy")
        return spot_total, perp_total

    def _spot_exit_capacity(
        self,
        symbol: str,
        requested: float,
    ) -> tuple[float, float, float | None]:
        """Maximum sellable quantity within the configured impact cap.

        Venues that expose ``max_exit_qty`` answer in one order-book read. The
        fallback keeps lightweight fakes and other venue adapters usable by
        binary-searching their impact probe. Adapters with no book capability
        retain their prior behaviour; the live CCXT adapter always exposes one.
        """
        venue = getattr(self.spot, "venue", None)
        stage_cap = min(self.close_max_impact_bps, self.close_stage_target_impact_bps)
        direct_order = getattr(venue, "max_exit_order", None)
        if callable(direct_order):
            try:
                answer = direct_order(
                    symbol,
                    requested,
                    side="sell",
                    max_impact_bps=stage_cap,
                )
            except Exception as exc:  # noqa: BLE001 - unreadable book is not a pass
                raise PairExecutionError(
                    f"cannot verify spot exit depth: {type(exc).__name__}: {exc}"
                ) from exc
            if answer:
                allowed, impact, limit_price = answer
                allowed = min(float(requested), max(0.0, float(allowed)))
                if allowed > 0 and float(impact) <= stage_cap + 1e-12:
                    return allowed, float(impact), float(limit_price)

        direct = getattr(venue, "max_exit_qty", None)
        if callable(direct):
            try:
                answer = direct(
                    symbol,
                    requested,
                    side="sell",
                    max_impact_bps=stage_cap,
                )
            except Exception as exc:  # noqa: BLE001 - unreadable book is not a pass
                raise PairExecutionError(
                    f"cannot verify spot exit depth: {type(exc).__name__}: {exc}"
                ) from exc
            if not answer:
                raise PairExecutionError(
                    f"spot exit has no safe executable depth for {requested:g} {symbol}; "
                    "hedge left intact"
                )
            allowed, impact = answer
            allowed = min(float(requested), max(0.0, float(allowed)))
            if allowed <= 0 or float(impact) > stage_cap + 1e-12:
                raise PairExecutionError(
                    f"spot exit impact {float(impact):.1f} bps exceeds "
                    f"stage cap {stage_cap:.1f} bps; hedge left intact"
                )
            return allowed, float(impact), None

        probe = getattr(venue, "entry_impact_bps", None)
        if not callable(probe):
            return requested, 0.0, None

        initial: float | None
        try:
            initial = probe(symbol, requested, "sell")
        except Exception as exc:  # noqa: BLE001
            raise PairExecutionError(
                f"cannot verify spot exit depth: {type(exc).__name__}: {exc}"
            ) from exc
        if initial is not None and float(initial) <= stage_cap:
            return requested, float(initial), None

        best_qty = 0.0
        best_impact: float | None = None
        low, high = 0.0, float(requested)
        for _ in range(48):
            candidate = (low + high) / 2.0
            if candidate <= 0:
                break
            try:
                impact = probe(symbol, candidate, "sell")
            except Exception as exc:  # noqa: BLE001
                raise PairExecutionError(
                    f"cannot verify spot exit depth: {type(exc).__name__}: {exc}"
                ) from exc
            if impact is not None and float(impact) <= stage_cap:
                best_qty, best_impact = candidate, float(impact)
                low = candidate
            else:
                high = candidate
        if best_qty <= 0 or best_impact is None:
            if initial is None:
                raise PairExecutionError(
                    f"spot exit has no safe executable depth for {requested:g} {symbol}; "
                    "hedge left intact"
                )
            raise PairExecutionError(
                f"spot exit impact {float(initial):.1f} bps exceeds "
                f"stage cap {stage_cap:.1f} bps; hedge left intact"
            )
        return best_qty, best_impact, None

    @staticmethod
    def _floor_to_contract_step(qty: float, step: float) -> float:
        if qty <= 0 or step <= 0:
            return 0.0
        tolerance = max(1e-12, abs(qty) * 1e-9)
        contracts = math.floor((qty + tolerance) / step)
        return max(0.0, contracts * step)

    def _sell_spot_stage(
        self,
        stage_id: str,
        symbol: str,
        qty: float,
        tag: str,
        stage_no: int,
        before_spot: float,
        contract_step: float,
        limit_price: float | None,
        contract_ct_val: float,
    ) -> Order:
        order_type = "limit" if limit_price is not None else "market"
        order = self.spot.submit(
            OrderRequest(
                client_order_id=f"{stage_id}s",
                symbol=symbol,
                side="sell",
                qty=qty,
                type=order_type,
                price=limit_price,
                ioc=limit_price is not None,
                tag=tag,
            )
        )
        order = self._await_fill(
            self.spot,
            order,
            symbol,
            target_qty=qty,
        )
        tolerance = max(1e-9, qty * 1e-9)
        if float(order.filled_qty or 0.0) + tolerance < qty:
            order = self._settle_incomplete_spot_order(order, symbol, stage_no)
            after_spot = self._free_spot_base(
                symbol,
                max(0.0, before_spot - float(order.filled_qty or 0.0)),
            )
            sold = min(qty, max(0.0, before_spot - after_spot))
            sold = max(sold, float(order.filled_qty or 0.0))
            shortfall = max(0.0, qty - sold)
            restore_qty = self._floor_to_contract_step(shortfall, contract_step)
            restored = 0.0
            if restore_qty > 0:
                restored = self._restore_stage_hedge(
                    stage_id,
                    symbol,
                    restore_qty,
                    tag,
                    contract_ct_val,
                )
            raise PairExecutionError(
                f"spot close incomplete ({sold:g} of {qty:g}) in stage {stage_no}; "
                f"re-hedged {restored:g} base, pair state retained"
            )
        return order

    def _settle_incomplete_spot_order(self, order: Order, symbol: str, stage_no: int) -> Order:
        """Cancel a partial spot exit and wait until the venue says it is terminal.

        Re-hedging before this proof would be unsafe: a still-live remainder could
        fill after we restored the short and turn the compensation into excess
        hedge.
        """
        # Submit-time rejection is already terminal proof: the venue accepted
        # nothing, so there is no remainder that can fill later. This also covers
        # IOC price-limit rejections, whose order id does not exist for polling.
        if order.status in ("rejected", "canceled"):
            return order
        probe = getattr(self.spot, "order_state", None)
        cancel = getattr(self.spot, "cancel", None)
        state = None
        for _ in range(6):
            if callable(probe):
                try:
                    state = probe(order.client_order_id, symbol)
                except Exception:  # noqa: BLE001 - retry before declaring state
                    state = None
            if state is not None and str(state[0]) in ("canceled", "rejected", "filled"):
                status, filled = state
                return replace(
                    order,
                    filled_qty=max(float(order.filled_qty or 0.0), float(filled or 0.0)),
                    status=str(status),
                )
            if callable(cancel):
                try:
                    cancel(order.client_order_id, symbol)
                except Exception:  # noqa: BLE001 - re-read below
                    pass
            time.sleep(0.5)
        raise PairExecutionError(
            f"spot stage {stage_no} did not reach a terminal state; "
            "hedge compensation blocked to avoid over-hedging"
        )

    def _restore_stage_hedge(
        self,
        stage_id: str,
        spot_symbol: str,
        qty: float,
        tag: str,
        contract_ct_val: float,
    ) -> float:
        """Re-open the small short removed by a partially failed spot slice."""
        perp_name = perp_symbol(spot_symbol)
        order = self.perp.submit(
            OrderRequest(
                client_order_id=f"{stage_id}r",
                symbol=perp_name,
                side="sell",
                qty=qty,
                type="market",
                position_side="short",
                tag=f"{tag}-restage",
            )
        )
        if order.status == "rejected":
            raise PairExecutionError(
                f"spot stage partially filled and hedge restore was rejected: {order.reason}"
            )
        order = self._await_fill(
            self.perp,
            order,
            perp_name,
            target_qty=qty,
            fill_qty_scale=contract_ct_val,
        )
        filled_base = float(order.filled_qty or 0.0) * contract_ct_val
        tolerance = max(1e-9, qty * 1e-9)
        if filled_base + tolerance < qty:
            raise PairExecutionError(
                f"spot stage partially filled and hedge restore was incomplete "
                f"({filled_base:g} of {qty:g} base)"
            )
        return filled_base

    @staticmethod
    def _merge_stage_orders(orders: list[Order], symbol: str, side: str) -> Order:
        if not orders:
            return Order(
                client_order_id=f"staged-{side}-none",
                symbol=symbol,
                side=side,
                qty=0.0,
                status="filled",
                filled_qty=0.0,
                reason="already flat",
            )
        filled = sum(float(order.filled_qty or 0.0) for order in orders)
        notional = sum(
            float(order.filled_qty or 0.0) * float(order.avg_price or 0.0)
            for order in orders
        )
        return Order(
            client_order_id=f"staged-{side}-{len(orders)}",
            symbol=symbol,
            side=side,
            qty=sum(float(order.qty or 0.0) for order in orders),
            status="filled",
            filled_qty=filled,
            avg_price=notional / filled if filled > 0 else 0.0,
            reason=f"{len(orders)} stage(s)",
        )

    def _close_perp(
        self,
        pair_id: str,
        symbol: str,
        qty: float,
        tag: str,
    ) -> Order:
        # Tell the venue which side this position is on BEFORE buying it back.
        # OKX is in long/short mode, so `posSide` decides whether "buy" closes the
        # short or OPENS A LONG. Explicit order-level intent must survive wrappers.
        venue = getattr(self.perp, "venue", None)
        if venue is not None:
            try:
                setattr(venue, "default_pos_side", "short")
            except Exception:  # noqa: BLE001 - a sink without the attribute is fine
                pass
        order = self.perp.submit(
            OrderRequest(
                client_order_id=f"{pair_id}p",
                symbol=symbol,
                side="buy",
                qty=qty,
                type="market",
                reduce_only=True,
                position_side="short",
                tag=tag,
            )
        )
        if order.status == "rejected":
            raise PairExecutionError(
                f"could not close the perp leg ({order.reason}); spot left hedged on purpose"
            )
        return order

    @staticmethod
    def funding_edge_bps(daily_bps: float, round_trip_bps: float, hold_days: float) -> float:
        """Net bps from carrying for `hold_days` at `daily_bps` of funding.

        The decision rule for opening a pair, in one line: the funding collected
        over the intended hold has to beat the measured round trip. Anything else
        is a bet on the price, which is the thing the pair is built to remove.
        """
        return daily_bps * hold_days - round_trip_bps
