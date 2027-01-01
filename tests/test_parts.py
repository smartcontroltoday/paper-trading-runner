"""Feed rules, risk rules, journal, configuration and reports."""

from __future__ import annotations

import csv
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from harness import BARS, CALENDAR, D, World
from hypothesis import given
from hypothesis import strategies as st

from runner import cli, report
from runner.broker import Side
from runner.config import ConfigError, load
from runner.demo import session_bars, sessions
from runner.feed import FeedError, Timeframe, closed_bars
from runner.journal import Journal, JournalError
from runner.risk import Limits, daily_loss, violations

EXAMPLE = Path(__file__).parent.parent / "configs" / "spy-30min.toml"

# ------------------------------------------------------------------ feed


def test_daily_bar_is_known_only_after_the_close() -> None:
    """Contract: the ts of a daily bar is the start of the New York day, not the open."""
    day = Timeframe.parse("1Day")
    friday, monday = CALENDAR[4], CALENDAR[5]
    bars = [BARS[0]._replace(ts=datetime(2026, 3, n, 5, tzinfo=UTC)) for n in (5, 6)]
    before = closed_bars(bars, day, CALENDAR, friday.close - timedelta(seconds=1), 9)
    assert len(before.bars) == 1
    after = closed_bars(bars, day, CALENDAR, friday.close, 9)
    assert len(after.bars) == 2
    assert after.next_close == monday.close
    assert after.is_fresh(monday.open, timedelta(0)), "a weekend does not make data stale"
    assert not after.is_fresh(monday.close + timedelta(seconds=61), timedelta(minutes=1))


def test_summer_time_changes_the_utc_open() -> None:
    assert sessions(date(2026, 3, 6), 1)[0].open.hour == 14
    assert sessions(date(2026, 3, 9), 1)[0].open.hour == 13


def test_calendar_that_ends_is_an_error() -> None:
    with pytest.raises(FeedError, match="calendar"):
        closed_bars(BARS, Timeframe.parse("30Min"), CALENDAR, CALENDAR[-1].close, 5)


def test_unsupported_timeframe() -> None:
    with pytest.raises(ValueError, match="1Hour"):
        Timeframe.parse("1Hour")


# ------------------------------------------------------------------ risk

quantity = st.integers(-300, 300).map(Decimal)


@given(position=quantity, order=quantity, loss=st.booleans(), short=st.booleans())
def test_allowed_orders_respect_every_limit(
    position: Decimal, order: Decimal, loss: bool, short: bool
) -> None:
    limits = Limits(D(100), D(50), D(4_000), D(10), short)
    flags = {"loss_limit_hit": loss, "killed": False, "trading_blocked": False}
    allowed = not violations(limits, position=position, signed_qty=order, price=D(100), **flags)
    after = position + order
    smaller = abs(after) < abs(position) and position * after >= 0
    if allowed:
        assert abs(order) <= 40
        assert smaller or (abs(after) <= 100 and not loss and (short or after >= 0))
    killed = flags | {"killed": True}
    assert violations(limits, position=position, signed_qty=order, price=D(1), **killed)


def test_daily_loss_uses_the_worse_baseline() -> None:
    assert daily_loss(D(90), last_equity=D(100), first_today=D(95)) == 10
    assert daily_loss(D(90), last_equity=D(0), first_today=D(95)) == 5


@pytest.mark.parametrize("bad", [D(0), D(-1), D("NaN"), 5.0])
def test_limits_must_be_positive_numbers(bad: Decimal) -> None:
    with pytest.raises(ValueError, match="max_order_qty"):
        Limits(D(1), bad, D(1), D(1))


# ------------------------------------------------------------------ journal


