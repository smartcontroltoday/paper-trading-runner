"""The process dies, or the answer is lost, at every possible point.

``Killer`` counts every call the engine makes to the broker and to the journal and stops the
process before or after call number n. Each of these calls is atomic, so together they are all
the places where a crash can leave a trace. A new step added to the engine is covered without
changing this file.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from harness import BARS, SYMBOL, D, World

from runner.broker import OrderStatus


class Crash(BaseException):
    """Not an ``Exception``: no handler in the engine may swallow it."""


class Killer:
    def __init__(self, at: int, after: bool, kill: Any) -> None:
        self.at, self.after, self.kill, self.calls = at, after, kill, 0

    def wrap(self, target: Any) -> Any:
        killer = self

        class Proxy:
            def __getattr__(self, name: str) -> Any:
                attribute = getattr(target, name)
                if not callable(attribute):
                    return attribute

                def call(*args: Any, **kwargs: Any) -> Any:
                    killer.calls += 1
                    mine = killer.calls == killer.at
                    if mine and not killer.after:
                        killer.kill()
                    result = attribute(*args, **kwargs)
                    if mine:
                        killer.kill()
                    return result

                return call

        return Proxy()


def trade(world: World) -> None:
    """The scenario under test: open 5, then reverse to -3 (two orders)."""
    for bar in (0, 1):
        world.play(bar)


def crash(*_: object) -> None:
    raise Crash


def count_calls(folder: Path) -> int:
    world = World(folder, [D(5), D(-3)])
    world.journal.close()
    killer = Killer(0, False, crash)
    world.start(killer.wrap)
    trade(world)
    world.journal.close()
    return killer.calls


def finish(world: World) -> None:
    """Restart, poll until settled, and then let two more bars pass."""
    world.step()
    world.broker.move(world.broker.now + timedelta(seconds=31), world.broker.price)
    world.settle()
    world.check_invariants()
    world.strategy.targets = [D(5), D(-3), D(-3), D(-3)]
    bar = next(i for i, b in enumerate(BARS) if b.ts + timedelta(hours=1) > world.broker.now)
    for number in range(bar, 4):
        world.play(number)
        world.check_invariants()
    assert world.position == -3
    assert not world.broker.open_orders()
    assert OrderStatus.INTENT not in world.statuses()
    assert OrderStatus.UNKNOWN not in world.statuses()


@pytest.mark.parametrize("after", [False, True], ids=["before", "after"])
def test_crash_at_every_call(tmp_path: Path, after: bool) -> None:
    (tmp_path / "count").mkdir()
    total = count_calls(tmp_path / "count")
    assert total > 50
    crashes = 0
    for at in range(1, total + 1):
        folder = tmp_path / str(at)
        folder.mkdir()
        world = World(folder, [D(5), D(-3)])
        world.journal.close()
        try:
            world.start(Killer(at, after, crash).wrap)
            trade(world)
        except Crash:
            crashes += 1
        world.restart()
        finish(world)
        world.journal.close()
    assert crashes == total


def test_killed_process(tmp_path: Path) -> None:
    """SIGKILL in a child process. The broker lives on in its file, as a real one would."""
    (tmp_path / "count").mkdir()
    total = count_calls(tmp_path / "count")
    survived_orders = set()
    for at in range(1, total + 1, 7):
        folder = tmp_path / str(at)
        folder.mkdir()
        child = subprocess.run(
            [sys.executable, __file__, str(folder), str(at)], capture_output=True, timeout=60
        )
        assert child.returncode == -signal.SIGKILL, child.stderr.decode()
        world = World(folder, [D(5), D(-3)])
        survived_orders.add(len(world.broker.submissions))
        finish(world)
        world.journal.close()
    assert survived_orders == {0, 1, 2, 3}, "the kills must cover every stage of the trade"


def test_crash_right_after_the_broker_accepted(world: World) -> None:
    """The most dangerous moment, spelled out: order live at the broker, journal says intent."""
    world.strategy.targets = [D(5)]
    world.at_bar(0)
    submit = world.broker.submit
    world.broker.submit = lambda order: (submit(order), crash())  # type: ignore[assignment]
    with pytest.raises(Crash):
        world.step()
    assert world.statuses() == [OrderStatus.INTENT]
    assert world.position == 5
    world.broker = world.load_broker()
    world.restart()
    world.settle()
    assert world.statuses() == [OrderStatus.FILLED]
    assert len(world.broker.submissions) == 1


def test_a_fill_and_its_order_are_written_together(world: World) -> None:
    """The tests above treat a journal call as atomic; here the second statement inside fails."""
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.broker.fill(world.broker.submissions[0], D(2))
    world.journal.db.execute(
        "CREATE TEMP TRIGGER fail BEFORE UPDATE ON orders BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="disk"):
        world.step()
    assert world.journal.position() == 0
    world.restart()
    world.step()
    assert world.journal.position() == 2


def test_restart_with_an_open_position_creates_no_duplicate_order(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    for bar in (0, 0, 1, 2):
        world.broker = world.load_broker()
        world.restart()
        world.play(bar)
    assert world.position == 5
    assert len(world.broker.submissions) == 1


def test_restart_with_a_working_order_creates_no_duplicate_order(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.broker.fill(world.broker.submissions[0], D(2))
    world.restart()
    for _ in range(5):
        assert world.step().status == "order_working"
    assert len(world.broker.submissions) == 1
    assert world.journal.position() == 2


def test_timeout_with_the_order_accepted(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.fault = "accepted_no_answer"
    world.at_bar(0)
    assert world.step().status == "order_in_doubt"
    assert world.statuses() == [OrderStatus.UNKNOWN]
    world.settle()
    assert world.statuses() == [OrderStatus.FILLED]
    assert len(world.broker.submissions) == 1


def test_timeout_with_the_order_not_accepted(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.fault = "lost"
    world.at_bar(0)
    world.step()
    for seconds in (10, 20, 34):
        world.at_bar(0, seconds)
        assert world.step().status == "order_in_doubt"
    world.at_bar(0, 35)
    world.settle()
    assert world.statuses() == [OrderStatus.NOT_FOUND]
    assert world.broker.submissions == [], "the same bar must not be tried again"
    world.play(1)
    assert world.position == 5, "the next bar decides afresh"


def test_order_that_arrives_after_it_was_given_up(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.broker.fault = "late"
    world.at_bar(0)
    world.step()
    world.at_bar(0, 60)
    world.step()
    assert world.statuses() == [OrderStatus.NOT_FOUND]
    world.broker.deliver_late()
    world.step()
    world.step()
    assert world.statuses() == [OrderStatus.CANCELED]
    world.broker.auto_fill = True
    world.play(1)
    assert world.position == 5


def test_late_order_that_was_already_filled_counts(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.fault = "late"
    world.at_bar(0)
    world.step()
    world.at_bar(0, 60)
    world.step()
    world.broker.deliver_late()
    world.play(1)
    assert world.position == 5
    assert len(world.broker.submissions) == 1


def test_position_changed_by_our_own_order_while_down(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.broker.auto_fill = False
    world.at_bar(0)
    world.step()
    world.journal.close()
    world.broker.fill(world.broker.submissions[0], D(5))
    world.start()
    assert world.settle().status == "idle"
    assert world.journal.position() == 5


def test_position_changed_by_somebody_else_while_down(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    world.journal.close()
    world.broker.external_trade(SYMBOL, D(-5))
    world.start()
    world.at_bar(1)
    outcome = world.step()
    assert outcome.status == "position_mismatch"
    assert outcome.detail == "broker has 0, the journal explains 5"
    assert len(world.broker.submissions) == 1


def test_lost_state_file_does_not_lead_to_orders(world: World) -> None:
    world.strategy.targets = [D(5)]
    world.play(0)
    world.journal.close()
    for path in world.folder.glob("state.sqlite*"):
        path.unlink()
    world.start()
    assert world.step().status == "position_mismatch"
    assert len(world.broker.submissions) == 1


if __name__ == "__main__":
    child_world = World(Path(sys.argv[1]), [D(5), D(-3)])
    child_world.journal.close()
    die = Killer(int(sys.argv[2]), True, lambda: os.kill(os.getpid(), signal.SIGKILL))
    child_world.start(die.wrap)
    trade(child_world)
