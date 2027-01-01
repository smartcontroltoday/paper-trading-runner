"""One step: orders, positions, data, signal, risk, order.

There is no separate recovery code. Every step first asks the broker about each order that is
not final and compares positions, so a restart is just the next step.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from honest_bt import Bars, Strategy, Target

from runner.broker import (
    EXCHANGE_TZ,
    Account,
    Broker,
    BrokerUnavailable,
    OrderRequest,
    OrderStatus,
    Side,
    SubmitRejected,
    SubmitUncertain,
)
from runner.feed import Feed, FeedError
from runner.journal import Decision, Journal, JournalOrder
from runner.risk import Limits, daily_loss, violations


class StrategyError(Exception):
    """The strategy returned something this runner must not guess about."""


@dataclass(frozen=True)
class Outcome:
    status: str
    detail: str = ""


@dataclass(frozen=True)
class EngineConfig:
    symbol: str
    strategy_id: str  # name and parameters
    timeframe: str
    limits: Limits
    kill_file: Path  # the kill switch is on while this file exists
    max_data_delay: timedelta = timedelta(minutes=2)
    lookup_grace: timedelta = timedelta(seconds=30)
    qty_step: Decimal = Decimal(1)


def read_target(value: object, qty_step: Decimal) -> Decimal:
    """Accept a plain target position; refuse everything else instead of ignoring it."""
    if not isinstance(value, Decimal):
        raise StrategyError(f"on_bar must return a Decimal, got {type(value).__name__}")
    if isinstance(value, Target):
        prices = [
            name
            for name in ("limit", "stop", "stop_loss", "take_profit")
            if getattr(value, name) is not None
        ]
        if prices:
            raise StrategyError(
                f"this runner sends market orders only; Target has {', '.join(prices)}"
            )
    if not value.is_finite() or value % qty_step:
        raise StrategyError(f"target {value} is not a multiple of {qty_step}")
    return Decimal(value)


class Engine:
    def __init__(
        self,
        broker: Broker,
        feed: Feed,
        strategy: Strategy,
        journal: Journal,
        config: EngineConfig,
    ) -> None:
        self.broker, self.feed, self.strategy = broker, feed, strategy
        self.journal, self.config = journal, config
        text = f"{config.symbol}|{config.timeframe}|{config.strategy_id}"
        self._run_id = hashlib.sha256(text.encode()).hexdigest()[:8]

    def start(self) -> None:
        """Prove the account is paper and that the state file belongs to this run."""
        fingerprint = self.broker.verify_paper()
        identity = {
            "account": fingerprint,
            "symbol": self.config.symbol,
            "timeframe": self.config.timeframe,
            "strategy": self.config.strategy_id,
        }
        self.journal.bind(identity, self.broker.clock().now)

    def killed(self) -> bool:
        return self.config.kill_file.exists()

    def step(self) -> Outcome:
        """Do everything that can be done now. Sends at most one order."""
        now: datetime | None = None
        try:
            clock = self.broker.clock()
            now = clock.now
            outcome = self._step(now, clock.is_open)
        except BrokerUnavailable as error:
            outcome = Outcome("broker_unavailable", str(error))
        except FeedError as error:
            outcome = Outcome("bad_data", str(error))
        except StrategyError as error:
            assert now is not None
            self.journal.note(now, "strategy_error", str(error))
            raise
        if now is not None:
            self.journal.note(now, outcome.status, outcome.detail)
        return outcome

    def _step(self, now: datetime, is_open: bool) -> Outcome:
        in_doubt = self.sync_orders(now)
        if self.killed():
            working = self.journal.working_orders()
            for order in working:
                self._cancel(order)
            if working or in_doubt:
                return Outcome("kill_switch", "cancelling own orders")
            return Outcome("killed", "kill switch is on, no own orders left")
        if in_doubt:
            return Outcome("order_in_doubt", "waiting for the broker to find the order or not")
        if problem := self.compare_with_broker(now):
            return problem

        account = self.broker.account()
        day = now.astimezone(EXCHANGE_TZ).date()
        first_today = self.journal.record_equity(now, day, account.equity)
        loss = daily_loss(account.equity, account.last_equity, first_today)
        if loss >= self.config.limits.max_daily_loss and not self.journal.loss_limit_hit(day):
            self.journal.hit_loss_limit(day, loss, now)
        if not is_open:
            return Outcome("market_closed")

        snapshot = self.feed.snapshot(now)
        if not snapshot.is_fresh(now, self.config.max_data_delay):
            due = snapshot.next_close.isoformat()
            return Outcome("stale_data", f"no bar since the one due at {due}")
        return self._decide(snapshot.bars, now, account)

    def _decide(self, bars: Bars, now: datetime, account: Account) -> Outcome:
        bar = bars[-1]
        if bar.symbol != self.config.symbol:
            raise FeedError(f"bars are for {bar.symbol}")
        last = self.journal.last_decision()
        if last is not None and bar.ts < last.bar_ts:
            raise FeedError("the newest bar is older than the last decision")
        if last is not None and bar.ts > last.bar_ts:
            times = bars.timestamps()
            if last.bar_ts in times:
                following = bars[times.index(last.bar_ts) + 1]
                self.journal.record_next_open(last.bar_ts, following.open)
        if last is None or last.bar_ts != bar.ts:
            # As in the backtester, an order works for one bar; a new bar replaces it.
            if working := self.journal.working_orders():
                for order in working:
                    self._cancel(order)
                return Outcome("replacing_order", "cancelling the order of the previous bar")
            try:
                answer = self.strategy.on_bar(bars)
            except Exception as error:
                raise StrategyError(f"on_bar failed: {error!r}") from error
            target = read_target(answer, self.config.qty_step)
            last = self.journal.add_decision(bar.ts, target, bar.close, now)
        return self._work(last, now, account)

    def _work(self, decision: Decision, now: datetime, account: Account) -> Outcome:
        """Send the next order that the decision needs, if any."""
        if decision.state != "open":
            return Outcome("idle")
        if self.journal.working_orders():
            return Outcome("order_working")
        position = self.journal.position()
        delta = decision.target - position
        orders = self.journal.orders_for(decision.bar_ts)
        # A reversal takes two orders: close, then open. Any other second order would be a resend.
        second_leg = len(orders) == 1 and position == 0 and orders[0].status is OrderStatus.FILLED
        if not delta or (orders and not second_leg):
            self.journal.close_decision(decision.bar_ts, now)
            return Outcome("idle")
        if position * decision.target < 0:
            delta = -position

        reasons = violations(
            self.config.limits,
            position=position,
            signed_qty=delta,
            price=decision.ref_price,
            loss_limit_hit=self.journal.loss_limit_hit(now.astimezone(EXCHANGE_TZ).date()),
            killed=self.killed(),
            trading_blocked=account.trading_blocked,
        )
        if reasons:
            self.journal.close_decision(decision.bar_ts, now, blocked_by=", ".join(reasons))
            return Outcome("blocked", ", ".join(reasons))
        leg = len(orders) + 1
        request = OrderRequest(
            self.client_order_id(decision.bar_ts, leg),
            self.config.symbol,
            Side.BUY if delta > 0 else Side.SELL,
            abs(delta),
        )
        return self.send(request, decision.bar_ts, leg, decision.ref_price, now)

    def client_order_id(self, bar_ts: datetime, leg: int) -> str:
        """The same run, bar and leg always give the same id, even with a lost state file."""
        return f"ptr-{self._run_id}-{bar_ts:%Y%m%dT%H%MZ}-{leg}"

    def send(
        self, request: OrderRequest, bar_ts: datetime, leg: int, expected: Decimal, now: datetime
    ) -> Outcome:
        """Write the intent to disk, then send exactly once."""
        cid = request.client_order_id
        self.journal.add_order(request, bar_ts, leg, expected, now)
        try:
            report = self.broker.submit(request)
        except SubmitRejected as error:
            self.journal.mark_order(cid, OrderStatus.REJECTED, now, str(error))
            return Outcome("order_rejected", str(error))
        except SubmitUncertain as error:
            self.journal.mark_order(cid, OrderStatus.UNKNOWN, now, str(error))
            return Outcome("order_in_doubt", str(error))
        self.journal.apply(report, now)
        return Outcome("order_sent", f"{request.side} {request.qty} {request.symbol}")

    def sync_orders(self, now: datetime) -> bool:
        """Copy the broker's view of our orders. True while any order is still in doubt."""
        in_doubt = False
        for order in self.journal.orders_to_check(now):
            report = self.broker.find(order.client_order_id)
            if report is not None:
                self.journal.apply(report, now)
                if order.status is OrderStatus.NOT_FOUND and report.status is OrderStatus.WORKING:
                    self.broker.cancel(report)  # arrived after we had given it up
            elif order.status is OrderStatus.WORKING:
                raise BrokerUnavailable(f"order {order.client_order_id} vanished at the broker")
            elif order.status is not OrderStatus.NOT_FOUND:
                if now - order.created_at >= self.config.lookup_grace:
                    self.journal.mark_order(
                        order.client_order_id, OrderStatus.NOT_FOUND, now, "no such order"
                    )
                else:
                    in_doubt = True
        return in_doubt

    def compare_with_broker(self, now: datetime) -> Outcome | None:
        """Refuse to trade next to orders or positions that the journal cannot explain."""
        symbol = self.config.symbol
        for attempt in (1, 2):
            foreign = [
                o.client_order_id
                for o in self.broker.open_orders(symbol)
                if self.journal.order(o.client_order_id) is None
            ]
            if foreign:
                return Outcome("foreign_order", f"open orders not from this run: {foreign}")
            actual, expected = self.broker.position(symbol), self.journal.position()
            if actual == expected:
                return None
            if attempt == 1:
                self.sync_orders(now)  # a fill may have arrived between the two readings
        return Outcome("position_mismatch", f"broker has {actual}, the journal explains {expected}")

    def _cancel(self, order: JournalOrder) -> None:
        report = self.broker.find(order.client_order_id)
        if report is not None and report.status is OrderStatus.WORKING:
            self.broker.cancel(report)
