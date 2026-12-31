"""Tests for the built-in spot price parsing (runs without Home Assistant)."""

import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "prices", Path(__file__).parent.parent / "custom_components" / "sauna_pay" / "prices.py"
)
prices = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prices)

RECORDS = [
    {"TimeUTC": "2026-12-22T23:15:00", "DayAheadPriceDKK": 1397.058853},
    {"TimeUTC": "2026-12-22T23:00:00", "DayAheadPriceDKK": 1447.220733},
    {"TimeUTC": "2026-12-22T23:30:00", "DayAheadPriceDKK": 1343.682355},
    {"TimeUTC": "broken"},
    {"DayAheadPriceDKK": 5},
]
START = 1797980400.0  # 2026-12-22T23:00:00Z


class ParseTests(unittest.TestCase):
    def test_parses_sorts_and_converts_to_kr_per_kwh(self):
        slots = prices.parse_records(RECORDS)
        self.assertEqual(len(slots), 3)
        self.assertEqual(slots[0][0], START)
        self.assertAlmostEqual(slots[0][1], 1.447220733)
        self.assertEqual([s[0] for s in slots], sorted(s[0] for s in slots))

    def test_price_inside_each_slot(self):
        slots = prices.parse_records(RECORDS)
        self.assertAlmostEqual(prices.price_at(slots, START), 1.447220733)
        self.assertAlmostEqual(prices.price_at(slots, START + 899), 1.447220733)
        self.assertAlmostEqual(prices.price_at(slots, START + 900), 1.397058853)
        self.assertAlmostEqual(prices.price_at(slots, START + 1800 + 899), 1.343682355)

    def test_no_price_outside_the_data(self):
        slots = prices.parse_records(RECORDS)
        self.assertIsNone(prices.price_at(slots, START - 1))
        self.assertIsNone(prices.price_at(slots, START + 2700))
        self.assertIsNone(prices.price_at([], START))

    def test_an_empty_or_odd_answer_gives_no_prices_and_no_error(self):
        for answer in (None, {}, "records", 5, [None, "x", 5, []]):
            self.assertEqual(prices.parse_records(answer), [])
        odd = [{"TimeUTC": "2026-12-22T23:00:00", "DayAheadPriceDKK": "nan"}, RECORDS[0]]
        self.assertEqual(len(prices.parse_records(odd)), 1)


class RefreshTests(unittest.TestCase):
    def make(self, now):
        clock = {"t": now}
        feed = prices.SpotPriceFeed(None, "DK1", now=lambda: clock["t"])
        return feed, clock

    def test_refresh_needed_without_data_then_waits_between_tries(self):
        feed, clock = self.make(START)
        self.assertTrue(feed.needs_refresh())
        feed._tried_at = clock["t"]
        self.assertFalse(feed.needs_refresh())
        clock["t"] += prices.RETRY_SECONDS + 1
        self.assertTrue(feed.needs_refresh())

    def test_refresh_when_less_than_three_hours_left_and_data_is_old(self):
        feed, clock = self.make(START + 100)
        feed._slots = [(START + i * 900, 1.0) for i in range(8)]  # two hours
        feed._fetched_at = START - 3600
        self.assertTrue(feed.needs_refresh())
        feed._fetched_at = START + 50
        self.assertFalse(feed.needs_refresh())

    def test_no_refresh_with_plenty_of_fresh_data(self):
        feed, clock = self.make(START + 100)
        feed._slots = [(START + i * 900, 1.0) for i in range(96)]
        feed._fetched_at = START
        self.assertFalse(feed.needs_refresh())
        self.assertEqual(feed.current(), 1.0)


if __name__ == "__main__":
    unittest.main()
