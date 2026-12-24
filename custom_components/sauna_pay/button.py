"""A button that stops a running heater and takes payment for the minutes used."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SaunaPayRuntime
from .const import SIGNAL_UPDATE, STATUS_ACTIVE, UNIT_LABELS
from .manager import SessionError
from .sensor import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime: SaunaPayRuntime = entry.runtime_data
    async_add_entities(StopButton(entry, runtime, unit) for unit in runtime.manager.units)


class StopButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "stop"

    def __init__(self, entry: ConfigEntry, runtime: SaunaPayRuntime, unit: str) -> None:
        self._manager = runtime.manager
        self._unit = unit
        self._attr_unique_id = f"{entry.entry_id}_{unit}_stop"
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
    def available(self) -> bool:
        session = self._manager.current(self._unit)
        return session is not None and session.status == STATUS_ACTIVE

    async def async_press(self) -> None:
        try:
            await self._manager.async_stop_unit(self._unit, "admin")
        except SessionError as err:
            raise HomeAssistantError(err.message) from err
