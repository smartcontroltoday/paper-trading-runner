"""Opt-in check against the real Alpaca PAPER account.

    uv run --env-file .env python scripts/paper_smoke.py            # reads only
    uv run --env-file .env python scripts/paper_smoke.py --order    # one order that cannot fill

With ``--order`` and only if the account has no positions and no open orders: place a limit order
for one share at half the last price, find it by client order id, restart the engine against it,
and cancel it. Prints no balances, account numbers or keys.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from honest_bt import Bars

from runner.alpaca import AlpacaFeed, AlpacaPaper
from runner.broker import OrderRequest, OrderStatus, Side
from runner.cli import connect
from runner.engine import Engine, EngineConfig
from runner.feed import Timeframe
from runner.journal import Journal
from runner.risk import Limits

SYMBOL = "SPY"


class Flat:
    def on_bar(self, history: Bars) -> Decimal:
        return Decimal(0)


def engine(broker: AlpacaPaper, journal: Journal, folder: Path) -> Engine:
    one = Decimal(1)
    config = EngineConfig(
        symbol=SYMBOL,
        strategy_id=f"smoke {folder.name}",  # a new client order id for every run of the script
        timeframe="1Day",
        limits=Limits(one, one, Decimal(1000), Decimal(100)),
        kill_file=folder / "KILL",
    )
    feed = AlpacaFeed(broker, SYMBOL, Timeframe.parse("1Day"), 5)
    result = Engine(broker, feed, Flat(), journal, config)
    result.start()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order", action="store_true", help="place and cancel one order")
    args = parser.parse_args()

    broker = connect()
    broker.verify_paper()
    print("paper account verified")
    clock = broker.clock()
    print(f"clock: market open = {clock.is_open}")
    clean = not broker.positions() and not broker.open_orders()
    print(f"account has no positions and no open orders: {clean}")
    snapshot = AlpacaFeed(broker, SYMBOL, Timeframe.parse("1Day"), 5).snapshot(clock.now)
    print(f"market data: {len(snapshot.bars)} closed daily bars, fresh = "
          f"{snapshot.is_fresh(clock.now, timedelta(minutes=30))}")  # fmt: skip
    if not args.order:
        return 0
    if not clean:
        print("the account is in use; no order placed")
        return 1

    price = (snapshot.bars[-1].close / 2).quantize(Decimal("0.01"))
    request: OrderRequest | None = None
    with tempfile.TemporaryDirectory(prefix="paper-smoke-") as name:
        folder = Path(name)
        try:
            journal = Journal(folder / "state.sqlite")
            first = engine(broker, journal, folder)
            bar_ts = datetime.now(UTC)
            request = OrderRequest(
                first.client_order_id(bar_ts, 1), SYMBOL, Side.BUY, Decimal(1), price
            )
            outcome = first.send(request, bar_ts, 1, price, broker.clock().now)
            print(f"sent one limit order at half the last price: {outcome.status}")
            found = broker.find(request.client_order_id)
            print(f"found by client order id: {found is not None and found.status.value}")
            journal.close()

            journal = Journal(folder / "state.sqlite")
            second = engine(broker, journal, folder)
            now = broker.clock().now
            print(f"restart: order in doubt = {second.sync_orders(now)}, "
                  f"difference to the broker = {second.compare_with_broker(now)}, "
                  f"own working orders = {len(journal.working_orders())}, "
                  f"open orders at the broker = {len(broker.open_orders())}")  # fmt: skip
            second.config.kill_file.touch()
            for _ in range(20):
                outcome = second.step()
                if outcome.status == "killed":
                    break
                time.sleep(1)
            print(f"kill switch: {outcome.status}")
            journal.close()
        finally:
            if request is not None:
                last = broker.find(request.client_order_id)
                if last is not None and last.status is OrderStatus.WORKING:
                    broker.cancel(last)  # only ever this one order
                    time.sleep(2)
                    last = broker.find(request.client_order_id)
                print(f"final order status: {last.status.value if last else 'not found'}")
    left = (len(broker.open_orders()), len(broker.positions()))
    print(f"left behind: {left[0]} open orders, {left[1]} positions")
    return 0 if left == (0, 0) else 1


if __name__ == "__main__":
    sys.exit(main())
