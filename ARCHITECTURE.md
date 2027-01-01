# Architecture

| Module | Job |
|---|---|
| `broker.py` | The `Broker` protocol, order types, and the errors that matter: *rejected* against *uncertain* |
| `fake.py` | Offline broker with faults; its state file outlives the runner process |
| `alpaca.py` | Alpaca paper account and market data, and the paper-only transport |
| `feed.py` | Which bars are closed, and when the next one is due |
| `engine.py` | One step of the loop |
| `risk.py` | Limits as pure functions |
| `journal.py` | SQLite state and audit trail |
| `report.py` | Reports, from the journal only |
| `cli.py`, `config.py`, `demo.py` | Commands, TOML settings, simulated week |

## Order safety

An order goes through these steps. Each journal write is one SQLite transaction
(`synchronous = FULL`), finished before the next step starts.

1. `decisions`: bar, target position, reference price.
2. Risk check.
3. `orders`: client order id, side, quantity, status `intent`.
4. HTTP request, once.
5. The broker's answer is merged into `orders` and `fills`.

| Process stops, or the answer is lost | What the next step finds | Result |
|---|---|---|
| before 1 | no decision | the strategy is asked again |
| between 1 and 3 | an open decision | the saved target is used, if the bar is still current |
| between 3 and 4 | an intent the broker does not know | looked up for 30 s, then `not_found`; not sent again |
| during or after 4 | an intent the broker knows | adopted, with its fills |
| after 5 | nothing unusual | continues |

The runner cannot tell "crashed just before sending" from "the request is still on its way", so both
get the same careful treatment. An order declared `not_found` is still looked up for a day. If it
appears after all, its fills are counted and an unfilled rest is cancelled.

**Why at-most-once.** The choice is between possibly missing an order and possibly sending two. A
missed order costs one signal and is visible in the journal. A duplicate changes the risk without
anybody deciding it. Alpaca documents the client order id as unique, so sending the same id again
might be safe, but the safety here does not depend on that.

**Derived ids.** `ptr-<hash of the run>-<bar>-<leg>` is the same on every attempt. The database
enforces one order per bar and leg, and one order in doubt at a time.

**Reversals** take two orders: close, then open. The second is sent only after the first is
completely filled. This way a partly failed reversal ends flat or smaller, never on the wrong side
by accident.

## Reconciliation

The expected position is the sum of journaled fills and of adjustments the operator accepted. It is
compared with the broker before every decision. If they differ, orders are read again once, because
a fill may have arrived between the two requests. If they still differ, the runner waits. It does
not trade the difference away: it cannot know whether a person sold on purpose. The operator
looks, and uses `accept-position`, which requires typing the quantity and a reason.

The same rule makes a lost state file safe: an unexplained position blocks trading.

## Time and data

* All decisions use the broker's clock, so the local clock does not matter.
* `feed.py` knows the trading calendar, including early closes. A bar is used only after its close.
  Following the shared contract, a daily bar carries the start of the New York day, so its `ts` says
  nothing about when it became known.
* Data is fresh until the *next* bar is overdue by `max_data_delay_seconds`. A weekend is therefore
  not stale, while a feed that freezes during the session is noticed within one bar.
* The last bar of a day is traded at the next open, as in the backtester.
* Only timeframes that line up with the 9:30 open are allowed. Alpaca aligns hourly bars to the
  clock hour, so an hourly bar at the open would mix in premarket trades.

## Paper only

1. The URL must equal the paper URL. It is compared as text, not parsed, and before keys are read.
2. The key id must start with `PK`. Alpaca calls this prefix a hint, so it is not enough alone.
3. The paper host must accept the login. Alpaca documents that live keys do not work there.
4. The account number must start with `PA`. This is observed, not documented. If Alpaca changes it,
   the runner refuses to start, which is the right way to be wrong.
5. `PaperSession` removes the default HTTPS adapter of `requests` and adds routes for two hosts
   only. A request to any other host fails inside the process, redirects are not followed, and
   `.netrc` and proxy variables are ignored.

## Why alpaca-py is not used as it comes

Version 0.45 repeats any request, including a POST, after HTTP 429 and 504. After a 504 the order
may already exist, so this is exactly the blind resend to avoid. It also sets no timeout and passes
quantities and prices through `float`. The adapter switches retries off, adds timeouts, and posts
decimal strings. Two private attributes (`_session`, `_retry`) are needed for that, so the version
is pinned to 0.45.x and tests cover the behaviour.

## Kill switch

A file next to the state file. It works when the database is locked or the runner hangs on a slow
request, and any tool can create it. It is checked before reconciliation problems are considered and
again in the risk check before sending. It cancels this runner's own orders and nothing else. It
does not close positions: selling in a situation nobody has understood yet should be a decision of
a person.

## Not built

Streaming order updates (polling is simpler, and reconciliation is needed anyway), protective orders
at the broker, several symbols, and Interactive Brokers.
