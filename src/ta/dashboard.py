"""Local, READ-ONLY operations dashboard for the trading agent.

Why this exists
---------------
Until now the only visible output was the exchange: you could see the trades in
the OKX app and nothing else. The interesting part - which strategy fired, why an
order was blocked, what the equity curve did between trades, which bug was fixed
and when, what the risk limits actually are - was scattered across
`data/ledger.*.jsonl`, `logs/*.jsonl`, `reports/`, `archive/` and README prose.

This module serves all of that as one page. Two properties matter:

  * **Read-only.** It opens files for reading and never writes state, never talks
    to a venue and never places an order. The live process is untouched.
  * **Zero dependencies.** Stdlib HTTP server + one HTML file, no CDN, so it works
    offline and behind the same proxy as everything else.

    python3 -m ta dashboard --port 9200
    open http://127.0.0.1:9200
"""

from __future__ import annotations

import datetime
import json
import os
import re
import socketserver
import subprocess
import statistics as st
import threading
import time
import tomllib
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from .config import Config
from .funding import inferred_contract_sizes
from .risk.engine import leg_of
from .risk_budget import build_risk_budget
from .strategy_policy import strategy_admission

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - stdlib remains the portable fallback
    _orjson = None

MAX_TIMELINE = 400
WEB_DIR = Path(__file__).resolve().parent / "web"

# Fallbacks when config/alerts.json is absent. Chosen to be *meaningfully* tight
# rather than dramatic: a 5% peak drawdown and a 2% day are already far beyond
# anything this book has produced, so they warn early instead of never.
DEFAULT_THRESHOLDS: dict[str, float] = {
    "max_drawdown_pct": 5.0,
    "daily_loss_pct": 2.0,
    "fees_pct_of_loss": 60.0,
    "unmanaged_notional_usd": 1.0,
    "onchain_zero_change_pct": 80.0,
    # Is the scanner still writing at all? 2026-10-16: the watcher went silent for
    # ~2 hours (round 647 finished, round 648 never started) and **nothing flagged
    # it** - the 10-minute rule only lived in the human inspection prompt. Limits:
    # warn at 15 minutes (3x the 300s round interval), critical at 30 (2x warn).
    "onchain_stale_minutes": 15.0,
    # The loop's own liveness, in minutes since the newest ledger equity event
    # (the runner writes one per completed tick). Measured 2026-10-10: the local
    # proxy's upstream died, every market-data call failed for ~25 minutes, and
    # NOTHING alerted - `ta_venue_degraded_total` stayed at 1 because it counts
    # venue-level state transitions while `fetch_bars` fails per symbol. The only
    # number that moved was this one.
    # 15 minutes, not 5: a restart re-warms bars for 64 symbols and the slowest
    # measured warmup was ~12 minutes, so a tighter limit fires on every restart.
    "runner_stale_minutes": 15.0,
    # 2026-10-13: venue-degradation events in the last 24h. Above this, the page
    # warns: one or two are a proxy hiccup, a steady stream means the upstream is
    # unreliable and every pause costs entry opportunities.
    "venue_degraded_24h": 5.0,
    "webhook_min_interval_seconds": 1800,
}

# The page is the operator's single view, so it has to answer "is each moving part
# alive" without them opening a terminal. These are the same jobs the installers
# create; a missing one is reported as missing rather than silently omitted.
KNOWN_SERVICES: tuple[tuple[str, str, int | None, str | None], ...] = (
    ("com.tradingagent.runner", "交易循环", 9101, "logs/ta-run.pid"),
    ("com.tradingagent.watcher", "链上扫描", None, None),
    ("com.tradingagent.dashboard", "运营看板", 9200, None),
)

