"""``paper-runner run`` from the command line to HTTP, with the fake broker behind a fake API."""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from harness import BARS, CALENDAR, D
from test_alpaca import ACCOUNT, KEY, SECRET, FakeHttp, Reply

from runner import alpaca, cli
from runner.broker import EXCHANGE_TZ, BrokerOrder, OrderRequest, OrderStatus, Side
from runner.fake import FakeBroker

CONFIG = """
symbol = "SPY"
timeframe = "30Min"
strategy = "runner.strategies:SmaCross"
state = "{folder}/state.sqlite"
[params]
fast = 1
slow = 2
qty = 5
[limits]
max_position_qty = 5
max_order_qty = 5
max_order_notional = 10000
max_daily_loss = 1000
"""


class FakeAlpaca:
    """Speaks just enough of the REST API; every clock reading moves time on by ten minutes."""

    def __init__(self, kill_file: Path) -> None:
        self.broker = FakeBroker(BARS[3].ts, BARS[3].open, CALENDAR)
        self.kill_file = kill_file
        self.lose_answers = 1

    def order(self, o: BrokerOrder) -> dict[str, Any]:
        return {
            "id": o.client_order_id,
            "client_order_id": o.client_order_id,
            "symbol": o.symbol,
            "side": o.side,
            "qty": str(o.qty),
            "filled_qty": str(o.filled_qty),
            "filled_avg_price": None if o.avg_price is None else str(o.avg_price),
            "status": "new" if o.status is OrderStatus.WORKING else o.status,
            "filled_at": None,
            "updated_at": o.updated_at.isoformat(),
        }

    def __call__(self, request: requests.PreparedRequest) -> Reply:
        url = urlsplit(str(request.url))
        query = parse_qs(url.query)
        broker = self.broker
        match (request.method, url.path):
            case ("GET", "/v2/clock"):
                now = broker.now + timedelta(minutes=10)
                price = next(b.open for b in reversed(BARS) if b.ts <= now)
                broker.move(now, price)
                if now >= BARS[11].ts:
                    self.kill_file.touch()
                clock = broker.clock()
                local = clock.now.astimezone(EXCHANGE_TZ)
                return 200, {"timestamp": local.isoformat(), "is_open": clock.is_open}
            case ("GET", "/v2/account"):
                equity = {"equity": str(broker.equity), "last_equity": str(broker.last_equity)}
                return 200, ACCOUNT | equity
            case ("GET", "/v2/positions"):
                return 200, [
                    {"symbol": s, "qty": str(q), "side": "long"}
                    for s, q in broker.positions.items()
                    if q
                ]
            case ("GET", "/v2/orders"):
                return 200, [self.order(o) for o in broker.open_orders()]
            case ("GET", "/v2/orders:by_client_order_id"):
                found = broker.find(query["client_order_id"][0])
                return (200, self.order(found)) if found else (404, {"message": "not found"})
            case ("POST", "/v2/orders"):
                p = json.loads(request.body or "")
                order = broker.submit(
                    OrderRequest(p["client_order_id"], p["symbol"], Side(p["side"]), D(p["qty"]))
                )
                if self.lose_answers:
                    self.lose_answers -= 1
                    return 504, "<html>gateway timeout</html>"
                return 200, self.order(order)
            case ("GET", "/v2/calendar"):
                return 200, [
                    {"date": str(s.day), "open": "09:30", "close": "16:00"} for s in CALENDAR
                ]
            case ("GET", "/v2/stocks/bars"):
                # Includes the bar that is still forming, as the real API does.
                rows = [
                    {"t": b.ts.isoformat(), "o": float(b.open), "h": float(b.high),
                     "l": float(b.low), "c": float(b.close), "v": int(b.volume)}
                    for b in BARS if b.ts <= broker.now
                ]  # fmt: skip
                return 200, {"bars": {"SPY": rows}, "next_page_token": None}
        raise AssertionError(f"unexpected request {request.method} {request.url}")


def test_run_until_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "run.toml"
    config.write_text(CONFIG.format(folder=tmp_path))
    api = FakeAlpaca(tmp_path / "state.sqlite.kill")
    http = FakeHttp(api)
    monkeypatch.setattr(alpaca, "HTTPAdapter", lambda max_retries: http)
    monkeypatch.setattr(threading.Event, "wait", lambda self, timeout=None: False)
    monkeypatch.setenv("APCA_API_KEY_ID", KEY)
    monkeypatch.setenv("APCA_API_SECRET_KEY", SECRET)

    assert cli.main(["run", "--config", str(config)]) == 4
    sent = api.broker.submissions
    assert len(sent) >= 2
    assert len(sent) == len(set(sent)), "HTTP 504 must not lead to a second POST"
    output = capsys.readouterr()
    for expected in ("order_in_doubt", "order_sent", "idle", "killed"):
        assert expected in output.out
    assert SECRET not in output.out + output.err

    assert cli.main(["report", "--config", str(config), "--date", "2026-03-02",
                     "--out", str(tmp_path / "r")]) == 0  # fmt: skip
    assert "## Trades" in (tmp_path / "r" / "daily-2026-03-02.md").read_text()

    # The operator closes the position by hand and accepts that.
    position = api.broker.position("SPY")
    api.broker.external_trade("SPY", D(1))
    accept = ["accept-position", "--config", str(config), "--note", "test", "--qty"]
    assert cli.main([*accept, str(position)]) == 1
    assert cli.main([*accept, str(position + 1)]) == 0
    capsys.readouterr()
    assert cli.main(["status", "--config", str(config)]) == 0
    assert f"position in the journal: {position + 1}" in capsys.readouterr().out
