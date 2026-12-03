"""Integrate a single, consistently scoped power series in watts and seconds."""

from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite
from sys import float_info


def _validate_number(value: object, *, nonnegative: bool = False) -> None:
    if (
        type(value) not in (int, float)
        or not isinstance(value, (int, float))
        or abs(value) > float_info.max
        or not isfinite(value)
        or (nonnegative and value < 0)
    ):
        raise ValueError("Invalid power-series measurement")


@dataclass(frozen=True)
class PowerSample:
    timestamp_seconds: float
    power_watts: float | None
    reset: bool = False

    def __post_init__(self) -> None:
        _validate_number(self.timestamp_seconds)
        if self.power_watts is not None:
            _validate_number(self.power_watts, nonnegative=True)
        if type(self.reset) is not bool:
            raise ValueError("Invalid power-series reset flag")


@dataclass(frozen=True)
class EnergyIntegration:
    energy_joules: float | None
    integrated_seconds: float
    interval_count: int
    gap_count: int
    reset_count: int
    timestamp_discontinuities: int
    missing_count: int
    sample_count: int


def integrate_power(samples: Iterable[PowerSample], *, max_gap_seconds: float) -> EnergyIntegration:
    """Integrate observed intervals by trapezoids without crossing missing samples or resets.

    The caller selects one source, power series, and scope. No server-wide
    interval is attributed to individual tasks by this function.
    """
    _validate_number(max_gap_seconds)
    if max_gap_seconds <= 0:
        raise ValueError("Maximum sample gap must be positive")

    total = duration = 0.0
    intervals = gaps = resets = discontinuities = missing = count = 0
    previous: PowerSample | None = None
    for sample in samples:
        if not isinstance(sample, PowerSample):
            raise ValueError("Invalid power-series sample")
        count += 1
        if sample.reset:
            resets += 1
            previous = None
        if sample.power_watts is None:
            missing += 1
            previous = None
            continue
        if previous is not None and previous.power_watts is not None:
            delta = sample.timestamp_seconds - previous.timestamp_seconds
            if not isfinite(delta):
                raise ValueError("Power-series interval overflow")
            if delta <= 0:
                discontinuities += 1
            elif delta > max_gap_seconds:
                gaps += 1
            else:
                total += (previous.power_watts / 2 + sample.power_watts / 2) * delta
                duration += delta
                if not isfinite(total) or not isfinite(duration):
                    raise ValueError("Power-series integration overflow")
                intervals += 1
        previous = sample

    return EnergyIntegration(
        energy_joules=total if intervals else None,
        integrated_seconds=duration,
        interval_count=intervals,
        gap_count=gaps,
        reset_count=resets,
        timestamp_discontinuities=discontinuities,
        missing_count=missing,
        sample_count=count,
    )
