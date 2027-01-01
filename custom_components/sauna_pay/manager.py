"""Price the session, reserve the money, run the heater, take payment for what was used."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, fields
from datetime import timedelta
import logging
import math
import re
import secrets
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AWAY_SECONDS,
    DEVICE_OFF_CONFIRM,
    DEVICE_OFF_GRACE,
    DEVICE_OFF_WAIT,
    DEVICE_ON_WAIT,
    DOMAIN,
    EVENT_FINISHED,
    HISTORY_LIMIT,
    MAX_PAYMENT_FAILURES,
    MIN_MINUTES,
    MINUTE_STEP,
    OFF_MEANS_STOPPED,
    PENDING_TIMEOUT,
    SETTLE_ALERT_AFTER,
    SETTLE_RETRY_MAX,
    SETTLE_WAIT,
    SIGNAL_UPDATE,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_FINISHED,
    STATUS_PENDING,
    STORAGE_KEY,
    STORAGE_KEY_SEEN,
    STORAGE_VERSION,
    STRIPE_MINIMUM_MINOR,
    TICK_SECONDS,
    UNIT_LABELS,
    UNSTARTED_LIMIT,
)
from .prices import SpotPriceFeed
from .stripe_api import StripeClient, StripeError

_LOGGER = logging.getLogger(__name__)

# Messages shown to the guest (Danish), keyed by error code.
MESSAGES = {
    "unknown_unit": "Den enhed findes ikke.",
    "bad_duration": "Ugyldig tid.",
    "bad_temperature": "Ugyldig temperatur.",
    "busy": "Er optaget lige nu. Prøv igen om lidt.",
    "closed": "Der er lukket for gæster lige nu.",
    "one_at_a_time": "Der er allerede en betaling i gang herfra. Gør den færdig, eller vent et par minutter.",
    "device_unavailable": "Kan ikke tændes lige nu. Prøv igen om lidt.",
    "price_unavailable": "Prisen kan ikke beregnes lige nu. Prøv igen om lidt.",
    "payment_unavailable": "Betalingen kan ikke startes lige nu. Prøv igen om lidt.",
    "not_found": "Sessionen findes ikke.",
    "not_pending": "Sessionen kan ikke startes igen.",
    "payment_not_ready": "Betalingen er ikke gennemført endnu.",
    "start_failed": "Kunne ikke tænde. Dit kort er ikke belastet.",
    "not_active": "Sessionen kører ikke.",
    "not_loaded": "Sauna Pay er ikke klar lige nu. Prøv igen om lidt.",
}

# Money a price sensor may be in without being Danish kroner: such a sensor is not used.
FOREIGN_MONEY = frozenset(
    {"eur", "euro", "€", "cent", "cents", "ct", "c", "sek", "nok", "usd", "$", "gbp", "£", "chf", "pln", "öre"}
)


class SessionError(Exception):
    """A request the guest (or an admin) can understand and retry."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message or MESSAGES.get(code, code)


class _ReservationGone(Exception):
    """Stripe no longer holds the reservation, so nothing can be taken from it."""


@dataclass
class UnitConfig:
    """What one heater is wired to and how much power it draws."""

    unit: str
    entity_id: str
    power_kw: float
    min_load: float = 1.0  # share of full power at the lowest temperature (0-1)
    temperature_entity: str | None = None
    energy_entity: str | None = None
    max_temperature: float | None = None  # the owner's ceiling for what a guest may choose


@dataclass
class Quote:
    """The price of one planned session, locked when the guest starts paying."""

    per_minute_minor: float  # øre per minute at the chosen temperature
    hold_minor: int  # øre reserved on the card
    price_kwh: float
    markup_percent: float
    load: float
    temperature: int | None


@dataclass
class Session:
    """One guest's use of one heater."""

    id: str
    unit: str
    payment_intent_id: str
    max_minutes: int
    price_minor: float  # øre per minute
    currency: str
    hold_minor: int
    status: str
    created_at: float
    started_at: float | None = None
    ends_at: float | None = None
    stopped_at: float | None = None
    minutes_used: int = 0
    charged_minor: int = 0
    stop_reason: str | None = None
    entity_id: str | None = None
    device_off_done: bool = True
    settled: bool = False
    event_sent: bool = False
    error: str | None = None
    # How the price was made up, kept for the history and for "match consumption".
    temperature: int | None = None
    price_kwh: float = 0.0
    markup_percent: float = 0.0
    power_kw: float = 0.0
    load: float = 1.0
    # Measured consumption of the heater during the session (kWh), if known.
    energy_entity: str | None = None
    energy_start: float | None = None
    energy_acc: float = 0.0
    last_sample: float | None = None
    kwh_used: float | None = None
    # The last moment the heater itself said it was on (or, after Home Assistant was away,
    # the moment it came back). Time Home Assistant was away after it is not paid for.
    seen_at: float | None = None
    unbilled_seconds: float = 0.0
    # Cards that Stripe refused for this reservation (counted from the webhook).
    payment_failures: int = 0
    # Taking or releasing the money: failed attempts, when to try next, which key to use.
    settle_attempts: int = 0
    settle_retry_at: float | None = None
    settle_key: int = 0
    # Fingerprint of the guest link the session was made with, so its guest can still
    # press SLUK after the owner has made a new link.
    link: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def minutes_for(seconds: float, max_minutes: int) -> int:
    """Every started minute counts, at least one, never above the maximum."""
    return min(max_minutes, max(1, math.ceil(round(seconds, 3) / 60)))


def load_factor(min_load: float, temperature: int | None, low: int, high: int) -> float:
    """Share of full power used at `temperature` (linear from `min_load` to 1)."""
    if temperature is None or high <= low:
        return 1.0
    share = (min(max(temperature, low), high) - low) / (high - low)
    return min_load + (1.0 - min_load) * share


def sensor_price(value: str, unit: str | None) -> float | None:
    """kr/kWh from a price sensor's state and unit; None when it cannot be used.

    No unit means kr/kWh. Øre is divided by 100 and a price per MWh by 1000. A sensor
    that says it is in other money (EUR, cent, SEK ...) is not used at all.
    """
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price < 0:
        return None
    money, _, energy = str(unit or "").lower().partition("/")
    words = set(re.findall(r"[a-zæøåö]+|[€$£]", money))
    if words & FOREIGN_MONEY:
        return None
    if words & {"øre", "ore"}:
        price /= 100
    if "mwh" in energy:
        price /= 1000
    return price