def test_audit_tables_are_append_only(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    for sql in ("DELETE FROM events", "UPDATE fills SET price = '1'", "DELETE FROM fills"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            world.journal.db.execute(sql)


def test_events_tell_the_story_in_order(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    story = [e for e in world.events() if e not in ("order_sent", "idle")]
    assert story == ["started", "decision", "intent", "order_filled"]


def test_state_file_from_another_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "s.sqlite"
    Journal(path).close()
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(JournalError, match="schema 99"):
        Journal(path)


# ------------------------------------------------------------------ configuration


def test_example_config_is_complete_and_loads() -> None:
    config = load(EXAMPLE)
    config.load_strategy()
    assert config.engine().limits == Limits(D(1), D(1), D(1500), D(200))


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("poll_seconds", "pol_seconds", "unknown settings: pol_seconds"),
        ("max_daily_loss = 200 ", "# ", "max_daily_loss"),
        ("30Min", "7Min", "timeframe"),
        ("max_order_qty = 1", "max_order_qty = -1", "max_order_qty"),
        ('symbol = "SPY"', "", "missing .*'symbol'"),
        ("poll_seconds = 5", "poll_seconds = 0", "poll_seconds"),
        ('feed = "iex"', 'feed = "live"', "feed"),
    ],
)
def test_config_mistakes_are_errors(tmp_path: Path, old: str, new: str, message: str) -> None:
    text = EXAMPLE.read_text()
    assert old in text
    path = tmp_path / "c.toml"
    path.write_text(text.replace(old, new))
    with pytest.raises(ConfigError, match=message):
        load(path)


# ------------------------------------------------------------------ reports


@given(st.lists(st.integers(1, 1000).map(Decimal), max_size=30))
def test_max_drawdown(curve: list[Decimal]) -> None:
    slow = max((a - b for i, a in enumerate(curve) for b in curve[i:]), default=D(0))
    assert report.max_drawdown(curve) == slow


def test_report_numbers(world: World) -> None:
    world.strategy.targets = [D(10), D(0), D(90), D(200)]
    world.broker.auto_fill = False
    for bar, price in ((0, D(101)), (1, D(104)), (2, None)):
        world.at_bar(bar)
        world.step()
        if price:
            world.broker.fill(world.broker.submissions[-1], D(10), price)
            world.step()
    world.at_bar(3)
    world.settle()
    world.settle()

    result = report.build(world.journal, "daily", date(2026, 3, 2))
    buy, sell = result.trades
    assert (buy.signal_price, buy.next_open) == (BARS[0].close, BARS[1].open)
    assert buy.slippage(buy.signal_price) == 101 - BARS[0].close
    assert sell.side is Side.SELL
    assert sell.slippage(sell.signal_price) == BARS[1].close - 104
    assert result.orders == {"filled": 2, "canceled": 1}
    assert result.blocked == {"max_order_qty, max_position": 1}
    assert result.equity_end == world.broker.equity
    assert report.build(world.journal, "daily", date(2026, 3, 3)).trades == []
    assert len(report.build(world.journal, "weekly", date(2026, 3, 8)).trades) == 2
    assert report.build(world.journal, "weekly", date(2026, 3, 9)).trades == []


def test_trades_file_has_the_contract_columns(world: World, tmp_path: Path) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    path = report.write(world.journal, "daily", date(2026, 3, 2), tmp_path / "r")
    assert "not that the strategy has an edge" in path.read_text()
    with (tmp_path / "r" / "daily-2026-03-02-trades.csv").open() as file:
        rows = list(csv.DictReader(file))
    assert list(rows[0]) == ["trade_id", "symbol", "side", "qty", "price", "ts", "commission"]
    assert (rows[0]["side"], rows[0]["qty"]) == ("buy", "5")
    assert datetime.fromisoformat(rows[0]["ts"]).tzinfo is not None


# ------------------------------------------------------------------ command line


def test_demo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["demo", "--out", str(tmp_path)]) == 0
    first = capsys.readouterr().out
    assert "FAIL" not in first
    assert len(list((tmp_path / "reports").glob("*.md"))) == 6
    assert cli.main(["demo", "--out", str(tmp_path)]) == 0
    assert capsys.readouterr().out == first, "the demo is reproducible"


def test_operator_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "s.sqlite"
    path = tmp_path / "c.toml"
    path.write_text(EXAMPLE.read_text().replace("state/spy-30min.sqlite", str(state)))
    assert cli.main(["status", "--config", str(path)]) == 2  # never ran
    Journal(state).close()
    assert cli.main(["kill", "--config", str(path)]) == 0
    assert cli.main(["status", "--config", str(path)]) == 0
    assert "kill switch: ON" in capsys.readouterr().out
    assert cli.main(["resume", "--config", str(path)]) == 0
    assert not load(path).kill_file.exists()
    assert cli.main(["run", "--config", str(path)]) == 2  # no keys
    assert "APCA_API_KEY_ID is not set" in capsys.readouterr().err


def test_sessions_hold_whole_bars() -> None:
    assert len(session_bars(CALENDAR[:1], 30, 1, "X")) == 13
