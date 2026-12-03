#!/usr/bin/env python3
"""Attribute the full OKX demo history to the strategy that opened each leg."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics as st
from collections import defaultdict
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parents[1]

STRATEGIES = {
    "trend_breakout",
    "trend_pullback",
    "mean_reversion",
    "new_listing_breakout",
    "trend_breakout_daily",
    "perp_trend_funding",
}
CARRY_PREFIXES = ("carry", "options-funding", "btc-premium-inventory")
MANUAL_LABELS = {"ccxt", "manual-reconcile", "adopted", ""}
PHASES = (
    ("方向性策略 / 执行止血", "2026-09-30T00:00:00+08:00", "2026-10-08T00:00:00+08:00"),
    ("carry 扩容", "2026-10-08T00:00:00+08:00", "2026-11-10T00:00:00+08:00"),
    ("carry 防护加固", "2026-11-10T00:00:00+08:00", None),
)


def _ts(value: str) -> int:
    return int(dt.datetime.fromisoformat(value).timestamp() * 1000)


def load_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if isinstance(row, dict):
            rows.append(row)
    return rows


def strategy_for_order(order: dict[str, Any] | None) -> str:
    request = (order or {}).get("request") or {}
    tag = str(request.get("tag") or (order or {}).get("tag") or "")
    base = tag.split(":", 1)[0]
    if base in STRATEGIES:
        return base
    if base.startswith(CARRY_PREFIXES):
        return "carry_funding"
    if base in MANUAL_LABELS:
        return "manual_untagged"
    return base or "manual_untagged"


def _fee_usd(fill: dict[str, Any]) -> float:
    fee = float(fill.get("fee") or 0.0)
    base = str(fill.get("symbol") or "").split("/", 1)[0].split(":", 1)[0]
    if fee and str(fill.get("fee_ccy") or "") == base:
        return fee * float(fill.get("price") or 0.0)
    return fee


def _contract_sizes(
    rows: list[dict[str, Any]],
) -> dict[str, float]:
    orders = {
        str(row["client_order_id"]): row
        for row in rows
        if row.get("kind") == "order" and row.get("client_order_id")
    }
    filled: dict[str, float] = defaultdict(float)
    for row in rows:
        if row.get("kind") == "fill" and row.get("client_order_id"):
            filled[str(row["client_order_id"])] += float(row.get("qty") or 0.0)
    ratios: dict[str, list[float]] = defaultdict(list)
    for client_id, order in orders.items():
        symbol = str(order.get("symbol") or "")
        qty = filled.get(client_id, 0.0)
        if ":" not in symbol or qty <= 0:
            continue
        ratio = float(order.get("qty") or 0.0) / qty
        if 1e-8 <= ratio <= 1e8:
            ratios[symbol].append(ratio)
    return {symbol: float(st.median(values)) for symbol, values in ratios.items()}


def _blank_strategy() -> dict[str, float]:
    return {
        "realized_gross": 0.0,
        "unrealized": 0.0,
        "fees": 0.0,
        "funding": 0.0,
        "closed_notional": 0.0,
        "open_notional": 0.0,
        "closed_trades": 0.0,
        "wins": 0.0,
    }


def analyse(rows: list[dict[str, Any]]) -> dict[str, Any]:
    orders = {
        str(row["client_order_id"]): row
        for row in rows
        if row.get("kind") == "order" and row.get("client_order_id")
    }
    contract_sizes = _contract_sizes(rows)
    stats: dict[str, dict[str, float]] = defaultdict(_blank_strategy)
    positions: dict[str, dict[str, Any]] = {}
    last_strategy: dict[str, str] = {}

    fills = [row for row in rows if row.get("kind") == "fill"]
    funding = [row for row in rows if row.get("kind") == "funding"]
    events: list[tuple[int, int, str, dict[str, Any]]] = []
    for fill in fills:
        events.append((int(fill.get("ts") or 0), 0, "fill", fill))
    for bill in funding:
        events.append(
            (
                int(bill.get("bill_ts") or bill.get("ts") or 0),
                1,
                "funding",
                bill,
            )
        )

    ordered_events = sorted(
        events,
        key=lambda item: (
            item[0],
            item[1],
            str(item[3].get("bill_id") or item[3].get("client_order_id") or ""),
        ),
    )
    for _, _, kind, event in ordered_events:
        symbol = str(event.get("symbol") or "")
        if not symbol:
            continue
        if kind == "funding":
            amount = float(event.get("amount") or 0.0)
            state = positions.get(symbol) or {}
            strategy = state.get("strategy") or last_strategy.get(symbol, "unattributed")
            stats[strategy]["funding"] += amount
            continue

        qty = float(event.get("qty") or 0.0)
        price = float(event.get("price") or 0.0)
        if qty <= 0 or price <= 0:
            continue
        unit = contract_sizes.get(symbol, 1.0) if ":" in symbol else 1.0
        signed = qty * unit * (1.0 if event.get("side") == "buy" else -1.0)
        fee = _fee_usd(event)
        order = orders.get(str(event.get("client_order_id") or ""))
        fill_strategy = strategy_for_order(order)
        state = positions.setdefault(
            symbol,
            {
                "qty": 0.0,
                "entry_qty": 0.0,
                "avg": 0.0,
                "strategy": "",
                "entry_notional": 0.0,
                "trade_gross": 0.0,
                "trade_fees": 0.0,
            },
        )
        old_qty = float(state["qty"])
        if abs(old_qty) < 1e-12:
            state.update(
                qty=signed,
                entry_qty=abs(signed),
                avg=price,
                strategy=fill_strategy,
                entry_notional=abs(signed) * price,
                trade_gross=0.0,
                trade_fees=fee,
            )
            last_strategy[symbol] = fill_strategy
            stats[fill_strategy]["fees"] += fee
            continue

        if old_qty * signed > 0:
            new_qty = old_qty + signed
            state["avg"] = (
                abs(old_qty) * float(state["avg"]) + abs(signed) * price
            ) / abs(new_qty)
            state["qty"] = new_qty
            state["entry_qty"] = float(state["entry_qty"]) + abs(signed)
            state["entry_notional"] = float(state["entry_notional"]) + abs(signed) * price
            state["trade_fees"] = float(state["trade_fees"]) + fee
            stats[state["strategy"]]["fees"] += fee
            continue

        close_qty = min(abs(old_qty), abs(signed))
        gross = (
            (price - float(state["avg"])) * close_qty
            if old_qty > 0
            else (float(state["avg"]) - price) * close_qty
        )
        strategy = str(state["strategy"])
        stats[strategy]["realized_gross"] += gross
        stats[strategy]["fees"] += fee
        state["trade_gross"] = float(state["trade_gross"]) + gross
        state["trade_fees"] = float(state["trade_fees"]) + fee * close_qty / abs(signed)
        state["qty"] = old_qty + signed

        residue = max(1e-9, float(state["entry_qty"]) * 1e-6)
        if abs(float(state["qty"])) <= residue:
            stats[strategy]["closed_trades"] += 1
            net = float(state["trade_gross"]) - float(state["trade_fees"])
            stats[strategy]["wins"] += net > 0
            stats[strategy]["closed_notional"] += float(state["entry_notional"])
            state.update(
                qty=0.0,
                entry_qty=0.0,
                avg=0.0,
                strategy="",
                entry_notional=0.0,
                trade_gross=0.0,
                trade_fees=0.0,
            )
        elif float(state["qty"]) * old_qty < 0:
            state.update(
                qty=float(state["qty"]),
                entry_qty=abs(float(state["qty"])),
                avg=price,
                strategy=fill_strategy,
                entry_notional=abs(float(state["qty"])) * price,
                trade_gross=0.0,
                trade_fees=fee * (abs(signed) - close_qty) / abs(signed),
            )
            last_strategy[symbol] = fill_strategy

    equity = [row for row in rows if row.get("kind") == "equity"]
    last_equity = equity[-1] if equity else {}
    marks = last_equity.get("marks") or {}
    for symbol, state in positions.items():
        qty = float(state.get("qty") or 0.0)
        if abs(qty) <= max(1e-9, float(state.get("entry_qty") or 0.0) * 1e-6):
            continue
        mark = float(
            marks.get(symbol)
            or marks.get(symbol.split(":", 1)[0])
            or state.get("avg")
            or 0.0
        )
        strategy = str(state.get("strategy") or "unattributed")
        unrealized = (mark - float(state.get("avg") or 0.0)) * qty
        stats[strategy]["unrealized"] += unrealized
        stats[strategy]["open_notional"] += float(state.get("entry_notional") or 0.0)

    rows_out = []
    for strategy, values in stats.items():
        total = (
            values["realized_gross"]
            - values["fees"]
            + values["unrealized"]
            + values["funding"]
        )
        closed = int(values["closed_trades"])
        notional = values["closed_notional"] or values["open_notional"]
        rows_out.append(
            {
                "strategy": strategy,
                "closed_trades": closed,
                "wins": int(values["wins"]),
                "win_rate": round(100.0 * values["wins"] / closed, 1) if closed else 0.0,
                "realized_gross": round(values["realized_gross"], 2),
                "unrealized": round(values["unrealized"], 2),
                "fees": round(values["fees"], 2),
                "funding": round(values["funding"], 2),
                "total": round(total, 2),
                "notional": round(notional, 2),
                "return_pct": round(100.0 * total / notional, 3) if notional else 0.0,
            }
        )
    rows_out.sort(key=lambda row: (-row["total"], row["strategy"]))

    if equity:
        start = float(equity[0]["equity"])
        end = float(equity[-1]["equity"])
        peak = start
        max_dd = 0.0
        for row in equity:
            value = float(row["equity"])
            peak = max(peak, value)
            max_dd = max(max_dd, 100.0 * (peak - value) / peak if peak else 0.0)
        days = {
            dt.datetime.fromtimestamp(
                float(row["ts"]) / 1000,
                dt.timezone(dt.timedelta(hours=8)),
            ).date()
            for row in equity
        }
    else:
        start = end = peak = max_dd = 0.0
        days = set()

    total_fees = sum(_fee_usd(row) for row in fills)
    total_funding = sum(float(row.get("amount") or 0.0) for row in funding)
    attributed = sum(row["total"] for row in rows_out)
    equity_delta = end - start
    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "window": {
            "start": dt.datetime.fromtimestamp(
                float(equity[0]["ts"]) / 1000, dt.timezone.utc
            ).isoformat()
            if equity
            else "",
            "end": dt.datetime.fromtimestamp(
                float(equity[-1]["ts"]) / 1000, dt.timezone.utc
            ).isoformat()
            if equity
            else "",
            "cst_days": len(days),
        },
        "equity": {
            "start": round(start, 2),
            "end": round(end, 2),
            "delta": round(equity_delta, 2),
            "return_pct": round(100.0 * equity_delta / start, 3) if start else 0.0,
            "peak": round(peak, 2),
            "max_drawdown_pct": round(max_dd, 3),
        },
        "fills": {
            "count": len(fills),
            "fees": round(total_fees, 2),
            "funding": round(total_funding, 2),
        },
        "attribution": {
            "total": round(attributed, 2),
            "other": round(equity_delta - attributed, 2),
            "rows": rows_out,
        },
        "phases": _phase_summary(rows),
    }


def _phase_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    equity = [row for row in rows if row.get("kind") == "equity"]
    if not equity:
        return []

    def at(boundary: int) -> dict[str, Any]:
        candidates = [row for row in equity if int(row.get("ts") or 0) <= boundary]
        return candidates[-1] if candidates else equity[0]

    out = []
    for name, raw_start, raw_end in PHASES:
        start_ts = _ts(raw_start)
        end_ts = _ts(raw_end) if raw_end else int(equity[-1]["ts"])
        cst = dt.timezone(dt.timedelta(hours=8))
        start_row, end_row = at(start_ts), at(end_ts)
        phase_fills = [
            row
            for row in rows
            if row.get("kind") == "fill" and start_ts <= int(row.get("ts") or 0) <= end_ts
        ]
        phase_funding = [
            row
            for row in rows
            if row.get("kind") == "funding"
            and start_ts <= int(row.get("bill_ts") or row.get("ts") or 0) <= end_ts
        ]
        out.append(
            {
                "name": name,
                "start": raw_start[:10],
                "end": dt.datetime.fromtimestamp(end_ts / 1000, cst).date().isoformat(),
                "equity_start": round(float(start_row["equity"]), 2),
                "equity_end": round(float(end_row["equity"]), 2),
                "delta": round(float(end_row["equity"]) - float(start_row["equity"]), 2),
                "fills": len(phase_fills),
                "fees": round(sum(_fee_usd(row) for row in phase_fills), 2),
                "funding": round(
                    sum(float(row.get("amount") or 0.0) for row in phase_funding), 2
                ),
            }
        )
    return out


def markdown(report: dict[str, Any]) -> str:
    equity = report["equity"]
    attribution = report["attribution"]
    lines = [
        "# 上线至今策略复盘",
        "",
        f"生成于 {report['generated_at']}；账本窗口 {report['window']['start'][:10]} "
        f"→ {report['window']['end'][:10]}，覆盖 {report['window']['cst_days']} 个 CST 交易日。",
        "",
        "## 结论",
        "",
        f"- 权益 ${equity['start']:,.2f} → ${equity['end']:,.2f}，"
        f"变化 **${equity['delta']:+,.2f} / {equity['return_pct']:+.2f}%**，"
        f"最大回撤 **{equity['max_drawdown_pct']:.2f}%**。",
        f"- 成交 {report['fills']['count']} 笔，手续费 **${report['fills']['fees']:,.2f}**；"
        f"资金费 **${report['fills']['funding']:+,.2f}**。",
        f"- 按开仓策略归因合计 **${attribution['total']:+,.2f}**，"
        f"账户外部/未归因净变化 **${attribution['other']:+,.2f}**。",
        "",
        "## 策略归因",
        "",
        "| 策略 | 平仓腿/回合 | 胜率 | 已实现毛额 | 浮动 | 手续费 | 资金费 | 合计 | 名义回报 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in attribution["rows"]:
        lines.append(
            f"| `{row['strategy']}` | {row['closed_trades']} | {row['win_rate']:.1f}% | "
            f"{row['realized_gross']:+.2f} | {row['unrealized']:+.2f} | "
            f"{row['fees']:.2f} | {row['funding']:+.2f} | **{row['total']:+.2f}** | "
            f"{row['return_pct']:+.3f}% |"
        )
    lines.extend(
        [
            "",
            "## 阶段",
            "",
            "| 阶段 | 日期 | 权益变化 | 成交 | 手续费 | 资金费 |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for phase in report["phases"]:
        lines.append(
            f"| {phase['name']} | {phase['start']} → {phase['end']} | "
            f"${phase['delta']:+,.2f} | {phase['fills']} | ${phase['fees']:.2f} | "
            f"${phase['funding']:+,.2f} |"
        )
    lines.extend(
        [
            "",
            "## 解释纪律",
            "",
            "- `carry_funding` 的合计包含现货腿、永续腿、手续费和资金费，不能用单腿盈亏评价。",
            "- 模拟盘资金费账单不是实盘费率；任何收益率结论必须另看公开费率口径。",
            "- `manual_untagged` 是历史迁移/对账成交，不是策略业绩。",
            "- 账户外部/未归因净变化不能算作策略收益。",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", default="data/ledger.okx_demo.jsonl")
    parser.add_argument("--out", default="reports/strategy-retrospective.md")
    parser.add_argument("--json-out", default="data/readiness/strategy-retrospective.json")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    report = analyse(load_rows(PROJECT / args.ledger))
    text = markdown(report)
    print(text)
    if args.write:
        for relative, payload in (
            (args.out, text),
            (args.json_out, json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
        ):
            path = PROJECT / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
            print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
