"""What the engine needs from a broker, and nothing more."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

EXCHANGE_TZ = ZoneInfo("America/New_York")


class NotPaperError(Exception):
    """The endpoint or the account could not be proven to be paper. The program must exit."""


class BrokerUnavailable(Exception):
    """A read failed. Nothing is known, so nothing may be done; try again later."""


class SubmitRejected(Exception):
    """The broker answered that it did not accept the order."""


class SubmitUncertain(Exception):
    """No usable answer: the order may or may not exist. Look it up, never send it again."""


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class OrderStatus(StrEnum):
    """Life of an order in the journal. A broker reports only the last five."""

    INTENT = "intent"  # written down, answer of the broker not known
    UNKNOWN = "unknown"  # sent, but the answer was lost
    NOT_FOUND = "not_found"  # looked up until the grace period ended; the broker has no such order
    WORKING = "working"
    FILLED = "filled"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    symbol: str
    side: Side
    qty: Decimal
    limit_price: Decimal | None = None  # None is a market order. Always good for the day.


@dataclass(frozen=True)
class BrokerOrder:
    client_order_id: str
    broker_id: str
    symbol: str
    side: Side
    qty: Decimal
    status: OrderStatus
    filled_qty: Decimal
    avg_price: Decimal | None
    updated_at: datetime
    commission: Decimal = Decimal(0)


@dataclass(frozen=True)
class Account:
    equity: Decimal
    last_equity: Decimal  # at the previous close
    trading_blocked: bool = False


@dataclass(frozen=True)
class Clock:
    now: datetime
    is_open: bool


class Broker(Protocol):
    def verify_paper(self) -> str:
        """Return an opaque account fingerprint, or raise ``NotPaperError``."""

    def clock(self) -> Clock: ...

    def account(self) -> Account: ...

    def position(self, symbol: str) -> Decimal:
        """Signed units; 0 when there is no position."""

    def open_orders(self, symbol: str | None = None) -> list[BrokerOrder]: ...

    def find(self, client_order_id: str) -> BrokerOrder | None:
        """``None`` only if the broker answered that the order does not exist."""

    def submit(self, order: OrderRequest) -> BrokerOrder:
        """Send once. Raises ``SubmitRejected`` or ``SubmitUncertain``; never retries."""

    def cancel(self, order: BrokerOrder) -> None:
        """Ask for cancellation. The result is read back with ``find``."""
