"""Admin-only websocket commands behind the Sauna Pay panel (history and "Match forbrug")."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.translation import (
    async_get_cached_translations,
    async_load_integrations,
)

from .calibration import calibrate, samples_from_history
from .const import DOMAIN, UNIT_LABELS, UNIT_LOAD_KEYS, UNIT_POWER_KEYS, UNITS
from .manager import SessionError

if TYPE_CHECKING:
    from . import SaunaPayRuntime

_LOGGER = logging.getLogger(__name__)

FLAG_REGISTERED = "websocket_registered"
SETTINGS_PATH = "Settings → Devices & services → Sauna Pay → Configure"


async def async_register_websocket(hass: HomeAssistant) -> None:
    """Register the commands once; safe to call again (for instance after a reload)."""
    # the error texts are read from the translation files when a command is refused
    await async_load_integrations(hass, {DOMAIN})
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(FLAG_REGISTERED):
        return
    websocket_api.async_register_command(hass, ws_overview)
    websocket_api.async_register_command(hass, ws_match_consumption)
    domain_data[FLAG_REGISTERED] = True


def _runtime(hass: HomeAssistant) -> SaunaPayRuntime | None:
    return hass.data.get(DOMAIN, {}).get("runtime")


def admin_text(hass: HomeAssistant, key: str, placeholders: dict[str, str] | None = None) -> str:
    """An administrator's error text from the translation files (`exceptions`).

    Home Assistant's own language first, then English. The panel shows the text in the
    administrator's language when it can; this is what it falls back to.
    """
    name = f"component.{DOMAIN}.exceptions.{key}.message"
    for language in dict.fromkeys((hass.config.language, "en")):
        text = async_get_cached_translations(hass, language, "exceptions", DOMAIN).get(name)
        if text:
            try:
                return text.format(**(placeholders or {}))
            except (KeyError, IndexError, ValueError):
                return text
    return key


def _refuse(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    key: str,
    **placeholders: str,
) -> None:
    connection.send_error(
        msg["id"],
        key,
        admin_text(hass, key, placeholders),
        translation_key=key,
        translation_domain=DOMAIN,
        translation_placeholders=placeholders,
    )


@websocket_api.websocket_command({vol.Required("type"): "sauna_pay/overview"})
@websocket_api.require_admin
@callback
def ws_overview(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The units with their settings and the history of finished sessions."""
    runtime = _runtime(hass)
    if runtime is None:
        _refuse(hass, connection, msg, "not_loaded")
        return
    manager = runtime.manager
    history = manager.history_public()
    try:
        price = manager.price_per_kwh()
    except SessionError:
        price = None

    units = []
    for unit, config in manager.units.items():
        per_minute = None
        if price is not None:
            # Øre per minute at full power; the temperature only lowers it.
            per_minute = round(
                config.power_kw * price * (1 + manager.markup_percent / 100) * 100 / 60, 2
            )
        units.append(
            {
                "unit": unit,
                "label": UNIT_LABELS.get(unit, unit),
                "power_kw": config.power_kw,
                "min_load_percent": round(config.min_load * 100, 1),
                "temperature": manager.temperature_range(unit),
                "energy_entity": config.energy_entity,
                "samples": len(samples_from_history(history, unit)),
                "price_kwh": price,
                "markup_percent": manager.markup_percent,
                "per_minute_full_minor": per_minute,
                "active": manager.current(unit) is not None,
            }
        )
    connection.send_result(msg["id"], {"units": units, "history": history})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "sauna_pay/match_consumption",
        vol.Required("unit"): vol.In(UNITS),
        vol.Optional("apply", default=False): bool,
    }
)
@websocket_api.require_admin
@callback
def ws_match_consumption(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Suggest (and, with `apply`, store) a power and a load that fit the measured consumption."""
    runtime = _runtime(hass)
    if runtime is None:
        _refuse(hass, connection, msg, "not_loaded")
        return
    manager = runtime.manager
    unit: str = msg["unit"]
    label = UNIT_LABELS.get(unit, unit)
    config = manager.units.get(unit)
    if config is None:
        _refuse(hass, connection, msg, "unit_not_set_up", unit=label, path=SETTINGS_PATH)
        return

    span = manager.temperature_range(unit)
    result = calibrate(
        samples_from_history(manager.history_public(), unit),
        config.power_kw,
        config.min_load,
        span["min"] if span else None,
        # the heater's own highest temperature, not the owner's ceiling for guests
        span["load_max"] if span else None,
    )

    applied = False
    message = result.message
    if msg["apply"]:
        if manager.current(unit) is not None:
            _refuse(hass, connection, msg, "unit_busy", unit=label)
            return
        if result.samples_used == 0:
            _refuse(hass, connection, msg, "no_samples", path=SETTINGS_PATH)
            return
        entry = runtime.entry
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                UNIT_POWER_KEYS[unit]: result.suggested_power_kw,
                UNIT_LOAD_KEYS[unit]: result.suggested_min_load_percent,
            },
        )
        applied = True
        message = "Prisen er opdateret. " + result.message
        _LOGGER.info(
            "Match consumption applied to %s: %s kW, %s %% at the lowest temperature (%s samples)",
            unit,
            result.suggested_power_kw,
            result.suggested_min_load_percent,
            result.samples_used,
        )

    connection.send_result(
        msg["id"],
        {
            "samples_used": result.samples_used,
            "current": {
                "power_kw": result.current_power_kw,
                "min_load_percent": result.current_min_load_percent,
            },
            "suggested": {
                "power_kw": result.suggested_power_kw,
                "min_load_percent": result.suggested_min_load_percent,
            },
            "applied": applied,
            "message": message,
            "method": result.method,
        },
    )
