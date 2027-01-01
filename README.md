# paper-trading-runner

Runs a strategy written for [honest-backtester](vendor/README.md) on an Alpaca **paper** account,
with risk limits, orders that survive a crash, and a journal that explains every one of them.

**A short paper run proves that the plumbing works, not that the strategy has an edge.** The paper
broker simulates fills, the bundled strategy is a textbook example, and nothing here is a claim
about profit. Not financial advice.

## The problem

The step from a backtest to a broker adds failures a backtest does not have:

* A request times out. Was the order accepted? Sending it again may double the position.
* The process dies between "order sent" and "order recorded".
* The data feed freezes and the strategy keeps trading on an old price.
* Somebody closes the position by hand, and the program still believes it exists.
* One wrong URL or key turns a test into real trading.

This project is about those cases. It trades one symbol per process, with market orders.

## Quick start

Needs [uv](https://docs.astral.sh/uv/), and macOS or Linux. The demo needs no keys and no network:

```bash
uv run paper-runner demo
```

It plays one simulated week on synthetic random-walk bars with the real engine and journal and a
fake broker. The week includes a restart with an open position, an order whose answer is lost, a
frozen data feed and the kill switch. Part of the output:

```text
Wednesday 2026-03-04
  Wed 09:30:05  position     0  order_in_doubt timeout; the order was accepted
  -- the answer to an order was lost; restarting the runner here
  Wed 09:30:10  position  -100  idle
...
Checks
  ok    restart with an open position sent nothing
  ok    the order with the lost answer was found, not sent again
  ok    every order reached the broker once
  ok    journal and broker know the same orders
  ok    journal and broker agree on the position
  ok    stale data blocked trading
  ok    kill switch stopped the runner
```

Daily and weekly reports and trade lists are written to `out/demo/reports`. A report shows equity,
drawdown, orders, blocked signals, events, and for each fill the price the signal expected, the
open of the next bar (where the backtester would have filled) and the price actually paid:

```text
| Time (UTC) | Side | Qty | Signal price | Next open | Fill price | Slippage, bps |
|---|---|--:|--:|--:|--:|--:|
| 2026-03-02 14:30:05 | sell | 100 | 96.1887 | 96.1887 | 96.1787 | +1.04 |
```

The demo's fills are the bar open plus half of a fixed spread, so its slippage is constant by
construction and says nothing about a market.

### On an Alpaca paper account

```bash
cp .env.example .env                                   # then enter your PAPER keys
uv run --env-file .env paper-runner check              # verifies the account, reads only
uv run --env-file .env paper-runner run --config configs/spy-30min.toml
uv run paper-runner status --config configs/spy-30min.toml
uv run paper-runner report --config configs/spy-30min.toml --period weekly
uv run paper-runner kill   --config configs/spy-30min.toml
```

[docs/runbook.md](docs/runbook.md) explains each status and what to do about it.

## How it works

```mermaid
flowchart LR
    subgraph step [One step, repeated every few seconds]
        direction LR
        A[Look up every<br/>unfinished order] --> B[Compare<br/>position] --> C[Closed bars,<br/>fresh?] --> D[strategy.on_bar] --> E[Risk limits] --> F[Write intent] --> G[Send once]
    end
    A & B & G <--> P[(Broker:<br/>Alpaca paper<br/>or fake)]
    C <--> M[(Market data)]
    A & D & F & G --> J[(SQLite journal)]
    J --> R[Daily and<br/>weekly report]
```

Main decisions, with the reasons in [ARCHITECTURE.md](ARCHITECTURE.md):

* **At most one attempt per bar and leg.** The client order id is derived from the run, the bar and
  the leg, and is on disk before the order is sent. After a lost answer the runner asks the broker
  for that id. It never sends the order again, even if the broker does not have it.
* **No recovery mode.** Every step begins by reconciling with the broker, so a restart runs the same
  code as an ordinary step.
* **Blocks instead of guessing.** Stale data, an unexplained position or an unknown open order stop
  new orders until the cause is gone or the operator accepts it.
* **Paper only, checked several ways.** Exact endpoint URL, key prefix, login on the paper host,
  account number, and an HTTP session that has no route to any other host. There is no live mode.
* **Market orders only.** A `Target` with limit, stop, stop-loss or take-profit prices is refused
  with an error, because ignoring them would run a different strategy from the one that was tested.

## Development

```bash
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest
```

The tests are offline: they block network access and use the fake broker or a fake HTTP layer. The
crash tests stop the engine before and after every single call to the broker and the journal, and
repeat a sample of these with `SIGKILL` in a child process. `scripts/paper_smoke.py` is a separate,
opt-in check against a real paper account.

## Known limitations

* One symbol per process, and one runner per symbol and account.
* A lost order costs the signal of that bar. This is the price of never sending twice.
* Between two steps nothing watches the position. There are no stop orders at the broker, and the
  daily loss limit blocks new risk but does not close what is open.
* The daily loss is measured on the whole account, including trades from elsewhere.
* A strategy must compute its answer from the bars it is given. State kept inside the object is lost
  on restart, and bars that closed while the runner was down are not replayed.
* Fills are read from the order, not from individual executions. Several executions between two
  polls become one row with their average price.
* The free IEX feed covers one exchange: its bars differ from consolidated ones, and a thinly traded
  symbol can have missing bars, which the runner treats as stale data.
* Alpaca paper fills ignore market impact, queue position, regulatory fees and dividends
  ([their list](https://docs.alpaca.markets/us/docs/paper-trading)).
* The runner has been checked against the real paper API with one order that could not fill. It has not yet traded there through an open session.
* Interactive Brokers is not supported. It would be a second class behind the `Broker` protocol.

## License

MIT