class SessionManager:
    """Owns all sessions. Each heater has its own lock, and Stripe is never asked under it."""

    def __init__(
        self,
        hass: HomeAssistant,
        stripe: StripeClient,
        units: dict[str, UnitConfig],
        *,
        currency: str,
        max_minutes: int,
        price_entity: str | None,
        fixed_price: float | None,
        price_addition: float = 0.0,
        price_vat: float = 0.0,
        sensor_price_final: bool = False,
        price_feed: SpotPriceFeed | None = None,
        markup_percent: float,
        guests_open: bool = True,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.hass = hass
        self.stripe = stripe
        self.units = units
        self.currency = currency
        self.max_minutes = max_minutes
        self.price_entity = price_entity
        self.fixed_price = fixed_price
        self.price_addition = price_addition
        self.price_vat = price_vat
        self.sensor_price_final = sensor_price_final
        self.price_feed = price_feed
        self.markup_percent = markup_percent
        self.guests_open = guests_open
        self._now = now
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._seen_store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY_SEEN)
        self._seen_saved: dict[str, float] = {}
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closing = False  # unloading: nothing new is started
        self._closed = False  # unloaded: nothing is written any more
        self._settling: set[str] = set()  # sessions whose money is on its way to Stripe
        self._idle = asyncio.Event()  # set while no money is on its way
        self._idle.set()
        self._clients: dict[str, str] = {}  # unpaid reservation -> the address that made it
        self._events: deque[str] = deque(maxlen=200)  # webhook events already counted
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._off_since: dict[str, float] = {}
        self._off_alerts: set[str] = set()  # heaters the owner was told we cannot switch off
        self._unsub_tick: CALLBACK_TYPE | None = None
        self._unsub_started: CALLBACK_TYPE | None = None
        self._price_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ setup

    async def async_load(self) -> None:
        """Read the saved sessions and leave out the time Home Assistant was away."""
        data = await self._store.async_load() or {}
        for raw in data.get("sessions", []):
            try:
                session = Session.from_dict(raw)
            except TypeError:
                _LOGGER.error("A saved session could not be read and is left out")
                continue
            self._sessions[session.id] = session
        notes = await self._seen_store.async_load()
        notes = notes if isinstance(notes, dict) else {}
        seen = notes.get("seen") if isinstance(notes.get("seen"), dict) else {}
        alive = notes.get("alive") if isinstance(notes.get("alive"), (int, float)) else None
        self._seen_saved = dict(seen)
        now = self._now()
        changed = False
        for session in self._sessions.values():
            if session.status != STATUS_ACTIVE or session.started_at is None:
                continue
            marks = [
                mark
                for mark in (session.seen_at, seen.get(session.id))
                if isinstance(mark, (int, float))
            ]
            if not marks:
                continue  # started by an older version: paid for by the clock, as it was then
            last = max(max(marks), session.started_at)
            end = now if session.ends_at is None else min(now, session.ends_at)
            # `alive` is written every tick while a heater runs: an old one means that
            # Home Assistant itself was away, not merely that the heater was out of reach.
            if now - (last if alive is None else alive) > AWAY_SECONDS and end > last:
                # Nobody could see whether the heater was on (a power cut, a restart), so
                # the guest pays only up to the last moment the heater was seen on.
                session.unbilled_seconds += end - last
                _LOGGER.warning(
                    "Home Assistant was away during a %s session: %d seconds are not charged",
                    session.unit,
                    end - last,
                )
                last = now
            if session.seen_at != last:
                session.seen_at = last
                changed = True
        if changed:
            await self._async_save()

    async def async_setup(self) -> None:
        await self.async_load()
        for session in self._sessions.values():
            if session.status == STATUS_ACTIVE:
                self._schedule_stop(session)
        self._unsub_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=TICK_SECONDS)
        )
        # The heaters first: every running session is held against its heater right away.
        # The price and Stripe may take their time and must not hold the start-up back.
        self._refresh_price()
        await self._check_all()
        self._background(self._settle_due())
        await self._save_seen()
        self._notify()
        if self.hass.state is not CoreState.running:
            # While Home Assistant starts, the heaters' own states are not all in yet.
            self._unsub_started = async_at_started(self.hass, self._async_started)

    async def _async_started(self, _hass: HomeAssistant) -> None:
        self._unsub_started = None
        await self._async_tick(None)

    async def async_unload(self) -> None:
        """Wait for whatever is running, then stop for good: nothing is written afterwards.

        A reload starts a new manager that reads the same file. If this one kept writing,
        the two would overwrite each other's sessions.
        """
        self._closing = True
        if self._unsub_tick:
            self._unsub_tick()
            self._unsub_tick = None
        if self._unsub_started:
            self._unsub_started()
            self._unsub_started = None
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        if self._price_task is not None:
            self._price_task.cancel()
            self._price_task = None
        for lock in list(self._locks.values()):
            async with lock:
                pass  # a start or a stop that was under way has finished and is saved
        with suppress(TimeoutError):
            async with asyncio.timeout(SETTLE_WAIT):
                await self._idle.wait()
        self._closed = True

    @asynccontextmanager
    async def _locked(self, unit: str) -> AsyncIterator[None]:
        """One thing at a time per heater; refuses once the manager is being unloaded."""
        async with self._locks.setdefault(unit, asyncio.Lock()):
            if self._closing:
                raise SessionError("not_loaded")
            yield

    def _background(self, work: Any) -> None:
        task = self.hass.async_create_background_task(work, f"{DOMAIN} background")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _async_save(self) -> None:
        if self._closed:
            return
        done = sorted(
            (
                s
                for s in self._sessions.values()
                if s.status in (STATUS_FINISHED, STATUS_CANCELLED)
                and s.settled
                and s.device_off_done
            ),
            key=lambda s: s.created_at,
        )
        # Reservations that never started are counted on their own and dropped first, so
        # a stream of unpaid reservations can never push the real history out.
        for kept, limit in (
            ([s for s in done if s.started_at is None], UNSTARTED_LIMIT),
            ([s for s in done if s.started_at is not None], HISTORY_LIMIT),
        ):
            for old in kept[: max(0, len(kept) - limit)]:
                del self._sessions[old.id]
                self._clients.pop(old.id, None)
        await self._store.async_save(
            {"sessions": [asdict(s) for s in self._sessions.values()]}
        )

    async def _save_seen(self) -> None:
        """Write down that Home Assistant is here, and when each running heater was last
        seen on. A small file of its own, written every tick while a heater runs: after a
        power cut it tells how long nobody was watching.
        """
        if self._closed:
            return
        running = [s for s in self._sessions.values() if s.status == STATUS_ACTIVE]
        if not running and not self._seen_saved:
            return  # nothing runs and nothing old is left in the file
        seen = {s.id: s.seen_at for s in running if s.seen_at is not None}
        self._seen_saved = seen
        await self._seen_store.async_save({"alive": self._now(), "seen": seen})

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # ---------------------------------------------------------------- pricing

    def _sensor_price(self) -> float | None:
        """kr/kWh from the chosen price sensor, if it has a usable value."""
        state = self.hass.states.get(self.price_entity) if self.price_entity else None
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        return sensor_price(state.state, state.attributes.get("unit_of_measurement"))

    def _with_taxes(self, base: float) -> float:
        return (base + self.price_addition) * (1 + self.price_vat / 100)

    def _price(self) -> tuple[str, float] | None:
        """Where the price comes from (sensor, api or fixed) and what it is, taxes included.

        The first source that gives a price above zero is used. A free or negative price
        would make offers that Stripe cannot take, so it counts as "no price".
        """
        prices: list[tuple[str, float]] = []
        sensor = self._sensor_price()
        if sensor is not None:
            prices.append(
                ("sensor", sensor if self.sensor_price_final else self._with_taxes(sensor))
            )
        spot = self.price_feed.current() if self.price_feed is not None else None
        if spot is not None:
            prices.append(("api", self._with_taxes(spot)))
        if self.fixed_price is not None:
            prices.append(("fixed", float(self.fixed_price)))
        for source, price in prices:
            if math.isfinite(price) and price > 0:
                return source, price
        return None

    def price_source(self) -> str | None:
        """Where the price comes from right now: sensor, api, fixed (or None)."""
        found = self._price()
        return found[0] if found else None

    def price_per_kwh(self) -> float:
        """What a kWh costs us right now, taxes and fees included (kr).

        The built-in spot price gets the fixed addition (tariffs) and VAT on top. So does
        a sensor, unless the owner has said it already includes them. A fixed price is
        taken as it is.
        """
        found = self._price()
        if found is None:
            raise SessionError("price_unavailable")
        return found[1]

    def temperature_entity(self, unit: str) -> str | None:
        """The entity whose target temperature the guest's degrees are written to."""
        config = self.units[unit]
        if config.temperature_entity:
            return config.temperature_entity
        if config.entity_id.startswith("climate."):
            return config.entity_id
        return None

    def temperature_range(self, unit: str) -> dict[str, int] | None:
        """Lowest, highest, step and current target in whole degrees, if the heater has one.

        `max` is what the guest may choose (the owner's ceiling, if there is one).
        `load_max` is the heater's own highest temperature, where it draws full power:
        the price follows that, so a ceiling never makes the degrees below it dearer.
        """
        entity_id = self.temperature_entity(unit)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        attrs = state.attributes
        if entity_id.startswith("climate."):
            low, high = attrs.get("min_temp"), attrs.get("max_temp")
            step = attrs.get("target_temp_step") or 1
            current = attrs.get("temperature")
        else:
            low, high = attrs.get("min"), attrs.get("max")
            step = attrs.get("step") or 1
            try:
                current = float(state.state)
            except ValueError:
                current = None
        try:
            low, high = math.ceil(float(low)), math.floor(float(high))
            step = max(1, round(float(step)))
            current = None if current is None else float(current)
        except (TypeError, ValueError, OverflowError):
            return None
        if high <= low:
            return None
        allowed = high
        ceiling = self.units[unit].max_temperature
        if ceiling is not None:
            allowed = max(low, min(high, math.floor(ceiling)))
        if current is None or not math.isfinite(current):
            current = (low + allowed) / 2
        current = min(max(round(current), low), allowed)
        return {"min": low, "max": allowed, "step": step, "current": current, "load_max": high}

    def _per_minute(self, config: UnitConfig, price: float, markup: float, load: float) -> float:
        return config.power_kw * price * (1 + markup / 100) * load * 100 / 60

    def min_minutes(self, unit: str) -> int:
        """Shortest session whose price Stripe will accept (at the cheapest temperature)."""
        config = self.units[unit]
        per_minute = self._per_minute(
            config, self.price_per_kwh(), self.markup_percent, config.min_load
        )
        if not (math.isfinite(per_minute) and per_minute > 0):
            raise SessionError("price_unavailable")
        wanted = MIN_MINUTES
        minimum = STRIPE_MINIMUM_MINOR.get(self.currency, 0)
        if minimum:
            wanted = max(wanted, math.ceil(minimum / per_minute))
        lowest = math.ceil(wanted / MINUTE_STEP) * MINUTE_STEP
        if lowest > self.max_minutes:
            # even the longest session costs less than the smallest amount Stripe takes
            raise SessionError("price_unavailable")
        return lowest

    def quote(self, unit: str, minutes: int, temperature: int | None) -> Quote:
        """The price of `minutes` at `temperature`, with today's electricity price."""
        config = self.units.get(unit) if isinstance(unit, str) else None
        if config is None:
            raise SessionError("unknown_unit")
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not self.min_minutes(unit) <= minutes <= self.max_minutes
        ):
            raise SessionError("bad_duration")
        span = self.temperature_range(unit)
        if span is None:
            temperature = None
        else:
            if temperature is None:
                temperature = span["current"]
            if (
                isinstance(temperature, bool)
                or not isinstance(temperature, int)
                or not span["min"] <= temperature <= span["max"]
            ):
                raise SessionError("bad_temperature")
        price = self.price_per_kwh()
        load = (
            load_factor(config.min_load, temperature, span["min"], span["load_max"])
            if span
            else 1.0
        )
        per_minute = self._per_minute(config, price, self.markup_percent, load)
        hold = math.ceil(round(per_minute * minutes, 6))
        if not per_minute > 0 or hold < STRIPE_MINIMUM_MINOR.get(self.currency, 1):
            raise SessionError("price_unavailable")
        return Quote(per_minute, hold, price, self.markup_percent, load, temperature)

    def unit_info(self, unit: str) -> dict[str, Any]:
        """Everything the guest's sliders need to show a live price."""
        config = self.units[unit]
        info: dict[str, Any] = {
            "id": unit,
            "label": UNIT_LABELS[unit],
            "busy": self.current(unit) is not None,
            "available": self.guests_open and self._heating(config.entity_id) is not None,
        }
        try:
            price = self.price_per_kwh()
            span = self.temperature_range(unit)
            info.update(
                {
                    "full_per_minute_minor": self._per_minute(
                        config, price, self.markup_percent, 1.0
                    ),
                    "min_load": config.min_load,
                    "min_minutes": self.min_minutes(unit),
                    "max_minutes": self.max_minutes,
                    "step_minutes": MINUTE_STEP,
                    "temperature": span,
                }
            )
        except SessionError:
            info["available"] = False
        return info

    # ---------------------------------------------------------------- queries

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def current(self, unit: str) -> Session | None:
        """The session that currently occupies the unit, if any."""
        now = self._now()
        for session in self._sessions.values():
            if session.unit != unit:
                continue
            if session.status == STATUS_ACTIVE:
                return session
            if not session.device_off_done:
                # stopped or given up, but the heater has not confirmed that it is off
                return session
            if (
                session.status == STATUS_PENDING
                and now - session.created_at <= PENDING_TIMEOUT
            ):
                return session
        return None

    def has_unfinished(self) -> bool:
        """A reservation, a running session or money that is not yet taken or released."""
        return any(
            s.status in (STATUS_PENDING, STATUS_ACTIVE) or not s.settled
            for s in self._sessions.values()
        )

    def history(self) -> list[Session]:
        """Newest first; only sessions that really ran or were paid for."""
        return sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True)

    def _billed_seconds(self, session: Session, until: float) -> float:
        """Seconds to pay for up to `until`: the clock, less the time Home Assistant was away."""
        assert session.started_at is not None
        return until - session.started_at - session.unbilled_seconds

    def billed_minutes(self, session: Session) -> int:
        """Minutes charged so far (running) or in total (stopped)."""
        if session.status == STATUS_FINISHED:
            return session.minutes_used
        if session.status != STATUS_ACTIVE or session.started_at is None:
            return 0
        return minutes_for(self._billed_seconds(session, self._now()), session.max_minutes)

    def _amount_for(self, session: Session, minutes: int) -> int:
        return min(session.hold_minor, round_half_up(minutes * session.price_minor))

    def public(self, session: Session) -> dict[str, Any]:
        """What the guest's phone may see about a session."""
        minutes = self.billed_minutes(session)
        return {
            "id": session.id,
            "unit": session.unit,
            "status": session.status,
            "settled": session.settled,
            "max_minutes": session.max_minutes,
            "temperature": session.temperature,
            "price_minor": session.price_minor,
            "currency": session.currency,
            "hold_minor": session.hold_minor,
            "started_at": session.started_at,
            "ends_at": session.ends_at,
            "stopped_at": session.stopped_at,
            "now": self._now(),
            "minutes_used": minutes,
            "unbilled_seconds": session.unbilled_seconds,
            "amount_minor": (
                session.charged_minor
                if session.status == STATUS_FINISHED
                else self._amount_for(session, minutes)
            ),
            "stop_reason": session.stop_reason,
            # the number Stripe knows the payment by, for the receipt
            "reference": session.payment_intent_id,
        }

    def history_public(self) -> list[dict[str, Any]]:
        """History rows for the admin panel (sessions that were started)."""
        rows = []
        for s in self.history():
            if s.started_at is None:
                continue
            rows.append(
                {
                    "id": s.id,
                    "unit": s.unit,
                    "status": s.status,
                    "started_at": s.started_at,
                    "stopped_at": s.stopped_at,
                    "minutes_used": s.minutes_used,
                    "temperature": s.temperature,
                    "price_kwh": s.price_kwh,
                    "markup_percent": s.markup_percent,
                    "power_kw": s.power_kw,
                    "load": s.load,
                    "kwh_used": s.kwh_used,
                    "charged_minor": s.charged_minor,
                    "currency": s.currency,
                    "settled": s.settled,
                    "stop_reason": s.stop_reason,
                    # Stripe's number for the payment: what the owner looks up to pay back
                    "payment_intent_id": s.payment_intent_id,
                }
            )
        return rows

    # ---------------------------------------------------------- guest actions

    def _has_reservation(self, client: str) -> bool:
        """Whether this address already has a reservation that is not paid yet."""
        now = self._now()
        for session_id, who in list(self._clients.items()):
            session = self._sessions.get(session_id)
            if session is not None and not (
                session.status == STATUS_PENDING
                and now - session.created_at <= PENDING_TIMEOUT
            ):
                del self._clients[session_id]
            elif who == client:
                return True  # unpaid, or being made at Stripe this very moment
        return False

    async def async_create(
        self,
        unit: str,
        max_minutes: int,
        temperature: int | None = None,
        *,
        client: str | None = None,
        link: str | None = None,
    ) -> tuple[Session, str]:
        """Reserve the full price for `max_minutes` (nothing is taken yet)."""
        config = self.units.get(unit) if isinstance(unit, str) else None
        if config is None:
            raise SessionError("unknown_unit")
        if not self.guests_open:
            raise SessionError("closed")
        quote = self.quote(unit, max_minutes, temperature)
        if self._heating(config.entity_id) is None:
            # never take a reservation for a heater we cannot reach
            raise SessionError("device_unavailable")
        async with self._locked(unit):
            if self.current(unit) is not None:
                raise SessionError("busy")
            if client is not None and self._has_reservation(client):
                # one unpaid reservation per address: otherwise one phone could keep
                # every heater occupied without ever paying
                raise SessionError("one_at_a_time")
            session_id = secrets.token_urlsafe(16)
            if client is not None:
                self._clients[session_id] = client
            details = f"{UNIT_LABELS[unit]}, op til {max_minutes} min"
            if quote.temperature is not None:
                details += f", {quote.temperature} grader"
            try:
                intent = await self.stripe.create_intent(
                    amount=quote.hold_minor,
                    currency=self.currency,
                    description=details,
                    metadata={
                        "unit": unit,
                        "session": session_id,
                        "minutes": str(max_minutes),
                        "temperature": str(quote.temperature or ""),
                    },
                    idempotency_key=f"create-{session_id}",
                )
                intent_id, client_secret = intent["id"], intent["client_secret"]
            except asyncio.CancelledError:
                self._clients.pop(session_id, None)
                raise
            except (StripeError, KeyError, TypeError) as err:
                self._clients.pop(session_id, None)
                _LOGGER.error(
                    "Stripe could not create the reservation: %s",
                    getattr(err, "message", "unexpected answer"),
                )
                raise SessionError("payment_unavailable") from err
            session = Session(
                id=session_id,
                unit=unit,
                payment_intent_id=intent_id,
                max_minutes=max_minutes,
                price_minor=quote.per_minute_minor,
                currency=self.currency,
                hold_minor=quote.hold_minor,
                status=STATUS_PENDING,
                created_at=self._now(),
                entity_id=config.entity_id,
                temperature=quote.temperature,
                price_kwh=quote.price_kwh,
                markup_percent=quote.markup_percent,
                power_kw=config.power_kw,
                load=quote.load,
                energy_entity=config.energy_entity,
                link=link,
            )
            self._sessions[session_id] = session
            await self._async_save()
        self._notify()
        return session, client_secret

    async def async_confirm(self, session_id: str) -> Session:
        """The card is reserved: check with Stripe, then switch the heater on."""
        session = self._require(session_id)
        if session.status == STATUS_ACTIVE:
            return session
        if session.status != STATUS_PENDING:
            raise SessionError("not_pending")
        try:
            # asked before the heater's lock is taken: a slow Stripe holds nothing back
            intent = await self.stripe.get_intent(session.payment_intent_id)
        except StripeError as err:
            raise SessionError("payment_unavailable") from err
        if (
            intent.get("status") != "requires_capture"
            or intent.get("amount_capturable") != session.hold_minor
        ):
            raise SessionError("payment_not_ready")
        async with self._locked(session.unit):
            if session.status == STATUS_ACTIVE:
                return session
            if session.status != STATUS_PENDING:
                raise SessionError("not_pending")
            failure = await self._start_locked(session)
        if failure is not None:
            await self._settle(session)
            self._notify()
            raise SessionError(failure)
        self._notify()
        return session

    async def _start_locked(self, session: Session) -> str | None:
        """Switch the heater on. Returns an error code when the start was given up instead."""
        if not self.guests_open:
            await self._cancel_locked(session, "closed")
            return "closed"
        if self._other_running(session) is not None:
            await self._cancel_locked(session, "busy")
            return "busy"
        config = self.units.get(session.unit)
        if config is None:
            await self._cancel_locked(session, "unit_removed")
            return "unknown_unit"
        if self._heating(config.entity_id) is None:
            # Home Assistant skips a device it cannot reach without any error, so the
            # guest would pay for a heater that never came on.
            _LOGGER.error("%s cannot be reached; not starting", config.entity_id)
            await self._cancel_locked(session, "start_failed")
            return "start_failed"
        # Written down before the heater is touched: whatever interrupts the start from
        # here on (a restart, a lost connection), the safety net knows the heater may be
        # on and switches it off.
        session.entity_id = config.entity_id
        session.device_off_done = False
        await self._async_save()
        try:
            await self._start_device(config, session.temperature)
        except Exception as err:  # noqa: BLE001 - any failure means "do not start"
            _LOGGER.error("Could not switch on %s: %s", config.entity_id, err)
            await self._cancel_locked(session, "start_failed")
            return "start_failed"
        now = self._now()
        session.status = STATUS_ACTIVE
        session.started_at = now
        session.ends_at = now + session.max_minutes * 60
        session.seen_at = now
        session.energy_entity = config.energy_entity
        session.energy_start = self._read_energy_kwh(config.energy_entity)
        session.last_sample = now
        self._clients.pop(session.id, None)
        await self._async_save()
        await self._save_seen()  # from now on Home Assistant notes regularly that it is here
        self._schedule_stop(session)
        return None

    async def async_stop(self, session_id: str, reason: str = "guest") -> Session:
        """Stop the heater and take payment for the minutes used."""
        session = self._require(session_id)
        async with self._locked(session.unit):
            if session.status == STATUS_PENDING:
                await self._cancel_locked(
                    session, "guest_cancelled" if reason == "guest" else reason
                )
            elif session.status == STATUS_ACTIVE:
                await self._stop_locked(session, reason)
            elif not session.device_off_done:
                # pressed again while the heater has not said that it is off: try once more
                session.device_off_done = await self._switch_off(session)
                await self._async_save()
        # the heater comes first; only now is Stripe asked, and no lock is held meanwhile
        await self._settle(session)
        await self._finished(session)
        self._notify()
        return session

    async def async_cancel(self, session_id: str) -> Session:
        """Give up before the heater started: release the reservation."""
        session = self._require(session_id)
        async with self._locked(session.unit):
            if session.status != STATUS_PENDING:
                raise SessionError("not_pending")
            await self._cancel_locked(session, "guest_cancelled")
        await self._settle(session)
        self._notify()
        return session

    async def async_stop_unit(self, unit: str, reason: str = "admin") -> Session:
        """The owner's stop: ends a running session, or lets go of an unpaid reservation."""
        for status in (STATUS_ACTIVE, STATUS_PENDING):
            for session in self._sessions.values():
                if session.unit == unit and session.status == status:
                    return await self.async_stop(session.id, reason)
        raise SessionError("not_active")

    async def async_stop_all(self, reason: str, *, reservations: bool = False) -> None:
        """Stop every running session: heater off, payment for the minutes used.

        With `reservations`, unpaid reservations are let go of as well.
        """
        wanted = (STATUS_ACTIVE, STATUS_PENDING) if reservations else (STATUS_ACTIVE,)
        sessions = [s for s in self._sessions.values() if s.status in wanted]
        results = await asyncio.gather(
            *(self.async_stop(s.id, reason) for s in sessions), return_exceptions=True
        )
        for session, result in zip(sessions, results, strict=True):
            if isinstance(result, BaseException):
                _LOGGER.error(
                    "Could not stop the %s session (%s): %r", session.unit, reason, result
                )

    async def async_handle_webhook(self, event: Any) -> None:
        """Stripe tells us about a reservation of ours.

        Card reserved: start even if the page was closed. Card refused: after a few
        refusals the reservation is given up, so the page cannot be used to try out
        stolen cards. Raises SessionError("payment_unavailable") when Stripe should
        send the event again.
        """
        if not isinstance(event, dict):
            return
        data = event.get("data")
        intent = data.get("object") if isinstance(data, dict) else None
        intent_id = intent.get("id") if isinstance(intent, dict) else None
        session = next(
            (
                s
                for s in self._sessions.values()
                if s.payment_intent_id == intent_id and s.status == STATUS_PENDING
            ),
            None,
        )
        if session is None or not intent_id:
            return
        kind = event.get("type")
        if kind == "payment_intent.amount_capturable_updated":
            try:
                await self.async_confirm(session.id)
            except SessionError as err:
                if err.code in ("payment_unavailable", "not_loaded"):
                    raise  # nothing is decided yet: Stripe sends the event again
                _LOGGER.warning("Webhook could not start the %s session: %s", session.unit, err.code)
        elif kind == "payment_intent.payment_failed":
            event_id = event.get("id")
            if isinstance(event_id, str):
                if event_id in self._events:
                    return  # Stripe sent the same event twice
                self._events.append(event_id)
            await self._payment_failed(session)

    async def _payment_failed(self, session: Session) -> None:
        async with self._locked(session.unit):
            if session.status != STATUS_PENDING:
                return
            session.payment_failures += 1
            if session.payment_failures < MAX_PAYMENT_FAILURES:
                await self._async_save()
                return
            _LOGGER.warning(
                "%d cards were refused for one %s reservation; it is given up",
                session.payment_failures,
                session.unit,
            )
            await self._cancel_locked(session, "card_refused")
        await self._settle(session)
        self._notify()

    # --------------------------------------------------------------- internals

    def _require(self, session_id: str) -> Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise SessionError("not_found")
        return session

    def _other_running(self, session: Session) -> Session | None:
        for other in self._sessions.values():
            if other.id == session.id or other.unit != session.unit:
                continue
            if other.status == STATUS_ACTIVE or not other.device_off_done:
                return other
        return None

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        async with asyncio.timeout(60):
            await self.hass.services.async_call(domain, service, data, blocking=True)

    async def _set_device(self, entity_id: str, on: bool) -> None:
        await self._call(
            "homeassistant", "turn_on" if on else "turn_off", {"entity_id": entity_id}
        )

    def _heating(self, entity_id: str) -> bool | None:
        """Whether the heater reports on (True) or off (False); None when it cannot be reached."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        return state.state != "off"

    async def _wait_for(self, entity_id: str, on: bool, seconds: float) -> bool:
        """Wait until the heater itself reports the wanted state. False if it never does."""
        deadline = time.monotonic() + seconds
        while self._heating(entity_id) is not on:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)
        return True

    def _gone(self, entity_id: str) -> bool:
        """The entity no longer exists in Home Assistant at all (not merely out of reach)."""
        return (
            self.hass.is_running
            and self.hass.states.get(entity_id) is None
            and er.async_get(self.hass).async_get(entity_id) is None
        )

    async def _switch_off(self, session: Session) -> bool:
        """Switch the heater off. True only once the heater itself reports that it is off.

        Home Assistant skips a device it cannot reach without raising an error, so the
        answer is read from the heater's state and never taken from the call. Until it is
        True the heater counts as possibly on: the tick tries again and the unit stays busy.
        """
        entity_id = session.entity_id
        if not entity_id:
            return True
        first = entity_id not in self._off_alerts
        if self._gone(entity_id):
            # nothing left to switch; only the owner can check the heater now
            self._alert(session.unit, entity_id, "gone")
            return True
        off = False
        if self._heating(entity_id) is None:
            _LOGGER.log(
                logging.ERROR if first else logging.DEBUG,
                "%s cannot be reached, so it is not switched off yet (will retry)",
                entity_id,
            )
        else:
            try:
                await self._set_device(entity_id, False)
                off = await self._wait_for(entity_id, False, DEVICE_OFF_WAIT)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Could not switch off %s (will retry): %s", entity_id, err)
            else:
                if not off:
                    _LOGGER.log(
                        logging.ERROR if first else logging.DEBUG,
                        "%s still reports that it is on (will retry)",
                        entity_id,
                    )
        self._alert(session.unit, entity_id, "off" if off else "stuck")
        return off

    def _alert(self, unit: str, entity_id: str, what: str) -> None:
        """Tell the owner about a heater we cannot switch off; take the message away again."""
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        note = f"{DOMAIN}_off_{unit}"
        if what == "off":
            if entity_id in self._off_alerts:
                self._off_alerts.discard(entity_id)
                persistent_notification.async_dismiss(self.hass, note)
            return
        if entity_id in self._off_alerts:
            return
        self._off_alerts.add(entity_id)
        label = UNIT_LABELS.get(unit, unit)
        if what == "gone":
            text = (
                f"{label} kunne ikke slukkes: {entity_id} findes ikke længere i Home Assistant. "
                "Sluk den selv."
            )
        else:
            text = (
                f"{label} kunne ikke slukkes: {entity_id} svarer ikke. Sluk den selv. "
                "Sauna Pay prøver igen hvert halve minut."
            )
        persistent_notification.async_create(
            self.hass, text, title="Sauna Pay", notification_id=note
        )

    async def _start_device(self, config: UnitConfig, temperature: int | None) -> None:
        """Write the chosen degrees, switch the heater on and wait until it says it is on."""
        target = self.temperature_entity(config.unit)
        if temperature is not None and target:
            domain = target.split(".")[0]
            if domain == "climate":
                await self._call(
                    "climate", "set_temperature", {"entity_id": target, "temperature": temperature}
                )
            elif domain in ("number", "input_number"):
                await self._call(domain, "set_value", {"entity_id": target, "value": temperature})
        await self._set_device(config.entity_id, True)
        if not await self._wait_for(config.entity_id, True, DEVICE_ON_WAIT):
            raise RuntimeError(f"{config.entity_id} did not report that it is on")

    # Consumption -----------------------------------------------------------

    def _read_energy_kwh(self, entity_id: str | None) -> float | None:
        """Meter reading in kWh when the entity is an energy sensor."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        factor = {"kwh": 1.0, "wh": 0.001, "mwh": 1000.0}.get(
            str(state.attributes.get("unit_of_measurement", "")).lower()
        )
        if factor is None:
            return None
        try:
            return float(state.state) * factor
        except ValueError:
            return None

    def _read_power_kw(self, entity_id: str | None) -> float | None:
        """Momentary power in kW when the entity is a power sensor."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        factor = {"w": 0.001, "kw": 1.0}.get(
            str(state.attributes.get("unit_of_measurement", "")).lower()
        )
        if factor is None:
            return None
        try:
            return float(state.state) * factor
        except ValueError:
            return None

    def _sample_power(self, session: Session, now: float) -> None:
        """Add up kWh from a power sensor (called every tick and at stop)."""
        power = self._read_power_kw(session.energy_entity)
        if power is not None and session.last_sample is not None:
            session.energy_acc += power * max(0.0, now - session.last_sample) / 3600
        session.last_sample = now

    def _finish_energy(self, session: Session, now: float) -> None:
        end = self._read_energy_kwh(session.energy_entity)
        if end is not None and session.energy_start is not None:
            session.kwh_used = round(max(0.0, end - session.energy_start), 4)
        elif self._read_power_kw(session.energy_entity) is not None:
            self._sample_power(session, now)
            session.kwh_used = round(session.energy_acc, 4)

    # Timers and stopping -----------------------------------------------------

    def _schedule_stop(self, session: Session) -> None:
        if session.id in self._timers:
            self._timers.pop(session.id)()
        if session.ends_at is None or self._closing:
            return
        delay = max(0.0, session.ends_at - self._now())

        async def _fire(_now: Any) -> None:
            self._timers.pop(session.id, None)
            try:
                await self.async_stop(session.id, "max_time")
            except SessionError:
                pass

        self._timers[session.id] = async_call_later(self.hass, delay, _fire)

    async def _stop_locked(self, session: Session, reason: str) -> None:
        """End a running session and switch its heater off. The money is taken afterwards."""
        if session.status != STATUS_ACTIVE or session.started_at is None:
            return
        if timer := self._timers.pop(session.id, None):
            timer()
        now = self._now()
        stopped = now
        if reason == "device_off" and session.id in self._off_since:
            stopped = self._off_since[session.id]
        if session.ends_at is not None:
            stopped = min(stopped, session.ends_at)
        self._off_since.pop(session.id, None)
        self._finish_energy(session, now)
        session.stopped_at = stopped
        session.stop_reason = reason
        session.minutes_used = minutes_for(
            self._billed_seconds(session, stopped), session.max_minutes
        )
        session.charged_minor = self._amount_for(session, session.minutes_used)
        session.status = STATUS_FINISHED
        await self._async_save()
        session.device_off_done = await self._switch_off(session)
        await self._async_save()

    async def _cancel_locked(self, session: Session, reason: str) -> None:
        """Give up a reservation that never became a running heater. Released afterwards."""
        session.status = STATUS_CANCELLED
        session.stop_reason = reason
        self._clients.pop(session.id, None)
        if not session.device_off_done:
            # the start was given up after the heater may already have been switched on
            session.device_off_done = await self._switch_off(session)
        await self._async_save()
        self._notify()

    # Money ---------------------------------------------------------------------

    async def _settle(self, session: Session) -> None:
        """Take the money for a finished session, or release a cancelled reservation.

        Never called under a heater's lock: Stripe may take its time, and that must not
        keep anything from being switched off. One failure never touches another session.
        Failures are tried again by the tick, with longer and longer breaks.
        """
        if (
            session.settled
            or session.status not in (STATUS_FINISHED, STATUS_CANCELLED)
            or session.id in self._settling
            or self._closed
            or (session.settle_retry_at is not None and self._now() < session.settle_retry_at)
        ):
            return
        self._settling.add(session.id)
        self._idle.clear()
        try:
            try:
                if session.status == STATUS_FINISHED:
                    await self._capture(session)
                else:
                    await self._release(session)
            except _ReservationGone:
                session.charged_minor = 0
                session.settled = True
                session.error = "reservation_gone"
                session.settle_retry_at = None
                self._pay_alert(session, "gone")
            except StripeError as err:
                self._settle_failed(session, err.message, answered=err.status is not None)
            except Exception as err:  # noqa: BLE001 - must never stop the other sessions
                _LOGGER.exception("Unexpected error while settling a %s session", session.unit)
                self._settle_failed(session, repr(err), answered=False)
            else:
                session.settled = True
                session.error = None
                session.settle_retry_at = None
                self._pay_alert(session, "clear")
            await self._async_save()
            await self._finished(session)
        finally:
            self._settling.discard(session.id)
            if not self._settling:
                self._idle.set()
        self._notify()

    def _settle_failed(self, session: Session, message: str, *, answered: bool) -> None:
        session.error = message
        session.settle_attempts += 1
        if answered:
            # Stripe keeps the answer to a key and gives it again, the error too: a
            # retry with the same key could never succeed. A payment can only be taken
            # once whatever the key, so a new key is safe.
            session.settle_key += 1
        wait = min(TICK_SECONDS * 2 ** min(session.settle_attempts - 1, 20), SETTLE_RETRY_MAX)
        session.settle_retry_at = self._now() + wait
        _LOGGER.error(
            "Could not %s for a %s session (attempt %d, next in %d s): %s",
            "take payment" if session.status == STATUS_FINISHED else "release the reservation",
            session.unit,
            session.settle_attempts,
            wait,
            message,
        )
        if session.settle_attempts >= SETTLE_ALERT_AFTER:
            self._pay_alert(session, "failing")

    def _pay_alert(self, session: Session, what: str) -> None:
        """Tell the owner about money that cannot be taken (never anything about the card)."""
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        note = f"{DOMAIN}_pay_{session.payment_intent_id}"
        if what == "clear":
            if session.settle_attempts >= SETTLE_ALERT_AFTER:
                persistent_notification.async_dismiss(self.hass, note)
            return
        label = UNIT_LABELS.get(session.unit, session.unit)
        when = dt_util.as_local(
            dt_util.utc_from_timestamp(session.started_at or session.created_at)
        ).strftime("%d.%m.%Y kl. %H:%M")
        amount = f"{session.charged_minor / 100:.2f}".replace(".", ",")
        money = f"{amount} {session.currency.upper()}"
        where = f"Betalingen hedder {session.payment_intent_id} i Stripe."
        if what == "gone":
            text = (
                f"{label} {when}: betalingen kunne ikke trækkes, fordi reservationen ikke "
                f"længere findes hos Stripe. Der er ikke trukket noget. {where}"
            )
        elif session.status == STATUS_FINISHED:
            text = (
                f"{label} {when}: betalingen på {money} kunne ikke trækkes hos Stripe "
                f"({session.settle_attempts} forsøg). Sauna Pay prøver igen med længere og "
                "længere mellemrum. Efter ca. 7 dage udløber reservationen hos Stripe, og "
                f"så kan pengene ikke trækkes. {where} Træk beløbet dér, hvis fejlen bliver ved."
            )
        else:
            text = (
                f"{label} {when}: reservationen kunne ikke frigives hos Stripe "
                f"({session.settle_attempts} forsøg). Sauna Pay prøver igen. Stripe frigiver "
                f"den selv efter ca. 7 dage. {where}"
            )
        persistent_notification.async_create(
            self.hass, text, title="Sauna Pay", notification_id=note
        )

    def _key(self, what: str, session: Session, amount: int | None = None) -> str:
        """The key that lets Stripe recognise a repeated request."""
        key = f"{what}-{session.id}" if amount is None else f"{what}-{session.id}-{amount}"
        return f"{key}-r{session.settle_key}" if session.settle_key else key

    async def _capture(self, session: Session) -> None:
        amount = session.charged_minor
        if amount <= 0:
            await self._release(session)
            return
        intent_id = session.payment_intent_id
        try:
            await self.stripe.capture(
                intent_id, amount, idempotency_key=self._key("capture", session, amount)
            )
        except StripeError as err:
            minimum = STRIPE_MINIMUM_MINOR.get(session.currency)
            if err.code == "amount_too_small" and minimum and amount < minimum:
                if minimum <= session.hold_minor:
                    session.charged_minor = minimum
                    await self.stripe.capture(
                        intent_id, minimum, idempotency_key=self._key("capture", session, minimum)
                    )
                else:
                    # less than Stripe can take and no more than that was reserved
                    session.charged_minor = 0
                    await self._release(session)
            elif err.code == "payment_intent_unexpected_state":
                intent = await self.stripe.get_intent(intent_id)
                if intent.get("status") == "succeeded":
                    session.charged_minor = intent.get("amount_received", amount)
                elif intent.get("status") == "canceled":
                    raise _ReservationGone from err
                else:
                    raise
            else:
                raise

    async def _release(self, session: Session) -> None:
        try:
            await self.stripe.cancel(
                session.payment_intent_id, idempotency_key=self._key("cancel", session)
            )
        except StripeError as err:
            if err.code != "payment_intent_unexpected_state":
                raise
            intent = await self.stripe.get_intent(session.payment_intent_id)
            if intent.get("status") not in ("canceled", "succeeded"):
                raise

    async def _finished(self, session: Session) -> None:
        """Tell Home Assistant once: the session is over, paid for and the heater is off."""
        if (
            session.status != STATUS_FINISHED
            or not (session.settled and session.device_off_done)
            or session.event_sent
            or self._closed
        ):
            return
        session.event_sent = True
        await self._async_save()
        self.hass.bus.async_fire(
            EVENT_FINISHED,
            {
                "unit": session.unit,
                "minutes": session.minutes_used,
                "temperature": session.temperature,
                "kwh": session.kwh_used,
                "amount": session.charged_minor / 100,
                "currency": session.currency,
                "reason": session.stop_reason,
            },
        )

    # The safety net -----------------------------------------------------------

    def _refresh_price(self) -> None:
        """Fetch the spot price in the background: it must never hold a heater check back."""
        feed = self.price_feed
        if feed is None or not feed.needs_refresh():
            return
        if self._price_task is not None and not self._price_task.done():
            return

        async def _fetch() -> None:
            try:
                if await feed.async_refresh():
                    self._notify()
            except Exception:  # noqa: BLE001 - the old price is kept
                _LOGGER.exception("Unexpected error while fetching the electricity price")

        self._price_task = self.hass.async_create_background_task(_fetch(), f"{DOMAIN} price")

    async def _async_tick(self, _now: Any) -> None:
        """Safety net: expire unpaid sessions, retry failures, enforce the maximum."""
        if self._closing:
            return
        self._refresh_price()
        await self._check_all()  # every heater first ...
        await self._settle_due()  # ... and only then Stripe
        await self._save_seen()
        self._notify()

    async def _check_all(self) -> None:
        """Hold every session against its heater. The heaters do not wait for each other."""
        units = {session.unit for session in self._sessions.values()}
        await asyncio.gather(*(self._check_unit(unit) for unit in units))

    async def _check_unit(self, unit: str) -> None:
        try:
            async with self._locked(unit):
                for session in [s for s in self._sessions.values() if s.unit == unit]:
                    try:
                        await self._check_locked(session, self._now())
                    except Exception:  # noqa: BLE001 - the next session is still checked
                        _LOGGER.exception("Could not check a %s session", unit)
        except SessionError:
            return  # being unloaded

    async def _check_locked(self, session: Session, now: float) -> None:
        if session.status == STATUS_PENDING:
            if not session.device_off_done:
                # a start that was interrupted halfway (we hold the lock, so none
                # is running now): the heater may be on and nobody is paying
                await self._cancel_locked(session, "start_failed")
            elif now - session.created_at > PENDING_TIMEOUT:
                await self._cancel_locked(session, "timeout")
        elif session.status == STATUS_ACTIVE:
            if session.entity_id and self._heating(session.entity_id):
                session.seen_at = now
            self._sample_power(session, now)
            if session.ends_at is not None and now >= session.ends_at:
                await self._stop_locked(session, "max_time")
            elif self._device_is_off(session, now):
                await self._stop_locked(session, "device_off")
        elif not session.device_off_done:
            # stopped or given up, but the heater has not said that it is off: again
            session.device_off_done = await self._switch_off(session)
            if session.device_off_done:
                await self._async_save()
                await self._finished(session)

    async def _settle_due(self) -> None:
        """Take or release the money that is still owed, each session on its own."""
        due = [
            s
            for s in self._sessions.values()
            if s.status in (STATUS_FINISHED, STATUS_CANCELLED) and not s.settled
        ]
        await asyncio.gather(*(self._settle(s) for s in due), return_exceptions=True)

    def _device_is_off(self, session: Session, now: float) -> bool:
        """True once the heater has been off long enough that billing should end."""
        if not session.entity_id or session.started_at is None:
            return False
        if session.entity_id.split(".")[0] not in OFF_MEANS_STOPPED:
            return False
        state = self.hass.states.get(session.entity_id)
        if (
            state is None
            or state.state != "off"
            or now - session.started_at < DEVICE_OFF_GRACE
        ):
            self._off_since.pop(session.id, None)
            return False
        since = self._off_since.setdefault(session.id, now)
        return now - since >= DEVICE_OFF_CONFIRM


__all__ = ["Quote", "Session", "SessionError", "SessionManager", "UnitConfig", "sensor_price"]
