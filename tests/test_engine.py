from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from harness import BARS, CALENDAR, SYMBOL, D, World
from honest_bt import Target
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from runner.broker import Account, BrokerUnavailable, OrderRequest, OrderStatus, Side
from runner.engine import StrategyError, read_target
from runner.journal import JournalError


def test_trades_the_difference_between_target_and_position(world: World) -> None:
    world.strategy.targets = [D(5), D(7), D(7), D(0)]
    positions = []
    for bar in range(4):
        world.play(bar)
        positions.append(world.position)
    assert positions == [5, 7, 7, 0]
    assert [o.qty for o in world.broker.orders.values()] == [5, 2, 7]
    world.check_invariants()


def test_one_decision_per_bar_however_often_it_polls(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.at_bar(0)
    for _ in range(20):
        world.step()
    assert len(world.strategy.seen) == 1
    assert len(world.broker.submissions) == 1


def test_strategy_sees_closed_bars_only(world: World) -> None:
    world.at_bar(3, seconds=-1)  # one second before bar 3 closes
    world.step()
    assert world.strategy.seen[0][-1].ts == BARS[2].ts


def test_reversal_closes_first_and_then_opens(world: World) -> None:
    world.strategy.targets = [D(5), D(-3)]
    world.play(0)
    world.play(1)
    assert world.position == -3
    assert [(o.side, o.qty) for o in world.broker.orders.values()] == [
        (Side.BUY, 5),
        (Side.SELL, 5),
        (Side.SELL, 3),
    ]


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    targets=st.lists(st.integers(-120, 120).map(Decimal), min_size=1, max_size=10),
    faults=st.lists(st.sampled_from([None, "accepted_no_answer", "lost", "reject"]), max_size=10),
    restarts=st.sets(st.integers(0, 9)),
)
def test_no_sequence_breaks_the_invariants(
    tmp_path_factory: pytest.TempPathFactory,
    targets: list[Decimal],
    faults: list[str | None],
    restarts: set[int],
) -> None:
    world = World(tmp_path_factory.mktemp("w"), targets)
    for bar in range(len(targets)):
        world.broker.fault = faults[bar] if bar < len(faults) else None
        world.at_bar(bar)
        world.step()
        if bar in restarts:
            world.restart()
        world.at_bar(bar, seconds=60)
        world.settle()
        world.check_invariants()
        assert abs(world.position) <= world.config.limits.max_position_qty
    world.journal.close()


# ------------------------------------------------------------------ strategy answers


@pytest.mark.parametrize(
    "target",
    [
        Target(1, limit="99"),
        Target(1, stop="101"),
        Target(1, stop_loss="95"),
        Target(1, take_profit="110"),
    ],
)
def test_target_with_prices_is_refused(world: World, target: Target) -> None:
    world.strategy.targets = [target]
    world.at_bar(0)
    with pytest.raises(StrategyError, match="market orders only"):
        world.step()
    assert world.broker.submissions == []
    assert "strategy_error" in world.events()


@pytest.mark.parametrize("value", [1, 1.0, None, "1", D("0.5"), D("NaN"), D("Infinity")])
def test_answers_that_are_not_a_whole_decimal_are_refused(value: object) -> None:
    with pytest.raises(StrategyError):
        read_target(value, D(1))


def test_plain_target_is_accepted() -> None:
    assert type(read_target(Target(3), D(1))) is Decimal


# ------------------------------------------------------------------ data


def test_stale_data_blocks_new_orders(world: World) -> None:
    world.strategy.targets = [D(5), D(0)]
    world.play(0)
    world.feed.frozen_at = world.broker.now
    world.at_bar(1, seconds=119)
    assert world.step().status == "idle"  # late, but within max_data_delay
    world.at_bar(1, seconds=121)
    assert world.step().status == "stale_data"
    assert world.position == 5
    assert len(world.strategy.seen) == 1, "the strategy must not be asked about old data"
    world.feed.frozen_at = None
    assert world.settle().status == "idle"
    assert world.position == 0


def test_missing_or_broken_data_blocks_orders(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.at_bar(0, seconds=-60)
    assert world.step().status == "bad_data"
    world.at_bar(1)
    world.feed.bars = [BARS[0], BARS[1]._replace(high=D(1))]
    assert world.step().status == "bad_data"
    assert world.broker.submissions == []


def test_bar_older_than_the_last_decision_is_refused(world: World) -> None:
    world.play(1)
    world.feed.bars = BARS[:1]
    world.broker.move(world.broker.now - timedelta(minutes=30), D(100))
    assert world.step().status == "bad_data"


def test_market_closed(world: World) -> None:
    world.strategy.targets = [D(0)] * 12 + [D(5)]
    world.at_bar(12)  # closes at 16:00 with the session
    assert world.step().status == "market_closed"
    world.broker.move(CALENDAR[1].open, D(100))
    world.settle()
    assert world.position == 5, "the last bar of a day is traded at the next open"


# ------------------------------------------------------------------ limits


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"max_position_qty": D(4)}, "max_position"),
        ({"max_order_qty": D(4)}, "max_order_qty"),
        ({"max_order_notional": D(100)}, "max_order_notional"),
    ],
)
def test_limits_block_the_order(world: World, changes: dict[str, Decimal], reason: str) -> None:
    world.strategy.targets = [D(5)]
    world.limits(**changes)
    assert world.play(0).status in ("blocked", "idle")
    row = world.journal.rows("SELECT * FROM decisions")[0]
    assert (row["state"], row["reason"]) == ("blocked", reason)
    assert world.broker.submissions == []
    world.settle()
    assert world.broker.submissions == []


