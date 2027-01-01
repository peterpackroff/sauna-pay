"""What the security and reliability screening found, each with the test that keeps it fixed.

Run like test_manager.py: a real Home Assistant core in local Docker, a stand-in relay and
a stand-in Stripe. The real Stripe is never contacted.
"""

import asyncio
from dataclasses import asdict
import hashlib
import hmac
import json
from pathlib import Path
import time
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

import test_manager as base
from custom_components.sauna_pay import admin_error, build_units, websocket
from custom_components.sauna_pay import manager as manager_module
from custom_components.sauna_pay.config_flow import _check_units, _other_account
from custom_components.sauna_pay.const import (
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_FINISHED,
    STATUS_PENDING,
)
from custom_components.sauna_pay.manager import SessionError, UnitConfig, sensor_price
from custom_components.sauna_pay.stripe_api import StripeError, verify_webhook_signature
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

RELAY = base.RELAY
INFRARED = base.INFRARED
TRANSLATIONS = Path(__file__).resolve().parents[1] / "custom_components/sauna_pay/translations"
# What a session saved by version 0.1.1 did not have.
NEW_FIELDS = (
    "seen_at",
    "unbilled_seconds",
    "payment_failures",
    "settle_attempts",
    "settle_retry_at",
    "settle_key",
    "link",
)


def failed_card(session, number: int) -> dict:
    """Stripe's message that a card was refused for the session's reservation."""
    return {
        "id": f"evt_{number}",
        "type": "payment_intent.payment_failed",
        "data": {"object": {"id": session.payment_intent_id}},
    }


