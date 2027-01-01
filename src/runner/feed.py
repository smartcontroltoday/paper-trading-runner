"""Closed bars only, and the moment at which the next one is due."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol, Self

from honest_bt import Bar, Bars, DataQualityError

from runner.broker import EXCHANGE_TZ


class FeedError(Exception):
    """Market data is missing or cannot be trusted. Blocks new orders."""


@dataclass(frozen=True)
class Session:
    """Regular trading hours of one day, UTC."""

    day: date
    open: datetime
    close: datetime


@dataclass(frozen=True)
class Timeframe:
    """Minutes that divide the half hour (the session opens at 9:30), or one day."""

    minutes: int | None  # None is daily

    @classmethod
    def parse(cls, text: str) -> Self:
        allowed = {"1Min": 1, "5Min": 5, "15Min": 15, "30Min": 30, "1Day": None}
        if text not in allowed:
            raise ValueError(f"timeframe must be one of {', '.join(allowed)}, got {text!r}")
        return cls(allowed[text])

    def bar_close(self, ts: datetime, sessions: Iterable[Session]) -> datetime | None:
        """Close time of the bar opened at ``ts``; None outside regular trading hours."""
        if self.minutes is None:
            day = ts.astimezone(EXCHANGE_TZ).date()
            return next((s.close for s in sessions if s.day == day), None)
        end = ts + timedelta(minutes=self.minutes)
        return end if any(s.open <= ts and end <= s.close for s in sessions) else None

    def next_close(self, last_close: datetime, sessions: Iterable[Session]) -> datetime:
        """When the bar after the one that closed at ``last_close`` will close."""
        for s in sessions:
            if s.close <= last_close:
                continue
            if self.minutes is None:
                return s.close
            return max(last_close, s.open) + timedelta(minutes=self.minutes)
        raise FeedError("the trading calendar does not reach the next session")


@dataclass(frozen=True)
class Snapshot:
    bars: Bars
    next_close: datetime

    def is_fresh(self, now: datetime, max_delay: timedelta) -> bool:
        return now <= self.next_close + max_delay


def closed_bars(
    rows: Iterable[Bar],
    timeframe: Timeframe,
    sessions: Sequence[Session],
    now: datetime,
    limit: int,
) -> Snapshot:
    """Drop bars that are still forming or outside regular hours, then validate the rest."""
    closed: list[tuple[Bar, datetime]] = []
    for bar in rows:
        close = timeframe.bar_close(bar.ts, sessions)
        if close is not None and close <= now:
            closed.append((bar, close))
    if not closed:
        raise FeedError("no closed bar available")
    try:
        bars = Bars(bar for bar, _ in closed[-limit:])
    except DataQualityError as error:
        raise FeedError(str(error)) from error
    return Snapshot(bars, timeframe.next_close(closed[-1][1], sessions))


class Feed(Protocol):
    def snapshot(self, now: datetime) -> Snapshot:
        """Raises ``FeedError`` if there is nothing trustworthy to return."""


class SimFeed:
    """Plays back prepared bars. ``frozen_at`` simulates a feed that stopped updating."""

    def __init__(
        self, bars: Sequence[Bar], timeframe: Timeframe, sessions: Sequence[Session], limit: int
    ) -> None:
        self.bars, self.timeframe, self.sessions, self.limit = bars, timeframe, sessions, limit
        self.frozen_at: datetime | None = None

    def snapshot(self, now: datetime) -> Snapshot:
        until = min(now, self.frozen_at) if self.frozen_at else now
        return closed_bars(self.bars, self.timeframe, self.sessions, until, self.limit)
