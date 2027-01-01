# Changelog

## 0.1.0 - 2027-01-01

First version.

* Engine with reconciliation in every step and at most one attempt per bar and leg.
* Alpaca paper adapter with a transport that can reach only the paper API and market data.
* Limits for position, order size, order value and daily loss; stale data check; kill switch.
* SQLite journal, daily and weekly reports, trades export in the shared format.
* Fake broker with a state file and faults; offline demo of one week.
