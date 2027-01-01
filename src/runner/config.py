"""Run settings from a TOML file. Unknown and missing keys are errors."""

from __future__ import annotations

import importlib
import json
import tomllib
from dataclasses import dataclass, field, fields
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from honest_bt import Strategy

from runner.engine import EngineConfig
from runner.feed import Timeframe
from runner.risk import Limits


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class RunConfig:
    symbol: str
    timeframe: str
    strategy: str  # "module:name"
    state: Path
    limits: Limits
    params: dict[str, Any] = field(default_factory=dict)
    history_bars: int = 200
    feed: str = "iex"
    poll_seconds: int = 5
    max_data_delay_seconds: int = 120
    lookup_grace_seconds: int = 30

    @property
    def kill_file(self) -> Path:
        return Path(f"{self.state}.kill")

    def load_strategy(self) -> Strategy:
        module, _, name = self.strategy.partition(":")
        try:
            return cast(Strategy, getattr(importlib.import_module(module), name)(**self.params))
        except (ImportError, AttributeError, TypeError, ValueError) as error:
            raise ConfigError(f"cannot load strategy {self.strategy!r}: {error}") from error

    def engine(self) -> EngineConfig:
        params = json.dumps(self.params, sort_keys=True, default=str)
        return EngineConfig(
            symbol=self.symbol,
            strategy_id=f"{self.strategy} {params}",
            timeframe=self.timeframe,
            limits=self.limits,
            kill_file=self.kill_file,
            max_data_delay=timedelta(seconds=self.max_data_delay_seconds),
            lookup_grace=timedelta(seconds=self.lookup_grace_seconds),
        )


def load(path: Path) -> RunConfig:
    try:
        raw = tomllib.loads(path.read_text(), parse_float=Decimal)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read {path}: {error}") from error
    try:
        known = {f.name for f in fields(RunConfig)}
        if unknown := set(raw) - known:
            raise ConfigError(f"unknown settings: {', '.join(sorted(unknown))}")
        limits: dict[str, Any] = {
            k: Decimal(v) if type(v) is int else v for k, v in raw.pop("limits").items()
        }
        for name in ("history_bars", "poll_seconds", "lookup_grace_seconds"):
            if name in raw and (type(raw[name]) is not int or raw[name] < 1):
                raise ConfigError(f"{name} must be a whole number >= 1")
        if raw.get("feed", "iex") not in ("iex", "sip"):
            raise ConfigError("feed must be iex or sip")
        Timeframe.parse(raw["timeframe"])
        return RunConfig(limits=Limits(**limits), state=Path(raw.pop("state")), **raw)
    except KeyError as error:
        raise ConfigError(f"missing setting {error}") from error
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from error
