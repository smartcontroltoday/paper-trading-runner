"""Command line: demo, check, run, status, report, kill, resume, accept-position."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from runner import demo, report
from runner.alpaca import PAPER_URL, AlpacaFeed, AlpacaPaper, require_paper_url
from runner.broker import EXCHANGE_TZ, BrokerUnavailable, NotPaperError
from runner.config import ConfigError, RunConfig, load
from runner.engine import Engine, StrategyError
from runner.feed import Timeframe
from runner.journal import Journal, JournalError

ERRORS = (NotPaperError, BrokerUnavailable, ConfigError, JournalError, StrategyError)


def connect(base_url: str | None = None) -> AlpacaPaper:
    """Check the URL before the keys are even read, and long before any request."""
    url = base_url or os.environ.get("APCA_API_BASE_URL") or PAPER_URL
    require_paper_url(url)
    try:
        key, secret = os.environ["APCA_API_KEY_ID"], os.environ["APCA_API_SECRET_KEY"]
    except KeyError as error:
        raise NotPaperError(f"{error.args[0]} is not set; see .env.example") from None
    return AlpacaPaper(key, secret, url)


def cmd_check(base_url: str | None) -> int:
    broker = connect(base_url)
    broker.verify_paper()
    clock = broker.clock()
    print("paper account verified: endpoint, key prefix, login on the paper host, account number")
    print(f"market open: {clock.is_open}; broker time {clock.now:%Y-%m-%d %H:%M:%S} UTC")
    print(f"positions: {len(broker.positions())}; open orders: {len(broker.open_orders())}")
    return 0


def cmd_run(config: RunConfig, base_url: str | None) -> int:
    broker = connect(base_url)
    strategy = config.load_strategy()
    feed = AlpacaFeed(
        broker, config.symbol, Timeframe.parse(config.timeframe), config.history_bars, config.feed
    )
    stop = threading.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: stop.set())
    journal = Journal(config.state)
    try:
        engine = Engine(broker, feed, strategy, journal, config.engine())
        engine.start()
        print(f"paper account verified, running {config.symbol}; Ctrl-C stops after this step")
        last = None
        while not stop.is_set():
            outcome = engine.step()
            if outcome != last:
                print(f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S}  {outcome.status}  {outcome.detail}")
            last = outcome
            if outcome.status == "killed":
                return 4
            stop.wait(0 if outcome.status == "order_sent" else config.poll_seconds)
    finally:
        journal.close()
    return 0


def cmd_accept_position(config: RunConfig, qty: Decimal, note: str, base_url: str | None) -> int:
    """Only for a mismatch the operator has looked into; the quantity must be typed in."""
    broker = connect(base_url)
    broker.verify_paper()
    journal = Journal(config.state)
    try:
        actual, expected = broker.position(config.symbol), journal.position()
        if actual != qty:
            print(f"the broker has {actual}, not {qty}; nothing changed", file=sys.stderr)
            return 1
        journal.adjust_position(actual - expected, note, broker.clock().now)
        print(f"position accepted: {expected} -> {actual}")
    finally:
        journal.close()
    return 0


def cmd_status(config: RunConfig) -> int:
    journal = Journal(config.state, readonly=True)
    status, detail = journal.status()
    print(f"last status: {status} {detail}".rstrip())
    print(f"kill switch: {'ON' if config.kill_file.exists() else 'off'}")
    print(f"position in the journal: {journal.position()}")
    for row in reversed(journal.rows("SELECT * FROM events ORDER BY id DESC LIMIT 10")):
        print(f"  {row['ts'][:19]}  {row['kind']}  {row['data']}")
    journal.close()
    return 0


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(prog="paper-runner", description=__doc__)
    sub = main_parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("demo", help="simulated week with a fake broker; offline, no keys")
    p.add_argument("--out", type=Path, default=Path("out/demo"))
    p = sub.add_parser("check", help="verify the paper account; reads only")
    p.add_argument("--base-url")
    for name, text in {
        "run": "trade on the paper account",
        "status": "show the last status and events",
        "report": "write a daily or weekly report",
        "kill": "stop trading and cancel own orders",
        "resume": "remove the kill switch",
        "accept-position": "accept a position the journal cannot explain",
    }.items():
        p = sub.add_parser(name, help=text)
        p.add_argument("--config", type=Path, required=True)
        if name in ("run", "accept-position"):
            p.add_argument("--base-url")
        if name == "report":
            p.add_argument("--period", choices=["daily", "weekly"], default="daily")
            p.add_argument("--date", type=date.fromisoformat, help="exchange date; default today")
            p.add_argument("--out", type=Path, default=Path("out/reports"))
        if name == "accept-position":
            p.add_argument("--qty", type=Decimal, required=True, help="position at the broker now")
            p.add_argument("--note", required=True, help="why it is different; goes to the journal")
    return main_parser


def dispatch(args: argparse.Namespace) -> int:
    if args.command == "demo":
        return demo.run(args.out)
    if args.command == "check":
        return cmd_check(args.base_url)
    config = load(args.config)
    if args.command == "run":
        return cmd_run(config, args.base_url)
    if args.command == "accept-position":
        return cmd_accept_position(config, args.qty, args.note, args.base_url)
    if args.command == "status":
        return cmd_status(config)
    if args.command == "report":
        journal = Journal(config.state, readonly=True)
        day = args.date or datetime.now(EXCHANGE_TZ).date()
        print(report.write(journal, args.period, day, args.out))
        journal.close()
        return 0
    if args.command == "kill":
        config.kill_file.parent.mkdir(parents=True, exist_ok=True)
        config.kill_file.touch()
        print("kill switch on; a running runner cancels its orders and exits. Positions stay open.")
        return 0
    config.kill_file.unlink(missing_ok=True)
    print("kill switch off")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return dispatch(args)
    except ERRORS as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