class TwoHeaters(base.HaCase):
    """Sauna and infrared, each on its own relay."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.relay.add(INFRARED)
        self.units["infrared"] = UnitConfig("infrared", INFRARED, 2.0)

    def infrared(self) -> str:
        return self.hass.states.get(INFRARED).state


class RestartTests(base.HaCase):
    """Finding 5 and 14: what happens to a paid session when Home Assistant goes away."""

    async def test_a_paid_session_goes_on_after_a_restart_and_still_ends_on_time(self):
        session = await self.running()
        self.clock["now"] += 300
        await self.manager._async_tick(None)  # the heater is seen on, and that is written down
        await self.restart(away=60)
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        self.assertEqual(again.unbilled_seconds, 0)

        # A heater that is out of reach while Home Assistant runs is another matter than
        # Home Assistant being away: saving the settings then takes no time off the bill.
        self.relay.lose()
        self.clock["now"] += 600
        await self.manager._async_tick(None)
        await self.restart(away=10)
        again = self.manager.get(session.id)
        self.assertEqual(again.unbilled_seconds, 0)
        self.relay.back("on")
        self.assertIn(session.id, self.manager._timers)  # the stop at the end is planned again
        self.clock["now"] = again.ends_at + 1
        await self.manager._async_tick(None)
        self.assertEqual(again.status, STATUS_FINISHED)
        self.assertEqual(again.stop_reason, "max_time")
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(again.minutes_used, 30)
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 1125)

    async def test_a_heater_found_off_after_a_power_cut_ends_the_session_without_the_lost_time(self):
        session = await self.running()
        self.clock["now"] += 300
        await self.manager._async_tick(None)
        self.relay.back("off")  # the power went: the relay comes back switched off
        await self.restart(away=600)
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_ACTIVE)  # held against the heater at once ...
        self.assertEqual(again.unbilled_seconds, 600)  # ... and the time away is not paid for
        self.assertEqual(self.manager.public(again)["minutes_used"], 5)
        self.clock["now"] += 60
        await self.manager._async_tick(None)  # still off a minute later: the session ends
        self.assertEqual(again.status, STATUS_FINISHED)
        self.assertEqual(again.stop_reason, "device_off")
        self.assertEqual(again.minutes_used, 5)
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 188)
        self.assertEqual(self.relay.calls[-1], "turn_off")

    async def test_a_session_that_ran_out_while_home_assistant_was_away_is_switched_off(self):
        session = await self.running()
        self.clock["now"] += 300
        await self.manager._async_tick(None)
        await self.restart(away=3600)  # back long after the 30 minutes were over
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_FINISHED)
        self.assertEqual(again.stop_reason, "max_time")
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(again.device_off_done)
        self.assertEqual(again.minutes_used, 5)  # only up to when the heater was last seen on
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 188)

    async def test_every_session_is_checked_again_when_home_assistant_has_started(self):
        session = await self.running()
        self.clock["now"] += 300
        await self.manager._async_tick(None)
        await self.manager.async_unload()
        self.clock["now"] += 3600  # back long after the time was up ...
        self.relay.lose()  # ... and while it starts, the relay has not reported in yet
        self.hass.set_state(CoreState.starting)
        self.manager = self.make_manager()
        await self.manager.async_setup()
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_FINISHED)
        self.assertFalse(again.device_off_done)  # it could not be switched off yet
        self.relay.back("on")
        self.hass.set_state(CoreState.running)
        self.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)  # everything is in: look again
        await self.hass.async_block_till_done()
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(again.device_off_done)
        self.assertEqual(self.notes, {})

    async def test_a_session_saved_by_the_previous_version_loads_and_runs_on(self):
        session = await self.running()
        await self.manager.async_unload()
        old = {k: v for k, v in asdict(session).items() if k not in NEW_FIELDS}
        await Store(self.hass, 1, "sauna_pay.sessions").async_save({"sessions": [old]})
        await Store(self.hass, 1, "sauna_pay.seen").async_remove()
        await self.restart(away=600)
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_ACTIVE)
        self.assertEqual(again.unbilled_seconds, 0)  # paid for by the clock, as it was then
        await self.manager.async_stop(again.id)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(again.minutes_used, 10)
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 375)

    async def test_an_unload_waits_for_a_start_and_nothing_is_written_afterwards(self):
        """Finding 13: saving the settings in the middle of a start loses nothing."""
        session = await self.reserve()
        self.relay.hold = asyncio.Event()
        old = self.manager
        start = self.hass.async_create_task(old.async_confirm(session.id))
        await asyncio.sleep(0.3)
        unload = self.hass.async_create_task(old.async_unload())
        await asyncio.sleep(0.3)
        self.assertFalse(unload.done())  # the start is not finished: the unload waits for it
        self.relay.hold.set()
        await start
        await unload
        self.assertEqual(session.status, STATUS_ACTIVE)

        with self.assertRaises(SessionError) as refused:
            await old.async_stop(session.id)  # the old manager begins nothing new ...
        self.assertEqual(refused.exception.code, "not_loaded")
        session.status = STATUS_CANCELLED
        await old._async_save()  # ... and never writes again
        await self.restart()
        again = self.manager.get(session.id)
        self.assertEqual(again.status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        await self.manager.async_stop(again.id)
        self.assertEqual(self.relay.state, "off")


class LockTests(TwoHeaters):
    """Finding 7: nothing waits for Stripe or for the other heater before it switches off."""

    async def test_a_slow_stripe_never_delays_switching_the_heaters_off(self):
        sauna = await self.running("sauna")
        infrared = await self.running("infrared")
        self.stripe.hold = asyncio.Event()  # Stripe does not answer
        self.clock["now"] += 31 * 60
        tick = self.hass.async_create_task(self.manager._async_tick(None))
        await asyncio.sleep(1)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(self.infrared(), "off")
        self.assertEqual(self.stripe.captured, {})
        self.assertFalse(tick.done())
        self.stripe.hold.set()
        await tick
        self.assertEqual(
            self.stripe.captured, {sauna.payment_intent_id: 1125, infrared.payment_intent_id: 375}
        )

    async def test_a_guest_can_switch_off_while_stripe_is_slow_for_the_other_heater(self):
        sauna = await self.running("sauna")
        infrared = await self.running("infrared")
        self.stripe.hold = asyncio.Event()
        first = self.hass.async_create_task(self.manager.async_stop(sauna.id))
        await asyncio.sleep(0.5)
        self.assertEqual(self.relay.state, "off")
        self.assertFalse(first.done())  # still waiting for Stripe
        second = self.hass.async_create_task(self.manager.async_stop(infrared.id))
        await asyncio.sleep(0.5)
        self.assertEqual(self.infrared(), "off")
        self.stripe.hold.set()
        await first
        await second
        self.assertTrue(sauna.settled and infrared.settled)

    async def test_an_error_in_one_session_does_not_stop_the_check_of_the_other(self):
        sauna = await self.running("sauna")
        infrared = await self.running("infrared")
        self.clock["now"] += 31 * 60
        stop = self.manager._stop_locked

        async def broken(session, reason):
            if session.unit == "sauna":
                raise RuntimeError("unexpected")
            await stop(session, reason)

        self.stripe.errors = [StripeError("no network")]  # and the money cannot be taken yet
        with patch.object(self.manager, "_stop_locked", broken):
            with self.assertLogs(manager_module._LOGGER, "ERROR"):
                await self.manager._async_tick(None)
        self.assertEqual(self.infrared(), "off")
        self.assertEqual(infrared.status, STATUS_FINISHED)
        self.assertFalse(infrared.settled)
        self.assertEqual(sauna.status, STATUS_ACTIVE)

        # The same with the money: both payments are due now, and Stripe answers something
        # unexpected for the first one. The other one is still taken.
        self.clock["now"] += 30
        self.stripe.errors = [RuntimeError("odd answer")]
        with self.assertLogs(manager_module._LOGGER, "ERROR"):
            await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(sauna.status, STATUS_FINISHED)
        self.assertEqual((sauna.settled, infrared.settled), (False, True))
        self.clock["now"] += 60
        await self.manager._async_tick(None)
        self.assertTrue(sauna.settled and infrared.settled)

    async def test_one_address_can_hold_only_one_unpaid_reservation(self):
        """Finding 10."""
        first = await self.reserve("sauna", client="10.0.0.7")
        with self.assertRaises(SessionError) as refused:
            await self.reserve("infrared", client="10.0.0.7")
        self.assertEqual(refused.exception.code, "one_at_a_time")
        self.assertEqual(len(self.stripe.intents), 1)
        other = await self.reserve("infrared", client="10.0.0.8")  # another address may
        await self.manager.async_cancel(other.id)
        await self.manager.async_confirm(first.id)  # paid: no longer an unpaid reservation
        await self.reserve("infrared", client="10.0.0.7")


class ReservationTests(base.HaCase):
    """Findings 10, 11, 16 and 24: unpaid reservations cannot be used against the owner."""

    async def test_an_unpaid_reservation_lapses_after_five_minutes(self):
        session = await self.reserve()
        self.clock["now"] += 299
        await self.manager._async_tick(None)
        self.assertEqual(session.status, STATUS_PENDING)
        self.clock["now"] += 2
        await self.manager._async_tick(None)
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertEqual(session.stop_reason, "timeout")
        self.assertEqual(self.stripe.released, [session.payment_intent_id])

    async def test_the_owners_stop_lets_go_of_an_unpaid_reservation(self):
        session = await self.reserve()
        await self.manager.async_stop_unit("sauna")
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertEqual(session.stop_reason, "admin")
        self.assertEqual(self.stripe.released, [session.payment_intent_id])
        self.assertIsNone(self.manager.current("sauna"))
        with self.assertRaises(SessionError) as refused:
            await self.manager.async_stop_unit("sauna")
        self.assertEqual(refused.exception.code, "not_active")

    async def test_three_refused_cards_give_up_the_reservation(self):
        session = await self.reserve()
        await self.manager.async_handle_webhook(failed_card(session, 1))
        await self.manager.async_handle_webhook(failed_card(session, 1))  # sent twice: once
        await self.manager.async_handle_webhook(failed_card(session, 2))
        self.assertEqual(session.status, STATUS_PENDING)
        self.assertEqual(session.payment_failures, 2)
        for odd in (None, [], "x", {"type": "x"}, {"data": None}, {"data": {"object": "pi"}}):
            await self.manager.async_handle_webhook(odd)  # nothing Stripe sends can crash it
        await self.manager.async_handle_webhook(failed_card(session, 3))
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertEqual(session.stop_reason, "card_refused")
        self.assertEqual(self.stripe.released, [session.payment_intent_id])
        self.assertIsNone(self.manager.current("sauna"))

    async def test_unpaid_reservations_never_push_the_real_history_out(self):
        with (
            patch.object(manager_module, "UNSTARTED_LIMIT", 2),
            patch.object(manager_module, "HISTORY_LIMIT", 2),
        ):
            ran = []
            for _ in range(3):
                session = await self.running()
                self.clock["now"] += 60
                await self.manager.async_stop(session.id)
                ran.append(session.id)
                self.clock["now"] += 1
            for _ in range(4):
                session = await self.reserve()
                await self.manager.async_cancel(session.id)
                self.clock["now"] += 1
            kept = self.manager.history()
            self.assertEqual({s.id for s in kept if s.started_at is not None}, set(ran[1:]))
            self.assertEqual(len([s for s in kept if s.started_at is None]), 2)
            rows = self.manager.history_public()
            self.assertEqual(len(rows), 2)
            # finding 28: Stripe's number for the payment, so the owner can pay back
            self.assertEqual({row["payment_intent_id"] for row in rows}, {"pi_2", "pi_3"})

    async def test_a_price_of_nothing_makes_no_offer(self):
        for price in (0, -1.5, float("nan")):
            self.manager.fixed_price = price
            self.assertFalse(self.manager.unit_info("sauna")["available"])
            with self.assertRaises(SessionError) as refused:
                await self.reserve()
            self.assertEqual(refused.exception.code, "price_unavailable")
        self.manager.fixed_price = 3.0
        self.units["sauna"].power_kw = 0.0  # no power: nothing to pay for
        with self.assertRaises(SessionError) as refused:
            await self.reserve()
        self.assertEqual(refused.exception.code, "price_unavailable")
        self.units["sauna"].power_kw = 6.0
        for minutes in (True, 30.0, "30", None, 5, 185):
            with self.assertRaises(SessionError) as refused:
                self.manager.quote("sauna", minutes, None)
            self.assertEqual(refused.exception.code, "bad_duration")
        self.assertEqual(self.stripe.intents, {})


class MoneyTests(base.HaCase):
    """Finding 12: money that cannot be taken is tried again properly, and the owner is told."""

    async def test_a_failing_payment_gets_a_new_key_longer_breaks_and_a_message(self):
        session = await self.running()
        self.clock["now"] += 600
        server_error = StripeError("Stripe answered 500", status=500)
        self.stripe.errors = [server_error, server_error, server_error, StripeError("no network")]
        key = f"capture-{session.id}-375"
        await self.manager.async_stop(session.id)
        self.assertEqual(self.relay.state, "off")
        self.assertFalse(session.settled)
        self.assertEqual(self.stripe.keys, [key])
        self.assertEqual(session.settle_retry_at, self.clock["now"] + 30)
        await self.manager._async_tick(None)  # too early: Stripe is not asked again yet
        await self.manager.async_stop(session.id)  # nor when the guest presses SLUK again
        self.assertEqual(len(self.stripe.keys), 1)

        self.clock["now"] += 30
        await self.manager._async_tick(None)
        self.assertEqual(self.stripe.keys[-1], f"{key}-r1")  # a new key after a server error
        self.assertEqual(session.settle_retry_at, self.clock["now"] + 60)
        self.assertEqual(self.notes, {})

        self.clock["now"] += 60
        await self.manager._async_tick(None)
        self.assertEqual(self.stripe.keys[-1], f"{key}-r2")
        self.assertEqual(session.settle_retry_at, self.clock["now"] + 120)
        note = self.notes[f"sauna_pay_pay_{session.payment_intent_id}"]  # the third failure
        self.assertIn("kunne ikke trækkes", note)
        self.assertIn(session.payment_intent_id, note)
        self.assertIn("3,75 DKK", note)

        self.clock["now"] += 120
        await self.manager._async_tick(None)  # no answer at all this time: the key is kept
        self.assertEqual(self.stripe.keys[-1], f"{key}-r3")
        self.assertEqual(session.settle_key, 3)
        self.clock["now"] += 240
        await self.manager._async_tick(None)
        self.assertEqual(self.stripe.keys[-1], f"{key}-r3")
        self.assertTrue(session.settled)
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 375)
        self.assertEqual(self.notes, {})

    async def test_a_reservation_that_is_gone_is_reported_and_not_tried_forever(self):
        session = await self.running()
        self.clock["now"] += 600
        self.stripe.intents[session.payment_intent_id]["status"] = "canceled"
        self.stripe.errors = [
            StripeError("already canceled", code="payment_intent_unexpected_state", status=400)
        ]
        await self.manager.async_stop(session.id)
        self.assertTrue(session.settled)
        self.assertEqual(session.charged_minor, 0)
        self.assertIn(
            "ikke længere findes", self.notes[f"sauna_pay_pay_{session.payment_intent_id}"]
        )
        await self.manager._async_tick(None)
        self.assertEqual(len(self.stripe.keys), 1)

    async def test_the_check_never_waits_for_the_electricity_price(self):
        """Finding 29."""

        class SlowFeed:
            def __init__(self):
                self.asked = asyncio.Event()
                self.answer = asyncio.Event()

            def needs_refresh(self):
                return True

            def current(self):
                return None

            async def async_refresh(self):
                self.asked.set()
                await self.answer.wait()
                return True

        feed = self.manager.price_feed = SlowFeed()
        session = await self.running()
        self.clock["now"] += 31 * 60
        await asyncio.wait_for(self.manager._async_tick(None), 10)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(session.status, STATUS_FINISHED)
        self.assertTrue(feed.asked.is_set())  # the price is being fetched meanwhile
        feed.answer.set()


class PriceTests(base.HaCase):
    """Findings 15 and 21: the price sensor's unit, VAT put on once, and the owner's ceiling."""

    async def test_vat_and_addition_go_on_the_sensor_only_when_it_does_not_hold_them(self):
        self.manager.price_entity = "sensor.price"
        self.manager.price_vat = 25.0
        self.manager.price_addition = 1.0
        self.hass.states.async_set("sensor.price", "1.00", {"unit_of_measurement": "kr/kWh"})
        self.assertAlmostEqual(self.manager.price_per_kwh(), 2.5)  # as before: both on top
        self.manager.sensor_price_final = True
        self.assertAlmostEqual(self.manager.price_per_kwh(), 1.0)  # the sensor as it is
        self.assertEqual(self.manager.price_source(), "sensor")

        self.hass.states.async_set("sensor.price", "1000", {"unit_of_measurement": "DKK/MWh"})
        self.assertAlmostEqual(self.manager.price_per_kwh(), 1.0)
        self.hass.states.async_set("sensor.price", "0.20", {"unit_of_measurement": "EUR/kWh"})
        self.assertEqual(self.manager.price_source(), "fixed")  # euro is not read as kroner
        self.assertAlmostEqual(self.manager.price_per_kwh(), 3.0)

    async def test_the_owner_can_set_a_ceiling_for_the_temperature(self):
        self.hass.states.async_set(
            "input_number.sauna_temperature", "70", {"min": 40, "max": 110, "step": 5}
        )
        unit = self.units["sauna"]
        unit.temperature_entity = "input_number.sauna_temperature"
        unit.min_load = 0.5
        self.assertEqual(self.manager.temperature_range("sauna")["max"], 110)
        unit.max_temperature = 90.0
        span = self.manager.temperature_range("sauna")
        self.assertEqual((span["min"], span["max"], span["load_max"]), (40, 90, 110))
        with self.assertRaises(SessionError) as refused:
            self.manager.quote("sauna", 30, 95)
        self.assertEqual(refused.exception.code, "bad_temperature")
        # the price at 90 degrees is what it was without the ceiling
        self.assertAlmostEqual(self.manager.quote("sauna", 30, 90).load, 0.5 + 0.5 * 50 / 70)
        self.hass.states.async_set(
            "input_number.sauna_temperature", "105", {"min": 40, "max": 110, "step": 5}
        )
        self.assertEqual(self.manager.temperature_range("sauna")["current"], 90)
        unit.max_temperature = 20.0  # below what the heater can do: only its lowest is offered
        span = self.manager.temperature_range("sauna")
        self.assertEqual((span["min"], span["max"]), (40, 40))


class ShutdownTests(base.EntryCase):
    """Finding 5: shutting down, disabling and removing, as the owner decided."""

    def saved(self) -> dict:
        """The session as Home Assistant wrote it to disk when it shut down."""
        file = Path(self.temp.name) / ".storage" / "sauna_pay.sessions"
        return json.loads(file.read_text("utf-8"))["data"]["sessions"][0]

    async def test_the_heat_is_switched_off_at_shutdown_when_the_owner_has_asked_for_it(self):
        entry = await self.add_entry(stop_on_shutdown=True)
        session = await self.start(entry)
        await self.hass.async_stop()  # Home Assistant shuts down
        self.assertEqual(session.status, STATUS_FINISHED)
        self.assertEqual(session.stop_reason, "shutdown")
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(session.minutes_used, 1)
        self.assertIn(session.payment_intent_id, self.stripe.captured)
        self.assertEqual(self.saved()["status"], STATUS_FINISHED)
        self.assertTrue(self.saved()["settled"])

    async def test_a_paid_session_goes_on_over_a_shutdown_unless_the_owner_asked_otherwise(self):
        entry = await self.add_entry()  # the checkbox is off: the standard
        self.assertNotIn("stop_on_shutdown", [k for k, v in entry.options.items() if v])
        session = await self.start(entry)
        await self.hass.async_stop()
        self.assertEqual(session.status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        self.assertEqual(self.stripe.captured, {})
        self.assertEqual(self.saved()["status"], STATUS_ACTIVE)

    async def test_a_reload_keeps_the_session_and_disabling_stops_it(self):
        entry = await self.add_entry()
        session = await self.start(entry)
        await self.hass.config_entries.async_reload(entry.entry_id)  # settings were saved
        await self.hass.async_block_till_done()
        self.assertEqual(entry.runtime_data.manager.get(session.id).status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        self.assertEqual(self.stripe.captured, {})

        await self.hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await self.hass.async_block_till_done()
        self.assertEqual(self.relay.state, "off")
        self.assertIn(session.payment_intent_id, self.stripe.captured)
        await self.hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        await self.hass.async_block_till_done()
        again = entry.runtime_data.manager.get(session.id)
        self.assertEqual((again.status, again.stop_reason), (STATUS_FINISHED, "disabled"))

    async def test_removing_the_integration_stops_what_is_running(self):
        entry = await self.add_entry()
        session = await self.start(entry)
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(self.relay.state, "off")
        self.assertIn(session.payment_intent_id, self.stripe.captured)
        saved = await Store(self.hass, 1, "sauna_pay.sessions").async_load()
        self.assertEqual(saved["sessions"][0]["stop_reason"], "removed")


class OwnerTests(base.EntryCase):
    """Findings 9, 17, 18, 20 and 31: what only the owner may do."""

    def entity(self, entry, domain: str, name: str) -> str:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            domain, "sauna_pay", f"{entry.entry_id}_{name}"
        )
        self.assertIsNotNone(entity_id)
        return entity_id

    async def call(self, domain: str, service: str, entity_id: str, user) -> None:
        await self.hass.services.async_call(
            domain,
            service,
            {"entity_id": entity_id},
            blocking=True,
            context=Context(user_id=user.id),
        )
        await self.hass.async_block_till_done()

    async def test_only_an_administrator_can_stop_a_guest_close_or_change_the_link(self):
        entry = await self.add_entry()
        # the first user of all is the owner, who may do everything
        owner = await self.hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
        user = await self.hass.auth.async_create_user("House guest", group_ids=[GROUP_ID_USER])
        self.assertFalse(user.is_admin)
        stop = self.entity(entry, "button", "sauna_stop")
        new_link = self.entity(entry, "button", "new_link")
        guests_open = self.entity(entry, "switch", "guests_open")
        session = await self.start(entry)
        key = entry.data["access_key"]
        for domain, service, entity_id in (
            ("button", "press", stop),
            ("button", "press", new_link),
            ("switch", "turn_off", guests_open),
        ):
            with self.assertRaises(HomeAssistantError) as refused:
                await self.call(domain, service, entity_id, user)
            self.assertEqual(refused.exception.translation_key, "admin_only")
        self.assertEqual(session.status, STATUS_ACTIVE)
        self.assertEqual(entry.data["access_key"], key)
        self.assertEqual(self.hass.states.get(guests_open).state, "on")

        await self.call("button", "press", stop, owner)
        self.assertEqual((session.status, session.stop_reason), (STATUS_FINISHED, "admin"))
        self.assertEqual(self.relay.state, "off")

        # finding 31: the owner's error texts come from the translation files
        with self.assertRaises(HomeAssistantError) as refused:
            await self.hass.services.async_call(
                "sauna_pay", "stop", {"unit": "sauna"}, blocking=True
            )
        self.assertEqual(refused.exception.translation_domain, "sauna_pay")
        self.assertEqual(refused.exception.translation_key, "not_active")
        self.assertEqual(admin_error(SessionError("busy")).translation_key, "failed")
        self.assertEqual(
            websocket.admin_text(self.hass, "unit_busy", {"unit": "Sauna"}),
            "Sauna is in use right now. Wait until the session has ended, "
            "then press Anvend again.",
        )

        # finding 18: the sensor with the link is switched off until the owner wants it
        link = er.async_get(self.hass).async_get(self.entity(entry, "sensor", "guest_link"))
        self.assertEqual(link.disabled_by, er.RegistryEntryDisabler.INTEGRATION)

    async def test_a_new_link_shuts_the_old_one_but_a_guest_in_the_sauna_can_switch_off(self):
        entry = await self.add_entry()
        owner = await self.hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
        manager = entry.runtime_data.manager
        old = entry.data["access_key"]
        site = f"http://127.0.0.1:{self.hass.http.server_port}"
        async with aiohttp.ClientSession() as web:
            async with web.post(
                f"{site}/api/sauna_pay/{old}/sessions", json={"unit": "sauna", "max_minutes": 30}
            ) as r:
                self.assertEqual(r.status, 201)
                session_id = (await r.json())["id"]
            async with web.post(f"{site}/api/sauna_pay/{old}/sessions/{session_id}/confirm") as r:
                self.assertEqual(r.status, 200)

            await self.call("button", "press", self.entity(entry, "button", "new_link"), owner)
            new = entry.data["access_key"]
            self.assertNotEqual(new, old)
            self.assertIs(entry.runtime_data.manager, manager)  # no reload: the session runs on
            self.assertEqual(self.relay.state, "on")

            async with web.post(
                f"{site}/api/sauna_pay/{old}/sessions", json={"unit": "sauna", "max_minutes": 30}
            ) as r:
                self.assertEqual(r.status, 404)  # the old link reserves nothing
            async with web.post(f"{site}/api/sauna_pay/{old}/sessions/nobody/stop") as r:
                self.assertEqual(r.status, 404)
            async with web.get(f"{site}/sauna-pay/{new}") as r:
                self.assertEqual(r.status, 200)
            # The guest who is in the sauna still has the old link. The phone may load the
            # page again when it wakes up, and SLUK must still work.
            for address in (f"{site}/sauna-pay/{old}", f"{site}/api/sauna_pay/{old}/state"):
                async with web.get(address) as r:
                    self.assertEqual(r.status, 200)
            async with web.get(f"{site}/api/sauna_pay/{old}/sessions/{session_id}") as r:
                self.assertEqual((await r.json())["status"], STATUS_ACTIVE)
            async with web.post(f"{site}/api/sauna_pay/{old}/sessions/{session_id}/stop") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["status"], STATUS_FINISHED)
            self.assertEqual(self.relay.state, "off")
            # the session is over: now the old link opens nothing at all
            for address in (f"{site}/sauna-pay/{old}", f"{site}/api/sauna_pay/{old}/state"):
                async with web.get(address) as r:
                    self.assertEqual(r.status, 404)

    async def test_closed_for_guests_takes_no_reservations_but_lets_a_session_run(self):
        entry = await self.add_entry()
        owner = await self.hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
        manager = entry.runtime_data.manager
        guests_open = self.entity(entry, "switch", "guests_open")
        session = await self.start(entry)
        await self.call("switch", "turn_off", guests_open, owner)
        self.assertIs(entry.runtime_data.manager, manager)  # applied at once, no reload
        self.assertEqual(self.hass.states.get(guests_open).state, "off")
        self.assertEqual(session.status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        self.assertFalse(manager.unit_info("sauna")["available"])
        await manager.async_stop(session.id)
        with self.assertRaises(SessionError) as refused:
            await manager.async_create("sauna", 30)
        self.assertEqual(refused.exception.code, "closed")

        await self.hass.config_entries.async_reload(entry.entry_id)  # it survives a restart
        await self.hass.async_block_till_done()
        manager = entry.runtime_data.manager
        self.assertFalse(manager.guests_open)
        await self.call("switch", "turn_on", guests_open, owner)
        self.assertTrue(manager.guests_open)
        waiting, _secret = await manager.async_create("sauna", 30)
        await self.call("switch", "turn_off", guests_open, owner)
        with self.assertRaises(SessionError) as refused:  # reserved before, but not started
            await manager.async_confirm(waiting.id)
        self.assertEqual(refused.exception.code, "closed")
        self.assertEqual(self.relay.state, "off")
        self.assertIn(waiting.payment_intent_id, self.stripe.released)

    async def test_keys_of_another_stripe_account_are_refused_while_something_is_unfinished(self):
        entry = await self.add_entry()
        session = await self.start(entry)

        class OtherAccount:
            def __init__(self, *args):
                pass

            async def get_intent(self, intent_id):
                raise StripeError("No such payment_intent", code="resource_missing", status=404)

        target = "custom_components.sauna_pay.config_flow.StripeClient"
        with patch(target, lambda *args: self.stripe):  # a new key of the same account
            self.assertIsNone(await _other_account(self.hass, entry, "sk_test_same"))
        flows = self.hass.config_entries.flow
        accepted = AsyncMock(return_value=None)
        with (
            patch(target, OtherAccount),
            patch("custom_components.sauna_pay.config_flow._check_keys", accepted),
        ):
            flow = await flows.async_init(
                "sauna_pay", context={"source": "reconfigure", "entry_id": entry.entry_id}
            )
            flow = await flows.async_configure(
                flow["flow_id"],
                {"stripe_secret_key": "sk_test_other", "stripe_publishable_key": "pk_test_other"},
            )
            self.assertEqual(flow["errors"], {"base": "sessions_unfinished"})
            self.assertEqual(entry.data["stripe_secret_key"], "sk_test_x")
            await entry.runtime_data.manager.async_stop(session.id)  # paid: nothing is open
            self.assertIsNone(await _other_account(self.hass, entry, "sk_test_other"))
            flows.async_abort(flow["flow_id"])


class WebTests(base.EntryCase):
    """Findings 23 to 27: what the guest's phone is sent, and what it may send."""

    async def test_the_seller_texts_reach_the_page_only_when_all_is_filled_in(self):
        """Finding 27."""
        entry = await self.add_entry(seller_name="Sauna ApS", seller_address="Gaden 1")
        page = f"http://127.0.0.1:{self.hass.http.server_port}/sauna-pay/{entry.data['access_key']}"
        async with aiohttp.ClientSession() as web:
            async with web.get(page) as r:
                self.assertIn('"seller": null', await r.text())
        self.hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "seller_email": "a@example.com",
                "seller_phone": "12345678",
                "seller_vat_registered": True,
            },
        )
        await self.hass.async_block_till_done()
        async with aiohttp.ClientSession() as web:
            async with web.get(page) as r:
                html = await r.text()
        self.assertIn('"name": "Sauna ApS"', html)
        self.assertIn('"vat": true', html)
        manager = entry.runtime_data.manager
        manager.stripe = self.stripe
        session = await self.start(entry)
        self.assertEqual(manager.public(session)["reference"], session.payment_intent_id)

    async def test_wrong_input_is_refused_and_never_crashes(self):
        entry = await self.add_entry()
        manager = entry.runtime_data.manager
        api = f"http://127.0.0.1:{self.hass.http.server_port}/api/sauna_pay/{entry.data['access_key']}"
        json_type = {"Content-Type": "application/json"}
        async with aiohttp.ClientSession() as web:
            for body in (
                "not json",
                "[]",
                '"x"',
                '{"unit": "sauna"}',
                '{"unit": ["sauna"], "max_minutes": 30}',
                '{"unit": "sauna", "max_minutes": "x"}',
                '{"unit": "sauna", "max_minutes": true}',
                '{"unit": "sauna", "max_minutes": 1e999}',
                '{"unit": "sauna", "max_minutes": 30, "temperature": 1e999}',
                '{"unit": "sauna", "max_minutes": 30, "temperature": {}}',
            ):
                async with web.post(f"{api}/sessions", data=body, headers=json_type) as r:
                    self.assertEqual((r.status, (await r.json())["error"]), (400, "bad_request"), body)
            odd = {"Content-Type": "application/json; charset=no-such-charset"}
            async with web.post(f"{api}/sessions", data=b"{}", headers=odd) as r:
                self.assertEqual(r.status, 400)
            async with web.post(f"{api}/sessions", json={"unit": "x", "max_minutes": 30}) as r:
                self.assertEqual((r.status, (await r.json())["error"]), (400, "unknown_unit"))
            self.assertEqual(self.stripe.intents, {})

            async with web.get(f"{api}/state") as r:
                state = await r.json()
                self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])
            self.assertEqual(state["max_minutes"], 180)  # finding 27: the real maximum
            self.assertEqual(state["minimum_minor"], 250)  # finding 23: the least that is charged
            self.assertTrue(state["open"])
            manager.fixed_price = 0
            async with web.get(f"{api}/state") as r:
                self.assertFalse((await r.json())["units"][0]["available"])
            async with web.post(f"{api}/sessions", json={"unit": "sauna", "max_minutes": 30}) as r:
                self.assertEqual((r.status, (await r.json())["error"]), (503, "price_unavailable"))

    async def test_the_page_says_where_its_content_may_come_from(self):
        """Finding 26."""
        entry = await self.add_entry()
        page = f"http://127.0.0.1:{self.hass.http.server_port}/sauna-pay/{entry.data['access_key']}"
        async with aiohttp.ClientSession() as web:
            async with web.get(page) as r:
                self.assertEqual(r.status, 200)
                policy = dict(
                    part.strip().split(" ", 1)
                    for part in r.headers["Content-Security-Policy"].split(";")
                )
                html = await r.text()
            async with web.get(page) as r:
                other = r.headers["Content-Security-Policy"]
        self.assertEqual(policy["default-src"], "'none'")
        self.assertEqual(policy["frame-ancestors"], "'none'")
        nonce, *hosts = policy["script-src"].split()
        self.assertTrue(nonce.startswith("'nonce-") and len(nonce) > 20)
        self.assertEqual(hosts, ["https://js.stripe.com", "https://*.js.stripe.com"])
        self.assertNotIn("unsafe-inline", policy["script-src"])
        self.assertIn("https://api.stripe.com", policy["connect-src"])
        self.assertIn("https://hooks.stripe.com", policy["frame-src"])
        # every script on the page carries the nonce of this answer, and each answer has its own
        self.assertEqual(html.count("<script"), 3)
        self.assertEqual(html.count(f'nonce="{nonce[7:-1]}"'), 3)
        self.assertNotIn("__NONCE__", html)
        self.assertNotIn(nonce, other)
        self.assertNotIn("3 timer", html)  # finding 27: no maximum written as fixed text

    async def test_stripe_gets_its_answer_only_when_the_event_is_dealt_with(self):
        """Finding 25 (and 11 over the web)."""
        entry = await self.add_entry(webhook_secret="whsec_test")
        manager = entry.runtime_data.manager
        session, _secret = await manager.async_create("sauna", 30)
        hook = f"http://127.0.0.1:{self.hass.http.server_port}/api/sauna_pay/webhook"

        def signed(event: dict) -> dict:
            payload = json.dumps(event).encode()
            stamp = str(int(time.time()))
            signature = hmac.new(
                b"whsec_test", f"{stamp}.".encode() + payload, hashlib.sha256
            ).hexdigest()
            return {"data": payload, "headers": {"Stripe-Signature": f"t={stamp},v1={signature}"}}

        reserved = {
            "id": "evt_start",
            "type": "payment_intent.amount_capturable_updated",
            "data": {"object": {"id": session.payment_intent_id}},
        }
        async with aiohttp.ClientSession() as web:
            async with web.post(hook, data=b"{}", headers={"Stripe-Signature": "t=1,v1=x"}) as r:
                self.assertEqual(r.status, 400)
            self.stripe.down = True  # the payment cannot be looked up: nothing is decided
            async with web.post(hook, **signed(reserved)) as r:
                self.assertEqual(r.status, 503)  # so Stripe sends the event again
            self.assertEqual(session.status, STATUS_PENDING)
            self.stripe.down = False
            async with web.post(hook, **signed(reserved)) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(session.status, STATUS_ACTIVE)  # started before the answer
            self.assertEqual(self.relay.state, "on")
            await manager.async_stop(session.id)

            waiting, _secret = await manager.async_create("sauna", 30)
            for number in (1, 2, 3):
                async with web.post(hook, **signed(failed_card(waiting, number))) as r:
                    self.assertEqual(r.status, 200)
            self.assertEqual(waiting.status, STATUS_CANCELLED)
            self.assertIn(waiting.payment_intent_id, self.stripe.released)


