"""SQLite state and audit trail.

Every public write is one transaction that is on disk when the method returns. Two rules are
enforced by the database itself: one order per bar and leg, and ``events`` and ``fills`` are
append-only.
"""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import IO, Any

from runner.broker import BrokerOrder, OrderRequest, OrderStatus, Side

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE decisions (
    bar_ts TEXT PRIMARY KEY, target TEXT NOT NULL, ref_price TEXT NOT NULL,
    position TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
    next_open TEXT, created_at TEXT NOT NULL
);
CREATE TABLE orders (
    client_order_id TEXT PRIMARY KEY, bar_ts TEXT NOT NULL, leg INTEGER NOT NULL,
    symbol TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL, limit_price TEXT,
    expected_price TEXT NOT NULL, status TEXT NOT NULL, filled_qty TEXT NOT NULL DEFAULT '0',
    avg_price TEXT, commission TEXT NOT NULL DEFAULT '0', broker_id TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (bar_ts, leg)
);
CREATE UNIQUE INDEX one_order_in_doubt ON orders (symbol) WHERE status IN ('intent', 'unknown');
CREATE TABLE fills (
    trade_id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT NOT NULL REFERENCES orders,
    cum_qty TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL,
    price TEXT NOT NULL, ts TEXT NOT NULL, commission TEXT NOT NULL,
    UNIQUE (client_order_id, cum_qty)
);
CREATE TABLE adjustments (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, qty TEXT NOT NULL, note TEXT NOT NULL
);
CREATE TABLE equity (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, day TEXT NOT NULL, equity TEXT NOT NULL
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TRIGGER events_keep BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER events_same BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER fills_keep BEFORE DELETE ON fills BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER fills_same BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT, 'append-only'); END;
"""


class JournalError(Exception):
    """The state file cannot be used, or contradicts what the broker reports."""


@dataclass(frozen=True)
class Decision:
    bar_ts: datetime
    target: Decimal
    ref_price: Decimal
    state: str  # open, done or blocked


@dataclass(frozen=True)
class JournalOrder:
    client_order_id: str
    bar_ts: datetime
    leg: int
    symbol: str
    side: Side
    qty: Decimal
    status: OrderStatus
    filled_qty: Decimal
    avg_price: Decimal | None
    commission: Decimal
    created_at: datetime


class Journal:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        self._lock: IO[str] | None = None
        if readonly:
            if not path.exists():
                raise JournalError(f"no state file at {path}")
            self.db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=10)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._lock = open(f"{path}.lock", "w")  # noqa: SIM115 - held until close()
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self._lock.close()
                raise JournalError(f"{path} is in use by another runner") from None
            self.db = sqlite3.connect(path, timeout=10)
        self.db.isolation_level = None
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if not readonly:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA synchronous = FULL")
            self.db.execute("PRAGMA foreign_keys = ON")
            if version == 0:
                self.db.executescript(
                    f"BEGIN;{SCHEMA}PRAGMA user_version = {SCHEMA_VERSION};COMMIT;"
                )
                version = SCHEMA_VERSION
        if version != SCHEMA_VERSION:
            self.close()
            raise JournalError(f"state file has schema {version}, expected {SCHEMA_VERSION}")

    def close(self) -> None:
        self.db.close()
        if self._lock is not None:
            self._lock.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _event(self, now: datetime, kind: str, **data: object) -> None:
        self.db.execute(
            "INSERT INTO events (ts, kind, data) VALUES (?, ?, ?)",
            (now.isoformat(), kind, json.dumps(data, default=str)),
        )

    def _meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # ---------------------------------------------------------------- run

    def bind(self, identity: dict[str, str], now: datetime) -> None:
        """Tie the file to one account, symbol and strategy; refuse to mix two of them."""
        wanted = json.dumps(identity, sort_keys=True)
        with self._write():
            stored = self._meta("identity")
            if stored is None:
                self._set_meta("identity", wanted)
            elif stored != wanted:
                old = json.loads(stored)
                changed = [k for k in identity if old.get(k) != identity[k]]
                raise JournalError(f"state file belongs to another run; differs: {changed}")
            self._event(now, "started")

    def note(self, now: datetime, status: str, detail: str) -> None:
        """Record a status of the loop, once per change and not once per poll."""
        current = json.dumps([status, detail])
        if current != self._meta("status"):
            with self._write():
                self._set_meta("status", current)
                self._event(now, status, detail=detail)

    def status(self) -> tuple[str, str]:
        stored = self._meta("status")
        status, detail = json.loads(stored) if stored else ("never ran", "")
        return status, detail

    # ---------------------------------------------------------------- decisions

    def decision(self, bar_ts: datetime) -> Decision | None:
        row = self.db.execute(
            "SELECT * FROM decisions WHERE bar_ts = ?", (bar_ts.isoformat(),)
        ).fetchone()
        return None if row is None else _decision(row)

    def last_decision(self) -> Decision | None:
        row = self.db.execute("SELECT * FROM decisions ORDER BY bar_ts DESC LIMIT 1").fetchone()
        return None if row is None else _decision(row)

    def add_decision(
        self, bar_ts: datetime, target: Decimal, ref_price: Decimal, now: datetime
    ) -> Decision:
        position = self.position()
        with self._write():
            self.db.execute(
                "INSERT INTO decisions (bar_ts, target, ref_price, position, state, created_at)"
                " VALUES (?, ?, ?, ?, 'open', ?)",
                (bar_ts.isoformat(), str(target), str(ref_price), str(position), now.isoformat()),
            )
            self._event(now, "decision", bar_ts=bar_ts, target=target, position=position)
        return Decision(bar_ts, target, ref_price, "open")

    def close_decision(self, bar_ts: datetime, now: datetime, blocked_by: str = "") -> None:
        state = "blocked" if blocked_by else "done"
        with self._write():
            self.db.execute(
                "UPDATE decisions SET state = ?, reason = ? WHERE bar_ts = ?",
                (state, blocked_by, bar_ts.isoformat()),
            )
            if blocked_by:
                self._event(now, "blocked", bar_ts=bar_ts, reason=blocked_by)

    def record_next_open(self, bar_ts: datetime, next_open: Decimal) -> None:
        """Open of the bar after ``bar_ts``: the price the backtester would have traded at."""
        with self._write():
            self.db.execute(
                "UPDATE decisions SET next_open = ? WHERE bar_ts = ? AND next_open IS NULL",
                (str(next_open), bar_ts.isoformat()),
            )

    # ---------------------------------------------------------------- orders and fills

    def add_order(
        self, order: OrderRequest, bar_ts: datetime, leg: int, expected: Decimal, now: datetime
    ) -> None:
        """Write the intent down. Must happen before the order is sent."""
        with self._write():
            self.db.execute(
                "INSERT INTO orders (client_order_id, bar_ts, leg, symbol, side, qty, limit_price,"
                " expected_price, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'intent', ?, ?)",
                (
                    order.client_order_id,
                    bar_ts.isoformat(),
                    leg,
                    order.symbol,
                    order.side,
                    str(order.qty),
                    None if order.limit_price is None else str(order.limit_price),
                    str(expected),
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            self._event(
                now, "intent", id=order.client_order_id, side=order.side, qty=order.qty, leg=leg
            )

    def mark_order(
        self, client_order_id: str, status: OrderStatus, now: datetime, reason: str
    ) -> None:
        with self._write():
            self.db.execute(
                "UPDATE orders SET status = ?, updated_at = ? WHERE client_order_id = ?",
                (status, now.isoformat(), client_order_id),
            )
            self._event(now, f"order_{status}", id=client_order_id, reason=reason)

    def apply(self, report: BrokerOrder, now: datetime) -> None:
        """Merge the broker's view of an order. Applying the same view twice changes nothing."""
        order = self.order(report.client_order_id)
        if order is None:
            raise JournalError(f"order {report.client_order_id} is not in the journal")
        if (report.symbol, report.side, report.qty) != (order.symbol, order.side, order.qty):
            raise JournalError(f"broker order {report.client_order_id} differs from the intent")
        if report.filled_qty < order.filled_qty:
            raise JournalError(f"filled quantity of {report.client_order_id} went down")
        new = report.filled_qty - order.filled_qty
        if not new and report.status is order.status:
            return
        with self._write():
            if new:
                if report.avg_price is None:
                    raise JournalError(f"fill of {report.client_order_id} without a price")
                # The broker reports a running average; recover the price of the new part.
                before = (order.avg_price or Decimal(0)) * order.filled_qty
                price = (report.avg_price * report.filled_qty - before) / new
                self.db.execute(
                    "INSERT INTO fills (client_order_id, cum_qty, symbol, side, qty, price, ts,"
                    " commission) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        report.client_order_id,
                        str(report.filled_qty),
                        report.symbol,
                        report.side,
                        str(new),
                        str(price.quantize(Decimal("0.000001")).normalize()),
                        report.updated_at.isoformat(),
                        str(report.commission - order.commission),
                    ),
                )
            self.db.execute(
                "UPDATE orders SET status = ?, filled_qty = ?, avg_price = ?, commission = ?,"
                " broker_id = ?, updated_at = ? WHERE client_order_id = ?",
                (
                    report.status,
                    str(report.filled_qty),
                    None if report.avg_price is None else str(report.avg_price),
                    str(report.commission),
                    report.broker_id,
                    now.isoformat(),
                    report.client_order_id,
                ),
            )
            self._event(
                now,
                f"order_{report.status}",
                id=report.client_order_id,
                filled=report.filled_qty,
                avg_price=report.avg_price,
            )

    def order(self, client_order_id: str) -> JournalOrder | None:
        rows = self._orders("client_order_id = ?", client_order_id)
        return rows[0] if rows else None

    def orders_for(self, bar_ts: datetime) -> list[JournalOrder]:
        return self._orders("bar_ts = ?", bar_ts.isoformat())

    def orders_to_check(self, now: datetime) -> list[JournalOrder]:
        """Everything not final, plus lost orders of the last day, which could still appear."""
        return self._orders(
            "status IN ('intent', 'unknown', 'working')"
            " OR (status = 'not_found' AND created_at > ?)",
            (now - timedelta(days=1)).isoformat(),
        )

    def working_orders(self) -> list[JournalOrder]:
        return self._orders("status = 'working'")

    def _orders(self, where: str, *args: str) -> list[JournalOrder]:
        rows = self.db.execute(f"SELECT * FROM orders WHERE {where} ORDER BY bar_ts, leg", args)
        return [
            JournalOrder(
                r["client_order_id"],
                datetime.fromisoformat(r["bar_ts"]),
                r["leg"],
                r["symbol"],
                Side(r["side"]),
                Decimal(r["qty"]),
                OrderStatus(r["status"]),
                Decimal(r["filled_qty"]),
                None if r["avg_price"] is None else Decimal(r["avg_price"]),
                Decimal(r["commission"]),
                datetime.fromisoformat(r["created_at"]),
            )
            for r in rows
        ]

    def position(self, before: datetime | None = None) -> Decimal:
        """Position explained by our fills and by adjustments the operator accepted."""
        end = "9999" if before is None else before.isoformat()
        total = Decimal(0)
        for r in self.db.execute("SELECT side, qty FROM fills WHERE ts < ?", (end,)):
            total += Side(r["side"]).sign * Decimal(r["qty"])
        for r in self.db.execute("SELECT qty FROM adjustments WHERE ts < ?", (end,)):
            total += Decimal(r["qty"])
        return total

    def adjust_position(self, qty: Decimal, note: str, now: datetime) -> None:
        with self._write():
            self.db.execute(
                "INSERT INTO adjustments (ts, qty, note) VALUES (?, ?, ?)",
                (now.isoformat(), str(qty), note),
            )
            self._event(now, "position_accepted", qty=qty, note=note)

    # ---------------------------------------------------------------- equity

    def record_equity(self, now: datetime, day: date, equity: Decimal) -> Decimal:
        """Store a reading if it changed; return the first reading of the day."""
        last = self.db.execute("SELECT day, equity FROM equity ORDER BY id DESC LIMIT 1").fetchone()
        if last is None or (last["day"], last["equity"]) != (day.isoformat(), str(equity)):
            with self._write():
                self.db.execute(
                    "INSERT INTO equity (ts, day, equity) VALUES (?, ?, ?)",
                    (now.isoformat(), day.isoformat(), str(equity)),
                )
        first = self.db.execute(
            "SELECT equity FROM equity WHERE day = ? ORDER BY id LIMIT 1", (day.isoformat(),)
        ).fetchone()
        return Decimal(first["equity"])

    def loss_limit_hit(self, day: date) -> bool:
        return self._meta("loss_limit_day") == day.isoformat()

    def hit_loss_limit(self, day: date, loss: Decimal, now: datetime) -> None:
        """Latched for the day: a recovery of the equity does not switch trading back on."""
        with self._write():
            self._set_meta("loss_limit_day", day.isoformat())
            self._event(now, "daily_loss_limit", loss=loss)

    # ---------------------------------------------------------------- reading for reports

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()


def _decision(row: sqlite3.Row) -> Decision:
    return Decision(
        datetime.fromisoformat(row["bar_ts"]),
        Decimal(row["target"]),
        Decimal(row["ref_price"]),
        row["state"],
    )
