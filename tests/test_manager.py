"""The heater must never be left on: run against a real Home Assistant core in local Docker.

No real relay and no real Stripe account are touched. Home Assistant's own on/off services
are replaced by a stand-in relay that can go out of reach, ignore a command or answer late.
"""

import asyncio
from contextlib import suppress
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.sauna_pay import build_units, http
from custom_components.sauna_pay import manager as manager_module
from custom_components.sauna_pay.config_flow import _check_units
from custom_components.sauna_pay.const import (
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_FINISHED,
    STATUS_PENDING,
)
from custom_components.sauna_pay.manager import SessionError, SessionManager, UnitConfig
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant

RELAY = "switch.sauna_relay"


class Relay:
    """A stand-in for the relay behind the heater."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.reachable = True
        self.obeys = True
        self.hold: asyncio.Event | None = None  # set to make "on" answer late
        self.calls: list[str] = []
        hass.states.async_set(RELAY, "off")
        hass.services.async_register("homeassistant", "turn_on", self.handle)
        hass.services.async_register("homeassistant", "turn_off", self.handle)

    @property
    def state(self) -> str:
        return self.hass.states.get(RELAY).state

    def lose(self) -> None:
        self.reachable = False
        self.hass.states.async_set(RELAY, "unavailable")

    def back(self, state: str) -> None:
        self.reachable = True
        self.hass.states.async_set(RELAY, state)

    async def handle(self, call) -> None:
        self.calls.append(call.service)
        if not self.reachable:
            return  # Home Assistant skips an unreachable entity without any error
        if self.obeys:
            self.hass.states.async_set(RELAY, "on" if call.service == "turn_on" else "off")
        if call.service == "turn_on" and self.hold is not None:
            await self.hold.wait()


class Stripe:
    """A stand-in for Stripe: every card is accepted."""

    def __init__(self) -> None:
        self.intents: dict[str, dict] = {}
        self.captured: dict[str, int] = {}
        self.released: list[str] = []

    async def create_intent(self, *, amount, currency, description, metadata, idempotency_key):
        intent_id = f"pi_{len(self.intents) + 1}"
        self.intents[intent_id] = {
            "id": intent_id,
            "status": "requires_capture",
            "amount_capturable": amount,
            "client_secret": "secret",
        }
        return self.intents[intent_id]

    async def get_intent(self, intent_id):
        return self.intents[intent_id]

    async def capture(self, intent_id, amount, idempotency_key):
        self.captured[intent_id] = amount
        self.intents[intent_id]["status"] = "succeeded"

    async def cancel(self, intent_id, idempotency_key):
        self.released.append(intent_id)
        self.intents[intent_id]["status"] = "canceled"


class HaCase(unittest.IsolatedAsyncioTestCase):
    """A real Home Assistant core with the stand-in relay and the stand-in Stripe."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        self.hass.loop.set_debug(False)
        loader.async_setup(self.hass)
        config = {
            "homeassistant": {
                "name": "Test",
                "time_zone": "Europe/Copenhagen",
                "latitude": 55.0,
                "longitude": 12.0,
                "elevation": 0,
                "unit_system": "metric",
                "country": "DK",
            },
            "persistent_notification": {},
        }
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        await self.hass.async_start()
        await self.hass.async_block_till_done()

        self.notes: dict[str, str] = {}
        for name, fake in (
            ("async_create", self._note),
            ("async_dismiss", lambda hass, notification_id: self.notes.pop(notification_id, None)),
        ):
            patcher = patch(f"homeassistant.components.persistent_notification.{name}", fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("DEVICE_ON_WAIT", "DEVICE_OFF_WAIT"):
            patcher = patch.object(manager_module, name, 0.6)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.relay = Relay(self.hass)
        self.stripe = Stripe()
        self.clock = {"now": 1_800_000_000.0}
        self.manager = SessionManager(
            self.hass,
            self.stripe,
            {"sauna": UnitConfig("sauna", RELAY, 6.0)},
            currency="dkk",
            max_minutes=180,
            price_entity=None,
            fixed_price=3.0,
            markup_percent=25,
            now=lambda: self.clock["now"],
        )
        await self.manager.async_setup()

    async def asyncTearDown(self):
        await self.manager.async_unload()
        await self.hass.async_stop()
        self.temp.cleanup()

    def _note(self, hass, message, title=None, notification_id=None):
        self.notes[notification_id] = message

    async def reserve(self):
        session, _secret = await self.manager.async_create("sauna", 30)
        return session

    async def running(self):
        session = await self.reserve()
        await self.manager.async_confirm(session.id)
        return session


class ManagerTests(HaCase):
    # --- the normal round ---------------------------------------------------------------------

    async def test_start_and_stop_switch_the_relay_and_take_the_money(self):
        session = await self.running()
        self.assertEqual(session.status, STATUS_ACTIVE)
        self.assertEqual(self.relay.state, "on")
        self.clock["now"] += 600
        await self.manager.async_stop(session.id)
        self.assertEqual(session.status, STATUS_FINISHED)
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(session.device_off_done)
        self.assertEqual(self.stripe.captured[session.payment_intent_id], 375)
        self.assertIsNone(self.manager.current("sauna"))
        self.assertEqual(self.notes, {})

    # --- a relay that is out of reach ---------------------------------------------------------

    async def test_no_reservation_is_taken_for_a_relay_out_of_reach(self):
        self.relay.lose()
        self.assertFalse(self.manager.unit_info("sauna")["available"])
        with self.assertRaises(SessionError) as refused:
            await self.reserve()
        self.assertEqual(refused.exception.code, "device_unavailable")
        self.assertEqual(self.stripe.intents, {})

    async def test_the_guest_is_not_charged_when_the_relay_drops_out_before_the_start(self):
        session = await self.reserve()
        self.relay.lose()
        with self.assertRaises(SessionError) as refused:
            await self.manager.async_confirm(session.id)
        self.assertEqual(refused.exception.code, "start_failed")
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertEqual(self.stripe.released, [session.payment_intent_id])
        self.assertEqual(self.stripe.captured, {})
        self.assertEqual(self.relay.calls, [])

    async def test_a_relay_that_never_comes_on_is_switched_off_and_not_charged(self):
        session = await self.reserve()
        self.relay.obeys = False
        with self.assertRaises(SessionError) as refused:
            await self.manager.async_confirm(session.id)
        self.assertEqual(refused.exception.code, "start_failed")
        self.assertEqual(self.relay.calls, ["turn_on", "turn_off"])
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertTrue(session.device_off_done)
        self.assertEqual(self.stripe.released, [session.payment_intent_id])
        self.assertIsNone(self.manager.current("sauna"))

    async def test_a_relay_out_of_reach_at_the_stop_is_not_counted_as_off(self):
        session = await self.running()
        self.clock["now"] += 600
        self.relay.lose()
        await self.manager.async_stop(session.id)
        self.assertEqual(session.status, STATUS_FINISHED)
        self.assertFalse(session.device_off_done)
        self.assertTrue(session.settled)  # the guest pays for the minutes used, no more
        self.assertIs(self.manager.current("sauna"), session)  # nobody else can start it
        self.assertIn("kunne ikke slukkes", self.notes["sauna_pay_off_sauna"])
        with self.assertRaises(SessionError) as refused:
            await self.reserve()
        self.assertEqual(refused.exception.code, "device_unavailable")

        self.relay.back("on")  # the relay is reachable again and the heater is still on
        with self.assertRaises(SessionError) as refused:
            await self.reserve()
        self.assertEqual(refused.exception.code, "busy")
        await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(session.device_off_done)
        self.assertIsNone(self.manager.current("sauna"))
        self.assertEqual(self.notes, {})

    async def test_a_relay_that_ignores_off_is_tried_again(self):
        session = await self.running()
        self.relay.obeys = False
        await self.manager.async_stop(session.id)
        self.assertFalse(session.device_off_done)
        self.assertEqual(self.relay.state, "on")
        self.relay.obeys = True
        await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(session.device_off_done)

    async def test_the_maximum_time_with_the_relay_out_of_reach_keeps_trying(self):
        session = await self.running()
        self.relay.lose()
        self.clock["now"] += 31 * 60
        await self.manager._async_tick(None)
        self.assertEqual(session.status, STATUS_FINISHED)
        self.assertEqual(session.minutes_used, 30)
        self.assertFalse(session.device_off_done)
        self.relay.back("on")
        await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertTrue(session.device_off_done)

    async def test_a_relay_removed_from_home_assistant_is_reported_and_frees_the_unit(self):
        session = await self.running()
        self.hass.states.async_remove(RELAY)
        await self.manager.async_stop(session.id)
        self.assertTrue(session.device_off_done)
        self.assertIn("findes ikke længere", self.notes["sauna_pay_off_sauna"])

    # --- a start that is cut in half ----------------------------------------------------------

    async def test_an_interrupted_start_switches_the_heater_off_again(self):
        session = await self.reserve()
        self.relay.hold = asyncio.Event()
        start = self.hass.async_create_task(self.manager.async_confirm(session.id))
        await asyncio.sleep(0.2)
        self.assertEqual(self.relay.state, "on")  # the relay is on, the start is not finished
        start.cancel()  # what Home Assistant does when the guest's phone loses the connection
        with suppress(asyncio.CancelledError):
            await start
        self.assertEqual(session.status, STATUS_PENDING)
        self.assertFalse(session.device_off_done)
        self.assertIs(self.manager.current("sauna"), session)

        await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertEqual(session.stop_reason, "start_failed")
        self.assertTrue(session.device_off_done)
        self.assertEqual(self.stripe.released, [session.payment_intent_id])
        self.assertEqual(self.stripe.captured, {})
        self.assertIsNone(self.manager.current("sauna"))

    async def test_a_start_interrupted_by_a_restart_is_switched_off_at_the_next_start(self):
        session = await self.reserve()
        self.relay.hold = asyncio.Event()
        start = self.hass.async_create_task(self.manager.async_confirm(session.id))
        await asyncio.sleep(0.2)
        start.cancel()
        with suppress(asyncio.CancelledError):
            await start
        await self.manager.async_unload()
        await self.hass.async_block_till_done()

        self.manager = SessionManager(
            self.hass,
            self.stripe,
            {"sauna": UnitConfig("sauna", RELAY, 6.0)},
            currency="dkk",
            max_minutes=180,
            price_entity=None,
            fixed_price=3.0,
            markup_percent=25,
            now=lambda: self.clock["now"],
        )
        await self.manager.async_setup()  # reads the saved sessions and runs the safety net
        again = self.manager.get(session.id)
        self.assertEqual(self.relay.state, "off")
        self.assertEqual(again.status, STATUS_CANCELLED)
        self.assertTrue(again.device_off_done)
        self.assertEqual(self.stripe.released, [session.payment_intent_id])

    async def test_a_cancelled_start_whose_relay_is_out_of_reach_keeps_the_unit_busy(self):
        session = await self.reserve()
        self.relay.hold = asyncio.Event()
        start = self.hass.async_create_task(self.manager.async_confirm(session.id))
        await asyncio.sleep(0.2)
        start.cancel()
        with suppress(asyncio.CancelledError):
            await start
        self.relay.lose()
        await self.manager._async_tick(None)
        self.assertEqual(session.status, STATUS_CANCELLED)
        self.assertFalse(session.device_off_done)
        self.assertTrue(session.settled)  # the money is released at once
        self.assertIs(self.manager.current("sauna"), session)
        self.relay.back("on")
        await self.manager._async_tick(None)
        self.assertEqual(self.relay.state, "off")
        self.assertIsNone(self.manager.current("sauna"))

    async def test_the_web_request_finishes_the_work_when_the_connection_is_lost(self):
        done = []

        async def work():
            await asyncio.sleep(0.2)
            done.append(True)
            return "answer"

        request = asyncio.ensure_future(http._finish(self.hass, work()))
        await asyncio.sleep(0.05)
        request.cancel()
        with suppress(asyncio.CancelledError):
            await request
        await asyncio.sleep(0.3)
        self.assertEqual(done, [True])
        self.assertEqual(await http._finish(self.hass, work()), "answer")

    async def test_a_refusal_still_reaches_the_guest(self):
        with self.assertRaises(SessionError):
            await http._finish(self.hass, self.manager.async_confirm("no-such-session"))


class EntryTests(HaCase):
    """The whole integration, set up through its own screens."""

    async def add_entry(self):
        flows = self.hass.config_entries.flow
        accepted = AsyncMock(return_value=None)  # Stripe is not asked about the test keys
        with patch("custom_components.sauna_pay.config_flow._check_keys", accepted):
            flow = await flows.async_init("sauna_pay", context={"source": "user"})
            flow = await flows.async_configure(
                flow["flow_id"],
                {"stripe_secret_key": "sk_test_x", "stripe_publishable_key": "pk_test_x"},
            )
        self.assertEqual(flow["step_id"], "units")
        flow = await flows.async_configure(
            flow["flow_id"],
            {
                "fixed_price_kwh": 3,
                "markup_percent": 25,
                "sauna_entity": RELAY,
                "sauna_power_kw": 6,
                "sauna_min_load_percent": 100,
                "infrared_min_load_percent": 100,
                "max_minutes": 180,
            },
        )
        self.assertEqual(flow["type"], "create_entry")
        await self.hass.async_block_till_done()
        return flow["result"]

    async def test_a_script_from_an_older_setup_takes_the_heater_out_of_use(self):
        entry = await self.add_entry()
        self.assertEqual(list(entry.runtime_data.manager.units), ["sauna"])
        self.assertNotIn("sauna_pay_unsupported_sauna", self.notes)

        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, "sauna_entity": "script.sauna_on"}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(list(entry.runtime_data.manager.units), [])
        self.assertIn("ikke slukke den igen", self.notes["sauna_pay_unsupported_sauna"])

        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, "sauna_entity": RELAY}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(list(entry.runtime_data.manager.units), ["sauna"])
        self.assertNotIn("sauna_pay_unsupported_sauna", self.notes)

    async def test_the_guest_page_starts_and_stops_the_heater_over_the_web(self):
        entry = await self.add_entry()
        entry.runtime_data.manager.stripe = self.stripe
        port = self.hass.http.server_port
        api = f"http://127.0.0.1:{port}/api/sauna_pay/{entry.data['access_key']}"
        async with aiohttp.ClientSession() as web:
            async with web.post(f"{api}/sessions", json={"unit": "sauna", "max_minutes": 30}) as r:
                self.assertEqual(r.status, 201)
                session_id = (await r.json())["id"]
            async with web.post(f"{api}/sessions/{session_id}/confirm") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["status"], STATUS_ACTIVE)
            self.assertEqual(self.relay.state, "on")
            async with web.post(f"{api}/sessions/{session_id}/stop") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["status"], STATUS_FINISHED)
            self.assertEqual(self.relay.state, "off")
            async with web.post(f"{api}/sessions/no-such-session/stop") as r:
                self.assertEqual(r.status, 404)
                self.assertEqual((await r.json())["error"], "not_found")
            self.relay.lose()
            async with web.get(f"{api}/state") as r:
                self.assertFalse((await r.json())["units"][0]["available"])
            async with web.post(f"{api}/sessions", json={"unit": "sauna", "max_minutes": 30}) as r:
                self.assertEqual(r.status, 503)
                self.assertEqual((await r.json())["error"], "device_unavailable")


class SetupTests(unittest.TestCase):
    """A script can switch the heater on but never off again, so it is not accepted."""

    def test_a_script_is_refused_in_the_setup_screens(self):
        chosen = {"sauna_entity": "script.sauna_on", "sauna_power_kw": 6, "fixed_price_kwh": 3}
        self.assertEqual(_check_units(chosen, "pk_test_x"), "unsupported_entity")
        chosen["sauna_entity"] = "switch.sauna_relay"
        self.assertIsNone(_check_units(chosen, "pk_test_x"))

    def test_a_script_from_an_older_setup_is_left_out(self):
        units = build_units(
            {
                "sauna_entity": "script.sauna_on",
                "sauna_power_kw": 6,
                "infrared_entity": "switch.infrared",
                "infrared_power_kw": 2,
            }
        )
        self.assertEqual(list(units), ["infrared"])


if __name__ == "__main__":
    unittest.main()