# The other two launchd jobs are BATCHES, not daemons (2026-10-10): the daily
# research job runs at 09:10/21:10 and the TradFi session sampler at 23:10/01:10.
# They were invisible on the board because they cannot be judged the way a
# resident service is - "no port answering" and "not running right now" are both
# NORMAL for them, so folding them into the list above would have made
# `all_alive` permanently false. Their health is "did it run recently", taken from
# the log the job itself writes.
BATCH_JOBS: tuple[tuple[str, str, str, float], ...] = (
    ("com.tradingagent.newlisting", "每日研究任务", "logs/ta-newlisting-service.log", 26.0),
    ("com.tradingagent.tradfi-session", "美股时段采集", "logs/ta-tradfi-session.log", 26.0),
    # Hourly, so a silent stop shows up within a couple of hours rather than a day.
    ("com.tradingagent.funding-sync", "资金费入账", "logs/ta-funding-sync.log", 3.0),
)


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------
def read_jsonl(path: Path, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Read a JSONL file, skipping blank and malformed lines.

    Malformed lines are counted, not raised: a dashboard that 500s because one
    log line was torn by a crash mid-write is worse than useless.
    """
    if not path.exists():
        return []
    loads = _orjson.loads if _orjson is not None else json.loads
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(loads(line))
            except (ValueError, json.JSONDecodeError):
                continue
    if limit is not None and len(rows) > limit:
        rows = rows[-limit:]
    return rows


def parse_metrics(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            out[parts[0]] = float(parts[1])
        except ValueError:
            continue
    return out


def round_trips(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate each open POSITION into one closed trade, net of both sides' fees.

    Partial exits belong to the same trade: the strategy banks 60% at 1R and lets
    the ATR trailing stop carry the rest, so treating the bank and the runner as two
    trades would double-count the entry fee and make the win rate meaningless.

    Net = proceeds - cost - every fee paid on that position.
    """
    open_pos: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    for fill in sorted(fills, key=lambda f: f.get("ts") or 0):
        symbol = str(fill.get("symbol") or "")
        qty = float(fill.get("qty") or 0.0)
        price = float(fill.get("price") or 0.0)
        fee = float(fill.get("fee") or 0.0)
        if qty <= 0 or price <= 0:
            continue
        pos = open_pos.setdefault(symbol, _blank_position())
        if fill.get("side") == "buy":
            if pos["qty"] <= 0:
                pos.update(_blank_position())
                pos["opened_ts"] = fill.get("ts")
            if fill.get("tag"):
                pos["tags"].append(str(fill["tag"]))
            pos["qty"] += qty
            pos["entry_qty"] += qty
            pos["cost"] += qty * price
            pos["fees"] += fee
        else:
            if pos["qty"] <= 0:
                continue  # a sell with no local entry: not ours to score
            pos["proceeds"] += qty * price
            pos["fees"] += fee
            pos["qty"] -= qty
            if fill.get("tag"):
                pos["tags"].append(str(fill["tag"]))
            # A full exit never lands on exactly zero: OKX charges spot fees in the
            # base asset, so ~0.01% of the position is left behind as unsellable
            # residue. Without a relative tolerance every trade would stay "open"
            # forever and the scoreboard would be empty.
            residue = max(1e-9, pos["entry_qty"] * 1e-4)
            if pos["qty"] <= residue:
                cost = pos["cost"]
                net = pos["proceeds"] - cost - pos["fees"]
                trades.append(
                    {
                        "symbol": symbol,
                        "opened_ts": pos["opened_ts"],
                        "closed_ts": fill.get("ts"),
                        "qty": round(pos["entry_qty"], 12),
                        "cost": round(cost, 4),
                        "proceeds": round(pos["proceeds"], 4),
                        "fees": round(pos["fees"], 4),
                        "net": round(net, 4),
                        "ret_pct": round(100.0 * net / cost, 4) if cost > 0 else 0.0,
                        "tag": ",".join(sorted(set(pos["tags"]))),
                    }
                )
                open_pos[symbol] = _blank_position()
    trades.sort(key=lambda t: t.get("closed_ts") or 0)
    return trades


def strategy_bucket(tag: str) -> str:
    """Collapse entry/exit labels to the strategy that owned the position.

    New fills carry labels such as ``trend_pullback`` on entry and
    ``trend_pullback:exit`` on exit. Historical rows use transport/account
    labels such as ``ccxt`` or ``manual-reconcile``; those are kept explicitly
    instead of being silently attributed to a strategy.
    """
    names = {
        part.strip().split(":", 1)[0]
        for part in str(tag or "").split(",")
        if part.strip()
    }
    if not names:
        return "untagged"
    if len(names) == 1:
        return next(iter(names))
    return "mixed:" + "+".join(sorted(names))


def _blank_position() -> dict[str, Any]:
    return {
        "qty": 0.0,
        "entry_qty": 0.0,
        "cost": 0.0,
        "proceeds": 0.0,
        "fees": 0.0,
        "opened_ts": 0,
        "tags": [],
    }


def merge_timeline(
    ledger: list[dict[str, Any]], alerts: list[dict[str, Any]], *, limit: int = MAX_TIMELINE
) -> list[dict[str, Any]]:
    """One chronological stream of everything that happened.

    Ledger events carry epoch-millisecond `ts`, alerts carry ISO strings, so
    everything is normalised to epoch ms before merging.
    """
    rows: list[dict[str, Any]] = []
    for event in ledger:
        kind = event.get("kind")
        if kind == "equity":
            continue  # 1000+ rows of noise; the equity curve chart covers it
        ts = int(event.get("ts") or 0)
        if kind == "order":
            rows.append(
                {
                    "ts": ts,
                    "type": "order",
                    "level": "error" if event.get("status") == "rejected" else "info",
                    "symbol": event.get("symbol"),
                    "text": f"{event.get('side')} {event.get('qty')} → {event.get('status')}",
                    "detail": event.get("reason") or event.get("tag") or "",
                }
            )
        elif kind == "fill":
            rows.append(
                {
                    "ts": ts,
                    "type": "fill",
                    "level": "info",
                    "symbol": event.get("symbol"),
                    "text": (
                        f"{event.get('side')} {event.get('qty')} @ {event.get('price')}"
                    ),
                    "detail": f"fee {float(event.get('fee') or 0):.4f} {event.get('fee_ccy') or ''}",
                }
            )
        elif kind == "blocked":
            rows.append(
                {
                    "ts": ts,
                    "type": "blocked",
                    "level": "warn",
                    "symbol": (event.get("request") or {}).get("symbol"),
                    "text": "blocked by risk engine",
                    "detail": str(event.get("reason") or ""),
                }
            )
        elif kind == "risk":
            rows.append(
                {
                    "ts": ts,
                    "type": "risk",
                    "level": "critical",
                    "symbol": event.get("symbol"),
                    "text": str(event.get("action") or ""),
                    "detail": "",
                }
            )
    for alert in alerts:
        ts = alert.get("ts")
        rows.append(
            {
                "ts": _iso_to_ms(ts),
                "type": "alert",
                "level": str(alert.get("level") or "info"),
                "symbol": alert.get("symbol"),
                "text": str(alert.get("title") or ""),
                "detail": str(alert.get("reason") or alert.get("error") or ""),
            }
        )
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return rows[:limit]


def _iso_to_ms(value: Any) -> int:
    import datetime as dt

    if not value:
        return 0
    try:
        return int(dt.datetime.fromisoformat(str(value)).timestamp() * 1000)
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------
CASH_RESIDUAL_DRIFT_USD = 50.0


def cash_residuals(ledger: list[dict[str, Any]]) -> list[float]:
    """`expected - actual` from every periodic cash reconciliation, oldest first.

    The runner's cash check is `venue cash at first start + our flow`, which can
    only reach zero if nothing but this bot ever touched the account. Measured
    2026-10-08: this demo account carries 2,404 venue bills against our 140 fills,
    so the residual settles at a stable ~$1,062 rather than drifting. The useful
    question is therefore **is it stable**, not **is it zero** - and that is what
    this series is for.
    """
    out: list[float] = []
    for event in ledger:
        if event.get("kind") != "risk":
            continue
        if str(event.get("action")) != "reconciliation mismatch":
            continue
        for diff in event.get("diffs") or []:
            text = str(diff)
            if not text.startswith("cash delta"):
                continue
            match = re.search(
                r"expected\s+(-?[\d.eE+]+).*?but venue shows\s+(-?[\d.eE+]+)", text
            )
            if match:
                out.append(float(match.group(1)) - float(match.group(2)))
    return out


def cash_series(ledger: list[dict[str, Any]]) -> list[tuple[float, float]]:
    """每个周期一条 `(our flow, venue cash)`，oldest first（纯函数）。

    2026-10-12 加它，是因为「**换口径**」与「**钱真的在动**」在这两个数上的形状不同：

    * 钱动了（资金费到账）：`our flow` 与 `venue cash` **一起**变 → 残余不变；
    * 我们换了期望口径（例如今天把资金费并进 flow）：`our flow` **跳**、`venue cash` **不动**
      → 残余跳一下 —— 那不是漂移，是模型变了。

    实测：12:22:54 那次 flow 从 −11,283.88 跳到 −11,035.02（+248.85），而 venue 一动没动，
    于是残余从 $828 变成 $1,053，看板据此喊了 8 小时的"在漂移"。
    """
    out: list[tuple[float, float]] = []
    for event in ledger:
        if event.get("kind") != "risk":
            continue
        if str(event.get("action")) != "reconciliation mismatch":
            continue
        for diff in event.get("diffs") or []:
            text = str(diff)
            if not text.startswith("cash delta"):
                continue
            flow = re.search(r"\+\s*our flow\s+(-?[\d.eE+]+)", text)
            venue = re.search(r"but venue shows\s+(-?[\d.eE+]+)", text)
            if flow and venue:
                out.append((float(flow.group(1)), float(venue.group(1))))
    return out


def reconciliation_checks_since(
    ledger: list[dict[str, Any]], since_ms: int = 0
) -> list[dict[str, Any]]:
    """Reconciliation mismatch rows at or after a baseline checkpoint."""
    return [
        event
        for event in ledger
        if event.get("kind") == "risk"
        and event.get("action") == "reconciliation mismatch"
        and int(event.get("ts") or 0) >= int(since_ms)
    ]


def basis_step_index(
    series: list[tuple[float, float]], *, tolerance: float = CASH_RESIDUAL_DRIFT_USD
) -> int:
    """最后一个「换口径」点在序列中的位置（0 = 没有换过）。

    判据：相邻两条里 `our flow` 变了、而 `venue cash` **几乎没变** —— 钱不可能只动我们这边。
    容差用一个远小于资金费单笔的量级（默认 $50，与残余漂移阈值同一个数），
    因为真实的资金费到账会**同时**推动两边、差不出 $50。
    """
    last = 0
    for index in range(1, len(series)):
        prev_flow, prev_venue = series[index - 1]
        flow, venue = series[index]
        if abs(flow - prev_flow) > tolerance and abs(venue - prev_venue) <= tolerance:
            last = index
    return last


def position_diff_count(diffs: list[Any]) -> int:
    return sum(1 for d in diffs if str(d).startswith("position "))


def cash_residual_flag(
    residuals: list[float], threshold: float = CASH_RESIDUAL_DRIFT_USD
) -> tuple[str, str]:
    """(level, detail) for a cash-residual series.

    A residual that does not move is this account's floor and deserves no more
    than an info line; one that MOVES is a real signal, because it means money is
    leaving the account in a way the book does not model.

    "Moves" is judged against the window's MEDIAN, not its range. Measured
    2026-10-09: an excursion from $1,062 to $611 kept the range above the
    threshold for nine further checks (~8 hours) while the last four sat within
    $40 of each other - an alarm that stays on after the thing it reported has
    stopped is a cry-wolf, and this project has already spent effort removing
    those.
    """
    window = residuals[-10:]
    spread = max(window) - min(window)
    drift = residuals[-1] - st.median(window)
    detail = (
        f"残余 ${residuals[-1]:+,.2f}（窗口 ${min(window):+,.0f}..${max(window):+,.0f}，"
        f"波动 ${spread:,.2f}）；相对窗口中位偏离 ${drift:+,.2f}"
    )
    if abs(drift) > threshold:
        return "warn", detail + f"（阈 ${threshold:,.0f} —— 在漂移，说明有未建模的资金流出）"
    return (
        "info",
        detail
        + " —— 账户有账本之外的活动（2,404 账单 vs 140 成交），此差额构造上不可能归零，只看它是否漂移",
    )


class DashboardData:
    """Read-only views over the project's own artefacts."""

    def __init__(
        self,
        config_dir: str | Path = "config",
        *,
        venue: str = "okx_demo",
        metrics_host: str = "127.0.0.1",
        metrics_port: int = 9101,
        max_rows: int = 60_000,
    ) -> None:
        self.config = Config.load(config_dir)
        self.venue = venue
        self.metrics_url = f"http://{metrics_host}:{metrics_port}/metrics"
        self.root = Path(self.config.project_dir)
        self.ledger_path = self.config.data_dir / f"ledger.{venue}.jsonl"
        self.alerts_path = self.config.log_dir / "alerts.jsonl"
        self.max_rows = max_rows
        self._onchain_caches: dict[bool, tuple[float, dict[str, Any]]] = {}
        self._carry_cache: tuple[float, dict[str, Any]] | None = None
        self._monitor_cache: tuple[float, dict[str, Any]] | None = None
        self._services_cache: tuple[float, dict[str, Any]] | None = None
        self._live_cache: tuple[float, dict[str, Any]] | None = None
        self._live_swap_cache: tuple[float, dict[str, Any]] | None = None
        self._newcoin_cache: tuple[float, dict[str, Any]] | None = None
        self._audit_cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None
        self._ledger_cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None
        self._alerts_cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None
        self._trades_cache: tuple[tuple[int, int], dict[str, Any]] | None = None
        self._ledger_lock = threading.Lock()
        self._alerts_lock = threading.Lock()
        self._live_exchange: Any = None
        self._live_swap_exchange: Any = None
        # 2026-10-12：/api/snapshot 的单飞缓存。原来每个请求都重算一整份（实测进程内
        # 冷 2.7s + 场馆调用 5s），而页面每 15s 轮询、慢的时候还会堆积 5 条并发 →
        # 彼此拖到 60~190 秒，之后就再也追不上轮询节奏了。这里让 N 个并发**共用一次构建**。
        self._snap_caches: dict[bool, tuple[float, dict[str, Any]]] = {}
        self._snap_lock = threading.Lock()
        self._snap_refreshing: set[bool] = set()

    @staticmethod
    def _file_signature(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _live_client(self) -> Any:
        """Build the venue client ONCE and reuse it.

        Measured 2026-10-01 after a reboot: the first /api/snapshot took **20
        seconds** because every cache miss constructed a new ccxt client and
        called `load_markets()` (which downloads every OKX instrument). The page
        polls every 15s against a 15s cache, so it paid that cost repeatedly and
        the browser showed "看板取数失败". The loop keeps its client alive; the
        dashboard must too.
        """
        if self._live_exchange is not None:
            return self._live_exchange
        import ccxt  # type: ignore

        section = self.config.venue(self.venue)
        api_key = os.environ.get(section.api_key_env, "")
        secret = os.environ.get(section.secret_env, "")
        password = os.environ.get(section.password_env, "") if section.password_env else ""
        if not (api_key and secret):
            raise RuntimeError(f"缺少 {section.api_key_env} / {section.secret_env}")
        params: dict[str, Any] = {
            "apiKey": api_key,
            "secret": secret,
            "enableRateLimit": True,
            "options": {"defaultType": section.market_type},
        }
        if password:
            params["password"] = password
        exchange = getattr(ccxt, section.exchange_id)(params)
        if section.sandbox:
            exchange.set_sandbox_mode(True)
        proxy = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
        )
        if proxy:
            exchange.proxies = {"http": proxy, "https": proxy}
        self._live_exchange = exchange
        return exchange

    def _swap_client(self) -> Any:
        """Build the read-only swap client used by the hedge leg."""
        if self._live_swap_exchange is not None:
            return self._live_swap_exchange
        import ccxt  # type: ignore

        venue_name = self.config.app.hedge_venue
        if not venue_name:
            raise RuntimeError("未配置永续 hedge venue")
        section = self.config.venue(venue_name)
        api_key = os.environ.get(section.api_key_env, "")
        secret = os.environ.get(section.secret_env, "")
        password = os.environ.get(section.password_env, "") if section.password_env else ""
        if not (api_key and secret):
            raise RuntimeError(f"缺少 {section.api_key_env} / {section.secret_env}")
        params: dict[str, Any] = {
            "apiKey": api_key,
            "secret": secret,
            "enableRateLimit": True,
            "options": {"defaultType": section.market_type},
        }
        if password:
            params["password"] = password
        exchange = getattr(ccxt, section.exchange_id)(params)
        if section.sandbox:
            exchange.set_sandbox_mode(True)
        proxy = (
            os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY")
            or os.environ.get("http_proxy")
        )
        if proxy:
            exchange.proxies = {"http": proxy, "https": proxy}
        self._live_swap_exchange = exchange
        return exchange

    # ---- live venue read ---------------------------------------------------
    def live_venue(self, *, ttl: float = 15.0) -> dict[str, Any]:
        """Read the venue directly, so the page can match the exchange app.

        WHY THIS EXISTS: everything else on the page comes from the loop's last
        completed tick. A tick is ~75s, so with an open position the page showed a
        mark-to-market up to a minute and a half old while the OKX app marked
        continuously - the numbers were both "right" and visibly different. This
        reads the venue itself (balance + live tickers) and is still strictly
        read-only: no orders, no cancels, no writes. It degrades to
        `available: false` on any failure so the page always has the tick numbers.
        """
        if self._live_cache and (time.time() - self._live_cache[0]) < ttl:
            return self._live_cache[1]

        result: dict[str, Any] = {"available": False, "error": ""}
        try:
            exchange = self._live_client()
            balance = exchange.fetch_balance()
            totals = balance.get("total") or {}
            base = self.config.app.base_currency
            cash = float((totals.get(base) or 0.0))
            positions: dict[str, float] = {}
            position_details: list[dict[str, Any]] = []
            dust: dict[str, float] = {}
            dust_details: list[dict[str, Any]] = []
            # Same rule the runner uses: a holding the bot could never sell is
            # rounding residue, not a position. OKX charges spot fees in the base
            # asset, so every closed trade leaves ~1e-7 behind - counting those
            # made the page say "6 positions" while the book said 0.
            trivial_usd = self.config.risk.per_trade.min_order_notional_usd / 4.0
            value = 0.0
            dust_value = 0.0
            holdings: list[tuple[str, float, str]] = []
            for ccy, amount in totals.items():
                amount = float(amount or 0.0)
                if ccy == base or amount <= 0:
                    continue
                symbol = f"{ccy}/{base}"
                if symbol not in (exchange.markets or {}):
                    continue
                holdings.append((ccy, amount, symbol))
            symbols = sorted({symbol for _, _, symbol in holdings})
            try:
                tickers = exchange.fetch_tickers(symbols) if symbols else {}
            except Exception:  # noqa: BLE001 - fall back to individual public tickers
                tickers = {}
            for ccy, amount, symbol in holdings:
                ticker = tickers.get(symbol) or exchange.fetch_ticker(symbol)
                price = float(ticker.get("last") or 0.0)
                if price <= 0:
                    continue
                notional = amount * price
                value += notional
                if trivial_usd > 0 and notional < trivial_usd:
                    dust[symbol] = amount
                    dust_details.append({
                        "symbol": symbol,
                        "qty": amount,
                        "price": round(price, 12),
                        "notional": round(notional, 6),
                    })
                    dust_value += notional
                else:
                    positions[symbol] = amount
                    position_details.append({
                        "symbol": symbol,
                        "qty": amount,
                        "price": round(price, 12),
                        "notional": round(notional, 2),
                    })
            open_order_ids: list[str] = []
            open_orders_available = False
            try:
                open_order_ids = sorted(
                    str(order.get("id") or "")
                    for order in (exchange.fetch_open_orders() or [])
                    if order.get("id")
                )
                open_orders_available = True
            except Exception:  # noqa: BLE001 - fall back to ledger evidence
                pass
            result = {
                "available": True,
                "error": "",
                "cash": round(cash, 6),
                "equity": round(cash + value, 6),
                "positions": positions,
                "position_details": sorted(
                    position_details, key=lambda row: row["notional"], reverse=True
                ),
                "position_count": len(positions),
                "dust_count": len(dust),
                "dust_notional": round(dust_value, 6),
                "dust_details": sorted(
                    dust_details, key=lambda row: row["notional"], reverse=True
                ),
                "open_order_ids": open_order_ids,
                "open_orders_available": open_orders_available,
                "read_at": int(time.time() * 1000),
            }
        except Exception as exc:  # noqa: BLE001 - the page must survive a venue outage
            result = {"available": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}

        self._live_cache = (time.time(), result)
        return result

    def live_swap_positions(self, *, ttl: float = 15.0) -> dict[str, Any]:
        """Read derivative positions without changing OKX position mode."""
        if self._live_swap_cache and (time.time() - self._live_swap_cache[0]) < ttl:
            return self._live_swap_cache[1]
        result: dict[str, Any] = {
            "available": False,
            "error": "",
            "position_mode": "unknown",
            "position_mode_label": "未知",
            "positions": [],
        }
        try:
            exchange = self._swap_client()
            mode_code = ""
            try:
                config_rows = (exchange.privateGetAccountConfig() or {}).get("data") or []
                mode_code = str((config_rows[0] if config_rows else {}).get("posMode") or "")
            except Exception:  # noqa: BLE001 - positions are still useful without config
                pass
            if mode_code == "long_short_mode":
                mode, mode_label = "hedge", "分仓（多空双向）"
            elif mode_code == "net_mode":
                mode, mode_label = "net", "合仓（单向净持仓）"
            else:
                mode, mode_label = "unknown", "未知"
            positions: list[dict[str, Any]] = []
            for row in exchange.fetch_positions() or []:
                symbol = str(row.get("symbol") or "")
                contracts = abs(float(row.get("contracts") or 0.0))
                if not symbol or contracts <= 1e-12:
                    continue
                market = exchange.markets.get(symbol) or {}
                contract_size = float(market.get("contractSize") or 1.0) or 1.0
                base_qty = contracts * contract_size
                mark = float(row.get("markPrice") or row.get("last") or 0.0)
                entry = float(row.get("entryPrice") or 0.0)
                positions.append({
                    "symbol": symbol,
                    "side": str(row.get("side") or "").lower(),
                    "contracts": round(contracts, 8),
                    "contract_size": round(contract_size, 8),
                    "qty": round(base_qty, 12),
                    "entry_price": round(entry, 12) if entry else None,
                    "mark_price": round(mark, 12) if mark else None,
                    "notional": round(base_qty * mark, 2) if mark else None,
                    "unrealized_pnl": round(float(row.get("unrealizedPnl") or 0.0), 2),
                    "leverage": row.get("leverage"),
                    "margin_mode": row.get("marginMode") or "",
                    "position_id": row.get("id") or "",
                    "status": "持仓",
                    "source": "venue",
                })
            open_order_ids: list[str] = []
            open_orders_available = False
            try:
                open_order_ids = sorted(
                    str(order.get("id") or "")
                    for order in (exchange.fetch_open_orders() or [])
                    if order.get("id")
                )
                open_orders_available = True
            except Exception:  # noqa: BLE001 - fall back to ledger evidence
                pass
            result.update({
                "available": True,
                "position_mode": mode,
                "position_mode_label": mode_label,
                "positions": positions,
                "open_order_ids": open_order_ids,
                "open_orders_available": open_orders_available,
                "read_at": int(time.time() * 1000),
            })
        except Exception as exc:  # noqa: BLE001 - dashboard must remain readable
            result["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        self._live_swap_cache = (time.time(), result)
        return result

    # ---- raw inputs --------------------------------------------------------
    def _ledger(self) -> list[dict[str, Any]]:
        signature = self._file_signature(self.ledger_path)
        if signature is None:
            return []
        with self._ledger_lock:
            if self._ledger_cache and self._ledger_cache[0] == signature:
                return self._ledger_cache[1]
            rows = read_jsonl(self.ledger_path, limit=self.max_rows)
            self._ledger_cache = (signature, rows)
            return rows

    def _baseline_created_ms(self) -> int:
        path = self.config.data_dir / f"baseline.{self.venue}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        return _iso_to_ms(payload.get("created_at"))

    def _alerts(self) -> list[dict[str, Any]]:
        signature = self._file_signature(self.alerts_path)
        if signature is None:
            return []
        with self._alerts_lock:
            if self._alerts_cache and self._alerts_cache[0] == signature:
                return self._alerts_cache[1]
            rows = read_jsonl(self.alerts_path, limit=self.max_rows)
            self._alerts_cache = (signature, rows)
            return rows

    def live_metrics(self) -> dict[str, float]:
        try:
            with urlopen(self.metrics_url, timeout=2) as response:  # noqa: S310 - loopback
                return parse_metrics(response.read().decode("utf-8", "replace"))
        except (URLError, OSError, TimeoutError, ValueError):
            return {}

    # ---- views -------------------------------------------------------------
    def summary(self, *, live: dict[str, Any] | None = None) -> dict[str, Any]:
        ledger = self._ledger()
        metrics = self.live_metrics()
        equity = [e for e in ledger if e.get("kind") == "equity"]
        fills = [e for e in ledger if e.get("kind") == "fill"]
        first = equity[0]["equity"] if equity else 0.0
        last = equity[-1]["equity"] if equity else 0.0
        peak = max((e["equity"] for e in equity), default=0.0)
        fees = sum(float(f.get("fee") or 0.0) for f in fills)
        # Fees measured against TRADED NOTIONAL, not against the net loss.
        # `fees_pct_of_loss` moves when the loss moves (it fell from 62.8% to 44%
        # in two hours today purely because the loss grew), so it cannot answer
        # "how much does one round trip cost me". This can: measured 0.100%, which
        # is exactly the 10bps-per-side taker fee the account actually pays.
        traded_notional = sum(
            float(f.get("qty") or 0.0) * float(f.get("price") or 0.0) for f in fills
        )
        # Freshness of the tick-based numbers. The metrics endpoint carries no
        # timestamp, but it is written in the same tick as the last ledger equity
        # record, so that record IS "data as of". Without showing this, the page
        # silently looked wrong next to the exchange app whenever a position was
        # open: both numbers were correct, one was ~75s older.
        as_of = int(equity[-1]["ts"]) if equity else 0
        return {
            "venue": self.venue,
            "equity": metrics.get("ta_equity", last),
            "cash": metrics.get("ta_cash", 0.0),
            "as_of": as_of,
            "age_seconds": round(max(0.0, time.time() - as_of / 1000.0), 1) if as_of else None,
            "live": live if live is not None else self.live_venue(),
            "equity_start": first,
            "equity_delta": round(last - first, 2),
            "return_pct": round(100.0 * (last - first) / first, 4) if first else 0.0,
            "peak_equity": peak,
            "drawdown_pct": metrics.get("ta_drawdown_pct", 0.0),
            "daily_pnl_pct": metrics.get("ta_daily_pnl_pct", 0.0),
            "kill_switch": bool(metrics.get("ta_kill_switch", 0.0)),
            "open_positions": int(metrics.get("ta_open_positions", 0)),
            "heat_pct": metrics.get("ta_heat_pct", 0.0),
            "ticks": int(metrics.get("ta_ticks_total", 0)),
            "fills": len(fills),
            "fees": round(fees, 2),
            "traded_notional": round(traded_notional, 2),
            "fee_rate_pct": (
                round(100.0 * fees / traded_notional, 4) if traded_notional > 0 else 0.0
            ),
            "fees_pct_of_loss": (
                round(100.0 * fees / abs(last - first), 1) if last < first else 0.0
            ),
            "unmanaged_notional": metrics.get("ta_unmanaged_notional", 0.0),
            # Declared manual holdings (config/reserved_inventory.json). Reported next
            # to the unmanaged figure so the two can be read together: the alarm uses
            # unmanaged MINUS this, while the snapshot shows both.
            "reserved_notional": metrics.get("ta_reserved_notional", 0.0),
            "dust_notional": metrics.get("ta_dust_notional", 0.0),
            "metrics_live": bool(metrics),
        }

    def equity_series(self, *, max_points: int = 720) -> dict[str, Any]:
        equity = [e for e in self._ledger() if e.get("kind") == "equity"]
        if not equity:
            return {"points": [], "count": 0}
        stride = max(1, len(equity) // max_points)
        sampled = equity[::stride]
        if sampled[-1] is not equity[-1]:
            sampled.append(equity[-1])
        return {
            "points": [
                {
                    "ts": int(e.get("ts") or 0),
                    "equity": float(e.get("equity") or 0.0),
                    "cash": float(e.get("cash") or 0.0),
                    "positions": len(e.get("positions") or {}),
                }
                for e in sampled
            ],
            "count": len(equity),
        }

    def trades(self) -> dict[str, Any]:
        signature = self._file_signature(self.ledger_path)
        if signature is not None and self._trades_cache and self._trades_cache[0] == signature:
            return self._trades_cache[1]
        fills = [e for e in self._ledger() if e.get("kind") == "fill"]
        closed = round_trips(fills)
        wins = [t for t in closed if t["net"] > 0]
        grouped: dict[str, dict[str, Any]] = {}
        for trade in closed:
            name = strategy_bucket(str(trade.get("tag") or ""))
            row = grouped.setdefault(
                name, {"strategy": name, "count": 0, "wins": 0, "net": 0.0, "fees": 0.0}
            )
            row["count"] += 1
            row["wins"] += 1 if trade["net"] > 0 else 0
            row["net"] += float(trade["net"])
            row["fees"] += float(trade["fees"])
        by_strategy = []
        for row in grouped.values():
            count = row["count"]
            by_strategy.append({
                **row,
                "net": round(row["net"], 2),
                "fees": round(row["fees"], 2),
                "win_rate": round(100.0 * row["wins"] / count, 1) if count else 0.0,
            })
        by_strategy.sort(key=lambda row: (-row["net"], row["strategy"]))
        result = {
            "closed": closed[::-1],  # newest first
            "count": len(closed),
            "wins": len(wins),
            "losses": len(closed) - len(wins),
            "win_rate": round(100.0 * len(wins) / len(closed), 1) if closed else 0.0,
            "net_total": round(sum(t["net"] for t in closed), 2),
            "fees_total": round(sum(t["fees"] for t in closed), 2),
            "best": max((t["net"] for t in closed), default=0.0),
            "worst": min((t["net"] for t in closed), default=0.0),
            "by_strategy": by_strategy,
        }
        if signature is not None:
            self._trades_cache = (signature, result)
        return result

    def order_center(
        self,
        *,
        trades: dict[str, Any] | None = None,
        live: dict[str, Any] | None = None,
        swap: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One normalized view for positions, queued signals and order history.

        The old page spread this information over KPIs, the closed-trade table
        and the event timeline. This method keeps the source records intact but
        gives the UI one stable schema with the fields an operator actually
        needs: symbol, time, quantity, amount and state.
        """
        ledger = self._ledger()
        if live is None or swap is None:
            with ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="ta-order-live"
            ) as pool:
                live_future = pool.submit(self.live_venue)
                swap_future = pool.submit(self.live_swap_positions)
                live = live if live is not None else live_future.result()
                swap = swap if swap is not None else swap_future.result()
        closed = trades if trades is not None else self.trades()
        now_ms = int(time.time() * 1000)
        since_ms = now_ms - 24 * 60 * 60 * 1000
        equity_rows = [row for row in ledger if row.get("kind") == "equity"]
        latest_equity = equity_rows[-1] if equity_rows else {}

        position_details = list(live.get("position_details") or [])
        if not position_details and live.get("available"):
            position_details = [
                {"symbol": symbol, "qty": float(qty), "price": None, "notional": None}
                for symbol, qty in (live.get("positions") or {}).items()
            ]
        positions = [{
            "symbol": item["symbol"],
            "qty": float(item.get("qty") or 0.0),
            "price": item.get("price"),
            "notional": item.get("notional"),
            "status": "持仓",
        } for item in position_details]
        dust_positions = [{
            "symbol": item["symbol"],
            "qty": float(item.get("qty") or 0.0),
            "price": item.get("price"),
            "notional": item.get("notional"),
            "status": "灰尘",
        } for item in (live.get("dust_details") or [])]
        contract_positions = list(swap.get("positions") or [])
        if not swap.get("available"):
            sizes = inferred_contract_sizes(ledger)
            marks = latest_equity.get("marks") or {}
            for symbol, raw_qty in (latest_equity.get("positions") or {}).items():
                if ":" not in str(symbol) or abs(float(raw_qty or 0.0)) < 1e-12:
                    continue
                contracts = abs(float(raw_qty))
                base_symbol = str(symbol).split(":", 1)[0]
                contract_size = sizes.get(str(symbol), 1.0)
                mark = float(marks.get(str(symbol)) or marks.get(base_symbol) or 0.0)
                contract_positions.append({
                    "symbol": str(symbol),
                    "side": "long" if float(raw_qty) > 0 else "short",
                    "contracts": round(contracts, 8),
                    "contract_size": round(contract_size, 8),
                    "qty": round(contracts * contract_size, 12),
                    "entry_price": None,
                    "mark_price": mark or None,
                    "notional": round(contracts * contract_size * mark, 2) if mark else None,
                    "unrealized_pnl": None,
                    "leverage": None,
                    "margin_mode": "",
                    "position_id": "",
                    "status": "账本持仓",
                    "source": "ledger_fallback",
                })

        new_symbols = {
            symbol for symbol, tier in self.config.symbol_tiers.items() if tier == "new"
        }
        members = {
            name: set(leg.symbols) for name, leg in self.config.risk.legs.items() if leg.symbols
        }
        prefixes = {
            name: leg.symbol_prefix
            for name, leg in self.config.risk.legs.items()
            if leg.symbol_prefix
        }

        def spot_asset(symbol: str) -> str:
            if symbol.upper().endswith(("-C", "-P")):
                return "options"
            if symbol in new_symbols:
                return "newcoin"
            if leg_of(symbol, members, prefixes) == "tradfi":
                return "tradfi"
            return "spot"

        group_defs = [
            ("spot", "现货"),
            ("spot_dust", "现货灰尘"),
            ("perp_long", "合约多单"),
            ("perp_short", "合约空单"),
            ("tradfi", "TradFi"),
            ("options", "期权"),
            ("newcoin", "新币 / 链上"),
        ]
        position_groups = {
            key: {"key": key, "label": label, "positions": [], "notional": 0.0}
            for key, label in group_defs
        }
        for row in positions:
            row["asset_class"] = spot_asset(str(row["symbol"]))
            group = position_groups[row["asset_class"]]
            group["positions"].append(row)
            group["notional"] += float(row.get("notional") or 0.0)
        for row in dust_positions:
            row["asset_class"] = "spot_dust"
            group = position_groups["spot_dust"]
            group["positions"].append(row)
            group["notional"] += float(row.get("notional") or 0.0)
        for row in contract_positions:
            key = "perp_long" if str(row.get("side")) == "long" else "perp_short"
            row["asset_class"] = key
            group = position_groups[key]
            group["positions"].append(row)
            group["notional"] += float(row.get("notional") or 0.0)
        for group in position_groups.values():
            group["count"] = len(group["positions"])
            group["notional"] = round(float(group["notional"]), 2)

        # Repeated risk refusals are one queued intent, not N independent rows.
        queued: dict[str, dict[str, Any]] = {}
        blocked_total = 0
        for event in ledger:
            if event.get("kind") != "blocked" or int(event.get("ts") or 0) < since_ms:
                continue
            blocked_total += 1
            request = event.get("request") or {}
            symbol = str(request.get("symbol") or event.get("symbol") or "")
            if not symbol:
                continue
            row = queued.setdefault(symbol, {
                "symbol": symbol,
                "side": request.get("side") or "",
                "tag": request.get("tag") or "",
                "reason": event.get("reason") or "",
                "first_ts": int(event.get("ts") or 0),
                "last_ts": int(event.get("ts") or 0),
                "qty": float(request.get("qty") or 0.0),
                "price": None,
                "notional": None,
                "attempts_24h": 0,
            })
            row["attempts_24h"] = int(row["attempts_24h"]) + 1
            if int(event.get("ts") or 0) >= int(row["last_ts"]):
                row.update({
                    "side": request.get("side") or row["side"],
                    "tag": request.get("tag") or row["tag"],
                    "reason": event.get("reason") or row["reason"],
                    "last_ts": int(event.get("ts") or 0),
                    "qty": float(request.get("qty") or 0.0),
                })

        prices = {
            row["symbol"]: float(row["price"])
            for row in position_details
            if row.get("price")
        }
        # Queued intents may reference symbols outside the current positions.
        # Those displayed amounts use the latest ledger mark, never a synchronous
        # second market-data fan-out. The old fetch_tickers(missing) path was the
        # dominant slow request on 2026-11-01 (~60s in order_center).
        marks = latest_equity.get("marks") or {}
        price_sources = {symbol: "venue" for symbol in prices}
        for symbol, raw_mark in marks.items():
            mark = float(raw_mark or 0.0)
            if mark > 0 and symbol not in prices:
                prices[str(symbol)] = mark
                price_sources[str(symbol)] = "ledger_mark"
        queued_rows = []
        for row in queued.values():
            price = prices.get(row["symbol"])
            if price:
                row["price"] = round(price, 12)
                row["notional"] = round(float(row["qty"]) * price, 2)
                row["price_source"] = price_sources.get(row["symbol"], "")
                row["price_as_of"] = int(latest_equity.get("ts") or now_ms)
            queued_rows.append(row)
        queued_rows.sort(key=lambda row: row["last_ts"], reverse=True)

        fills_by_order: dict[str, float] = {}
        for event in ledger:
            if event.get("kind") == "fill" and event.get("client_order_id"):
                key = str(event["client_order_id"])
                fills_by_order[key] = fills_by_order.get(key, 0.0) + float(event.get("qty") or 0.0)
        latest_orders: dict[str, dict[str, Any]] = {}
        for event in ledger:
            if event.get("kind") == "order" and event.get("client_order_id"):
                latest_orders[str(event["client_order_id"])] = event
        pending_orders = []
        known_open_ids = {
            str(client_id)
            for source in (live, swap)
            for client_id in (source.get("open_order_ids") or [])
        }
        for client_id, event in latest_orders.items():
            if int(event.get("ts") or 0) < since_ms:
                continue
            qty = float(event.get("qty") or 0.0)
            # Market-order acknowledgements may say status=open before the
            # subsequent fill row arrives. Any matched fill means the order is
            # not sitting in the venue queue; unlike a limit order, it should not
            # remain here forever because of fee/contract-unit rounding.
            if qty <= 0 or client_id in fills_by_order:
                continue
            symbol = str(event.get("symbol") or "")
            source = swap if ":" in symbol else live
            # A cancelled order remains status=open in the append-only ledger
            # because the OMS does not write a second "order" row on cancel.
            # When the venue's open-order list is readable, it is authoritative:
            # absent from that list means the order is no longer pending.
            if source.get("open_orders_available") and client_id not in known_open_ids:
                continue
            price = float(event.get("avg_price") or event.get("price") or 0.0)
            pending_orders.append({
                "client_order_id": client_id,
                "symbol": event.get("symbol") or "",
                "side": event.get("side") or "",
                "tag": event.get("tag") or "",
                "ts": int(event.get("ts") or 0),
                "qty": round(qty, 12),
                "price": price or None,
                "notional": round(qty * price, 2) if price else None,
                "status": event.get("status") or "open",
            })
        pending_orders.sort(key=lambda row: row["ts"], reverse=True)

        return {
            "as_of": int(swap.get("read_at") or live.get("read_at") or now_ms),
            "live": bool(live.get("available") or swap.get("available")),
            "position_mode": swap.get("position_mode", "unknown"),
            "position_mode_label": swap.get("position_mode_label", "未知"),
            "position_mode_source": "venue" if swap.get("available") else "ledger_fallback",
            "summary": {
                "spot_positions": len(positions),
                "spot_dust_positions": len(dust_positions),
                "contract_positions": len(contract_positions),
                "positions": len(positions) + len(contract_positions),
                "dust_notional": round(
                    sum(float(row.get("notional") or 0.0) for row in dust_positions), 6
                ),
                "queued_signals": len(queued_rows),
                "blocked_24h": blocked_total,
                "pending_orders": len(pending_orders),
                "closed_trades": int(closed.get("count") or 0),
                "closed_net": closed.get("net_total", 0.0),
                "closed_win_rate": closed.get("win_rate", 0.0),
            },
            "positions": positions,
            "dust_positions": dust_positions,
            "contract_positions": contract_positions,
            "position_groups": list(position_groups.values()),
            "queued": queued_rows,
            "pending_orders": pending_orders,
            "closed": closed.get("closed", []),
            "by_strategy": closed.get("by_strategy", []),
        }

    def asset_pnl(self, newcoin: dict[str, Any] | None = None) -> dict[str, Any]:
        """Realized and open PnL grouped by the strategy's asset sleeves.

        The legacy closed-trade table only pairs long spot positions. This view
        additionally recognizes perpetual shorts, converts contract quantities
        to base units when the ledger contains the matching order/fill pair, and
        keeps the new-listing project's paper ledger separate from the Demo
        account.
        """
        rows = self._ledger()
        fills = [row for row in rows if row.get("kind") == "fill"]
        equity = [row for row in rows if row.get("kind") == "equity"]
        if not equity:
            return {"available": False, "reason": "账本没有权益快照", "rows": []}

        orders = {
            str(row["client_order_id"]): row
            for row in rows
            if row.get("kind") == "order" and row.get("client_order_id")
        }
        fill_by_order: dict[str, float] = {}
        for fill in fills:
            client_id = fill.get("client_order_id")
            if client_id:
                fill_by_order[str(client_id)] = (
                    fill_by_order.get(str(client_id), 0.0) + float(fill.get("qty") or 0.0)
                )
        contract_sizes: dict[str, list[float]] = {}
        for client_id, order in orders.items():
            symbol = str(order.get("symbol") or "")
            filled = fill_by_order.get(client_id, 0.0)
            if ":" not in symbol or filled <= 0:
                continue
            ratio = float(order.get("qty") or 0.0) / filled
            if 1e-8 <= ratio <= 1e8:
                contract_sizes.setdefault(symbol, []).append(ratio)
        contract_size = {
            symbol: float(st.median(values)) for symbol, values in contract_sizes.items()
        }

        new_symbols = {
            symbol for symbol, tier in self.config.symbol_tiers.items() if tier == "new"
        }
        members = {
            name: set(leg.symbols) for name, leg in self.config.risk.legs.items() if leg.symbols
        }
        prefixes = {
            name: leg.symbol_prefix
            for name, leg in self.config.risk.legs.items()
            if leg.symbol_prefix
        }
        labels = {
            "spot": "现货",
            "perp_long": "合约多单",
            "perp_short": "合约空单",
            "tradfi": "TradFi",
            "options": "期权",
            "newcoin": "新币 / 链上",
            "newcoin_paper": "新币研究（纸面）",
        }

        def symbol_bucket(symbol: str, signed_qty: float | None = None) -> str:
            upper = symbol.upper()
            if ":" in symbol:
                return "perp_long" if (signed_qty or 0.0) > 0 else "perp_short"
            if upper.endswith(("-C", "-P")):
                return "options"
            if symbol in new_symbols:
                return "newcoin"
            if leg_of(symbol, members, prefixes) == "tradfi":
                return "tradfi"
            return "spot"

        def fee_usd(fill: dict[str, Any]) -> float:
            fee = float(fill.get("fee") or 0.0)
            if fee == 0:
                return 0.0
            fee_ccy = str(fill.get("fee_ccy") or "")
            symbol = str(fill.get("symbol") or "")
            base = symbol.split("/", 1)[0].split(":", 1)[0]
            price = float(fill.get("price") or 0.0)
            if fee_ccy and fee_ccy == base and price > 0:
                return fee * price
            return fee

        states: dict[str, dict[str, float]] = {}
        realized = {key: 0.0 for key in labels}
        for fill in sorted(fills, key=lambda row: int(row.get("ts") or 0)):
            symbol = str(fill.get("symbol") or "")
            qty = float(fill.get("qty") or 0.0)
            price = float(fill.get("price") or 0.0)
            if not symbol or qty <= 0 or price <= 0:
                continue
            unit = contract_size.get(symbol, 1.0) if ":" in symbol else 1.0
            signed_qty = qty * unit * (1.0 if fill.get("side") == "buy" else -1.0)
            fee = fee_usd(fill)
            state = states.setdefault(symbol, {"qty": 0.0, "avg": 0.0, "fees": 0.0})
            old_qty = float(state["qty"])
            if abs(old_qty) < 1e-12:
                state.update({"qty": signed_qty, "avg": price, "fees": fee})
                continue
            if old_qty * signed_qty > 0:
                new_qty = old_qty + signed_qty
                state["avg"] = (
                    abs(old_qty) * float(state["avg"]) + abs(signed_qty) * price
                ) / abs(new_qty)
                state["qty"] = new_qty
                state["fees"] = float(state["fees"]) + fee
                continue

            close_qty = min(abs(old_qty), abs(signed_qty))
            bucket = symbol_bucket(symbol, old_qty)
            gross = (
                (price - float(state["avg"])) * close_qty
                if old_qty > 0
                else (float(state["avg"]) - price) * close_qty
            )
            opening_fee = float(state["fees"]) * close_qty / abs(old_qty)
            realized[bucket] += gross - opening_fee - fee * close_qty / abs(signed_qty)
            state["fees"] = max(0.0, float(state["fees"]) - opening_fee)
            state["qty"] = old_qty + signed_qty
            if abs(float(state["qty"])) < 1e-12:
                state.update({"qty": 0.0, "avg": 0.0, "fees": 0.0})
            elif float(state["qty"]) * old_qty < 0:
                state.update({"qty": float(state["qty"]), "avg": price, "fees": 0.0})

        snapshot = equity[-1]
        live_positions = snapshot.get("positions") or {}
        marks = snapshot.get("marks") or {}
        unrealized = {key: 0.0 for key in labels}
        position_counts = {key: 0 for key in labels}
        unknown_cost: list[str] = []
        for symbol, raw_qty in live_positions.items():
            symbol = str(symbol)
            qty = float(raw_qty or 0.0)
            if abs(qty) < 1e-12:
                continue
            unit = contract_size.get(symbol, 1.0) if ":" in symbol else 1.0
            qty_base = qty * unit
            state = states.get(symbol)
            bucket = symbol_bucket(symbol, qty_base)
            position_counts[bucket] += 1
            base_symbol = symbol.split(":", 1)[0]
            mark = float(marks.get(symbol) or marks.get(base_symbol) or 0.0)
            if not state or abs(float(state["qty"])) < 1e-12 or mark <= 0:
                unknown_cost.append(symbol)
                continue
            avg = float(state["avg"])
            pnl = (
                (mark - avg) * qty_base if qty_base > 0 else (avg - mark) * abs(qty_base)
            )
            unrealized[bucket] += pnl - float(state["fees"])

        funding = {key: 0.0 for key in labels}
        funding_times = [int(row.get("ts") or 0) for row in equity]
        for event in rows:
            if event.get("kind") != "funding":
                continue
            symbol = str(event.get("symbol") or "")
            amount = float(event.get("amount") or 0.0)
            if not symbol or amount == 0:
                continue
            event_ts = int(event.get("bill_ts") or event.get("ts") or 0)
            index = bisect_right(funding_times, event_ts) - 1
            position_qty = 0.0
            if index >= 0:
                position_qty = float(
                    (equity[index].get("positions") or {}).get(symbol) or 0.0
                )
            bucket = symbol_bucket(symbol, position_qty)
            funding[bucket] += amount

        paper = newcoin or {}
        journal = paper.get("journal") or {}
        if paper.get("available") and journal.get("net_usd") is not None:
            realized["newcoin_paper"] = float(journal.get("net_usd") or 0.0)

        out_rows = []
        for key in ("spot", "perp_long", "perp_short", "tradfi", "options", "newcoin", "newcoin_paper"):
            is_paper = key == "newcoin_paper"
            real = realized[key]
            unreal = unrealized[key]
            funding_value = funding[key]
            out_rows.append({
                "key": key,
                "label": labels[key],
                "realized": round(real, 2),
                "unrealized": round(unreal, 2),
                "funding": round(funding_value, 2),
                "total": round(real + unreal + funding_value, 2),
                "positions": position_counts[key],
                "scope": "paper" if is_paper else "account",
                "note": (
                    "新币主观策略独立纸面账，不计入 OHK Demo 账户合计"
                    if is_paper else ""
                ),
            })
        account_rows = [row for row in out_rows if row["scope"] == "account"]
        account_trade_total = round(
            sum(row["realized"] + row["unrealized"] for row in account_rows), 2
        )
        account_funding = round(sum(row["funding"] for row in account_rows), 2)
        account_component_total = round(account_trade_total + account_funding, 2)
        equity_delta = (
            float(snapshot.get("equity") or 0.0)
            - float(equity[0].get("equity") or 0.0)
        )
        return {
            "available": True,
            "as_of": int(snapshot.get("ts") or 0),
            "rows": out_rows,
            "account_realized": round(sum(row["realized"] for row in account_rows), 2),
            "account_unrealized": round(sum(row["unrealized"] for row in account_rows), 2),
            "account_funding": account_funding,
            "account_trade_total": account_trade_total,
            "account_component_total": account_component_total,
            "account_total": account_component_total,
            "paper_total": round(realized["newcoin_paper"], 2),
            "equity_delta": round(equity_delta, 2),
            "other_net": round(equity_delta - account_component_total, 2),
            "unknown_cost_symbols": sorted(unknown_cost),
            "scope": "交易损益（已实现 + 浮动）+ 资金费；新币研究纸面账单列",
            "contract_sizes": {key: round(value, 8) for key, value in contract_size.items()},
        }

    def timeline(self) -> list[dict[str, Any]]:
        return merge_timeline(self._ledger(), self._alerts())

    def strategies(self) -> list[dict[str, Any]]:
        # Read strategies.toml directly rather than the parsed model: the panel is
        # supposed to show the operator EVERY configured parameter, including any
        # the model does not surface as a field.
        raw_all: dict[str, Any] = {}
        toml_path = Path(self.config.config_dir) / "strategies.toml"
        if toml_path.exists():
            try:
                raw_all = tomllib.loads(toml_path.read_text(encoding="utf-8")).get(
                    "strategies"
                ) or {}
            except (tomllib.TOMLDecodeError, OSError):
                raw_all = {}
        policy = strategy_admission(self.config)
        admission = {
            row["strategy"]: row for row in policy["decisions"]
        }
        out: list[dict[str, Any]] = []
        for name, spec in self.config.strategies.items():
            raw = dict(raw_all.get(name) or {})
            configured_enabled = bool(
                raw.get("enabled", getattr(spec, "enabled", False))
            )
            decision = admission.get(name) or {
                "admitted": False,
                "state": "disabled",
                "reason": "strategy is disabled in config",
            }
            out.append(
                {
                    "name": name,
                    "enabled": configured_enabled,
                    "runtime_enabled": configured_enabled and bool(decision["admitted"]),
                    "admission": decision,
                    "timeframe": raw.get("timeframe") or getattr(spec, "timeframe", None),
                    "confirm": raw.get("confirm_timeframe"),
                    "description": raw.get("description", ""),
                    "symbols": raw.get("symbols", []),
                    "edge_cost_multiple": raw.get("min_edge_cost_multiple"),
                    "stop_atr": raw.get("stop_atr_multiple"),
                    "take_profit_r": raw.get("take_profit_r_multiple"),
                    "partial_fraction": raw.get("partial_fraction"),
                    "breakeven_at_r": raw.get("breakeven_at_r"),
                    "params": raw,
                }
            )
        out.sort(key=lambda s: (not s["enabled"], s["name"]))
        return out

    def risk_limits(self, *, summary: dict[str, Any] | None = None) -> dict[str, Any]:
        risk = self.config.risk
        per_trade = risk.per_trade
        account = risk.account
        circuit = risk.circuit
        equity = (summary if summary is not None else self.summary())["equity"] or 0.0

        def usd(pct: float) -> float:
            return round(equity * pct / 100.0, 2)

        return {
            "absolute_order_cap": per_trade.max_order_notional_usd,
            "order_cap_pct": per_trade.max_order_notional_pct,
            "max_positions": account.max_open_positions,
            "max_gross_pct": account.max_gross_exposure_pct,
            "max_heat_pct": account.max_heat_pct,
            "max_trades_per_day": account.max_trades_per_day,
            "min_cash_buffer_pct": account.min_cash_buffer_pct,
            "daily_stop_open_pct": circuit.daily_loss_stop_open_pct,
            "daily_flatten_pct": circuit.daily_loss_flatten_pct,
            "max_drawdown_kill_pct": circuit.max_drawdown_kill_pct,
            "adopt_existing": account.adopt_existing_positions,
            # The 50/50 split (README 20/28). Rendered as its own block because
            # the account-level numbers above are now the SUM of these, and a
            # reader who only sees "gross 100%" would think risk was doubled.
            "legs": {
                name: {
                    "max_gross_pct": leg.max_gross_exposure_pct,
                    "max_gross_usd": usd(leg.max_gross_exposure_pct),
                    "max_positions": leg.max_open_positions,
                    "max_heat_pct": leg.max_heat_pct,
                    "max_heat_usd": usd(leg.max_heat_pct),
                    "max_trades_per_day": leg.max_trades_per_day,
                }
                for name, leg in risk.legs.items()
            },
            # Stop distance lives in the risk tiers, not in strategies.toml, so the
            # strategy panel needs it from here to avoid showing a bare "-".
            "tier_stops": {
                name: {
                    "stop_atr": getattr(tier, "stop_atr_multiple", None),
                    "max_stop_pct": getattr(tier, "max_stop_pct", None),
                    "max_positions": getattr(tier, "max_positions", None),
                    "max_trades_per_day": getattr(tier, "max_trades_per_day", None),
                }
                for name, tier in risk.tiers.items()
            },
            "in_usd": {
                "max_order_majors": min(
                    usd(per_trade.max_order_notional_pct),
                    usd(risk.tiers["majors"].max_order_notional_pct),
                )
                if per_trade.max_order_notional_usd <= 0
                else per_trade.max_order_notional_usd,
                "gross": usd(account.max_gross_exposure_pct),
                "heat": usd(account.max_heat_pct),
                "daily_stop_open": usd(circuit.daily_loss_stop_open_pct),
                "daily_flatten": usd(circuit.daily_loss_flatten_pct),
                "kill_switch": usd(circuit.max_drawdown_kill_pct),
            },
        }

    def risk_budget(self) -> dict[str, Any]:
        pairs_path = self.config.data_dir / "carry" / "pairs.json"
        try:
            pairs = json.loads(pairs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pairs = {}
        metrics = self.live_metrics()
        return build_risk_budget(
            self.config,
            self._ledger(),
            pairs=pairs,
            total_heat_pct=metrics.get("ta_heat_pct"),
        )

    def audit(self) -> list[dict[str, Any]]:
        path = self.root / "docs" / "changelog.jsonl"
        signature = self._file_signature(path)
        if signature is None:
            return []
        if self._audit_cache and self._audit_cache[0] == signature:
            return self._audit_cache[1]
        rows = read_jsonl(path)
        rows.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
        self._audit_cache = (signature, rows)
        return rows

    def decisions(self) -> dict[str, Any]:
        """**待用户决定的事**（`docs/progress.json` 里 state = waiting_decision 的行）。

        2026-10-13：这些条目原来只活在巡检回复和进度表里 —— 而进度表看板根本不读，
        于是「下一步做什么」的唯一事实来源在看板上是隐形的。这里把它读进来，
        并在面板上把**兄弟项目的待决项**（它发布的 JSON 里有 progress.rows）一起列出来。
        """
        path = self.root / "docs" / "progress.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"updated": None, "rows": [], "reason": f"{type(exc).__name__}: {exc}"}
        rows = [r for r in (payload.get("rows") or [])
                if str(r.get("state")) == "waiting_decision"]
        return {
            "updated": payload.get("updated"),
            "rows": [{"id": r.get("id"), "item": r.get("item"),
                      "next": r.get("next"), "gate": r.get("gate")} for r in rows],
        }

    def readiness(self) -> dict[str, Any]:
        """切实盘门槛（README 70.6）的数字版。

        2026-10-13：六条门槛原来只写在散文里，每次问「能不能切实盘」都要重新论证一遍。
        `scripts/live_readiness.py` 每天把每条算成一个可复核的数，落 `data/readiness/readiness.json`；
        这里只读它 —— 读不到就给原因，不编一个 0（缺文件 ≠ 门槛全灭）。
        """
        path = self.root / "data" / "readiness" / "readiness.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        return {"available": True, **payload}

    def artifacts(self) -> list[dict[str, Any]]:
        """Raw trail: reports, archives and the running logs, newest first."""
        out: list[dict[str, Any]] = []
        for folder, label in (
            ("reports", "报告"),
            ("archive", "归档账本"),
            ("logs", "运行日志"),
        ):
            base = self.root / folder
            if not base.is_dir():
                continue
            for path in sorted(base.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:14]:
                if not path.is_file():
                    continue
                stat = path.stat()
                out.append(
                    {
                        "group": label,
                        "name": path.name,
                        "folder": folder,
                        "bytes": stat.st_size,
                        "mtime": int(stat.st_mtime * 1000),
                    }
                )
        out.sort(key=lambda r: r["mtime"], reverse=True)
        return out

    def refit_history(self) -> list[dict[str, Any]]:
        rows = read_jsonl(self.root / "reports" / "refit-changelog.jsonl", limit=200)
        out = []
        for row in rows:
            out.append(
                {
                    "ts": int(row.get("ts") or 0),
                    "strategy": row.get("strategy"),
                    "objective": row.get("objective"),
                    "decision": row.get("decision"),
                    "mean_delta_pp": row.get("mean_delta_pp"),
                    "reasons": row.get("reasons") or [],
                    "overrides": row.get("overrides") or {},
                }
            )
        out.sort(key=lambda r: r["ts"], reverse=True)
        return out

    def monitor(self) -> dict[str, Any]:
        """Six-dimension environment read, shown for OBSERVATION only.

        Measurement (scripts/monitor_study.py, 2026-10-07) said the framework's
        own claim does not hold here: in both halves of a 180-day sample the
        "risk_off" buckets had the BETTER forward 24h returns (+0.68%/-0.16% and
        +1.31%/+0.38% versus risk_on+neutral). So this panel is deliberately NOT
        wired into position sizing - it is here so the tape stays legible, and so
        a future regime can be compared against this reading.
        """
        if self._monitor_cache and (time.time() - self._monitor_cache[0]) < 300.0:
            return self._monitor_cache[1]
        from .history import read_bars
        from .monitor import detect

        directory = self.config.data_dir / "history" / self.venue
        bars: dict[str, list[Any]] = {}
        newest = 0
        for path in sorted(directory.glob("*-USDT__1h.jsonl")):
            symbol = path.name.split("__")[0].replace("-", "/", 1)
            rows = read_bars(path)
            if len(rows) > 300:
                bars[symbol] = rows
                newest = max(newest, int(rows[-1].ts))
        state = detect(bars)
        payload = {
            "score": state.score,
            "max_score": 30,
            "reds": state.reds,
            "label": state.label,
            "multiplier": state.multiplier,
            "symbols": state.symbols,
            "as_of": newest,
            "dimensions": [
                {
                    "name": d.name,
                    "score": d.score,
                    "value": d.value,
                    "detail": d.detail,
                    "red": d.red,
                }
                for d in state.dimensions
            ],
            "verdict": (
                "已实测：本数据上『环境差』那组未来 24h 收益反而更好"
                "（两半样本同向），故只作观察，不接仓位刹车"
            ),
        }
        self._monitor_cache = (time.time(), payload)
        return payload

    # A real two-leg round trip on the demo venue, 2026-10-07, notional $202:
    # fees 30.0bps (spot 10+10, perp 5+5) + 14.8bps of spread and leg risk =
    # 44.9bps. README section 26 modelled 34bps from fee schedules alone; the
    # measured number is what the panel shows, because carry's breakeven IS this
    # number divided by the funding it collects - a 11bps understatement is a
    # third of the trade.
    CARRY_ROUND_TRIP_BPS = 45.0

    def carry(self) -> dict[str, Any]:
        """Funding-rate carry: what the stream pays, and how long until it pays back.

        Read-only, from the cached funding history in data/history/funding (13 OKX
        perps, 8h settlements). This is the one non-directional path left open
        after README section 25 showed a coin flip beat every factor strategy: it
        forecasts nothing, so a null result cannot make it negative - only cost,
        funding flips, or a violent upside move liquidating the short leg can.
        """
        if self._carry_cache and (time.time() - self._carry_cache[0]) < 300.0:
            return self._carry_cache[1]
        from .funding import load_funding_dir

        series = load_funding_dir(self.config.path("data/history/funding"))
        cutoff = int(time.time() * 1000) - 30 * 86_400_000
        rows: list[dict[str, Any]] = []
        for name, fs in series.items():
            rates = [r for ts, r in zip(fs.timestamps, fs.rates) if ts >= cutoff]
            if len(rates) < 3:
                continue
            daily_bps = (sum(rates) / len(rates)) * 3 * 10_000.0  # 3 settlements/day
            rows.append(
                {
                    "symbol": f"{name.split('-')[0]}/USDT",
                    "samples": len(rates),
                    "bps_per_day": round(daily_bps, 2),
                    "annual_pct": round(daily_bps * 365 / 100.0, 2),
                    "breakeven_days": (
                        round(self.CARRY_ROUND_TRIP_BPS / daily_bps, 1)
                        if daily_bps > 0
                        else None
                    ),
                }
            )
        rows.sort(key=lambda r: -r["bps_per_day"])
        payload = {
            "round_trip_bps": self.CARRY_ROUND_TRIP_BPS,
            "window_days": 30,
            "symbols": rows,
            "positive": sum(1 for r in rows if r["bps_per_day"] > 0),
            "swap_venue_configured": "okx_demo_swap" in self.config.venues,
            "tool": "scripts/carry.py",
        }
        self._carry_cache = (time.time(), payload)
        return payload

    def options(self) -> dict[str, Any]:
        """期权腿（1.1）：每日闸门 + **执行能力的事实**。

        为什么把它放上面板（2026-10-12）：这天闸门**首次开启**（BTC 连续 5 天 RV−IV ≥1.5pp），
        但那是这条腿最重要的状态变化、却只能靠读 `data/options/gate.jsonl` 才看得到；
        更糟的是，**同一天我自己**就因为只看「落地清单」不看结论，把一件早已结案的事
        （换 ~$100 USDT→BTC）又做了一遍（净成本 $0.27，已卖回）。
        把「这套环境买不到期权」直接写在面板上，是防止下一个人重犯的最省事办法。
        """
        latest: dict[str, Any] = {}
        try:
            lines = [ln for ln in self.config.path("data/options/gate.jsonl")
                     .read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                latest = json.loads(lines[-1])
        except (OSError, ValueError):
            latest = {}
        premium: dict[str, Any] = {}
        try:
            premium = json.loads(self.config.path("config/options_premium.json")
                                 .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            premium = {}
        families = [
            {
                "family": name,
                "latest_date": spec.get("latest_date"),
                "run_days": spec.get("run_days"),
                "latest_pct": spec.get("latest_rv_minus_iv_pp"),
                "open": bool(spec.get("open")),
                "series": spec.get("series") or [],
            }
            for name, spec in (latest.get("families") or {}).items()
        ]
        return {
            "available": bool(latest),
            "generated_at": latest.get("generated_at"),
            "days": latest.get("days"),
            "min_edge_pp": latest.get("min_edge_pp"),
            "families": families,
            "open": latest.get("open") or [],
            "enabled": bool(premium.get("enabled")),
            "quota_pct": 20,
            "executable": False,
            "executable_reason": (
                "这套模拟环境买不到期权（README §69：市价被拒 50016、按展示卖一价被拒 51006、"
                "挂买一价等 25 分钟无人成交；2026-10-12 复测 12 分钟同样无人卖）—— "
                "差的是有对手方的场所，不是判据、也不是代码"
            ),
        }

    def onchain(self, *, include_study: bool = True) -> dict[str, Any]:
        # The research pass walks the whole snapshots store. Keep it off the core
        # request path and reuse a successful pass for 15 minutes; the cheap view
        # only reads the watchlist plus the store's line count/mtime.
        if not include_study:
            heavy = self._onchain_caches.get(True)
            if heavy and (time.time() - heavy[0]) < 900.0:
                return heavy[1]
        ttl = 900.0 if include_study else 15.0
        cached = self._onchain_caches.get(include_study)
        if cached and (time.time() - cached[0]) < ttl:
            return cached[1]
        watchlist = self.config.path("data/onchain/watchlist.json")
        candidates: list[dict[str, Any]] = []
        if watchlist.exists():
            try:
                payload = json.loads(watchlist.read_text(encoding="utf-8"))
                candidates = list(payload.get("candidates") or [])
            except (json.JSONDecodeError, OSError):
                candidates = []
        for row in candidates:
            liquidity = float(row.get("liquidity_usd") or 0.0)
            row["h1_turnover"] = round(
                (float(row.get("volume_h1_usd") or 0.0) / liquidity), 3
            ) if liquidity else 0.0
        candidates.sort(key=lambda r: -r.get("h1_turnover", 0.0))
        store = self.config.path("data/onchain/snapshots.jsonl")
        payload = {
            "candidates": candidates[:25],
            "candidate_count": len(candidates),
            "store_rows": sum(1 for _ in store.open("r", encoding="utf-8")) if store.exists() else 0,
            "store_mtime": int(store.stat().st_mtime * 1000) if store.exists() else 0,
            "zero_change": None,
        }
        if include_study and store.exists():
            try:
                from .onchain.study import dedupe_rows, zero_change_ratio

                wanted = {c.get("mint") for c in candidates}
                rows = [
                    r
                    for r in dedupe_rows(read_jsonl(store, limit=40_000))
                    if not wanted or r.get("mint") in wanted
                ]
                payload["zero_change"] = zero_change_ratio(rows)
            except Exception:  # noqa: BLE001 - the panel is context, never fatal
                payload["zero_change"] = None
        self._onchain_caches[include_study] = (time.time(), payload)
        return payload

    def funding_basis(self, hours: float = 24.0) -> dict[str, Any]:
        """资金费的两个口径：场馆账单（模拟盘费率）vs 公开费率（结论口径）。

        2026-10-12 定性：模拟盘给 CRV 的资金费是公开费率的 **约 248 倍**，结算频率也不同
        （每小时 vs 每 8 小时），甚至实盘费率为负的日子模拟盘照样付钱。钱是真的（进了账户），
        但**它不能证明任何策略收益**。这句话必须由看板自己说出来 —— 否则下一个人还会拿
        账单当收益，而这正是 10-11 那天 +0.700% 的来源。

        只读本地文件（账本 + 费率序列），不联网；口径计算只有一份实现
        （`ta.funding.income_from_rates`，复盘脚本用同一份）。
        """
        import time as _time

        from .funding import income_from_rates, load_funding_dir

        now_ms = int(_time.time() * 1000)
        start_ms = now_ms - int(hours * 3_600_000)
        ledger = self._ledger()
        demo = sum(
            float(e.get("amount") or 0.0)
            for e in ledger
            if e.get("kind") == "funding" and start_ms <= int(e.get("ts") or 0) <= now_ms
        )
        out: dict[str, Any] = {"window_hours": hours, "demo_usd": round(demo, 4),
                               "live_usd": None, "ratio": None, "level": "info"}
        equity = [e for e in ledger if e.get("kind") == "equity"]
        if not equity:
            return {**out, "available": False, "reason": "账本里没有 equity 记录"}
        series = load_funding_dir(self.config.path("data/history/funding"))
        if not series:
            return {**out, "available": False, "reason": "没有费率文件（data/history/funding）"}
        live = income_from_rates(
            equity[-1].get("positions") or {},
            equity[-1].get("marks") or {},
            series,
            start_ms,
            now_ms,
            contract_sizes=inferred_contract_sizes(ledger),
        )
        out.update({"available": True, "live_usd": live["total"], "partial": live["partial"],
                    "series_through": live["series_through"],
                    "missing_series": live["missing_series"]})
        if demo and live["total"] <= 0:
            out["level"] = "warn"                       # 连方向都不一样，必须说
        elif live["total"]:
            ratio = demo / live["total"]
            out["ratio"] = round(ratio, 1)
            out["level"] = "warn" if abs(ratio) >= 5 else "info"
        return out

    def redflags(self) -> list[dict[str, Any]]:
        """The same checks the 2-hourly inspection runs, computed live."""
        ledger = self._ledger()
        metrics = self.live_metrics()
        flags: list[dict[str, Any]] = []

        now_ms = int(time.time() * 1000)
        # 2026-10-12: 三条扫**全量历史**的检查（幽灵卖单 / 接管成交 / 熔断与强平）原来是
        # 「一旦发生过就永远报同一个级别」。那是把**审计发现**当成**现状**报：一次已经
        # 处理过的旧事会永久压在 critical 上，而这恰好会训练出「红旗看多了就不看」——
        # 本项目最怕的那种失效。改成**新鲜度决定音量**：24 小时内按原级别（那是"现在"），
        # 更早降为 info 并带上「最近一次」的日期 —— 不隐藏，但不再喊狼。
        def split_fresh(events: list[dict], within_hours: float = 24.0) -> tuple[list, list]:
            fresh, older = [], []
            for event in events:
                ts = event.get("ts")
                age_h = ((now_ms - int(ts)) / 3_600_000.0
                         if isinstance(ts, (int, float)) else None)
                (older if age_h is not None and age_h > within_hours else fresh).append(event)
            return fresh, older

        def stamp(events: list[dict]) -> str:
            ts = max((int(e.get("ts") or 0) for e in events), default=0)
            if not ts:
                return "时间未知"
            return datetime.datetime.fromtimestamp(ts / 1000).strftime("%m-%d %H:%M")

        ghost_all = [
            e
            for e in ledger
            if e.get("kind") == "order"
            and e.get("side") == "sell"
            and float(e.get("qty") or 0.0) in (1.0, 100.0)
        ]
        ghost, ghost_old = split_fresh(ghost_all)
        if ghost:
            flags.append(
                {
                    "level": "critical",
                    "title": "幽灵卖单",
                    "detail": f"24 小时内出现 {len(ghost)} 笔 1.0/100.0 的卖出 —— 可能卖掉手动底仓",
                }
            )
        elif ghost_old:
            flags.append(
                {
                    "level": "info",
                    "title": "幽灵卖单（历史）",
                    "detail": f"历史上出现过 {len(ghost_old)} 笔 1.0/100.0 的卖出，"
                              f"最近一次 {stamp(ghost_old)}（已不在 24 小时窗口内，仅存档）",
                }
            )

        adopted_all = [e for e in ledger if e.get("tag") == "adopted"]
        adopted, adopted_old = split_fresh(adopted_all)
        if adopted:
            flags.append(
                {
                    "level": "warn",
                    "title": "出现接管成交",
                    "detail": f"24 小时内 {len(adopted)} 笔 tag=adopted —— 接管逻辑被打开了",
                }
            )
        elif adopted_old:
            flags.append(
                {
                    "level": "info",
                    "title": "接管成交（历史）",
                    "detail": f"历史 {len(adopted_old)} 笔 tag=adopted，最近一次 "
                              f"{stamp(adopted_old)}",
                }
            )

        if metrics.get("ta_kill_switch"):
            flags.append({"level": "critical", "title": "熔断已触发", "detail": "ta_kill_switch=1"})

        # The daily research job reports on itself (bounded retries, then a named
        # list). A day that still needs a re-run is a data gap in the making - the
        # options IV-RV gate reads the series this job writes.
        job = self.daily_job()
        if job and job["needs_rerun"]:
            flags.append(
                {
                    "level": "warn",
                    "title": "每日任务需补跑",
                    "detail": (f"重试 3 次后仍失败 {len(job['needs_rerun'])} 步："
                               f"{'、'.join(job['needs_rerun'])}（{job['generated_at']}）"),
                }
            )

        for entry in self.batch_jobs():
            if not entry["stale"]:
                continue
            age = entry["age_hours"]
            flags.append(
                {
                    "level": "warn",
                    "title": f"批量任务超时未运行：{entry['name']}",
                    "detail": (f"{entry['label']} 的日志 "
                               f"{'缺失' if age is None else f'已 {age} 小时没更新'}"
                               f"（阈值 {entry['stale_after_hours']:g}h）"),
                }
            )

        risk_events = [e for e in ledger if e.get("kind") == "risk"]
        blocked = Counter(str(e.get("action")) for e in risk_events)
        # "reconciliation mismatch" is deliberately NOT in this list: it fires on a
        # schedule, so counting it says nothing. It is judged below on whether the
        # residual is DRIFTING.
        for title in ("killed", "daily loss flatten"):
            if not blocked.get(title):
                continue
            fresh_hits, old_hits = split_fresh(
                [e for e in risk_events if str(e.get("action")) == title])
            # 2026-10-01 那次 kill switch 是**故意实测**（清单里明确写着"不是事故"）——
            # 历史计数降为 info 之后，它至少不会再把 critical 位占着。
            if fresh_hits:
                flags.append(
                    {
                        "level": "warn" if title != "killed" else "critical",
                        "title": title,
                        "detail": f"24 小时内出现 {len(fresh_hits)} 次"
                                  f"（历史累计 {blocked[title]} 次）",
                    }
                )
            elif old_hits:
                flags.append(
                    {
                        "level": "info",
                        "title": f"{title}（历史）",
                        "detail": f"历史累计 {blocked[title]} 次，最近一次 "
                                  f"{stamp(old_hits)}（已不在 24 小时窗口内）",
                    }
                )

        # Position diffs are a HARD zero: a leg the venue does not have (or has at
        # a different size) is a real book error - that is what the phantoms were.
        recent_checks = reconciliation_checks_since(
            ledger, self._baseline_created_ms()
        )
        # 2026-10-12: 加**新鲜度**约束。runner 只在「不匹配签名变化」时记一条（成功时不记），
        # 而签名里含场馆现金值 —— 现金随资金费大约每小时变一次，所以**真的还在不一致**会
        # 每小时刷新一条；已经解决的那条不会再刷新。没有这条约束时，任何一次历史位置差都会
        # 永远挂在看板上：今天我自己就造出来过一次（外部换币 → 位置差 → 卖回后两边已一致，
        # warn 却还在），那正是「告警读的是历史而不是现状」这一类缺陷。
        latest = recent_checks[-1] if recent_checks else None
        fresh_age_ms = 2 * 3600 * 1000        # 约两个记录周期
        is_fresh = (
            latest is not None
            and (int(time.time() * 1000) - int(latest.get("ts") or 0)) <= fresh_age_ms
        )
        latest_positions = position_diff_count(latest.get("diffs")) if is_fresh else 0
        if latest_positions:
            flags.append(
                {
                    "level": "warn",
                    "title": "仓位对账不一致",
                    "detail": f"最近一次对账有 {latest_positions} 条仓位差异（应为 0）",
                }
            )

        # The cash residual cannot reach zero on this account, so judge stability.
        # Only the CURRENT stance counts: a stretch that still had position diffs is
        # a different regime (it was mid-repair), and folding it in would call a
        # settled account "drifting" for a week.
        current_from = 0
        for index, event in enumerate(recent_checks):
            if position_diff_count(event.get("diffs")):
                current_from = index + 1
        stable_checks = recent_checks[current_from:]
        # 2026-10-12: 再切一刀 —— **换过口径的那一段不跟前一段比**。判据写在
        # `basis_step_index`：我们的 flow 跳了而场馆现金没动，那是模型变了不是钱在动。
        # 不切的话，一次口径修正会让看板喊 8 小时的"在漂移"（今天实测），
        # 而"喊了 8 分钟就该停"的告警纪律在这个项目里已经写下过。
        series = cash_series(stable_checks)
        if series:
            stable_checks = stable_checks[basis_step_index(series):]
        residuals = cash_residuals(stable_checks)
        if residuals:
            level, detail = cash_residual_flag(residuals)
            flags.append(
                {
                    "level": level,
                    "title": "现金对账残余（稳定）" if level == "info" else "现金对账残余在漂移",
                    "detail": detail,
                }
            )

        degraded = metrics.get("ta_venue_degraded_total", 0.0)
        # 2026-10-13（10-12 复盘建议 ③）：只报「累计」等于永远等不到阈值 ——
        # 一次网络抖动会永久挂在面板上，而真正该看的是**最近 24h 的频次**。
        degraded_events = [e for e in risk_events
                           if str(e.get("action") or "").startswith("venue degraded")]
        fresh_degraded, _ = split_fresh(degraded_events)
        degraded_limit = float(self.thresholds().get("venue_degraded_24h", 5.0))
        if degraded or fresh_degraded:
            level = "warn" if len(fresh_degraded) > degraded_limit else "info"
            detail = (f"最近 24h **{len(fresh_degraded)} 次**"
                      f"（累计 {int(degraded)} 次；每次约暂停开仓 2 分钟）")
            if level == "warn":
                detail += (f"；**超过阈值 {degraded_limit:g} 次/24h** —— 代理/上游稳定性要看")
            flags.append({"level": level, "title": "网络降级计数", "detail": detail})
        basis = self.funding_basis()
        if basis.get("available") and basis.get("level") == "warn":
            live_text = (f"${basis['live_usd']:,.4f}"
                         if basis.get("live_usd") is not None else "n/a")
            if basis.get("ratio") is None:
                detail = (f"最近 {basis['window_hours']:g}h 模拟盘到账 "
                          f"${basis['demo_usd']:,.2f}，公开费率口径 {live_text} —— **方向相反**")
            else:
                detail = (f"最近 {basis['window_hours']:g}h 模拟盘到账 "
                          f"${basis['demo_usd']:,.2f} vs 公开费率口径 {live_text}"
                          f"（{basis['ratio']:,.0f} 倍）")
            if basis.get("partial") and basis.get("series_through"):
                through = datetime.datetime.fromtimestamp(
                    int(basis["series_through"]) / 1000).strftime("%m-%d %H:%M")
                detail += f"；费率序列只到 {through}，实盘口径是**下界**"
            flags.append(
                {
                    "level": "info",
                    "title": "资金费口径：账单是模拟盘费率",
                    "detail": detail + "；**收益率结论只能用公开费率口径**"
                                       "（2026-10-12 定性，见 README §16）",
                }
            )
        flags.extend(self.alert_breaches())
        order = {"critical": 0, "warn": 1, "info": 2}
        flags.sort(key=lambda f: order.get(f.get("level", "info"), 3))
        return flags

    # ---- threshold watchdog ----------------------------------------------
    @staticmethod
    def _port_alive(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
        """Is anything accepting connections on this loopback port?

        A TCP connect, not `lsof`. The launchd PATH does not include /usr/sbin
        (where lsof lives), so a subprocess lookup silently reported every service
        as "no pid" - a monitoring panel that fails open is worse than none.
        """
        import socket

        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    @staticmethod
    def _port_pid(port: int) -> str:
        """Best-effort pid lookup; empty is acceptable, callers use _port_alive."""
        for binary in ("/usr/sbin/lsof", "lsof"):
            try:
                res = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    [binary, "-tiTCP", str(port), "-sTCP:LISTEN"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            line = (res.stdout or "").strip()
            if line:
                return line.splitlines()[0]
        return ""

    def services(self) -> dict[str, Any]:
        """launchd job state + port + pid file for each moving part.

        Liveness is judged by the PORT ANSWERING first and the pid file second:
        `ps`/`kill -0` give false negatives in some sandboxes, which is exactly how
        a dead watchdog got reported as healthy before.

        ONE `launchctl list` call for all three jobs, not three `launchctl print`
        calls: the page polls every 15s and the first version spawned 5+
        subprocesses per refresh, which made the API intermittently time out.
        """
        if self._services_cache and (time.time() - self._services_cache[0]) < 30.0:
            return self._services_cache[1]

        listed: dict[str, str] = {}
        try:
            res = subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["launchctl", "list"], capture_output=True, text=True, timeout=8
            )
            for line in (res.stdout or "").splitlines():
                parts = line.split("\t")
                if len(parts) >= 3:
                    listed[parts[2].strip()] = parts[0].strip()  # label -> pid
        except (OSError, subprocess.SubprocessError):
            listed = {}

        jobs: list[dict[str, Any]] = []
        for label, name, port, pid_file in KNOWN_SERVICES:
            job: dict[str, Any] = {"label": label, "name": name, "port": port}
            job["loaded"] = label in listed
            launchd_pid = listed.get(label, "")
            job["launchd_pid"] = launchd_pid if launchd_pid.isdigit() else ""
            # launchctl list prints 0 for "registered but not running" and "-" for
            # "loaded, no pid"; only a non-zero pid means the job has a process.
            job["launchd_state"] = launchd_pid if launchd_pid.isdigit() else "idle"

            job["port_open"] = self._port_alive(port) if port else False
            job["listening_pid"] = ""
            if pid_file:
                path = self.root / pid_file
                job["pid_file_pid"] = (
                    path.read_text(encoding="utf-8").strip() if path.exists() else ""
                )
            else:
                job["pid_file_pid"] = ""
            # A service with a port is alive iff the port answers. The watcher has
            # no port, so it falls back to launchd reporting a live pid.
            job["alive"] = (
                bool(job["port_open"])
                if port
                else bool(job["launchd_pid"])
            )
            jobs.append(job)
        payload = {
            "jobs": jobs,
            "all_alive": all(j["alive"] for j in jobs),
            "watchdog": self.watchdog_state(),
            "daily_job": self.daily_job(),
            "batch_jobs": self.batch_jobs(),
        }
        self._services_cache = (time.time(), payload)
        return payload

    def daily_job(self) -> dict[str, Any] | None:
        """The daily research job's verdict on itself (data/daily_job_status.json).

        Written by scripts/daily_research.py since 2026-10-10: every step is retried
        three times, and whatever is STILL failing is named here. Before that, a lost
        day existed only in the launchd log - five steps came back rc != 0 on 10-10
        and the first anyone knew of it was an inspection hours later. The retries
        were only half the fix; this is the other half, because a fix nobody can see
        is a fix nobody can act on.
        """
        path = self.root / "data" / "daily_job_status.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        steps = payload.get("steps") or {}
        needs = [str(name) for name in (payload.get("needs_rerun") or [])]
        generated = payload.get("generated_at")
        age_hours = None
        if isinstance(generated, str):
            try:
                when = datetime.datetime.fromisoformat(generated)
                age_hours = round(
                    (datetime.datetime.now(datetime.UTC) - when).total_seconds() / 3600, 1
                )
            except ValueError:
                age_hours = None
        retried = {
            str(name): int((info or {}).get("attempts") or 1)
            for name, info in steps.items()
            if int((info or {}).get("attempts") or 1) > 1
        }
        return {
            "generated_at": generated,
            "age_hours": age_hours,
            "needs_rerun": needs,
            "ok": not needs,
            "steps": len(steps),
            "steps_that_needed_a_retry": retried,
        }

    def batch_jobs(self) -> list[dict[str, Any]]:
        """The two launchd jobs that are batches, judged by freshness rather than pids.

        A batch job is SUPPOSED to be idle most of the day, so "not running" is not
        a failure and port/pid checks would report a permanent one. What can be
        judged is whether it ran recently, and - for the research job - what it said
        (its own status file already names any step that needs a re-run).
        """
        status = self.daily_job() or {}
        jobs: list[dict[str, Any]] = []
        for label, name, log_rel, stale_after in BATCH_JOBS:
            entry: dict[str, Any] = {
                "label": label, "name": name, "log": log_rel,
                "stale_after_hours": stale_after,
            }
            age_hours = None
            try:
                age_hours = round((time.time() - (self.root / log_rel).stat().st_mtime) / 3600, 1)
            except OSError:
                pass
            entry["age_hours"] = age_hours
            entry["stale"] = age_hours is None or age_hours > stale_after
            if label == "com.tradingagent.newlisting" and status:
                entry["last_run"] = (
                    "ok" if status.get("ok")
                    else "needs rerun: " + ", ".join(status.get("needs_rerun") or [])
                )
                entry["last_run_at"] = status.get("generated_at")
            jobs.append(entry)
        return jobs

    def watchdog_state(self) -> dict[str, Any]:
        limits = self.thresholds()
        breaches = self.alert_breaches()
        url = os.environ.get("TA_ALERT_WEBHOOK_URL", "").strip()
        return {
            "period_seconds": 60,
            "thresholds": limits,
            "breaches": breaches,
            "breach_count": len(breaches),
            "webhook_configured": bool(url),
            "min_interval_seconds": limits.get("webhook_min_interval_seconds", 1800.0),
        }

    def thresholds(self) -> dict[str, float]:
        """Read config/alerts.json, falling back to the built-in defaults.

        Deliberately a data file rather than code: changing a threshold should not
        require touching the dashboard, and a typo should degrade to the default
        instead of taking the page down.
        """
        out = dict(DEFAULT_THRESHOLDS)
        path = Path(self.config.config_dir) / "alerts.json"
        if not path.exists():
            return out
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return out
        for key, value in (payload or {}).items():
            if key in out:
                try:
                    out[key] = float(value)
                except (TypeError, ValueError):
                    continue
        return out

    def alert_breaches(self) -> list[dict[str, Any]]:
        """Which thresholds are currently crossed, worst first."""
        limits = self.thresholds()
        summary = self.summary()
        breaches: list[dict[str, Any]] = []

        def add(key: str, level: str, title: str, value: float, limit: float, unit: str) -> None:
            breaches.append(
                {
                    "key": key,
                    "level": level,
                    "title": title,
                    "value": round(value, 4),
                    "limit": limit,
                    "detail": f"{title}：{value:,.2f}{unit}（阈值 {limit:,.2f}{unit}）",
                }
            )

        if summary["drawdown_pct"] >= limits["max_drawdown_pct"]:
            add(
                "max_drawdown_pct", "critical", "回撤超阈值",
                summary["drawdown_pct"], limits["max_drawdown_pct"], "%",
            )
        daily_loss = abs(min(0.0, summary["daily_pnl_pct"]))
        if daily_loss >= limits["daily_loss_pct"]:
            add(
                "daily_loss_pct", "critical", "单日亏损超阈值",
                daily_loss, limits["daily_loss_pct"], "%",
            )
        if (
            summary["fees_pct_of_loss"]
            and summary["fees_pct_of_loss"] >= limits["fees_pct_of_loss"]
        ):
            add(
                "fees_pct_of_loss", "warn", "手续费占亏损比超阈值",
                summary["fees_pct_of_loss"], limits["fees_pct_of_loss"], "%",
            )
        if summary["unmanaged_notional"] >= limits["unmanaged_notional_usd"]:
            # config/reserved_inventory.json declares holdings the operator bought
            # on purpose (the option premium coin). Those are subtracted before the
            # comparison - an alarm that fires every cycle about a deliberate
            # position is an alarm nobody reads - while the raw figure stays in the
            # snapshot, so "known" never becomes "invisible".
            reserved = float(self.live_metrics().get("ta_reserved_notional") or 0.0)
            effective = summary["unmanaged_notional"] - reserved
            if effective >= limits["unmanaged_notional_usd"]:
                add(
                    "unmanaged_notional_usd", "warn", "出现非托管敞口",
                    effective, limits["unmanaged_notional_usd"], " USD",
                )
        zero_change = (
            self.onchain(include_study=False).get("zero_change") or {}
        ).get("unchanged_fraction")
        if zero_change is not None and zero_change * 100.0 >= limits["onchain_zero_change_pct"]:
            add(
                "onchain_zero_change_pct", "info", "链上样本零变动占比过高",
                zero_change * 100.0, limits["onchain_zero_change_pct"], "%",
            )
        # Is the scanner still writing? 2026-10-16: it went silent for ~2 hours and
        # nothing said so - the only freshness rule was in the human巡检 prompt.
        # `store_mtime` is the snapshot file's own mtime, so this catches a stalled
        # loop, a hung request and a dead process alike (and does not care why).
        store_mtime = float(
            self.onchain(include_study=False).get("store_mtime") or 0.0
        )
        if store_mtime > 0:
            stale_min = (time.time() * 1000.0 - store_mtime) / 60_000.0
            if stale_min >= limits["onchain_stale_minutes"]:
                level = "critical" if stale_min >= limits["onchain_stale_minutes"] * 2 else "warn"
                add(
                    "onchain_stale_minutes", level, "链上扫描器没有在落盘",
                    stale_min, limits["onchain_stale_minutes"], " 分钟",
                )
        # Liveness last, so it cannot outrank a real risk breach - but critical on
        # its own: a stalled loop makes no decisions at all (no entries, no exits,
        # no stop enforcement) while every other number on the page looks calm.
        as_of = float(summary.get("as_of") or 0.0)
        if as_of > 0:
            age_min = (time.time() * 1000.0 - as_of) / 60_000.0
            if age_min >= limits["runner_stale_minutes"]:
                add(
                    "runner_stale_minutes", "critical", "交易循环停摆（最后一个 tick 过久）",
                    age_min, limits["runner_stale_minutes"], " 分钟",
                )
        return breaches

    def push_alerts(self, breaches: list[dict[str, Any]]) -> bool:
        """POST the breaches to TA_ALERT_WEBHOOK_URL. No-op when it is unset.

        Returns True only when a request was actually attempted and accepted, so
        the caller can decide whether to throttle.
        """
        url = os.environ.get("TA_ALERT_WEBHOOK_URL", "").strip()
        if not url or not breaches:
            return False
        body = json.dumps(
            {
                "source": "trading-agent/dashboard",
                "venue": self.venue,
                "equity": self.summary()["equity"],
                "alerts": breaches,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = Request(  # noqa: S310 - operator-configured webhook
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urlopen(request, timeout=5):
                return True
        except (URLError, OSError, TimeoutError, ValueError):
            return False

    # ---- one payload for the page -----------------------------------------
    def snapshot_cached(
        self,
        ttl: float = 20.0,
        *,
        max_stale: float = 0.0,
        compact: bool = False,
    ) -> dict[str, Any]:
        """`snapshot()` 的单飞 + 短 TTL 版本 —— HTTP 层用这个，别直接调 `snapshot()`。

        2026-10-12 实测：进程内整份快照冷 2.7s（其中场馆调用 5s 级、缓存 15s），
        而页面每 15s 轮询一次；一旦某次超过 15s，浏览器就会再发一条，堆到 5 条并发
        （lsof 上看得到），之后彼此拖慢到 60~190 秒，永久追不上 —— 看板看起来"取数失败"。
        这里做两件事：① TTL 内的请求直接吃缓存；② 缓存过期时只有**一个**线程构建，
        其余等待后复用结果（单飞），所以并发数不再放大成本。
        """
        background = False
        with self._snap_lock:
            now = time.time()
            cached = self._snap_caches.get(compact)
            if cached and (now - cached[0]) < ttl:
                return cached[1]
            if cached and max_stale > 0 and (now - cached[0]) < max_stale:
                if compact not in self._snap_refreshing:
                    self._snap_refreshing.add(compact)
                    background = True
                payload = cached[1]
            else:
                payload = self.snapshot(compact=True) if compact else self.snapshot()
                self._snap_caches[compact] = (time.time(), payload)
                return payload
        if background:
            threading.Thread(
                target=self._refresh_snapshot_cache,
                args=(compact,),
                daemon=True,
                name=f"ta-dashboard-snapshot-{compact}",
            ).start()
        return payload

    def _refresh_snapshot_cache(self, compact: bool) -> None:
        try:
            # Build outside the cache lock.  Holding it here made every request
            # arriving during a stale-while-revalidate refresh block until the
            # (possibly network-bound) rebuild finished, so the page still
            # stalled for 10+ seconds despite having a perfectly usable stale
            # payload.  Only the cache swap and the refreshing marker need the
            # lock; concurrent cold-cache callers remain single-flight.
            payload = self.snapshot(compact=True) if compact else self.snapshot()
            with self._snap_lock:
                self._snap_caches[compact] = (time.time(), payload)
        finally:
            with self._snap_lock:
                self._snap_refreshing.discard(compact)

    def snapshot(self, *, compact: bool = False) -> dict[str, Any]:
        started = time.perf_counter()
        timings: dict[str, float] = {}

        def timed(name: str, fn: Any) -> Any:
            step_started = time.perf_counter()
            value = fn()
            timings[name] = round((time.perf_counter() - step_started) * 1000, 1)
            return value

        live_started = time.perf_counter()
        with ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="ta-snapshot-live"
        ) as pool:
            live_future = pool.submit(self.live_venue)
            swap_future = pool.submit(self.live_swap_positions)
            live = live_future.result()
            swap = swap_future.result()
        timings["live_prefetch"] = round(
            (time.perf_counter() - live_started) * 1000, 1
        )
        newcoin = timed("newcoin", self.newcoin)
        summary = timed("summary", self.summary)
        trades = timed("trades", self.trades)
        payload = {
            "generated_at": int(__import__("time").time() * 1000),
            "summary": summary,
            "equity": timed("equity", self.equity_series),
            "trades": trades,
            "order_center": timed(
                "order_center",
                lambda: self.order_center(trades=trades, live=live, swap=swap),
            ),
            "asset_pnl": timed("asset_pnl", lambda: self.asset_pnl(newcoin)),
            "timeline": timed("timeline", self.timeline),
            "strategies": timed("strategies", self.strategies),
            "risk": timed("risk", lambda: self.risk_limits(summary=summary)),
            "risk_budget": timed("risk_budget", self.risk_budget),
            "artifacts": timed("artifacts", self.artifacts),
            "refit": timed("refit", self.refit_history),
            "carry": timed("carry", self.carry),
            "options": timed("options", self.options),
            "redflags": timed("redflags", self.redflags),
            "decisions": timed("decisions", self.decisions),
            "readiness": timed("readiness", self.readiness),
            "services": timed("services", self.services),
            "provenance": timed("provenance", self.provenance),
        }
        if not compact:
            payload["audit"] = timed("audit", self.audit)
            payload["onchain"] = timed("onchain", self.onchain)
            payload["monitor"] = timed("monitor", self.monitor)
            payload["newcoin"] = newcoin
        else:
            payload["_compact"] = True
        timings["total"] = round((time.perf_counter() - started) * 1000, 1)
        payload["performance"] = timings
        return payload

    def provenance(self) -> dict[str, Any]:
        """Identity of the process that most recently started the runner."""
        from . import __version__
        from .provenance import config_fingerprint, read_runtime_provenance, source_fingerprint

        payload = read_runtime_provenance(self.config)
        if not payload.get("available"):
            return payload
        current_config_hash, _ = config_fingerprint(Path(self.config.config_dir))
        current_source_hash, _ = source_fingerprint(Path(self.config.project_dir))
        payload["current_version"] = __version__
        payload["current_config_sha256"] = current_config_hash
        payload["current_source_sha256"] = current_source_hash
        payload["matches_version"] = payload.get("version") == __version__
        payload["matches_config"] = payload.get("config_sha256") == current_config_hash
        payload["matches_source"] = payload.get("source_sha256") == current_source_hash
        payload["deployment_ok"] = bool(
            payload["matches_version"]
            and payload["matches_config"]
            and payload["matches_source"]
            and not payload.get("source_dirty")
            and (
                payload.get("git_tag")
                or (
                    payload.get("nearest_tag")
                    and not payload.get("source_changed_since_tag")
                )
            )
        )
        return payload

    def newcoin(self) -> dict[str, Any]:
        """第二个项目（新币主观量化策略）的面板数据。

        2026-10-11：用户要求两个项目在看板上**分开展示**。它们是独立仓库、独立证据标准
        （README §71），所以这里只读对方自己发布的报告 JSON，不 import 对方的代码；
        读不到就返回原因，而不是把看板一起弄挂。
        """
        if self._newcoin_cache and (time.time() - self._newcoin_cache[0]) < 15.0:
            return self._newcoin_cache[1]
        try:
            from . import newcoin_panel
            payload = newcoin_panel.view()
        except Exception as exc:  # noqa: BLE001 - 一个面板不能拖垮整台看板
            payload = {"available": False, "reason": f"{type(exc).__name__}: {exc}"}
        try:
            progress = json.loads(
                (self.root / "docs" / "progress.json").read_text(encoding="utf-8")
            )
            lifecycle = [
                row for row in (progress.get("rows") or [])
                if str(row.get("id") or "").startswith("newcoin-lifecycle-")
            ]
            counts: dict[str, int] = {}
            for row in lifecycle:
                state = str(row.get("state") or "not_started")
                counts[state] = counts.get(state, 0) + 1
            payload["lifecycle"] = lifecycle
            payload["lifecycle_counts"] = counts
        except (OSError, ValueError, TypeError):
            payload["lifecycle"] = []
            payload["lifecycle_counts"] = {}
        self._newcoin_cache = (time.time(), payload)
        return payload


# ---------------------------------------------------------------------------
# server
# ---------------------------------------------------------------------------
class _Server(ThreadingHTTPServer):
    """HTTPServer without the reverse-DNS lookup.

    `http.server.HTTPServer.server_bind()` calls `socket.getfqdn(host)`, which does
    a reverse DNS lookup on every start. On a machine whose resolver is slow or
    blocked that call blocks *after* the socket is bound but *before* `listen()`,
    so the process looks alive while `lsof -sTCP:LISTEN` shows nothing - measured
    2026-10-01 under launchd, where the job sat there for minutes. We only ever
    serve loopback and never use the FQDN, so skip the lookup entirely.
    """

    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def _cors_origin_allowed(origin: str, port: int) -> bool:
    return origin in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}


class _Handler(BaseHTTPRequestHandler):
    data: DashboardData | None = None
    server_version = "ta-dashboard"
    sys_version = ""

    def log_message(self, *args: Any) -> None:  # noqa: D102 - quiet by default
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            # Same-origin requests do not need CORS. Only the dashboard's own
            # canonical loopback origins are accepted; `Origin: null` would let a
            # malicious sandboxed iframe read positions and P&L from localhost.
            origin = self.headers.get("Origin", "")
            port = int(getattr(self.server, "server_port", 9200))
            if _cors_origin_allowed(origin, port):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            # Headers AND body inside the guard: HTTP writes its header block in
            # end_headers(), which can raise BrokenPipeError on its own - that path
            # used to escape and spray tracebacks into the service log whenever a
            # 20s response outlived the client's patience.
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # The page polls every 15s and an operator navigating away mid-response
            # is normal.
            pass

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        assert self.data is not None
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                html = (WEB_DIR / "index.html").read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
            elif path == "/api/snapshot":
                # 单飞 + 5s TTL：页面 15s 轮询、并发多客户端时，N 个请求只构建一次
                compact = str((query.get("compact") or ["0"])[0]).lower() in {
                    "1", "true", "yes"
                }
                payload = json.dumps(
                    self.data.snapshot_cached(compact=compact, max_stale=600.0),
                    ensure_ascii=False,
                    default=str,
                )
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/audit":
                payload = json.dumps(
                    self.data.audit(), ensure_ascii=False, default=str
                )
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/onchain":
                payload = json.dumps(
                    self.data.onchain(), ensure_ascii=False, default=str
                )
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/monitor":
                payload = json.dumps(
                    self.data.monitor(), ensure_ascii=False, default=str
                )
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/newcoin":
                payload = json.dumps(self.data.newcoin(), ensure_ascii=False, default=str)
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/api/health":
                from . import __version__

                payload = json.dumps(
                    {
                        "status": "ok",
                        "version": __version__,
                        "provenance": self.data.provenance(),
                    },
                    ensure_ascii=False,
                    default=str,
                )
                self._send(200, payload.encode("utf-8"), "application/json; charset=utf-8")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")
        except Exception as exc:  # noqa: BLE001 - never take the page down
            body = json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode()
            self._send(500, body, "application/json")


def serve(
    config_dir: str | Path = "config",
    *,
    host: str = "127.0.0.1",
    port: int = 9200,
    venue: str = "okx_demo",
    metrics_port: int = 9101,
) -> None:
    data = DashboardData(config_dir, venue=venue, metrics_port=metrics_port)
    stop = threading.Event()
    watchdog = threading.Thread(
        target=_watchdog_loop, args=(data, stop), daemon=True, name="ta-alert-watchdog"
    )
    watchdog.start()
    handler = type("BoundDashboard", (_Handler,), {"data": data})
    httpd = _Server((host, port), handler)
    print(f"trading-agent dashboard  http://{host}:{port}")
    print(f"  账本   {data.ledger_path}")
    print(f"  指标   {data.metrics_url}")
    print(f"  留痕   {data.root / 'docs' / 'changelog.jsonl'}")
    thresholds = data.thresholds()
    webhook = os.environ.get("TA_ALERT_WEBHOOK_URL", "").strip()
    print(
        f"  告警   回撤 {thresholds['max_drawdown_pct']:g}% / 单日 {thresholds['daily_loss_pct']:g}%"
        f" / 手续费占比 {thresholds['fees_pct_of_loss']:g}%"
        f" | 推送 {'已配置' if webhook else '未配置（TA_ALERT_WEBHOOK_URL 为空）'}"
    )
    print("  只读：不会写入任何状态，也不会下单。Ctrl-C 退出。")
    def warm_snapshot() -> None:
        try:
            data.snapshot_cached(compact=True)
        except Exception:  # noqa: BLE001 - HTTP can still build it on demand
            pass

    threading.Thread(
        target=warm_snapshot, daemon=True, name="ta-dashboard-snapshot-warm"
    ).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        stop.set()
        httpd.server_close()


def _watchdog_loop(data: DashboardData, stop: threading.Event, *, period: float = 60.0) -> None:
    """Evaluate the thresholds on a timer and push only on state CHANGE.

    A watchdog that only runs when somebody has the page open is not a watchdog,
    so this is a background thread rather than a side effect of a page refresh.
    Pushing on change (not every minute) is the same lesson as the flatten breaker:
    a repeating alert trains the operator to ignore it.
    """
    last_signature = ""
    last_push = 0.0
    # Evaluate once immediately, then on the timer. This also WARMS the live venue
    # read (building the ccxt client costs ~20s on first use) so the first page
    # load after a restart is fast instead of timing out.
    first = True
    while first or not stop.wait(period):
        first = False
        try:
            data.live_venue()
            breaches = data.alert_breaches()
            signature = "|".join(f"{b['key']}={b['value']}" for b in breaches)
            if signature == last_signature:
                continue
            last_signature = signature
            if not breaches:
                continue
            floor = data.thresholds().get("webhook_min_interval_seconds", 1800.0)
            if time.time() - last_push < floor:
                continue
            if data.push_alerts(breaches):
                last_push = time.time()
        except Exception:  # noqa: BLE001 - the watchdog must never take the page down
            continue
