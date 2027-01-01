"""A simulated trading week: the real engine and journal, a fake broker and synthetic bars."""

from __future__ import annotations

import shutil
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from honest_bt import Bar, generate_bars

from runner.broker import EXCHANGE_TZ
from runner.engine import Engine, EngineConfig, Outcome
from runner.fake import FakeBroker
from runner.feed import Session, SimFeed, Timeframe
from runner.journal import Journal
from runner.report import DISCLAIMER, build, render, write
from runner.risk import Limits
from runner.strategies import SmaCross

SYMBOL = "SYNTH"
MONDAY = date(2026, 3, 2)


def sessions(first: date, days: int) -> list[Session]:
    """Weekdays, 9:30 to 16:00 New York time. No holidays: this is a simulation."""
    result = []
    for day in (first + timedelta(days=n) for n in range(days)):
        if day.weekday() < 5:
            opens, closes = (
                datetime.combine(day, t, EXCHANGE_TZ).astimezone(UTC)
                for t in (time(9, 30), time(16))
            )
            result.append(Session(day, opens, closes))
    return result


def session_bars(calendar: list[Session], minutes: int, seed: int, symbol: str) -> list[Bar]:
    """A random walk laid out on trading hours."""
    step = timedelta(minutes=minutes)
    times = [s.open + i * step for s in calendar for i in range((s.close - s.open) // step)]
    walk = generate_bars(len(times), seed=seed, symbol=symbol, volatility_bps=40)
    return [bar._replace(ts=ts) for bar, ts in zip(walk, times, strict=True)]


class Demo:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.timeframe = Timeframe.parse("30Min")
        self.calendar = sessions(MONDAY - timedelta(days=7), 21)
        self.bars = session_bars(self.calendar, 30, seed=11, symbol=SYMBOL)
        self.opens = {b.ts: b.open for b in self.bars}
        self.broker = FakeBroker(
            self.calendar[5].open, self.bars[0].open, self.calendar, path=out / "broker.json"
        )
        self.config = EngineConfig(
            symbol=SYMBOL,
            strategy_id="demo SmaCross(3, 8, qty=100)",
            timeframe="30Min",
            limits=Limits(
                max_position_qty=Decimal(100),
                max_order_qty=Decimal(100),
                max_order_notional=Decimal(20_000),
                max_daily_loss=Decimal(1_000),
                allow_short=True,
            ),
            kill_file=out / "KILL",
        )
        self.connect()

    def connect(self) -> None:
        self.journal = Journal(self.out / "state.sqlite")
        self.feed = SimFeed(self.bars, self.timeframe, self.calendar, limit=50)
        self.engine = Engine(
            self.broker, self.feed, SmaCross(3, 8, qty=100, short=True), self.journal, self.config
        )
        self.engine.start()

    def restart(self) -> None:
        """A new process would have only the state file and the broker; so does this."""
        self.journal.close()
        self.broker = FakeBroker(
            self.broker.now, self.broker.price, self.calendar, path=self.out / "broker.json"
        )
        self.connect()

    def settle(self, at: datetime, price: Decimal) -> Outcome:
        self.broker.move(at, price)
        for _ in range(6):
            outcome = self.engine.step()
            if outcome.status in ("idle", "stale_data", "killed", "blocked", "order_in_doubt"):
                break
        self.say(outcome)
        return outcome

    def say(self, outcome: Outcome) -> None:
        now = f"{self.broker.now.astimezone(EXCHANGE_TZ):%a %H:%M:%S}"
        line = f"{outcome.status} {outcome.detail}".strip()
        position = self.broker.position(SYMBOL)
        if (line, position) != getattr(self, "_last", None):
            print(f"  {now}  position {position:>5}  {line}")
        self._last = (line, position)


def run(out: Path) -> int:
    for name in ("state.sqlite", "broker.json", "KILL", "reports"):
        for path in out.glob(f"{name}*"):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    out.mkdir(parents=True, exist_ok=True)
    demo = Demo(out)
    week = [s for s in demo.calendar if MONDAY <= s.day < MONDAY + timedelta(days=5)]
    restarted = lost_answer = False
    for session in week:
        print(f"{session.day:%A %Y-%m-%d}")
        for i in range(13):
            at = session.open + timedelta(minutes=30 * i)
            # Shortly after the previous bar closed, as a polling runner would act.
            moment, price = at + timedelta(seconds=5), demo.opens[at]

            if session.day.weekday() == 1 and i == 6:
                before = len(demo.broker.submissions)
                position = demo.broker.position(SYMBOL)
                demo.restart()
                print(f"  -- runner restarted while the position is {position}")
                demo.engine.step()
                assert position, "the scenario needs an open position"
                assert len(demo.broker.submissions) == before, "a restart must not send orders"
                print("  -- orders sent by the restart: 0")
                restarted = True
            if session.day.weekday() == 2 and not lost_answer:
                demo.broker.fault = "accepted_no_answer"
            if session.day.weekday() == 3 and i == 4:
                demo.feed.frozen_at = at - timedelta(minutes=30)
                print("  -- market data stops updating")
            if session.day.weekday() == 3 and i == 8:
                demo.feed.frozen_at = None
                print("  -- market data is back")
            if session.day.weekday() == 4 and i == 10:
                demo.config.kill_file.touch()
                print("  -- operator creates the kill file")

            outcome = demo.settle(moment, price)
            if outcome.status == "order_in_doubt":
                print("  -- the answer to an order was lost; restarting the runner here")
                demo.restart()
                demo.settle(moment + timedelta(seconds=5), price)
                lost_answer = True
        demo.broker.fault = None
        demo.broker.move(session.close, demo.opens.get(session.close, demo.broker.price))
        demo.engine.step()
        write(demo.journal, "daily", session.day, out / "reports")
    weekly = write(demo.journal, "weekly", MONDAY, out / "reports")

    sent = demo.broker.submissions
    known = {r["client_order_id"] for r in demo.journal.rows("SELECT * FROM orders")}
    events = build(demo.journal, "weekly", MONDAY).events
    checks = {
        "restart with an open position sent nothing": restarted,
        "the order with the lost answer was found, not sent again": lost_answer,
        "every order reached the broker once": len(sent) == len(set(sent)),
        "journal and broker know the same orders": known == set(demo.broker.orders),
        "journal and broker agree on the position": (
            demo.journal.position() == demo.broker.position(SYMBOL)
        ),
        "stale data blocked trading": events["stale_data"] == 1,
        "kill switch stopped the runner": events["killed"] == 1,
    }
    print("\nChecks")
    for text, passed in checks.items():
        print(f"  {'ok  ' if passed else 'FAIL'}  {text}")
    print()
    print(render(build(demo.journal, "weekly", MONDAY)))
    demo.journal.close()
    print(f"Daily and weekly reports: {weekly.parent}")
    print(f"Synthetic random-walk data. {DISCLAIMER}")
    return 0 if all(checks.values()) else 1
