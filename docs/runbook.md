# Runbook

`CFG` is your configuration file, for example `configs/spy-30min.toml`.

## Before the first run

1. Create a paper account and its API keys at Alpaca. Put the keys in `.env` (see `.env.example`).
2. `uv run --env-file .env paper-runner check` must say "paper account verified".
3. Copy the example configuration. Set the symbol, the strategy and limits you would accept.
   Your own strategy is any class with `on_bar(history) -> Decimal` in an importable module:
   `PYTHONPATH=. uv run ...` makes modules in the current directory importable.
4. Use a paper account of its own if you can. A position in the same symbol that the runner did not
   open blocks it, and the daily loss limit looks at the whole account.

## Start, watch, stop

| Task | Command |
|---|---|
| Start | `uv run --env-file .env paper-runner run --config CFG` |
| Look | `uv run paper-runner status --config CFG` |
| Report | `uv run paper-runner report --config CFG --period daily --date 2026-03-02` |
| Stop | Ctrl-C or SIGTERM. The current step is finished. Orders and positions stay. |
| Emergency stop | `uv run paper-runner kill --config CFG`, or create the file `<state>.kill` |
| After an emergency | `uv run paper-runner resume --config CFG`, then start again |

Restarting is always safe, also after a crash or `kill -9`. Nothing needs to be cleaned up first.
The emergency stop cancels the runner's own orders if the runner is running; if it is not, start it
once with the switch on. It does not close the position. Close it on the Alpaca site if you want to.

Exit codes: 0 stopped normally, 2 refused or failed with an error message, 4 kill switch.

## Statuses

| Status | Meaning | What to do |
|---|---|---|
| `idle` | the decision for the current bar is done | nothing |
| `market_closed` | outside regular trading hours | nothing |
| `order_sent`, `order_working`, `replacing_order` | an order is on its way or being cancelled | nothing |
| `order_in_doubt` | the answer to an order was lost; it is being looked up | nothing; takes up to `lookup_grace_seconds` |
| `order_rejected` | the broker refused the order | read the reason; the next bar decides again |
| `blocked` | a limit refused the order | see `reason` in `status`; change limits only on purpose |
| `stale_data` | the next bar is overdue | check the feed; a thinly traded symbol on IEX has gaps |
| `bad_data` | bars missing, inconsistent or out of order | check the symbol and the feed |
| `broker_unavailable` | a request failed | wait; check the broker's status page if it lasts |
| `foreign_order` | an open order in this symbol is not ours | cancel it at the broker, or wait for it to finish |
| `position_mismatch` | the position is not what our fills explain | see below |
| `killed` | the kill switch is on | see above |

## Position mismatch

1. Stop the runner. Compare the positions and activities on the Alpaca site with `status`.
2. Usual causes: a trade by hand, another program on the account, a stock split, a deleted state file.
3. If the position at the broker is right and should be kept:
   `uv run --env-file .env paper-runner accept-position --config CFG --qty 5 --note "sold 3 by hand"`.
   `--qty` is the position at the broker now. The command refuses if it does not match.
4. Start the runner. It trades from the accepted position to the strategy's target at the next
   decision, so check first that this is what you want.

## Daily loss limit

The limit compares equity with the previous close or with the first reading of the day, whichever
is worse. Once hit, it holds until the next New York calendar day, also after a restart. Orders
that make the position smaller are still sent.

## The journal

The state file is SQLite. `events` and `fills` are append-only. To see what happened to an order:

```bash
sqlite3 -readonly state/spy-30min.sqlite "SELECT ts, kind, data FROM events ORDER BY id"
```

A state file belongs to one account, symbol, timeframe and strategy with its parameters. After
changing any of them, use a new `state` path. Start flat, or accept the existing position.
