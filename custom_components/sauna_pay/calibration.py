"""Match the price model to the consumption that was actually measured.

Pure Python, no Home Assistant imports, so it can be tested on its own.

The price model says that a heater draws ``power_kw * load(T)`` kW at target
temperature ``T``, where the load goes linearly from ``min_load`` (lowest
temperature) to 1 (highest temperature). Every finished session that has a
measured consumption is one sample: ``kwh`` over ``minutes`` gives an average
power. From the samples this module suggests a new ``power_kw`` and
``min_load`` so the model follows the measurements.

Minutes are the *billed* minutes (every started minute counts), because that is
what the price model is charged per.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import math
from typing import Any

# Sessions shorter than this say little about the average power (heating up, rounding).
MIN_SAMPLE_MINUTES = 5
# Fit a line through temperature and power only with at least this many sessions ...
MIN_REGRESSION_SAMPLES = 3
# ... that cover at least this many degrees.
MIN_TEMPERATURE_SPREAD = 5.0

# The suggested "share of full power at the lowest temperature".
MIN_LOAD_FLOOR = 0.05
MIN_LOAD_CEIL = 1.0
# The options form takes the power in steps of 0.1 kW between 0.1 and 50 kW.
POWER_STEP_KW = 0.1
POWER_MIN_KW = 0.1
POWER_MAX_KW = 50.0

METHOD_REGRESSION = "regression"
METHOD_SCALE = "scale"
METHOD_NONE = "none"

NO_SAMPLES_MESSAGE = (
    "Der er ingen sessioner med målt forbrug (mindst 5 minutter). "
    "Vælg en forbrugssensor (kWh eller W) for enheden under "
    "Settings → Devices & services → Sauna Pay → Configure, og kør derefter en session."
)


@dataclass(frozen=True)
class Sample:
    """One finished session with a measured consumption."""

    minutes: float
    temperature: float | None
    kwh: float

    @property
    def kw(self) -> float:
        """Average power over the session."""
        return self.kwh / (self.minutes / 60)


@dataclass(frozen=True)
class Calibration:
    """What the measurements suggest, next to what is set today."""

    method: str  # "regression", "scale" or "none"
    samples_used: int
    current_power_kw: float
    current_min_load: float  # 0-1
    suggested_power_kw: float
    suggested_min_load: float  # 0-1
    message: str  # short Danish explanation

    @property
    def current_min_load_percent(self) -> int:
        return _percent(self.current_min_load)

    @property
    def suggested_min_load_percent(self) -> int:
        return _percent(self.suggested_min_load)

    @property
    def changed(self) -> bool:
        """True when applying the suggestion would change a stored setting."""
        return (
            round(self.suggested_power_kw, 3) != round(self.current_power_kw, 3)
            or self.suggested_min_load_percent != self.current_min_load_percent
        )


def samples_from_history(rows: Iterable[Mapping[str, Any]], unit: str) -> list[Sample]:
    """The history rows of `unit` that are good enough to calibrate on."""
    samples: list[Sample] = []
    for row in rows:
        if row.get("unit") != unit:
            continue
        try:
            kwh = float(row["kwh_used"])
            minutes = float(row["minutes_used"])
            temperature = row.get("temperature")
            temperature = None if temperature is None else float(temperature)
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(kwh) and math.isfinite(minutes)):
            continue
        if temperature is not None and not math.isfinite(temperature):
            temperature = None
        # A meter that did not move (0 kWh) tells us nothing, not that the heater was idle.
        if minutes < MIN_SAMPLE_MINUTES or kwh <= 0:
            continue
        samples.append(Sample(minutes=minutes, temperature=temperature, kwh=kwh))
    return samples


def load_at(min_load: float, temperature: float | None, low: float | None, high: float | None) -> float:
    """Share of full power at `temperature` (same rule as the price model)."""
    if temperature is None or low is None or high is None or high <= low:
        return 1.0
    share = (min(max(temperature, low), high) - low) / (high - low)
    return min_load + (1.0 - min_load) * share


def calibrate(
    samples: Iterable[Sample],
    power_kw: float,
    min_load: float,
    t_min: float | None,
    t_max: float | None,
) -> Calibration:
    """Suggest `power_kw` and `min_load` (0-1) from the samples.

    `t_min` and `t_max` are the lowest and highest target temperature of the
    heater (None when it has no temperature control).
    """
    current_power = float(power_kw)
    current_load = float(min_load)
    items = [s for s in samples if s.minutes > 0]
    if not items:
        return Calibration(
            METHOD_NONE,
            0,
            current_power,
            current_load,
            current_power,
            current_load,
            NO_SAMPLES_MESSAGE,
        )

    why_not = ""
    if t_min is None or t_max is None or t_max <= t_min:
        why_not = "Enheden har ingen temperaturstyring, så procenten ved laveste temperatur er ikke ændret."
    else:
        with_temp = [s for s in items if s.temperature is not None]
        if len(with_temp) < MIN_REGRESSION_SAMPLES:
            why_not = (
                f"Der skal mindst {MIN_REGRESSION_SAMPLES} sessioner med temperatur til, "
                "før procenten ved laveste temperatur kan tilpasses."
            )
        elif (
            max(s.temperature for s in with_temp) - min(s.temperature for s in with_temp)
            < MIN_TEMPERATURE_SPREAD
        ):
            why_not = (
                f"Temperaturerne ligger for tæt (under {_dk(MIN_TEMPERATURE_SPREAD, 0)} grader fra hinanden) "
                "til at tilpasse procenten ved laveste temperatur."
            )
        else:
            fit = _fit_line(with_temp, t_min, t_max)
            if fit is not None:
                return _regression_result(with_temp, fit, current_power, current_load, t_min, t_max)
            why_not = (
                "Målingerne gav ikke en brugbar fuld effekt over nul, "
                "så procenten ved laveste temperatur er ikke ændret."
            )
    return _scale_result(items, current_power, current_load, t_min, t_max, why_not)


# --------------------------------------------------------------------------- internals


def _fit_line(samples: list[Sample], t_min: float, t_max: float) -> tuple[float, float] | None:
    """Weighted least squares of kW = a + b * (T - t_min); returns (a, full power) or None."""
    weight = sum(s.minutes for s in samples)
    xs = [s.temperature - t_min for s in samples]
    ys = [s.kw for s in samples]
    ws = [s.minutes for s in samples]
    x_mean = sum(w * x for w, x in zip(ws, xs)) / weight
    y_mean = sum(w * y for w, y in zip(ws, ys)) / weight
    sxx = sum(w * (x - x_mean) ** 2 for w, x in zip(ws, xs))
    if sxx <= 0:
        return None
    sxy = sum(w * (x - x_mean) * (y - y_mean) for w, x, y in zip(ws, xs, ys))
    slope = sxy / sxx
    intercept = y_mean - slope * x_mean
    full = intercept + slope * (t_max - t_min)
    if not math.isfinite(full) or full <= 0:
        return None
    return intercept, full


def _regression_result(
    samples: list[Sample],
    fit: tuple[float, float],
    current_power: float,
    current_load: float,
    t_min: float,
    t_max: float,
) -> Calibration:
    intercept, full = fit
    raw_load = intercept / full
    power = _round_power(full)
    load = _round_load(raw_load)
    temperatures = [s.temperature for s in samples]
    message = (
        f"Ud fra {len(samples)} målte sessioner ({_dk(min(temperatures), 0)}–{_dk(max(temperatures), 0)} °C) "
        f"er den fulde effekt beregnet til {_dk(power, 1)} kW, og forbruget ved laveste temperatur "
        f"({_dk(t_min, 0)} °C) til {_percent(load)} % af den."
    )
    if raw_load < MIN_LOAD_FLOOR:
        message += f" Procenten er sat til mindst {_percent(MIN_LOAD_FLOOR)} %."
    elif raw_load > MIN_LOAD_CEIL:
        message += (
            " Målingerne viser ikke højere forbrug ved højere temperatur, "
            f"så procenten er sat til {_percent(MIN_LOAD_CEIL)} %."
        )
    return _finish(METHOD_REGRESSION, len(samples), current_power, current_load, power, load, message)


def _scale_result(
    samples: list[Sample],
    current_power: float,
    current_load: float,
    t_min: float | None,
    t_max: float | None,
    why_not: str,
) -> Calibration:
    """Keep `min_load` and scale the power to the weighted mean of kW / load(T)."""
    weight = sum(s.minutes for s in samples)
    total = 0.0
    for s in samples:
        load = max(load_at(current_load, s.temperature, t_min, t_max), 0.01)
        total += s.minutes * (s.kw / load)
    power = _round_power(total / weight)
    message = (
        f"Ud fra {len(samples)} målte sessioner er den fulde effekt skaleret fra "
        f"{_dk(current_power, 1)} til {_dk(power, 1)} kW. "
        f"Procenten ved laveste temperatur er uændret ({_percent(current_load)} %)."
    )
    if why_not:
        message += " " + why_not
    return _finish(METHOD_SCALE, len(samples), current_power, current_load, power, current_load, message)


def _finish(
    method: str,
    used: int,
    current_power: float,
    current_load: float,
    power: float,
    load: float,
    message: str,
) -> Calibration:
    result = Calibration(method, used, current_power, current_load, power, load, message)
    if not result.changed:
        result = Calibration(
            method,
            used,
            current_power,
            current_load,
            power,
            load,
            message + " Det nuværende stemmer allerede med målingerne.",
        )
    return result


def _round_power(value: float) -> float:
    """Whole steps of 0.1 kW inside the range the options form accepts."""
    steps = math.floor(value / POWER_STEP_KW + 0.5)
    return round(min(POWER_MAX_KW, max(POWER_MIN_KW, steps * POWER_STEP_KW)), 1)


def _round_load(value: float) -> float:
    """Whole percent between the floor and 100 %, as a share (0-1)."""
    percent = math.floor(value * 100 + 0.5)
    return min(MIN_LOAD_CEIL, max(MIN_LOAD_FLOOR, percent / 100))


def _percent(share: float) -> int:
    return int(math.floor(share * 100 + 0.5))


def _dk(value: float, decimals: int) -> str:
    """Number with a decimal comma."""
    return f"{value:.{decimals}f}".replace(".", ",")


__all__ = [
    "Calibration",
    "Sample",
    "calibrate",
    "load_at",
    "samples_from_history",
]
