"""A public textbook example, here to have something to run. It has no claimed edge."""

from __future__ import annotations

from decimal import Decimal

from honest_bt import Bars


class SmaCross:
    """Long when the fast average is above the slow one, otherwise short (or flat)."""

    def __init__(self, fast: int = 10, slow: int = 30, qty: int = 1, short: bool = False) -> None:
        if not 0 < fast < slow:
            raise ValueError("need 0 < fast < slow")
        self.fast, self.slow, self.qty, self.short = fast, slow, Decimal(qty), short

    def on_bar(self, history: Bars) -> Decimal:
        if len(history) < self.slow:
            return Decimal(0)
        fast = sum(history.closes(self.fast)) / self.fast
        slow = sum(history.closes(self.slow)) / self.slow
        if fast > slow:
            return self.qty
        return -self.qty if self.short else Decimal(0)