def test_daily_loss_allows_only_smaller_positions_until_tomorrow(world: World) -> None:
    world.strategy.targets = [D(50), D(80), D(20), D(-20), D(50)]
    world.play(0)
    world.broker.move(world.broker.now + timedelta(minutes=1), world.broker.price - 21)
    world.step()
    assert world.events().count("daily_loss_limit") == 1
    world.play(1)  # the price, and with it the equity, is back
    assert world.position == 50, "an increase is blocked although the loss has recovered"
    world.restart()
    world.play(2)
    assert world.position == 20, "a reduction is allowed"
    world.play(3)
    assert world.position == 0, "a reversal stops at flat"
    world.broker.move(CALENDAR[1].open + timedelta(minutes=30, seconds=5), BARS[13].close)
    world.settle()
    assert world.position == 50, "a new day starts again"


def test_overnight_loss_counts(world: World) -> None:
    world.strategy.targets = [D(50), D(60)]
    world.play(0)
    world.broker.move(CALENDAR[1].open, world.broker.price - 30)
    world.settle()
    assert "daily_loss_limit" in world.events()
    assert world.position == 50


def test_blocked_account_sends_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.strategy.targets = [D(5)]
    monkeypatch.setattr(world.broker, "account", lambda: Account(D(1000), D(1000), True))
    world.at_bar(0)
    assert world.step().detail == "account_blocked"


# ------------------------------------------------------------------ kill switch


def test_kill_switch_cancels_own_orders_only_and_stays_on(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.broker.submit(OrderRequest("manual", "OTHER", Side.BUY, D(1)))
    world.config.kill_file.touch()
    assert world.step().status == "kill_switch"
    assert world.step().status == "killed"
    assert world.statuses() == [OrderStatus.CANCELED]
    assert world.broker.orders["manual"].status is OrderStatus.WORKING
    world.restart()
    world.at_bar(1)
    assert world.step().status == "killed"
    world.config.kill_file.unlink()
    world.broker.auto_fill = True
    world.settle()
    assert world.position == 5


def test_kill_switch_works_with_a_position_mismatch(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.broker.external_trade(SYMBOL, D(1))
    world.config.kill_file.touch()
    world.settle()
    assert world.statuses() == [OrderStatus.CANCELED]


# ------------------------------------------------------------------ order life


def test_partial_fills_are_recorded_one_by_one(world: World) -> None:
    world.strategy.targets = [D(10)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    cid = world.broker.submissions[0]
    for qty, price in ((D(3), D(100)), (D(4), D(101)), (D(3), D(99))):
        world.broker.fill(cid, qty, price)
        world.step()
        world.check_invariants()
    fills = world.journal.rows("SELECT qty, price FROM fills")
    assert [(D(r["qty"]), D(r["price"])) for r in fills] == [(3, 100), (4, 101), (3, 99)]
    assert world.statuses() == [OrderStatus.FILLED]
    assert len(world.broker.submissions) == 1


def test_new_bar_replaces_a_partly_filled_order(world: World) -> None:
    world.strategy.targets = [D(10), D(10)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.broker.fill(world.broker.submissions[0], D(4))
    world.at_bar(1)
    assert world.step().status == "replacing_order"
    world.step()
    assert world.statuses() == [OrderStatus.CANCELED, OrderStatus.WORKING]
    assert list(world.broker.orders.values())[1].qty == 6


def test_rejected_order_is_not_sent_again_for_the_same_bar(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.fault = "reject"
    world.play(0)
    for _ in range(3):
        world.step()
    assert len(world.broker.submissions) == 1
    assert world.statuses() == [OrderStatus.REJECTED]
    world.play(1)
    assert world.position == 5


def test_broker_outage_sends_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_: object) -> None:
        raise BrokerUnavailable("HTTP 500")

    world.strategy.targets = [D(5)]
    world.at_bar(0)
    for name in ("clock", "account", "position", "open_orders"):
        with monkeypatch.context() as patch:
            patch.setattr(world.broker, name, down)
            assert world.step().status == "broker_unavailable", name
    assert world.broker.submissions == []
    world.settle()
    assert world.position == 5


# ------------------------------------------------------------------ account changed by others


def test_foreign_position_blocks_until_accepted(world: World) -> None:
    world.strategy.targets = [D(5), D(6)]
    world.play(0)
    world.broker.external_trade(SYMBOL, D(-2))
    world.at_bar(1)
    assert world.step().status == "position_mismatch"
    assert len(world.broker.submissions) == 1
    world.journal.adjust_position(D(-2), "sold by hand", world.broker.now)
    world.settle()
    assert world.position == 6


def test_foreign_open_order_blocks(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.broker.submit(OrderRequest("manual", SYMBOL, Side.BUY, D(1)))
    world.at_bar(0)
    assert world.step().status == "foreign_order"
    assert world.broker.submissions == ["manual"]


def test_broker_order_that_differs_from_the_intent_stops_the_runner(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    cid = world.broker.submissions[0]
    world.broker.orders[cid] = replace(world.broker.orders[cid], qty=D(50))
    with pytest.raises(JournalError, match="differs from the intent"):
        world.step()


def test_state_file_of_another_run_is_refused(world: World, tmp_path: Path) -> None:
    world.config = replace(world.config, strategy_id="other")
    with pytest.raises(JournalError, match="strategy"):
        world.restart()


def test_two_runners_cannot_share_a_state_file(world: World) -> None:
    with pytest.raises(JournalError, match="in use"):
        world.start()
