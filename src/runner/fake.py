"""An offline broker with fault injection, for the tests and the demo.

With ``path`` every change is saved to a file, so the broker outlives a killed runner process
the way a real broker does. Use one instance at a time per file.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from runner.broker import (
    EXCHANGE_TZ,
    Account,
    BrokerOrder,
    Clock,
    OrderRequest,
    OrderStatus,
    Side,
    SubmitRejected,
    SubmitUncertain,
)
from runner.feed import Session

FAULTS = ("accepted_no_answer", "lost", "late", "reject")


class FakeBroker:
    def __init__(
        self,
        now: datetime,
        price: Decimal,
        sessions: Sequence[Session],
        *,
        cash: Decimal = Decimal(100_000),
        half_spread: Decimal = Decimal("0.01"),
        path: Path | None = None,
    ) -> None:
        self.now, self.price, self.sessions = now, price, sessions
        self.cash, self.last_equity, self.half_spread = cash, cash, half_spread
        self.positions: dict[str, Decimal] = {}
        self.orders: dict[str, BrokerOrder] = {}
        self.submissions: list[str] = []  # every request that reached the broker
        self.auto_fill = True
        self.fault: str | None = None  # applies to the next submit
        self.late: OrderRequest | None = None  # in flight: accepted only by ``deliver_late``
        self.path = path
        if path is not None and path.exists():
            self._load(path)

    # ---------------------------------------------------------------- Broker protocol

    def verify_paper(self) -> str:
        return "fake"

    def clock(self) -> Clock:
        return Clock(self.now, any(s.open <= self.now < s.close for s in self.sessions))

    def account(self) -> Account:
        return Account(self.equity, self.last_equity)

    def position(self, symbol: str) -> Decimal:
        return self.positions.get(symbol, Decimal(0))

    def open_orders(self, symbol: str | None = None) -> list[BrokerOrder]:
        return [
            o
            for o in self.orders.values()
            if o.status is OrderStatus.WORKING and symbol in (None, o.symbol)
        ]

    def find(self, client_order_id: str) -> BrokerOrder | None:
        return self.orders.get(client_order_id)

    def submit(self, order: OrderRequest) -> BrokerOrder:
        fault, self.fault = self.fault, None
        if fault == "lost":
            self._save()
            raise SubmitUncertain("timeout; the request never arrived")
        self.submissions.append(order.client_order_id)
        if fault == "late":
            self.late = order
            self._save()
            raise SubmitUncertain("timeout; the request is still on its way")
        if fault == "reject":
            self._save()
            raise SubmitRejected("rejected by test")
        self._accept(order)
        if fault == "accepted_no_answer":
            raise SubmitUncertain("timeout; the order was accepted")
        return self.orders[order.client_order_id]

    def cancel(self, order: BrokerOrder) -> None:
        current = self.orders[order.client_order_id]
        if current.status is OrderStatus.WORKING:
            self.orders[order.client_order_id] = replace(
                current, status=OrderStatus.CANCELED, updated_at=self.now
            )
            self._save()

    # ---------------------------------------------------------------- simulation control

    @property
    def equity(self) -> Decimal:
        return self.cash + sum((q * self.price for q in self.positions.values()), Decimal(0))

    def move(self, now: datetime, price: Decimal) -> None:
        """Advance time and price, then fill working orders if ``auto_fill`` is on."""
        if now.astimezone(EXCHANGE_TZ).date() != self.now.astimezone(EXCHANGE_TZ).date():
            self.last_equity = self.equity
        self.now, self.price = now, price
        if self.auto_fill:
            for order in self.open_orders():
                self.fill(order.client_order_id, order.qty - order.filled_qty)
        self._save()

    def fill(self, client_order_id: str, qty: Decimal, price: Decimal | None = None) -> None:
        order = self.orders[client_order_id]
        sign = order.side.sign
        price = self.price + sign * self.half_spread if price is None else price
        total = order.filled_qty + qty
        if not 0 < total <= order.qty:
            raise ValueError("fill exceeds the order")
        value = (order.avg_price or Decimal(0)) * order.filled_qty + price * qty
        self.orders[client_order_id] = replace(
            order,
            filled_qty=total,
            avg_price=value / total,
            status=OrderStatus.FILLED if total == order.qty else OrderStatus.WORKING,
            updated_at=self.now,
        )
        self._trade(order.symbol, sign * qty, price)

    def external_trade(self, symbol: str, qty: Decimal) -> None:
        """Somebody else trades on the same account."""
        self._trade(symbol, qty, self.price)

    def deliver_late(self) -> None:
        if self.late is not None:
            order, self.late = self.late, None
            self._accept(order)

    def _accept(self, order: OrderRequest) -> None:
        if order.client_order_id in self.orders:
            raise SubmitUncertain("client_order_id already exists")
        position = self.position(order.symbol)
        if position * (position + order.side.sign * order.qty) < 0:
            raise SubmitRejected("one order may not turn a long position into a short one")
        self.orders[order.client_order_id] = BrokerOrder(
            order.client_order_id,
            f"fake-{len(self.orders) + 1}",
            order.symbol,
            order.side,
            order.qty,
            OrderStatus.WORKING,
            Decimal(0),
            None,
            self.now,
        )
        if self.auto_fill and order.limit_price is None and self.clock().is_open:
            self.fill(order.client_order_id, order.qty)
        self._save()

    def _trade(self, symbol: str, signed_qty: Decimal, price: Decimal) -> None:
        self.cash -= signed_qty * price
        self.positions[symbol] = self.position(symbol) + signed_qty
        self._save()

    # ---------------------------------------------------------------- state file

    def _save(self) -> None:
        if self.path is None:
            return
        state = {
            "now": self.now.isoformat(),
            "price": str(self.price),
            "cash": str(self.cash),
            "last_equity": str(self.last_equity),
            "positions": {k: str(v) for k, v in self.positions.items()},
            "orders": [asdict(o) for o in self.orders.values()],
            "submissions": self.submissions,
            "auto_fill": self.auto_fill,
        }
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, default=_encode))
        os.replace(temporary, self.path)

    def _load(self, path: Path) -> None:
        state = json.loads(path.read_text())
        self.now = datetime.fromisoformat(state["now"])
        self.price, self.cash = Decimal(state["price"]), Decimal(state["cash"])
        self.last_equity = Decimal(state["last_equity"])
        self.positions = {k: Decimal(v) for k, v in state["positions"].items()}
        self.submissions, self.auto_fill = state["submissions"], state["auto_fill"]
        for o in state["orders"]:
            self.orders[o["client_order_id"]] = BrokerOrder(
                o["client_order_id"],
                o["broker_id"],
                o["symbol"],
                Side(o["side"]),
                Decimal(o["qty"]),
                OrderStatus(o["status"]),
                Decimal(o["filled_qty"]),
                Decimal(o["avg_price"]) if o["avg_price"] is not None else None,
                datetime.fromisoformat(o["updated_at"]),
                Decimal(o["commission"]),
            )


def _encode(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)
