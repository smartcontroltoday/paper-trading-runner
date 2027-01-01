"""The adapter against a fake HTTP layer. Response bodies follow Alpaca's published examples."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from harness import D
from requests.adapters import BaseAdapter

from runner import cli
from runner.alpaca import (
    DATA_URL,
    PAPER_URL,
    TIMEOUT,
    AlpacaFeed,
    AlpacaPaper,
    PaperSession,
    require_paper_url,
)
from runner.broker import (
    BrokerUnavailable,
    NotPaperError,
    OrderRequest,
    OrderStatus,
    Side,
    SubmitRejected,
    SubmitUncertain,
)
from runner.feed import Timeframe

KEY, SECRET = "PK" + "X" * 18, "not-a-real-secret"
ACCOUNT = {
    "id": "e6fe16f3-64a4-4921-8928-cadf02f92f98",
    "account_number": "PA0000000000",
    "status": "ACTIVE",
    "currency": "USD",
    "equity": "100000.10",
    "last_equity": "100001",
    "trading_blocked": False,
    "account_blocked": False,
    "trade_suspended_by_user": False,
}
ORDER = {
    "id": "61e69015-8549-4bfd-b9c3-01e75843f47d",
    "client_order_id": "ptr-1",
    "symbol": "SPY",
    "side": "buy",
    "qty": "10",
    "filled_qty": "4",
    "filled_avg_price": "500.125",
    "status": "partially_filled",
    "filled_at": None,
    "updated_at": "2026-03-02T14:30:05.337711497Z",
}
REQUEST = OrderRequest("ptr-1", "SPY", Side.BUY, D(10))

Reply = tuple[int, Any] | Exception
Handler = Callable[[requests.PreparedRequest], Reply]


class FakeHttp(BaseAdapter):
    def __init__(self, handler: Handler) -> None:
        super().__init__()
        self.handler = handler
        self.requests: list[requests.PreparedRequest] = []
        self.timeouts: list[Any] = []

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.requests.append(request)
        self.timeouts.append(kwargs["timeout"])
        reply = self.handler(request)
        if isinstance(reply, Exception):
            raise reply
        response = requests.Response()
        response.status_code, body = reply
        text = body if isinstance(body, str) else json.dumps(body)
        response.raw = io.BytesIO(text.encode())
        response.url, response.request = str(request.url), request
        return response

    def close(self) -> None: ...


def make(handler: Handler, key: str = KEY) -> tuple[AlpacaPaper, FakeHttp]:
    http = FakeHttp(handler)
    return AlpacaPaper(key, SECRET, session=PaperSession(http)), http


# ------------------------------------------------------------------ paper only

LIVE_URLS = [
    "https://api.alpaca.markets",
    "https://api.alpaca.markets/v2",
    "https://broker-api.alpaca.markets",
    "http://paper-api.alpaca.markets",
    "https://paper-api.alpaca.markets.example.com",
    "https://paper-api.alpaca.markets@api.alpaca.markets",
    "https://api.alpaca.markets/?x=https://paper-api.alpaca.markets",
    "https://paper-api.alpaca.markets:8443",
    "https://PAPER-API.alpaca.markets",
    "",
]


@pytest.mark.parametrize("url", LIVE_URLS)
def test_only_the_paper_url_is_accepted(url: str) -> None:
    with pytest.raises(NotPaperError):
        require_paper_url(url)
    with pytest.raises(NotPaperError):
        AlpacaPaper(KEY, SECRET, url)


@pytest.mark.parametrize("url", [PAPER_URL, PAPER_URL + "/", PAPER_URL + "/v2"])
def test_the_paper_url_is_accepted(url: str) -> None:
    require_paper_url(url)


@pytest.mark.parametrize("through", ["option", "environment"])
@pytest.mark.parametrize("command", ["check", "run"])
def test_live_url_exits_with_an_error_before_any_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], through: str, command: str
) -> None:
    sent: list[object] = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: sent.append(a))
    monkeypatch.setenv("APCA_API_KEY_ID", KEY)
    monkeypatch.setenv("APCA_API_SECRET_KEY", SECRET)
    argv = [command, "--config", "configs/spy-30min.toml"] if command == "run" else [command]
    if through == "option":
        argv += ["--base-url", "https://api.alpaca.markets"]
    else:
        monkeypatch.setenv("APCA_API_BASE_URL", "https://api.alpaca.markets")
    assert cli.main(argv) == 2
    output = capsys.readouterr()
    assert "paper only" in output.err
    assert sent == []
    assert SECRET not in output.err + output.out


def test_live_key_is_refused_before_any_request() -> None:
    http = FakeHttp(lambda r: (200, ACCOUNT))
    with pytest.raises(NotPaperError, match="PK"):
        AlpacaPaper("AK" + "X" * 18, SECRET, session=PaperSession(http))
    assert http.requests == []


def test_session_has_no_route_to_a_live_host() -> None:
    session = PaperSession(FakeHttp(lambda r: (200, {})))
    assert session.get(f"{PAPER_URL}/v2/clock").status_code == 200
    for url in (
        "https://api.alpaca.markets/v2/account",
        "https://paper-api.alpaca.markets@evil.example/",
    ):
        with pytest.raises(requests.exceptions.InvalidSchema):
            session.get(url)


@pytest.mark.parametrize(
    "reply",
    [
        (200, ACCOUNT | {"account_number": "123456789"}),
        (200, ACCOUNT | {"status": "ACCOUNT_CLOSED"}),
        (200, {k: v for k, v in ACCOUNT.items() if k != "account_number"}),
        (200, "<html>"),
        (200, []),
        (401, {"message": "unauthorized."}),
        (302, ""),
        requests.ConnectTimeout("no route"),
    ],
    ids=["number", "status", "missing", "html", "list", "401", "redirect", "timeout"],
)
def test_account_that_is_not_clearly_paper_is_refused(reply: Reply) -> None:
    broker, _ = make(lambda r: reply)
    with pytest.raises(NotPaperError):
        broker.verify_paper()


def test_verified_account_gives_a_fingerprint_without_the_number() -> None:
    broker, http = make(lambda r: (200, ACCOUNT))
    fingerprint = broker.verify_paper()
    assert len(fingerprint) == 12
    assert "0000000000" not in fingerprint
    assert http.requests[0].url == f"{PAPER_URL}/v2/account"


# ------------------------------------------------------------------ orders


def test_submit_sends_exact_strings_once_with_a_timeout() -> None:
    broker, http = make(lambda r: (200, ORDER))
    order = broker.submit(OrderRequest("ptr-1", "SPY", Side.BUY, D(10), D("500.10")))
    assert json.loads(http.requests[0].body or "") == {
        "symbol": "SPY",
        "qty": "10",
        "side": "buy",
        "type": "limit",
        "limit_price": "500.10",
        "time_in_force": "day",
        "client_order_id": "ptr-1",
    }
    assert http.timeouts == [TIMEOUT]
    assert (order.status, order.filled_qty, order.avg_price) == (
        OrderStatus.WORKING,
        4,
        D("500.125"),
    )
    assert order.updated_at == datetime(2026, 3, 2, 14, 30, 5, 337711, UTC)


@pytest.mark.parametrize(
    "reply",
    [
        requests.ReadTimeout("late"),
        requests.ConnectionError("reset"),
        (429, {"message": "rate limit"}),
        (500, {"message": "internal"}),
        (504, "<html>gateway timeout</html>"),
        (422, {"message": "client_order_id must be unique"}),
        (200, "not json"),
        (200, {}),
    ],
    ids=["timeout", "reset", "429", "500", "504", "duplicate", "garbage", "empty"],
)
def test_unclear_answer_to_a_submit_is_uncertain_and_never_repeated(reply: Reply) -> None:
    broker, http = make(lambda r: reply)
    with pytest.raises(SubmitUncertain):
        broker.submit(REQUEST)
    assert len(http.requests) == 1


@pytest.mark.parametrize("code", [400, 401, 403, 422])
def test_clear_refusal(code: int) -> None:
    broker, http = make(lambda r: (code, {"message": "insufficient buying power"}))
    with pytest.raises(SubmitRejected, match="buying power"):
        broker.submit(REQUEST)
    assert len(http.requests) == 1


def test_find_tells_absent_from_unknown() -> None:
    broker, http = make(lambda r: (200, ORDER))
    found = broker.find("ptr-1")
    assert found is not None
    assert found.broker_id == ORDER["id"]
    url = urlsplit(str(http.requests[0].url))
    assert url.path == "/v2/orders:by_client_order_id"
    assert parse_qs(url.query) == {"client_order_id": ["ptr-1"]}

    assert make(lambda r: (404, {"message": "order not found"}))[0].find("ptr-1") is None
    for reply in ((500, {}), (401, {}), requests.ReadTimeout(), (200, ORDER)):
        with pytest.raises(BrokerUnavailable):
            make(lambda r, reply=reply: reply)[0].find("other")  # type: ignore[misc]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("filled", OrderStatus.FILLED),
        ("canceled", OrderStatus.CANCELED),
        ("expired", OrderStatus.EXPIRED),
        ("rejected", OrderStatus.REJECTED),
        ("pending_cancel", OrderStatus.WORKING),
        ("done_for_day", OrderStatus.WORKING),
        ("a_status_from_the_future", OrderStatus.WORKING),
    ],
)
def test_order_status(text: str, status: OrderStatus) -> None:
    found = make(lambda r: (200, ORDER | {"status": text}))[0].find("ptr-1")
    assert found is not None
    assert found.status is status


def test_cancel_touches_one_order_and_accepts_too_late() -> None:
    broker, http = make(lambda r: (200, ORDER))
    order = broker.find("ptr-1")
    assert order is not None
    for reply in ((204, ""), (422, {"message": "not cancelable"})):
        http.handler = lambda r, reply=reply: reply  # type: ignore[misc]
        broker.cancel(order)
    assert [(r.method, r.path_url) for r in http.requests[1:]] == [
        ("DELETE", f"/v2/orders/{ORDER['id']}")
    ] * 2
    http.handler = lambda r: (500, {})
    with pytest.raises(BrokerUnavailable):
        broker.cancel(order)


def test_positions_are_signed() -> None:
    rows = [
        {"symbol": "SPY", "qty": "3", "side": "long"},
        {"symbol": "QQQ", "qty": "-2", "side": "short"},
        {"symbol": "IWM", "qty": "2", "side": "short"},
    ]
    assert make(lambda r: (200, rows))[0].positions() == {"SPY": 3, "QQQ": -2, "IWM": -2}


def test_account_and_clock() -> None:
    account = make(lambda r: (200, ACCOUNT | {"trade_suspended_by_user": True}))[0].account()
    assert (account.equity, account.trading_blocked) == (D("100000.10"), True)
    clock = make(lambda r: (200, {"timestamp": "2026-03-02T09:30:00-05:00", "is_open": True}))[0]
    assert clock.clock().now == datetime(2026, 3, 2, 14, 30, tzinfo=UTC)


def test_too_many_open_orders_is_not_taken_for_all() -> None:
    with pytest.raises(BrokerUnavailable, match="too many"):
        make(lambda r: (200, [ORDER] * 500))[0].open_orders("SPY")


# ------------------------------------------------------------------ market data


def test_feed_converts_exactly_and_drops_open_and_premarket_bars() -> None:
    def bar(ts: str, close: float) -> dict[str, Any]:
        return {"t": ts, "o": 1.1, "h": 9.9, "l": 0.1, "c": close, "v": 7, "n": 1, "vw": 1.0}

    def handler(request: requests.PreparedRequest) -> Reply:
        url = urlsplit(str(request.url))
        if url.path == "/v2/calendar":
            assert str(request.url).startswith(PAPER_URL)
            days = [date(2026, 3, 2) + timedelta(days=i) for i in range(4)]
            # The third day closes early.
            return 200, [
                {"date": str(d), "open": "09:30", "close": "13:00" if d.day == 4 else "16:00"}
                for d in days
            ]
        assert str(request.url).startswith(f"{DATA_URL}/v2/stocks/bars")
        query = parse_qs(url.query)
        assert (query["feed"], query["adjustment"]) == (["iex"], ["split"])
        bars = [
            bar("2026-03-04T14:00:00Z", 2.0),  # 9:00, before the open
            bar("2026-03-04T17:00:00Z", 2.3),
            bar("2026-03-04T17:30:00Z", 2.67),
            bar("2026-03-04T18:00:00Z", 2.5),  # after the early close
        ]
        return 200, {"bars": {"SPY": bars}, "next_page_token": None}

    broker, _ = make(handler)
    feed = AlpacaFeed(broker, "SPY", Timeframe.parse("30Min"), 20)
    snapshot = feed.snapshot(datetime(2026, 3, 4, 17, 59, tzinfo=UTC))
    assert snapshot.bars.closes() == (D("2.3"),)
    snapshot = feed.snapshot(datetime(2026, 3, 4, 18, 30, tzinfo=UTC))
    assert snapshot.bars.closes() == (D("2.3"), D("2.67"))
    assert snapshot.next_close == datetime(2026, 3, 5, 15, 0, tzinfo=UTC)
