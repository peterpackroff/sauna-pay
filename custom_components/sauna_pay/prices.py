"""Danish spot price straight from Energinet's open Energi Data Service API.

No key and no extra integration needed. The price is the day-ahead spot price
(DKK per kWh, before VAT, grid tariffs and taxes); the owner adds those in the
settings. Kept free of Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from collections.abc import Callable

    import aiohttp

_LOGGER = logging.getLogger(__name__)

EDS_API = "https://api.energidataservice.dk"
DATASET = "DayAheadPrices"
SLOT_SECONDS = 900  # prices are per quarter of an hour
RETRY_SECONDS = 300
MAX_AGE_SECONDS = 6 * 3600


def parse_records(records: Any) -> list[tuple[float, float]]:
    """(slot start as epoch seconds, kr per kWh), oldest first. Bad rows are skipped.

    Anything that is not a list of rows (an empty answer, for instance) gives no prices.
    """
    slots = []
    for record in records if isinstance(records, list) else []:
        try:
            start = (
                datetime.fromisoformat(record["TimeUTC"])
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
            price = float(record["DayAheadPriceDKK"]) / 1000
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(price):
            slots.append((start, price))
    slots.sort()
    return slots


def price_at(slots: list[tuple[float, float]], now: float) -> float | None:
    """The price of the slot that contains `now`, or None if there is none."""
    for index in range(len(slots) - 1, -1, -1):
        start, price = slots[index]
        if start <= now:
            end = slots[index + 1][0] if index + 1 < len(slots) else start + SLOT_SECONDS
            return price if now < end else None
    return None


class SpotPriceFeed:
    """Keeps today's and tomorrow's spot prices for one Danish price area."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        area: str,
        *,
        base_url: str = EDS_API,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._session = session
        self.area = area
        self._base_url = base_url.rstrip("/")
        self._now = now
        self._slots: list[tuple[float, float]] = []
        self._fetched_at = 0.0
        self._tried_at = 0.0

    def current(self) -> float | None:
        """kr per kWh right now, or None if the data does not cover this moment."""
        return price_at(self._slots, self._now())

    def needs_refresh(self) -> bool:
        now = self._now()
        if now - self._tried_at < RETRY_SECONDS:
            return False
        if price_at(self._slots, now) is None:
            return True
        coverage_left = self._slots[-1][0] + SLOT_SECONDS - now
        age = now - self._fetched_at
        # Tomorrow's prices appear in the afternoon: look again when less than 3 h are left.
        return age > MAX_AGE_SECONDS or (coverage_left < 3 * 3600 and age > 1800)

    async def async_refresh(self) -> bool:
        """Fetch today and tomorrow. Keeps the old data if the call fails."""
        import aiohttp  # noqa: PLC0415 - only needed when really fetching

        self._tried_at = self._now()
        today = datetime.now(ZoneInfo("Europe/Copenhagen")).date()
        params = {
            "start": f"{today.isoformat()}T00:00",
            "end": f"{(today + timedelta(days=2)).isoformat()}T00:00",
            "filter": json.dumps({"PriceArea": [self.area]}),
            "sort": "TimeUTC asc",
            "limit": "400",
        }
        try:
            async with self._session.get(
                f"{self._base_url}/dataset/{DATASET}",
                params=params,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                response.raise_for_status()
                body = await response.json(content_type=None)
            slots = parse_records(body.get("records") if isinstance(body, dict) else None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.warning("Could not fetch the electricity price (keeping the old one): %s", err)
            return False
        if not slots:
            _LOGGER.warning("Energi Data Service returned no prices for %s", self.area)
            return False
        self._slots = slots
        self._fetched_at = self._now()
        return True