class SetupTests(unittest.TestCase):
    """Findings 15, 19, 22, 24 and 31, where no Home Assistant is needed."""

    def test_the_price_sensors_unit_is_understood_or_the_sensor_is_left_alone(self):
        for value, unit, price in (
            ("1.5", "kr/kWh", 1.5),
            ("1.5", "DKK/kWh", 1.5),
            ("1.5", "", 1.5),
            ("1.5", None, 1.5),
            ("150", "øre/kWh", 1.5),
            ("150", "Øre/kWh", 1.5),
            ("1500", "DKK/MWh", 1.5),
            ("1500", "kr/MWh", 1.5),
            ("0.2", "EUR/kWh", None),
            ("0.2", "€/kWh", None),
            ("20", "cent/kWh", None),
            ("20", "c/kWh", None),
            ("2", "SEK/kWh", None),
            ("2", "NOK/kWh", None),
            ("0.2", "USD/kWh", None),
            ("200", "EUR/MWh", None),
            ("-0.1", "kr/kWh", None),
            ("nan", "kr/kWh", None),
            ("inf", "kr/kWh", None),
            ("unknown", "kr/kWh", None),
            (None, "kr/kWh", None),
        ):
            with self.subTest(value=value, unit=unit):
                found = sensor_price(value, unit)
                if price is None:
                    self.assertIsNone(found)
                else:
                    self.assertAlmostEqual(found, price)

    def test_one_switch_cannot_run_both_heaters(self):
        chosen = {
            "sauna_entity": "switch.heat",
            "sauna_power_kw": 6,
            "infrared_entity": "switch.heat",
            "infrared_power_kw": 2,
            "fixed_price_kwh": 3,
        }
        self.assertEqual(_check_units(chosen, "pk_test_x"), "same_entity")
        self.assertEqual(list(build_units(chosen)), ["sauna"])  # an older setup: one is left out
        chosen["infrared_entity"] = "switch.other"
        self.assertIsNone(_check_units(chosen, "pk_test_x"))
        self.assertEqual(list(build_units(chosen)), ["sauna", "infrared"])
        chosen["sauna_max_temperature"] = 90
        self.assertEqual(build_units(chosen)["sauna"].max_temperature, 90.0)
        self.assertIsNone(build_units(chosen)["infrared"].max_temperature)
        chosen["fixed_price_kwh"] = 0
        self.assertEqual(_check_units(chosen, "pk_test_x"), "no_price")

    def test_real_cards_need_an_encrypted_link(self):
        chosen = {"sauna_entity": "switch.heat", "sauna_power_kw": 6, "fixed_price_kwh": 3}
        home = "http://homeassistant.local:8123"
        self.assertIsNone(_check_units(chosen, "pk_test_x", home))  # test cards: anything goes
        self.assertEqual(_check_units(chosen, "pk_live_x", home), "https_required")
        self.assertEqual(_check_units(chosen, "pk_live_x", ""), "https_required")
        self.assertIsNone(_check_units(chosen, "pk_live_x", "https://example.ui.nabu.casa"))
        chosen["public_url"] = "http://sauna.example"
        self.assertEqual(
            _check_units(chosen, "pk_live_x", "https://example.ui.nabu.casa"), "https_required"
        )
        chosen["public_url"] = "https://sauna.example"
        self.assertIsNone(_check_units(chosen, "pk_live_x", home))
        chosen["public_url"] = "sauna.example"
        self.assertEqual(_check_units(chosen, "pk_test_x", home), "invalid_url")

    def test_an_odd_signature_is_refused_without_an_error(self):
        payload = b'{"id": "evt_1"}'
        good = hmac.new(b"whsec", b"100." + payload, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_signature(payload, f"t=100,v1={good}", "whsec", now=100))
        for header in ("t=100,v1=æøå", "t=100,v1=", "t=x,v1=1", "v1=1", "", None, "t=100,v1=\udcff"):
            self.assertFalse(verify_webhook_signature(payload, header, "whsec", now=100), header)

    def test_both_languages_have_the_same_texts(self):
        def keys(node, path=""):
            if not isinstance(node, dict):
                return {path}
            return set().union(*(keys(value, f"{path}/{key}") for key, value in node.items()))

        danish = json.loads((TRANSLATIONS / "da.json").read_text("utf-8"))
        english = json.loads((TRANSLATIONS / "en.json").read_text("utf-8"))
        self.assertEqual(keys(danish), keys(english))
        for texts in (danish, english):
            self.assertEqual(
                keys(texts["config"]["step"]["units"]), keys(texts["options"]["step"]["init"])
            )
            for key in ("stop_on_shutdown", "sensor_price_final", "sauna_max_temperature"):
                self.assertIn(key, texts["options"]["step"]["init"]["data"])
                self.assertIn(key, texts["options"]["step"]["init"]["data_description"])
            for key in ("admin_only", "not_active", "not_loaded", "unit_busy", "no_samples"):
                self.assertIn(key, texts["exceptions"])
        self.assertEqual(
            danish["options"]["step"]["init"]["data"]["stop_on_shutdown"],
            "Sluk varmen, når Home Assistant lukker ned",
        )
        self.assertEqual(
            danish["options"]["step"]["init"]["data"]["sensor_price_final"],
            "Prissensoren er allerede inkl. moms og afgifter",
        )
        self.assertEqual(danish["entity"]["switch"]["guests_open"]["name"], "Åben for gæster")


if __name__ == "__main__":
    unittest.main()
