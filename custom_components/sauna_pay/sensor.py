"""Status of each heater, and the link guests should open."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SaunaPayRuntime, guest_url
from .const import DOMAIN, SIGNAL_UPDATE, STATUS_ACTIVE, STATUS_PENDING, UNIT_LABELS
from .manager import SessionError


def device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Sauna Pay",
        manufacturer="Sauna Pay",
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime: SaunaPayRuntime = entry.runtime_data
    entities: list[SensorEntity] = [
        UnitStatusSensor(entry, runtime, unit) for unit in runtime.manager.units
    ]
    entities.append(PriceSensor(entry, runtime))
    entities.append(GuestLinkSensor(hass, entry))
    async_add_entities(entities)


class UnitStatusSensor(SensorEntity):
    """idle, reserving (waiting for the card) or running."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["idle", "reserving", "running"]
    _attr_translation_key = "unit_status"

    def __init__(self, entry: ConfigEntry, runtime: SaunaPayRuntime, unit: str) -> None:
        self._manager = runtime.manager
        self._unit = unit
        self._attr_unique_id = f"{entry.entry_id}_{unit}_status"
        self._attr_translation_placeholders = {"unit": UNIT_LABELS[unit]}
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._refresh)
        )

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        session = self._manager.current(self._unit)
        if session is None:
            return "idle"
        return "reserving" if session.status == STATUS_PENDING else "running"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        session = self._manager.current(self._unit)
        if session is None or session.status != STATUS_ACTIVE:
            return {}
        assert session.started_at is not None and session.ends_at is not None
        minutes = self._manager.billed_minutes(session)
        return {
            "started_at": datetime.fromtimestamp(session.started_at, timezone.utc),
            "ends_at": datetime.fromtimestamp(session.ends_at, timezone.utc),
            "minutes_so_far": minutes,
            "amount_so_far": round(minutes * session.price_minor / 100, 2),
            "reserved_amount": session.hold_minor / 100,
        }


class GuestLinkSensor(SensorEntity):
    """The address to share with guests (also shown as a QR code if you add one).

    Switched off until the owner switches it on: a sensor can be read by every login
    and is kept in the history, and the link holds the key to the guest page.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "guest_link"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_guest_link"
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._refresh)
        )

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        # read every time: the owner can make a new link without a reload
        return guest_url(self.hass, self._entry)


class PriceSensor(SensorEntity):
    """The electricity price (kr/kWh) that the guest prices are built on right now."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "electricity_price"
    _attr_native_unit_of_measurement = "kr/kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3

    def __init__(self, entry: ConfigEntry, runtime: SaunaPayRuntime) -> None:
        self._manager = runtime.manager
        self._attr_unique_id = f"{entry.entry_id}_electricity_price"
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._refresh)
        )

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        try:
            return round(self._manager.price_per_kwh(), 4)
        except SessionError:
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source": self._manager.price_source(),
            "markup_percent": self._manager.markup_percent,
        }
