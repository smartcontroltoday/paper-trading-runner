"""Limits. Pure functions: every input is an argument, so every rule is easy to test."""

from __future__ import annotations

from dataclasses import dataclass, fields
from decimal import Decimal


@dataclass(frozen=True)
class Limits:
    max_position_qty: Decimal
    max_order_qty: Decimal
    max_order_notional: Decimal
    max_daily_loss: Decimal  # account currency, measured on the equity of the whole account
    allow_short: bool = False

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name == "allow_short":
                if not isinstance(value, bool):
                    raise ValueError("allow_short must be true or false")
            elif not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
                raise ValueError(f"{field.name} must be a number > 0")


def daily_loss(equity: Decimal, last_equity: Decimal, first_today: Decimal) -> Decimal:
    """Loss since the previous close or since the first reading today, whichever is larger."""
    return max(last_equity, first_today) - equity


def violations(
    limits: Limits,
    *,
    position: Decimal,
    signed_qty: Decimal,
    price: Decimal,
    loss_limit_hit: bool,
    killed: bool,
    trading_blocked: bool,
) -> list[str]:
    """Reasons to refuse an order; an empty list means it may be sent."""
    after = position + signed_qty
    reduces = position * after >= 0 and abs(after) < abs(position)
    checks = {
        "kill_switch": killed,
        "account_blocked": trading_blocked,
        "max_order_qty": abs(signed_qty) > limits.max_order_qty,
        "max_order_notional": abs(signed_qty) * price > limits.max_order_notional,
        # An order that makes the position smaller is always allowed by these three.
        "max_position": abs(after) > limits.max_position_qty and not reduces,
        "short_not_allowed": after < 0 and not limits.allow_short and not reduces,
        "daily_loss": loss_limit_hit and not reduces,
    }
    return [name for name, violated in checks.items() if violated]
