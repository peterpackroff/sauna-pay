"""The switch "Åben for gæster": off means no new reservations."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import async_require_admin
from .const import CONF_GUESTS_OPEN, SIGNAL_UPDATE
from .sensor import device_info


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([GuestsOpenSwitch(entry)])


class GuestsOpenSwitch(SwitchEntity):
    """On: guests can reserve and start. Off: nobody can, but a running session goes on.

    The choice is kept in the integration's settings, so it survives a restart.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "guests_open"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_guests_open"
        self._attr_device_info = device_info(entry)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._refresh)
        )

    @callback
    def _refresh(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return bool(self._entry.options.get(CONF_GUESTS_OPEN, True))

    async def _set(self, is_open: bool) -> None:
        await async_require_admin(self.hass, self._context)
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_GUESTS_OPEN: is_open}
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
