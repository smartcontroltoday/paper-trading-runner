"""Alpaca paper account and market data, through alpaca-py with a transport of our own.

Three properties of alpaca-py 0.45 matter for orders, and ``PaperSession`` and ``_client`` change
them: it repeats a POST after HTTP 429 and 504, it sets no timeout, and ``paper=False`` or
``url_override`` can point it at a live host.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import requests
from alpaca.common.exceptions import APIError
from alpaca.common.rest import RESTClient
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest
from honest_bt import Bar
from requests.adapters import BaseAdapter, HTTPAdapter

from runner.broker import (
    EXCHANGE_TZ,
    Account,
    BrokerOrder,
    BrokerUnavailable,
    Clock,
    NotPaperError,
    OrderRequest,
    OrderStatus,
    Side,
    SubmitRejected,
    SubmitUncertain,
)
from runner.feed import FeedError, Session, Snapshot, Timeframe, closed_bars

PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
TIMEOUT = (5.0, 15.0)  # connect, read; seconds
MAX_OPEN_ORDERS = 500  # largest page of GET /v2/orders

# Everything else, known or not, counts as still working: the safe reading of a new status.
FINAL = {
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "replaced": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}


def require_paper_url(url: str) -> None:
    """Exact comparison, no URL parsing: there is exactly one right answer."""
    if url.rstrip("/").removesuffix("/v2") != PAPER_URL:
        raise NotPaperError(f"endpoint {url!r} is not {PAPER_URL}; this program is paper only")


class PaperSession(requests.Session):
    """HTTP session that has no route to any host except the paper API and market data."""

    def __init__(self, adapter: BaseAdapter | None = None) -> None:
        super().__init__()
        self.trust_env = False  # no credentials from .netrc, no proxy from the environment
        self.adapters.clear()
        adapter = adapter or HTTPAdapter(max_retries=0)
        self.mount(f"{PAPER_URL}/", adapter)
        self.mount(f"{DATA_URL}/", adapter)

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs["timeout"] = TIMEOUT
        kwargs["allow_redirects"] = False
        return super().request(*args, **kwargs)


def _client[T: RESTClient](client: T, session: PaperSession) -> T:
    client._session = session
    client._retry = 0  # the constructor argument ignores 0
    return client


class AlpacaPaper:
    def __init__(
        self,
        key_id: str,
        secret_key: str,
        base_url: str = PAPER_URL,
        session: PaperSession | None = None,
    ) -> None:
        require_paper_url(base_url)
        if not key_id.startswith("PK"):
            raise NotPaperError("the key id does not start with PK, so it is not a paper key")
        if not secret_key:
            raise NotPaperError("APCA_API_SECRET_KEY is empty")
        self.session = session or PaperSession()
        self._api = _client(
            TradingClient(key_id, secret_key, paper=True, raw_data=True), self.session
        )
        self._data = _client(
            StockHistoricalDataClient(key_id, secret_key, raw_data=True), self.session
        )

    def verify_paper(self) -> str:
        """Host and key prefix were checked before; now ask the account itself."""
        try:
            account: Any = self._api.get_account()
            number, identity = str(account["account_number"]), str(account["id"])
            status, currency = str(account["status"]), str(account["currency"])
        except APIError as error:
            raise NotPaperError(
                f"the paper endpoint refused the keys (HTTP {error.status_code})"
            ) from None
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            raise NotPaperError(f"could not read the account: {type(error).__name__}") from None
        if not number.startswith("PA"):
            raise NotPaperError("the account number does not look like a paper account (PA...)")
        if status != "ACTIVE" or currency != "USD":
            raise NotPaperError(f"account is {status} in {currency}, expected ACTIVE in USD")
        return hashlib.sha256(identity.encode()).hexdigest()[:12]

    def clock(self) -> Clock:
        return self._read(self._api.get_clock, lambda c: Clock(_time(c["timestamp"]), c["is_open"]))

    def account(self) -> Account:
        return self._read(
            self._api.get_account,
            lambda a: Account(
                Decimal(a["equity"]),
                Decimal(a["last_equity"]),
                bool(a["trading_blocked"] or a["account_blocked"] or a["trade_suspended_by_user"]),
            ),
        )

    def positions(self) -> dict[str, Decimal]:
        return self._read(
            self._api.get_all_positions,
            lambda rows: {
                p["symbol"]: abs(Decimal(p["qty"])) * (-1 if p["side"] == "short" else 1)
                for p in rows
            },
        )

    def position(self, symbol: str) -> Decimal:
        return self.positions().get(symbol, Decimal(0))

    def open_orders(self, symbol: str | None = None) -> list[BrokerOrder]:
        query = GetOrdersRequest(
            status=QueryOrderStatus.OPEN,
            limit=MAX_OPEN_ORDERS,
            symbols=[symbol] if symbol else None,
        )
        orders = self._read(
            lambda: self._api.get_orders(query), lambda rows: [_order(r) for r in rows]
        )
        if len(orders) >= MAX_OPEN_ORDERS:
            raise BrokerUnavailable("too many open orders to see all of them")
        return orders

    def find(self, client_order_id: str) -> BrokerOrder | None:
        def get() -> Any:
            try:
                return self._api.get_order_by_client_id(client_order_id)
            except APIError as error:
                if error.status_code == 404:
                    return None
                raise

        order = self._read(get, lambda o: None if o is None else _order(o))
        if order is not None and order.client_order_id != client_order_id:
            raise BrokerUnavailable("the broker returned a different order")
        return order

    def submit(self, order: OrderRequest) -> BrokerOrder:
        # Posted as strings: the request models of alpaca-py turn prices and quantities into floats.
        payload = {
            "symbol": order.symbol,
            "qty": str(order.qty),
            "side": order.side.value,
            "type": "market" if order.limit_price is None else "limit",
            "time_in_force": "day",
            "client_order_id": order.client_order_id,
        }
        if order.limit_price is not None:
            payload["limit_price"] = str(order.limit_price)
        try:
            return _order(self._api.post("/orders", payload))
        except APIError as error:
            text = f"HTTP {error.status_code}: {str(error)[:200]}"
            # A 4xx is an answer, except when it may be about an order that already exists.
            if error.status_code in (400, 401, 403, 422) and "client_order_id" not in text:
                raise SubmitRejected(text) from None
            raise SubmitUncertain(text) from None
        except (
            requests.RequestException,
            InvalidOperation,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            raise SubmitUncertain(f"no usable answer: {type(error).__name__}") from None

    def cancel(self, order: BrokerOrder) -> None:
        try:
            self._api.cancel_order_by_id(order.broker_id)
        except APIError as error:
            if error.status_code not in (404, 422):  # 422: too late to cancel; find() will tell
                raise BrokerUnavailable(f"cancel: HTTP {error.status_code}") from None
        except requests.RequestException as error:
            raise BrokerUnavailable(f"cancel: {type(error).__name__}") from None

    def sessions(self, start: date, end: date) -> list[Session]:
        def parse(rows: Any) -> list[Session]:
            return [
                Session(
                    date.fromisoformat(r["date"]),
                    _exchange_time(r["date"], r["open"]),
                    _exchange_time(r["date"], r["close"]),
                )
                for r in rows
            ]

        query = {"start": start.isoformat(), "end": end.isoformat()}
        return self._read(lambda: self._api.get("/calendar", query), parse)

    def raw_bars(self, request: StockBarsRequest) -> list[dict[str, Any]]:
        symbol = str(request.symbol_or_symbols)
        return self._read(
            lambda: self._data.get_stock_bars(request), lambda found: list(found.get(symbol, []))
        )

    def _read[T](self, get: Callable[[], Any], parse: Callable[[Any], T]) -> T:
        try:
            return parse(get())
        except APIError as error:
            raise BrokerUnavailable(f"HTTP {error.status_code}") from None
        except (
            requests.RequestException,
            InvalidOperation,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as error:
            raise BrokerUnavailable(f"no usable answer: {type(error).__name__}") from None


class AlpacaFeed:
    """Split-adjusted bars. ``iex`` needs no data subscription, but covers one exchange only."""

    def __init__(
        self, broker: AlpacaPaper, symbol: str, timeframe: Timeframe, limit: int, feed: str = "iex"
    ) -> None:
        self.broker, self.symbol, self.timeframe, self.limit = broker, symbol, timeframe, limit
        self.data_feed = DataFeed(feed)
        self._sessions: list[Session] = []
        self._loaded: date | None = None

    def snapshot(self, now: datetime) -> Snapshot:
        minutes = self.timeframe.minutes
        per_day = 1 if minutes is None else 390 // minutes
        days = self.limit // per_day + 2
        today = now.astimezone(EXCHANGE_TZ).date()
        if self._loaded != today:
            # Calendar days: 2 per session covers weekends and holidays; 10 ahead covers closures.
            self._sessions = self.broker.sessions(
                today - timedelta(days=days * 2 + 10), today + timedelta(days=10)
            )
            self._loaded = today
        past = [s for s in self._sessions if s.open <= now]
        if not past:
            raise FeedError("the trading calendar is empty")
        first = datetime.combine(past[-days:][0].day, datetime.min.time(), EXCHANGE_TZ)
        unit = (
            TimeFrame(1, TimeFrameUnit.Day)
            if minutes is None
            else TimeFrame(minutes, TimeFrameUnit.Minute)
        )
        request = StockBarsRequest(
            symbol_or_symbols=self.symbol,
            timeframe=unit,
            start=first,
            end=now,
            adjustment=Adjustment.SPLIT,
            feed=self.data_feed,
        )
        try:
            rows = [_bar(self.symbol, r) for r in self.broker.raw_bars(request)]
        except (InvalidOperation, ValueError, KeyError, TypeError) as error:
            raise FeedError(f"unreadable bar: {type(error).__name__}") from None
        return closed_bars(rows, self.timeframe, self._sessions, now, self.limit)


def _bar(symbol: str, r: dict[str, Any]) -> Bar:
    # Prices arrive as JSON numbers; str() gives the shortest decimal that reads back the same.
    o, h, low, c, v = (Decimal(str(r[k])) for k in ("o", "h", "l", "c", "v"))
    return Bar(_time(r["t"]), symbol, o, h, low, c, v)


def _order(r: Any) -> BrokerOrder:
    price = r["filled_avg_price"]
    return BrokerOrder(
        client_order_id=r["client_order_id"],
        broker_id=r["id"],
        symbol=r["symbol"],
        side=Side(r["side"]),
        qty=Decimal(r["qty"]),
        status=FINAL.get(r["status"], OrderStatus.WORKING),
        filled_qty=Decimal(r["filled_qty"]),
        avg_price=None if price is None else Decimal(price),
        updated_at=_time(r["filled_at"] or r["updated_at"]),
    )


def _time(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("timestamp without time zone")
    return value.astimezone(UTC)


def _exchange_time(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=EXCHANGE_TZ).astimezone(UTC)
