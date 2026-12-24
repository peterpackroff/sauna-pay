"""Tests for the consumption calibration (pure Python, no Home Assistant needed).

Run from the project folder:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

# Load the module by path: importing the package would pull in Home Assistant.
_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "sauna_pay" / "calibration.py"
_SPEC = importlib.util.spec_from_file_location("sauna_pay_calibration", _PATH)
cal = importlib.util.module_from_spec(_SPEC)
sys.modules["sauna_pay_calibration"] = cal
_SPEC.loader.exec_module(cal)

T_MIN, T_MAX = 40, 110


def model_sample(minutes, temperature, power_kw, min_load, t_min=T_MIN, t_max=T_MAX):
    """A session that consumed exactly what the price model predicts."""
    load = cal.load_at(min_load, temperature, t_min, t_max)
    return cal.Sample(minutes, temperature, power_kw * load * minutes / 60)


def row(unit="sauna", minutes=30, kwh=2.0, temperature=80, **extra):
    data = {"unit": unit, "minutes_used": minutes, "kwh_used": kwh, "temperature": temperature}
    data.update(extra)
    return data


class SamplesFromHistoryTests(unittest.TestCase):
    def test_keeps_only_usable_rows_of_the_unit(self):
        rows = [
            row(),  # usable
            row(unit="infrared"),  # other unit
            row(kwh=None),  # no measurement
            row(minutes=4),  # too short
            row(minutes=5),  # exactly the limit: usable
            row(kwh=0.0),  # meter did not move
            row(kwh=float("nan")),
            row(temperature=None),  # usable, without temperature
            {"unit": "sauna"},  # missing fields
        ]
        samples = cal.samples_from_history(rows, "sauna")
        self.assertEqual(len(samples), 3)
        self.assertEqual([s.minutes for s in samples], [30, 5, 30])
        self.assertIsNone(samples[2].temperature)

    def test_average_power(self):
        sample = cal.samples_from_history([row(minutes=30, kwh=4.0)], "sauna")[0]
        self.assertAlmostEqual(sample.kw, 8.0)

    def test_strings_are_converted(self):
        samples = cal.samples_from_history([row(minutes="20", kwh="1.5", temperature="70")], "sauna")
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].temperature, 70.0)


class NoSamplesTests(unittest.TestCase):
    def test_keeps_the_current_values_and_explains(self):
        result = cal.calibrate([], 8.0, 0.4, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_NONE)
        self.assertEqual(result.samples_used, 0)
        self.assertEqual(result.suggested_power_kw, 8.0)
        self.assertEqual(result.suggested_min_load, 0.4)
        self.assertFalse(result.changed)
        self.assertIn("Configure", result.message)
        self.assertIn("forbrugssensor", result.message)


class RegressionTests(unittest.TestCase):
    def test_recovers_the_exact_model(self):
        samples = [
            model_sample(20, 50, 8.0, 0.4),
            model_sample(45, 70, 8.0, 0.4),
            model_sample(30, 90, 8.0, 0.4),
            model_sample(60, 110, 8.0, 0.4),
        ]
        # Start from a wrong model so the suggestion has to move.
        result = cal.calibrate(samples, 6.0, 1.0, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertEqual(result.samples_used, 4)
        self.assertEqual(result.suggested_power_kw, 8.0)
        self.assertEqual(result.suggested_min_load, 0.4)
        self.assertEqual(result.suggested_min_load_percent, 40)
        self.assertTrue(result.changed)
        self.assertIn("8,0 kW", result.message)
        self.assertIn("40 %", result.message)

    def test_already_matching_model_is_reported_as_unchanged(self):
        samples = [model_sample(30, t, 8.0, 0.4) for t in (50, 80, 110)]
        result = cal.calibrate(samples, 8.0, 0.4, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertFalse(result.changed)
        self.assertIn("stemmer allerede", result.message)

    def test_exactly_three_samples_and_five_degrees_is_enough(self):
        samples = [model_sample(30, t, 5.0, 0.5) for t in (60, 62, 65)]
        result = cal.calibrate(samples, 5.0, 1.0, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)

    def test_samples_are_weighted_by_minutes(self):
        # Hand-computed weighted least squares on x = T - 40, y = kW.
        raw = [(10, 50, 4.0), (30, 70, 5.0), (60, 100, 8.0)]  # (minutes, T, kW)
        samples = [cal.Sample(m, t, kw * m / 60) for m, t, kw in raw]
        w = sum(m for m, _, _ in raw)
        xs = [t - T_MIN for _, t, _ in raw]
        ys = [kw for _, _, kw in raw]
        wx = sum(m * x for (m, _, _), x in zip(raw, xs)) / w
        wy = sum(m * y for (m, _, _), y in zip(raw, ys)) / w
        sxx = sum(m * (x - wx) ** 2 for (m, _, _), x in zip(raw, xs))
        sxy = sum(m * (x - wx) * (y - wy) for (m, _, _), x, y in zip(raw, xs, ys))
        b = sxy / sxx
        a = wy - b * wx
        full = a + b * (T_MAX - T_MIN)
        result = cal.calibrate(samples, 1.0, 1.0, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertEqual(result.suggested_power_kw, round(full, 1))
        self.assertEqual(result.suggested_min_load_percent, round(100 * a / full))
        # Unweighted fit would give something clearly different (guards the weighting).
        ux = sum(xs) / 3
        uy = sum(ys) / 3
        ub = sum((x - ux) * (y - uy) for x, y in zip(xs, ys)) / sum((x - ux) ** 2 for x in xs)
        ufull = (uy - ub * ux) + ub * (T_MAX - T_MIN)
        self.assertNotEqual(round(ufull, 1), round(full, 1))

    def test_min_load_is_clamped_to_five_percent(self):
        # Power rises steeply: the line cuts the axis below zero at the lowest temperature.
        samples = [cal.Sample(30, t, kw * 0.5) for t, kw in ((50, 1.0), (80, 8.0), (110, 15.0))]
        result = cal.calibrate(samples, 8.0, 0.5, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertEqual(result.suggested_min_load, 0.05)
        self.assertIn("mindst 5 %", result.message)

    def test_min_load_is_clamped_to_one_when_power_falls_with_temperature(self):
        samples = [cal.Sample(30, t, kw * 0.5) for t, kw in ((50, 8.0), (80, 7.0), (110, 6.0))]
        result = cal.calibrate(samples, 8.0, 0.5, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertEqual(result.suggested_min_load, 1.0)
        self.assertIn("100 %", result.message)

    def test_non_positive_full_power_falls_back_to_scaling(self):
        # Steeply falling power: extrapolated to the highest temperature it is below zero.
        samples = [cal.Sample(30, t, kw * 0.5) for t, kw in ((50, 4.0), (60, 2.0), (70, 0.2))]
        result = cal.calibrate(samples, 8.0, 0.5, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_SCALE)
        self.assertEqual(result.suggested_min_load, 0.5)
        self.assertIn("brugbar", result.message)

    def test_samples_without_temperature_are_ignored_by_the_fit(self):
        samples = [model_sample(30, t, 8.0, 0.4) for t in (50, 80, 110)]
        samples.append(cal.Sample(30, None, 99.0))  # would ruin the fit if it were used
        result = cal.calibrate(samples, 6.0, 1.0, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_REGRESSION)
        self.assertEqual(result.samples_used, 3)
        self.assertEqual(result.suggested_power_kw, 8.0)


class ScaleTests(unittest.TestCase):
    def test_too_few_samples_scale_the_power_and_keep_min_load(self):
        # Two sessions at 80 degrees, where the load is 0.4 + 0.6 * 40/70.
        load = 0.4 + 0.6 * (80 - T_MIN) / (T_MAX - T_MIN)
        samples = [cal.Sample(30, 80, 7.0 * load * 30 / 60), cal.Sample(30, 80, 7.0 * load * 30 / 60)]
        result = cal.calibrate(samples, 8.0, 0.4, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_SCALE)
        self.assertEqual(result.samples_used, 2)
        self.assertEqual(result.suggested_power_kw, 7.0)
        self.assertEqual(result.suggested_min_load, 0.4)
        self.assertIn("mindst 3 sessioner", result.message)

    def test_small_temperature_spread_scales(self):
        samples = [model_sample(30, t, 6.0, 0.4) for t in (80, 82, 84)]
        result = cal.calibrate(samples, 8.0, 0.4, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_SCALE)
        self.assertEqual(result.suggested_power_kw, 6.0)
        self.assertIn("for tæt", result.message)

    def test_weighted_mean_of_kw_over_load(self):
        # (minutes, kW measured, T): at Tmin the load is min_load.
        s1 = cal.Sample(10, T_MIN, 4.0 * 0.5 * 10 / 60)  # kW/load = 4.0
        s2 = cal.Sample(30, T_MAX, 8.0 * 30 / 60)  # kW/load = 8.0
        result = cal.calibrate([s1, s2], 5.0, 0.5, T_MIN, T_MAX)
        self.assertEqual(result.method, cal.METHOD_SCALE)
        # (10*4 + 30*8) / 40 = 7.0
        self.assertEqual(result.suggested_power_kw, 7.0)

    def test_without_temperature_range_the_load_is_one(self):
        samples = [cal.Sample(30, None, 3.0), cal.Sample(30, None, 4.0)]  # 6 kW and 8 kW
        result = cal.calibrate(samples, 5.0, 0.5, None, None)
        self.assertEqual(result.method, cal.METHOD_SCALE)
        self.assertEqual(result.suggested_power_kw, 7.0)
        self.assertEqual(result.suggested_min_load, 0.5)
        self.assertIn("ingen temperaturstyring", result.message)

    def test_power_is_rounded_to_a_tenth_and_kept_in_range(self):
        result = cal.calibrate([cal.Sample(30, None, 3.7)], 5.0, 1.0, None, None)  # 7.4 kW
        self.assertEqual(result.suggested_power_kw, 7.4)
        result = cal.calibrate([cal.Sample(30, None, 1000.0)], 5.0, 1.0, None, None)
        self.assertEqual(result.suggested_power_kw, cal.POWER_MAX_KW)
        result = cal.calibrate([cal.Sample(60, None, 0.001)], 5.0, 1.0, None, None)
        self.assertEqual(result.suggested_power_kw, cal.POWER_MIN_KW)

    def test_current_min_load_is_kept_even_below_the_floor(self):
        result = cal.calibrate([cal.Sample(30, None, 4.0)], 5.0, 0.02, None, None)
        self.assertEqual(result.suggested_min_load, 0.02)
        self.assertEqual(result.current_min_load_percent, 2)


class PercentAndMessageTests(unittest.TestCase):
    def test_percent_helpers(self):
        result = cal.calibrate([], 8.0, 0.35, T_MIN, T_MAX)
        self.assertEqual(result.current_min_load_percent, 35)
        self.assertEqual(result.suggested_min_load_percent, 35)

    def test_messages_use_decimal_comma(self):
        samples = [model_sample(30, t, 7.5, 0.4) for t in (50, 80, 110)]
        result = cal.calibrate(samples, 6.0, 1.0, T_MIN, T_MAX)
        self.assertIn("7,5 kW", result.message)
        self.assertNotIn("7.5", result.message)


if __name__ == "__main__":
    unittest.main()
