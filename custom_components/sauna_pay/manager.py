"""Price the session, reserve the money, run the heater, take payment for what was used."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import timedelta
import logging
import math
import secrets
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (
    DEVICE_OFF_CONFIRM,
    DEVICE_OFF_GRACE,
    DEVICE_OFF_WAIT,
    DEVICE_ON_WAIT,
    DOMAIN,
    EVENT_FINISHED,
    HISTORY_LIMIT,
    MIN_MINUTES,
    MINUTE_STEP,
    OFF_MEANS_STOPPED,
    PENDING_TIMEOUT,
    SIGNAL_UPDATE,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_FINISHED,
    STATUS_PENDING,
    STORAGE_KEY,
    STORAGE_VERSION,
    STRIPE_MINIMUM_MINOR,
    TICK_SECONDS,
    UNIT_LABELS,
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
    "device_unavailable": "Kan ikke tændes lige nu. Prøv igen om lidt.",
    "price_unavailable": "Prisen kan ikke beregnes lige nu. Prøv igen om lidt.",
    "payment_unavailable": "Betalingen kan ikke startes lige nu. Prøv igen om lidt.",
    "not_found": "Sessionen findes ikke.",
    "not_pending": "Sessionen kan ikke startes igen.",
    "payment_not_ready": "Betalingen er ikke gennemført endnu.",
    "start_failed": "Kunne ikke tænde. Dit kort er ikke belastet.",
    "not_active": "Sessionen kører ikke.",
}


class SessionError(Exception):
    """A request the guest (or an admin) can understand and retry."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message or MESSAGES.get(code, code)


@dataclass
class UnitConfig:
    """What one heater is wired to and how much power it draws."""

    unit: str
    entity_id: str
    power_kw: float
    min_load: float = 1.0  # share of full power at the lowest temperature (0-1)
    temperature_entity: str | None = None
    energy_entity: str | None = None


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


