"""Daily and weekly reports, computed from the journal and nothing else."""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from runner.broker import EXCHANGE_TZ, Side
from runner.journal import Journal

TRADE_COLUMNS = ("trade_id", "symbol", "side", "qty", "price", "ts", "commission")
DISCLAIMER = (
    "A short paper run proves that the plumbing works, not that the strategy has an edge. "
    "Not financial advice."
)


@dataclass(frozen=True)
class Trade:
    trade_id: int
    symbol: str
    side: Side
    qty: Decimal
    price: Decimal
    ts: datetime
    commission: Decimal
    signal_price: Decimal  # close of the bar that produced the signal
    next_open: Decimal | None  # open of the following bar: where the backtester would fill

    def slippage(self, expected: Decimal) -> Decimal:
        """Cost per unit against an expected price; positive is worse than expected."""
        return (self.price - expected) * self.side.sign


@dataclass(frozen=True)
class Report:
    title: str
    start: datetime
    end: datetime
    equity_start: Decimal | None
    equity_end: Decimal | None
    max_drawdown: Decimal
    position: Decimal
    trades: list[Trade]
    orders: Counter[str]
    events: Counter[str]
    blocked: Counter[str]


def period(kind: str, day: date) -> tuple[datetime, datetime]:
    """Exchange-local midnight to midnight; a week is Monday to Sunday."""
    first = day if kind == "daily" else day - timedelta(days=day.weekday())
    after = first + timedelta(days=1 if kind == "daily" else 7)
    return _midnight(first), _midnight(after)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time(), EXCHANGE_TZ).astimezone(UTC)


def build(journal: Journal, kind: str, day: date) -> Report:
    start, end = period(kind, day)
    span = (start.isoformat(), end.isoformat())
    before = journal.rows(
        "SELECT equity FROM equity WHERE ts < ? ORDER BY id DESC LIMIT 1", span[0]
    )
    inside = journal.rows("SELECT equity FROM equity WHERE ts >= ? AND ts < ? ORDER BY id", *span)
    curve = [Decimal(r["equity"]) for r in before + inside]
    trades = [
        Trade(
            r["trade_id"],
            r["symbol"],
            Side(r["side"]),
            Decimal(r["qty"]),
            Decimal(r["price"]),
            datetime.fromisoformat(r["ts"]),
            Decimal(r["commission"]),
            Decimal(r["expected_price"]),
            None if r["next_open"] is None else Decimal(r["next_open"]),
        )
        for r in journal.rows(
            "SELECT f.*, o.expected_price, d.next_open FROM fills f"
            " JOIN orders o USING (client_order_id) LEFT JOIN decisions d USING (bar_ts)"
            " WHERE f.ts >= ? AND f.ts < ? ORDER BY f.trade_id",
            *span,
        )
    ]
    label = f"{day}" if kind == "daily" else f"week of {start.astimezone(EXCHANGE_TZ).date()}"
    return Report(
        f"{kind.capitalize()} report, {label}",
        start,
        end,
        curve[0] if curve else None,
        curve[-1] if curve else None,
        max_drawdown(curve),
        journal.position(end),
        trades,
        _count(
            journal, "SELECT status k FROM orders WHERE created_at >= ? AND created_at < ?", span
        ),
        _count(journal, "SELECT kind k FROM events WHERE ts >= ? AND ts < ?", span),
        _count(
            journal,
            "SELECT reason k FROM decisions WHERE state = 'blocked'"
            " AND created_at >= ? AND created_at < ?",
            span,
        ),
    )


def _count(journal: Journal, sql: str, span: tuple[str, str]) -> Counter[str]:
    return Counter(r["k"] for r in journal.rows(sql, *span))


def max_drawdown(curve: list[Decimal]) -> Decimal:
    """Largest fall from a previous high, in account currency, as a positive number."""
    worst, peak = Decimal(0), None
    for value in curve:
        peak = value if peak is None else max(peak, value)
        worst = max(worst, peak - value)
    return worst


def render(report: Report) -> str:
    lines = [f"# {report.title}", "", f"> {DISCLAIMER}", "", "| | |", "|---|---|"]
    lines.append(f"| Period (UTC) | {report.start:%Y-%m-%d %H:%M} to {report.end:%Y-%m-%d %H:%M} |")
    if report.equity_start is not None and report.equity_end is not None:
        change = report.equity_end - report.equity_start
        lines += [
            f"| Account equity | {report.equity_start:.2f} to {report.equity_end:.2f}"
            f" ({change:+.2f}) |",
            f"| Max drawdown | {report.max_drawdown:.2f} |",
        ]
    else:
        lines.append("| Account equity | no readings |")
    lines += [
        f"| Position at the end | {report.position:f} |",
        f"| Orders | {_counts(report.orders)} |",
        f"| Fills | {len(report.trades)} |",
        f"| Commission | {sum((t.commission for t in report.trades), Decimal(0)):.2f} |",
        f"| Signals blocked by limits | {_counts(report.blocked)} |",
    ]
    known = [t for t in report.trades if t.next_open is not None]
    close_cost = sum((t.slippage(t.signal_price) * t.qty for t in report.trades), Decimal(0))
    open_cost = sum(
        (t.slippage(t.next_open) * t.qty for t in known if t.next_open is not None), Decimal(0)
    )
    lines += [
        f"| Slippage against the signal price | {close_cost:+.2f} |",
        f"| Slippage against the next bar open | {open_cost:+.2f} ({len(known)} fills) |",
        "",
        "## Trades",
        "",
    ]
    if report.trades:
        lines += [
            "| Time (UTC) | Side | Qty | Signal price | Next open | Fill price | Slippage, bps |",
            "|---|---|--:|--:|--:|--:|--:|",
        ]
        for t in report.trades:
            bps = t.slippage(t.signal_price) / t.signal_price * 10_000
            following = "pending" if t.next_open is None else f"{t.next_open:f}"
            lines.append(
                f"| {t.ts:%Y-%m-%d %H:%M:%S} | {t.side} | {t.qty:f} | {t.signal_price:f} |"
                f" {following} | {t.price:f} | {bps:+.2f} |"
            )
    else:
        lines.append("None.")
    lines += ["", "## Events", "", "| Event | Count |", "|---|--:|"]
    lines += [f"| {kind} | {count} |" for kind, count in sorted(report.events.items())]
    lines += [
        "",
        "Signal price is the close of the bar that gave the signal; the next bar's open is",
        "where the backtester would have filled. Positive slippage is a cost. Equity is that of",
        "the whole account.",
        "",
    ]
    return "\n".join(lines)


def _counts(counter: Counter[str]) -> str:
    return ", ".join(f"{n} {name}" for name, n in sorted(counter.items())) or "none"


def write_trades(path: Path, trades: list[Trade]) -> None:
    """The shared Trades contract: trade_id, symbol, side, qty, price, ts, commission."""
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(TRADE_COLUMNS)
        for t in trades:
            writer.writerow(
                [t.trade_id, t.symbol, t.side, f"{t.qty:f}", f"{t.price:f}", t.ts.isoformat(),
                 f"{t.commission:f}"]
            )  # fmt: skip


def write(journal: Journal, kind: str, day: date, directory: Path) -> Path:
    report = build(journal, kind, day)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{kind}-{report.start.astimezone(EXCHANGE_TZ).date()}"
    path = directory / f"{name}.md"
    path.write_text(render(report))
    write_trades(directory / f"{name}-trades.csv", report.trades)
    return path
