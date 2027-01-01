"""A small simulated market in which the strategy's answers are written down in advance."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from honest_bt import Bars

from runner.broker import Broker, OrderStatus
from runner.demo import session_bars, sessions
from runner.engine import Engine, EngineConfig, Outcome
from runner.fake import FakeBroker
from runner.feed import SimFeed, Timeframe
from runner.journal import Journal
from runner.risk import Limits

D = Decimal
SYMBOL = "TEST"
CALENDAR = sessions(date(2026, 3, 2), 14)
TIMEFRAME = Timeframe.parse("30Min")
BARS = session_bars(CALENDAR, 30, seed=3, symbol=SYMBOL)
LIMITS = Limits(D(100), D(100), D(1_000_000), D(1_000), allow_short=True)
SETTLED = ("idle", "blocked", "order_rejected", "killed", "market_closed", "stale_data")


class Script:
    """Target per bar number; the last one is kept for later bars."""

    def __init__(self, targets: list[Any]) -> None:
        self.targets = targets
        self.seen: list[Bars] = []

    def on_bar(self, history: Bars) -> Any:
        self.seen.append(history)
        number = [b.ts for b in BARS].index(history[-1].ts)
        return self.targets[min(number, len(self.targets) - 1)]


class World:
    """``at_bar(n)`` is five seconds after bar n has closed."""

    def __init__(self, folder: Path, targets: list[Any] | None = None) -> None:
        self.folder = folder
        self.strategy = Script([D(0)] if targets is None else targets)
        self.config = EngineConfig(SYMBOL, "script", "30Min", LIMITS, folder / "KILL")
        self.broker = self.load_broker()
        self.start()

    def load_broker(self) -> FakeBroker:
        return FakeBroker(
            CALENDAR[0].open, BARS[0].open, CALENDAR, path=self.folder / "broker.json"
        )

    def start(self, wrap: Callable[[Any], Any] = lambda x: x) -> None:
        self.journal = Journal(self.folder / "state.sqlite")
        self.feed = SimFeed(BARS, TIMEFRAME, CALENDAR, limit=50)
        broker: Broker = wrap(self.broker)
        self.engine = Engine(broker, self.feed, self.strategy, wrap(self.journal), self.config)
        self.engine.start()

    def restart(self) -> None:
        self.journal.close()
        self.start()

    def limits(self, **changes: Any) -> None:
        self.config = replace(self.config, limits=replace(self.config.limits, **changes))
        self.restart()

    def at_bar(self, number: int, seconds: int = 5) -> None:
        close = BARS[number].ts + timedelta(minutes=30, seconds=seconds)
        self.broker.move(close, BARS[number].close)

    def step(self) -> Outcome:
        return self.engine.step()

    def settle(self) -> Outcome:
        for _ in range(10):
            outcome = self.step()
            if outcome.status in SETTLED:
                break
        return outcome

    def play(self, number: int) -> Outcome:
        self.at_bar(number)
        return self.settle()

    @property
    def position(self) -> Decimal:
        return self.broker.position(SYMBOL)

    def statuses(self) -> list[OrderStatus]:
        return [OrderStatus(r["status"]) for r in self.journal.rows("SELECT * FROM orders")]

    def events(self) -> list[str]:
        return [r["kind"] for r in self.journal.rows("SELECT * FROM events ORDER BY id")]

    def check_invariants(self) -> None:
        sent = self.broker.submissions
        assert len(sent) == len(set(sent)), "an order was sent twice"
        assert self.journal.position() == self.position