class SessionManager:
    """Owns all sessions; every change happens under one lock."""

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
        price_feed: SpotPriceFeed | None = None,
        markup_percent: float,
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
        self.price_feed = price_feed
        self.markup_percent = markup_percent
        self._now = now
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._off_since: dict[str, float] = {}
        self._off_alerts: set[str] = set()  # heaters the owner was told we cannot switch off
        self._unsub_tick: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------ setup

    async def async_setup(self) -> None:
        data = await self._store.async_load() or {}
        for raw in data.get("sessions", []):
            session = Session.from_dict(raw)
            self._sessions[session.id] = session
        for session in self._sessions.values():
            if session.status == STATUS_ACTIVE:
                self._schedule_stop(session)
        self._unsub_tick = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=TICK_SECONDS)
        )
        await self._async_tick(None)

    async def async_unload(self) -> None:
        if self._unsub_tick:
            self._unsub_tick()
            self._unsub_tick = None
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()

    async def _async_save(self) -> None:
        finished = [
            s
            for s in self._sessions.values()
            if s.status in (STATUS_FINISHED, STATUS_CANCELLED) and s.settled and s.device_off_done
        ]
        if len(finished) > HISTORY_LIMIT:
            finished.sort(key=lambda s: s.created_at)
            for old in finished[: len(finished) - HISTORY_LIMIT]:
                del self._sessions[old.id]
        await self._store.async_save(
            {"sessions": [asdict(s) for s in self._sessions.values()]}
        )

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # ---------------------------------------------------------------- pricing

    def _sensor_price(self) -> float | None:
        """kr/kWh from the chosen price sensor, if it has a usable value."""
        state = self.hass.states.get(self.price_entity) if self.price_entity else None
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if value < 0:
            return None
        unit = str(state.attributes.get("unit_of_measurement", "")).lower()
        if "øre" in unit or "ore" in unit or "cent" in unit:
            value /= 100
        return value

    def price_source(self) -> str | None:
        """Where the price comes from right now: sensor, api, fixed (or None)."""
        if self._sensor_price() is not None:
            return "sensor"
        if self.price_feed is not None and self.price_feed.current() is not None:
            return "api"
        return "fixed" if self.fixed_price is not None else None

    def price_per_kwh(self) -> float:
        """What a kWh costs us right now, taxes and fees included (kr).

        A sensor or the built-in spot price gets the fixed addition (tariffs) and
        VAT on top; a fixed price is taken as it is.
        """
        source = self.price_source()
        if source == "fixed":
            return float(self.fixed_price)
        if source is None:
            raise SessionError("price_unavailable")
        base = self._sensor_price() if source == "sensor" else self.price_feed.current()
        return (base + self.price_addition) * (1 + self.price_vat / 100)

    def temperature_entity(self, unit: str) -> str | None:
        """The entity whose target temperature the guest's degrees are written to."""
        config = self.units[unit]
        if config.temperature_entity:
            return config.temperature_entity
        if config.entity_id.startswith("climate."):
            return config.entity_id
        return None

    def temperature_range(self, unit: str) -> dict[str, int] | None:
        """Lowest, highest, step and current target in whole degrees, if the heater has one."""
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
        if low is None or high is None:
            return None
        low, high = math.ceil(float(low)), math.floor(float(high))
        if high <= low:
            return None
        step = max(1, round(float(step)))
        if current is None:
            current = (low + high) / 2
        current = min(max(round(float(current)), low), high)
        return {"min": low, "max": high, "step": step, "current": current}

    def _per_minute(self, config: UnitConfig, price: float, markup: float, load: float) -> float:
        return config.power_kw * price * (1 + markup / 100) * load * 100 / 60

    def min_minutes(self, unit: str) -> int:
        """Shortest session whose price Stripe will accept (at the cheapest temperature)."""
        config = self.units[unit]
        per_minute = self._per_minute(
            config, self.price_per_kwh(), self.markup_percent, config.min_load
        )
        wanted = MIN_MINUTES
        minimum = STRIPE_MINIMUM_MINOR.get(self.currency, 0)
        if per_minute > 0 and minimum:
            wanted = max(wanted, math.ceil(minimum / per_minute))
        step = MINUTE_STEP
        return min(self.max_minutes, math.ceil(wanted / step) * step)

    def quote(self, unit: str, minutes: int, temperature: int | None) -> Quote:
        """The price of `minutes` at `temperature`, with today's electricity price."""
        config = self.units.get(unit)
        if config is None:
            raise SessionError("unknown_unit")
        if not isinstance(minutes, int) or not (
            self.min_minutes(unit) <= minutes <= self.max_minutes
        ):
            raise SessionError("bad_duration")
        span = self.temperature_range(unit)
        if span is None:
            temperature = None
        else:
            if temperature is None:
                temperature = span["current"]
            if not isinstance(temperature, int) or not span["min"] <= temperature <= span["max"]:
                raise SessionError("bad_temperature")
        price = self.price_per_kwh()
        load = (
            load_factor(config.min_load, temperature, span["min"], span["max"])
            if span
            else 1.0
        )
        per_minute = self._per_minute(config, price, self.markup_percent, load)
        hold = math.ceil(round(per_minute * minutes, 6))
        return Quote(per_minute, hold, price, self.markup_percent, load, temperature)

    def unit_info(self, unit: str) -> dict[str, Any]:
        """Everything the guest's sliders need to show a live price."""
        config = self.units[unit]
        info: dict[str, Any] = {
            "id": unit,
            "label": UNIT_LABELS[unit],
            "busy": self.current(unit) is not None,
            "available": self._heating(config.entity_id) is not None,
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

    def history(self) -> list[Session]:
        """Newest first; only sessions that really ran or were paid for."""
        return sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True)

    def billed_minutes(self, session: Session) -> int:
        """Minutes charged so far (running) or in total (stopped)."""
        if session.status == STATUS_FINISHED:
            return session.minutes_used
        if session.status != STATUS_ACTIVE or session.started_at is None:
            return 0
        return minutes_for(self._now() - session.started_at, session.max_minutes)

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
            "amount_minor": (
                session.charged_minor
                if session.status == STATUS_FINISHED
                else self._amount_for(session, minutes)
            ),
            "stop_reason": session.stop_reason,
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
                }
            )
        return rows

    # ---------------------------------------------------------- guest actions

    async def async_create(
        self, unit: str, max_minutes: int, temperature: int | None = None
    ) -> tuple[Session, str]:
        """Reserve the full price for `max_minutes` (nothing is taken yet)."""
        config = self.units.get(unit)
        if config is None:
            raise SessionError("unknown_unit")
        quote = self.quote(unit, max_minutes, temperature)
        if self._heating(config.entity_id) is None:
            # never take a reservation for a heater we cannot reach
            raise SessionError("device_unavailable")
        async with self._lock:
            if self.current(unit) is not None:
                raise SessionError("busy")
            session_id = secrets.token_urlsafe(16)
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
            except StripeError as err:
                _LOGGER.error("Stripe could not create the reservation: %s", err.message)
                raise SessionError("payment_unavailable") from err
            session = Session(
                id=session_id,
                unit=unit,
                payment_intent_id=intent["id"],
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
            )
            self._sessions[session_id] = session
            await self._async_save()
        self._notify()
        return session, intent["client_secret"]

    async def async_confirm(self, session_id: str) -> Session:
        """The card is reserved: check with Stripe, then switch the heater on."""
        async with self._lock:
            session = self._require(session_id)
            if session.status == STATUS_ACTIVE:
                return session
            if session.status != STATUS_PENDING:
                raise SessionError("not_pending")
            try:
                intent = await self.stripe.get_intent(session.payment_intent_id)
            except StripeError as err:
                raise SessionError("payment_unavailable") from err
            if (
                intent.get("status") != "requires_capture"
                or intent.get("amount_capturable") != session.hold_minor
            ):
                raise SessionError("payment_not_ready")
            other = self._other_running(session)
            if other is not None:
                await self._cancel_locked(session, "busy")
                raise SessionError("busy")
            config = self.units.get(session.unit)
            if config is None:
                await self._cancel_locked(session, "unit_removed")
                raise SessionError("unknown_unit")
            if self._heating(config.entity_id) is None:
                # Home Assistant skips a device it cannot reach without any error, so the
                # guest would pay for a heater that never came on.
                _LOGGER.error("%s cannot be reached; not starting", config.entity_id)
                await self._cancel_locked(session, "start_failed")
                raise SessionError("start_failed")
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
                raise SessionError("start_failed") from err
            now = self._now()
            session.status = STATUS_ACTIVE
            session.started_at = now
            session.ends_at = now + session.max_minutes * 60
            session.energy_entity = config.energy_entity
            session.energy_start = self._read_energy_kwh(config.energy_entity)
            session.last_sample = now
            await self._async_save()
            self._schedule_stop(session)
        self._notify()
        return session

    async def async_stop(self, session_id: str, reason: str = "guest") -> Session:
        """Stop the heater and take payment for the minutes used."""
        async with self._lock:
            session = self._require(session_id)
            if session.status == STATUS_PENDING:
                await self._cancel_locked(session, "guest_cancelled")
            elif session.status == STATUS_ACTIVE:
                await self._stop_locked(session, reason)
        self._notify()
        return session

    async def async_cancel(self, session_id: str) -> Session:
        """Give up before the heater started: release the reservation."""
        async with self._lock:
            session = self._require(session_id)
            if session.status != STATUS_PENDING:
                raise SessionError("not_pending")
            await self._cancel_locked(session, "guest_cancelled")
        self._notify()
        return session

    async def async_stop_unit(self, unit: str, reason: str = "admin") -> Session:
        session = next(
            (
                s
                for s in self._sessions.values()
                if s.unit == unit and s.status == STATUS_ACTIVE
            ),
            None,
        )
        if session is None:
            raise SessionError("not_active")
        return await self.async_stop(session.id, reason)

    async def async_handle_webhook(self, event: dict[str, Any]) -> None:
        """Stripe says the card was reserved: start even if the page was closed."""
        if event.get("type") != "payment_intent.amount_capturable_updated":
            return
        intent_id = (event.get("data", {}).get("object") or {}).get("id")
        session = next(
            (
                s
                for s in self._sessions.values()
                if s.payment_intent_id == intent_id and s.status == STATUS_PENDING
            ),
            None,
        )
        if session is None:
            return
        try:
            await self.async_confirm(session.id)
        except SessionError as err:
            _LOGGER.warning("Webhook could not start %s: %s", session.id, err.code)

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
        if session.ends_at is None:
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
            stopped - session.started_at, session.max_minutes
        )
        session.charged_minor = self._amount_for(session, session.minutes_used)
        session.status = STATUS_FINISHED
        await self._async_save()
        await self._settle_locked(session)

    async def _settle_locked(self, session: Session) -> None:
        """Switch the heater off and take (or release) the money; retried by the tick."""
        if not session.device_off_done:
            session.device_off_done = await self._switch_off(session)
        if not session.settled:
            try:
                await self._capture(session)
                session.settled = True
                session.error = None
            except StripeError as err:
                session.error = err.message
                _LOGGER.error(
                    "Could not take payment for session %s (will retry): %s",
                    session.id,
                    err.message,
                )
        await self._async_save()
        if session.settled and session.device_off_done and not session.event_sent:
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
        self._notify()

    async def _capture(self, session: Session) -> None:
        amount = session.charged_minor
        if amount <= 0:
            await self._release(session)
            return
        try:
            await self.stripe.capture(
                session.payment_intent_id,
                amount,
                idempotency_key=f"capture-{session.id}-{amount}",
            )
        except StripeError as err:
            minimum = STRIPE_MINIMUM_MINOR.get(session.currency)
            if (
                err.code == "amount_too_small"
                and minimum
                and amount < minimum <= session.hold_minor
            ):
                session.charged_minor = minimum
                await self.stripe.capture(
                    session.payment_intent_id,
                    minimum,
                    idempotency_key=f"capture-{session.id}-{minimum}",
                )
            elif err.code == "payment_intent_unexpected_state":
                intent = await self.stripe.get_intent(session.payment_intent_id)
                if intent.get("status") != "succeeded":
                    raise
                session.charged_minor = intent.get("amount_received", amount)
            else:
                raise

    async def _release(self, session: Session) -> None:
        try:
            await self.stripe.cancel(
                session.payment_intent_id, idempotency_key=f"cancel-{session.id}"
            )
        except StripeError as err:
            if err.code != "payment_intent_unexpected_state":
                raise
            intent = await self.stripe.get_intent(session.payment_intent_id)
            if intent.get("status") not in ("canceled", "succeeded"):
                raise

    async def _cancel_locked(self, session: Session, reason: str) -> None:
        """Release a reservation that never turned into a running heater; retried by the tick."""
        session.status = STATUS_CANCELLED
        session.stop_reason = reason
        if not session.device_off_done:
            # the start was given up after the heater may already have been switched on
            session.device_off_done = await self._switch_off(session)
        if not session.settled:
            try:
                await self._release(session)
                session.settled = True
                session.error = None
            except StripeError as err:
                session.error = err.message
                _LOGGER.error(
                    "Could not release the reservation for %s (will retry): %s",
                    session.id,
                    err.message,
                )
        await self._async_save()
        self._notify()

    async def _async_tick(self, _now: Any) -> None:
        """Safety net: expire unpaid sessions, retry failures, enforce the maximum."""
        if self.price_feed is not None and self.price_feed.needs_refresh():
            await self.price_feed.async_refresh()
        async with self._lock:
            now = self._now()
            for session in list(self._sessions.values()):
                if session.status == STATUS_PENDING:
                    if not session.device_off_done:
                        # a start that was interrupted halfway (we hold the lock, so none
                        # is running now): the heater may be on and nobody is paying
                        await self._cancel_locked(session, "start_failed")
                    elif now - session.created_at > PENDING_TIMEOUT:
                        await self._cancel_locked(session, "timeout")
                elif session.status == STATUS_ACTIVE:
                    self._sample_power(session, now)
                    if session.ends_at is not None and now >= session.ends_at:
                        await self._stop_locked(session, "max_time")
                    elif self._device_is_off(session, now):
                        await self._stop_locked(session, "device_off")
                elif session.status == STATUS_FINISHED:
                    if not (session.device_off_done and session.settled):
                        await self._settle_locked(session)
                elif session.status == STATUS_CANCELLED and not (
                    session.device_off_done and session.settled
                ):
                    await self._cancel_locked(session, session.stop_reason or "timeout")
        self._notify()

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


__all__ = ["Quote", "Session", "SessionError", "SessionManager", "UnitConfig"]
