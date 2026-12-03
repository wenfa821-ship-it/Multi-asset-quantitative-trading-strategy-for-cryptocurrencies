"""Pair-level mark-to-market guard for carry positions.

Carry is one economic position made of two venue legs: spot long plus perp
short. A price stop on either leg alone destroys the hedge, so the risk triggers
must be evaluated on the matched pair:

    net_pnl = qty * (spot_mark - spot_entry)
            + qty * (perp_entry - perp_mark)

Thresholds are expressed in basis points of the pair's spot notional. This keeps
the percentage comparable to the strategy's entry edge and avoids inflating the
number by dividing by the smaller perp margin.

The guard is deliberately pure. The runner owns order execution and state
persistence; this module only decides whether the pair should remain open.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True, slots=True)
class PairGuardPolicy:
    enabled: bool = False
    trail_arm_bps: float = 100.0
    trail_gap_bps: float = 30.0
    stop_loss_bps: float = 60.0
    take_profit_bps: float = 0.0
    min_hold_hours: float = 24.0

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> "PairGuardPolicy":
        def number(name: str, default: float) -> float:
            try:
                return float(params.get(name, default))
            except (TypeError, ValueError):
                return default

        enabled = str(params.get("pair_guard_enabled", "false")).lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        return cls(
            enabled=enabled,
            trail_arm_bps=max(0.0, number("pair_guard_trail_arm_bps", 100.0)),
            trail_gap_bps=max(0.0, number("pair_guard_trail_gap_bps", 30.0)),
            stop_loss_bps=max(0.0, number("pair_guard_stop_loss_bps", 60.0)),
            take_profit_bps=max(0.0, number("pair_guard_take_profit_bps", 0.0)),
            min_hold_hours=max(0.0, number("pair_guard_min_hold_hours", 24.0)),
        )


@dataclass(frozen=True, slots=True)
class PairMark:
    matched_qty: float
    spot_entry: float
    perp_entry: float
    spot_mark: float
    perp_mark: float
    spot_pnl: float
    perp_pnl: float
    net_pnl: float
    net_bps: float
    entry_notional: float


@dataclass(frozen=True, slots=True)
class PairGuardDecision:
    action: str
    reason: str
    high_water_bps: float
    mark: PairMark | None

    @property
    def should_close(self) -> bool:
        return self.action in (
            "hard_take_profit",
            "trailing_profit_lock",
            "loss_guard",
        )


def mark_pair(
    matched_qty: float,
    spot_entry: float,
    perp_entry: float,
    spot_mark: float,
    perp_mark: float,
) -> PairMark | None:
    """Mark a matched spot-long / perp-short pair in dollars and bps.

    Returns ``None`` when any price or quantity is unusable. "Cannot price the
    pair" must never be interpreted as a safe zero-PnL observation.
    """
    values = (matched_qty, spot_entry, perp_entry, spot_mark, perp_mark)
    if any(float(value) <= 0.0 for value in values):
        return None
    qty = float(matched_qty)
    spot_entry = float(spot_entry)
    perp_entry = float(perp_entry)
    spot_mark = float(spot_mark)
    perp_mark = float(perp_mark)
    entry_notional = qty * spot_entry
    spot_pnl = qty * (spot_mark - spot_entry)
    perp_pnl = qty * (perp_entry - perp_mark)
    net_pnl = spot_pnl + perp_pnl
    return PairMark(
        matched_qty=qty,
        spot_entry=spot_entry,
        perp_entry=perp_entry,
        spot_mark=spot_mark,
        perp_mark=perp_mark,
        spot_pnl=spot_pnl,
        perp_pnl=perp_pnl,
        net_pnl=net_pnl,
        net_bps=10_000.0 * net_pnl / entry_notional,
        entry_notional=entry_notional,
    )


def evaluate_pair_guard(
    mark: PairMark | None,
    policy: PairGuardPolicy,
    *,
    opened_ts_ms: int,
    now_ts_ms: int,
    high_water_bps: float = 0.0,
) -> PairGuardDecision:
    """Evaluate one pair against fixed and trailing pair-level thresholds.

    Precedence is intentionally conservative:

    1. hard loss guard;
    2. optional hard take-profit;
    3. trailing profit lock after the pair has first earned ``trail_arm_bps``.

    The minimum hold applies to every rule. Funding carry is not a scalp, and a
    newly opened pair can show a basis bounce before its economic thesis has had
    time to breathe.
    """
    if mark is None:
        return PairGuardDecision("hold", "pair mark unavailable", high_water_bps, None)

    previous_high = max(0.0, float(high_water_bps))
    current_high = max(previous_high, mark.net_bps)
    age_hours = max(0.0, (float(now_ts_ms) - float(opened_ts_ms)) / 3_600_000.0)
    if opened_ts_ms <= 0 or age_hours < policy.min_hold_hours:
        return PairGuardDecision("hold", "minimum hold not reached", current_high, mark)

    if policy.stop_loss_bps > 0 and mark.net_bps <= -policy.stop_loss_bps:
        return PairGuardDecision(
            "loss_guard",
            f"pair net {mark.net_bps:.2f} bps <= -{policy.stop_loss_bps:.2f}",
            current_high,
            mark,
        )

    if policy.take_profit_bps > 0 and mark.net_bps >= policy.take_profit_bps:
        return PairGuardDecision(
            "hard_take_profit",
            f"pair net {mark.net_bps:.2f} bps >= {policy.take_profit_bps:.2f}",
            current_high,
            mark,
        )

    armed = (
        policy.trail_arm_bps > 0
        and current_high >= policy.trail_arm_bps
        and policy.trail_gap_bps > 0
    )
    if armed and mark.net_bps <= current_high - policy.trail_gap_bps:
        return PairGuardDecision(
            "trailing_profit_lock",
            (
                f"pair net {mark.net_bps:.2f} bps gave back "
                f"{current_high - mark.net_bps:.2f} bps from {current_high:.2f}"
            ),
            current_high,
            mark,
        )

    return PairGuardDecision("hold", "pair guard not triggered", current_high, mark)
