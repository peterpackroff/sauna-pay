"""Buttons for the owner: stop a heater, and make a new link for the guests."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SaunaPayRuntime, admin_error, async_new_link, async_require_admin
from .const import SIGNAL_UPDATE, STATUS_ACTIVE, STATUS_PENDING, UNIT_LABELS
from .manager import SessionError
from .sensor import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    runtime: SaunaPayRuntime = entry.runtime_data
    entities: list[ButtonEntity] = [
        StopButton(entry, runtime, unit) for unit in runtime.manager.units
    ]
    entities.append(NewLinkButton(entry))
    async_add_entities(entities)


class StopButton(ButtonEntity):
    """Stops a running heater and takes payment for the minutes used.

    It also lets go of a reservation that is not paid yet, so nobody can keep the
    heater occupied without paying.
    """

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
        return session is not None and session.status in (STATUS_ACTIVE, STATUS_PENDING)

    async def async_press(self) -> None:
        # administrators only: otherwise any login could stop a paying guest
        await async_require_admin(self.hass, self._context)
        try:
            await self._manager.async_stop_unit(self._unit, "admin")
        except SessionError as err:
            raise admin_error(err) from err


class NewLinkButton(ButtonEntity):
    """Makes a new guest link. The old one stops working at once."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "new_link"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_new_link"
        self._attr_device_info = device_info(entry)

    async def async_press(self) -> None:
        await async_require_admin(self.hass, self._context)
        async_new_link(self.hass, self._entry)
