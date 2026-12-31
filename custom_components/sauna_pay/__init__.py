"""Sauna Pay: guests pay by card to run the sauna and the infrared panels."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    CONF_ACCESS_KEY,
    CONF_FIXED_PRICE,
    CONF_MARKUP,
    CONF_MAX_MINUTES,
    CONF_PRICE_ADDITION,
    CONF_PRICE_AREA,
    CONF_PRICE_ENTITY,
    CONF_PRICE_VAT,
    CONF_PUBLIC_URL,
    CONF_PUBLISHABLE_KEY,
    CONF_SECRET_KEY,
    CONF_STRIPE_API,
    CONF_WEBHOOK_SECRET,
    CURRENCY,
    DEFAULT_MARKUP,
    DEFAULT_MAX_MINUTES,
    DEFAULT_MIN_LOAD,
    DOMAIN,
    SERVICE_SHOW_LINK,
    SERVICE_STOP,
    STRIPE_API,
    MAX_MINUTES_LIMIT,
    OFF_MEANS_STOPPED,
    UNIT_ENERGY_KEYS,
    UNIT_ENTITY_KEYS,
    UNIT_LABELS,
    UNIT_LOAD_KEYS,
    UNIT_POWER_KEYS,
    UNIT_TEMP_KEYS,
    UNITS,
)
from .http import VIEWS, RateLimiter
from .manager import SessionError, SessionManager, UnitConfig
from .panel import async_register_panel, async_unregister_panel
from .prices import SpotPriceFeed
from .stripe_api import StripeClient
from .websocket import async_register_websocket

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "button"]
PAGE_FILE = Path(__file__).parent / "frontend" / "guest.html"


@dataclass
class SaunaPayRuntime:
    """Everything the web endpoints and entities need while the entry is loaded."""

    entry: ConfigEntry
    manager: SessionManager
    access_key: str
    publishable_key: str
    webhook_secret: str
    page_template: str
    limiter: RateLimiter
    create_limiter: RateLimiter


def build_units(options: dict) -> dict[str, UnitConfig]:
    """The heaters the owner has wired up (an empty entity means "not used")."""
    units: dict[str, UnitConfig] = {}
    for unit in UNITS:
        entity_id = options.get(UNIT_ENTITY_KEYS[unit])
        if not entity_id:
            continue
        if entity_id.split(".")[0] not in OFF_MEANS_STOPPED:
            # a script, for example: it can switch the heater on but never off again
            _LOGGER.error("%s cannot switch the heater off again; %s is not offered", entity_id, unit)
            continue
        units[unit] = UnitConfig(
            unit=unit,
            entity_id=entity_id,
            power_kw=float(options.get(UNIT_POWER_KEYS[unit]) or 0),
            min_load=min(
                1.0,
                max(0.01, float(options.get(UNIT_LOAD_KEYS[unit], DEFAULT_MIN_LOAD)) / 100),
            ),
            temperature_entity=options.get(UNIT_TEMP_KEYS[unit]) or None,
            energy_entity=options.get(UNIT_ENERGY_KEYS[unit]) or None,
        )
    return units


def guest_url(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """The link guests open (and the QR code should point to)."""
    base = (entry.options.get(CONF_PUBLIC_URL) or "").strip()
    if not base:
        try:
            base = get_url(hass, prefer_external=True, allow_internal=True)
        except NoURLAvailableError:
            base = ""
    return f"{base.rstrip('/')}/sauna-pay/{entry.data[CONF_ACCESS_KEY]}"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Sauna Pay from a config entry."""
    max_minutes = max(
        10, min(int(entry.options.get(CONF_MAX_MINUTES, DEFAULT_MAX_MINUTES)), MAX_MINUTES_LIMIT)
    )
    stripe = StripeClient(
        async_get_clientsession(hass),
        entry.data[CONF_SECRET_KEY],
        entry.options.get(CONF_STRIPE_API, STRIPE_API),
    )
    manager = SessionManager(
        hass,
        stripe,
        build_units(dict(entry.options)),
        currency=CURRENCY,
        max_minutes=max_minutes,
        price_entity=entry.options.get(CONF_PRICE_ENTITY) or None,
        fixed_price=(
            float(entry.options[CONF_FIXED_PRICE])
            if entry.options.get(CONF_FIXED_PRICE) is not None
            else None
        ),
        price_addition=float(entry.options.get(CONF_PRICE_ADDITION) or 0),
        price_vat=float(entry.options.get(CONF_PRICE_VAT) or 0),
        price_feed=(
            SpotPriceFeed(async_get_clientsession(hass), entry.options[CONF_PRICE_AREA])
            if entry.options.get(CONF_PRICE_AREA)
            else None
        ),
        markup_percent=float(entry.options.get(CONF_MARKUP, DEFAULT_MARKUP)),
    )
    page_template = await hass.async_add_executor_job(PAGE_FILE.read_text, "utf-8")
    runtime = SaunaPayRuntime(
        entry=entry,
        manager=manager,
        access_key=entry.data[CONF_ACCESS_KEY],
        publishable_key=entry.data[CONF_PUBLISHABLE_KEY],
        webhook_secret=entry.options.get(CONF_WEBHOOK_SECRET, "") or "",
        page_template=page_template,
        limiter=RateLimiter(240, 60),
        create_limiter=RateLimiter(20, 3600),
    )
    await manager.async_setup()
    entry.runtime_data = runtime
    _warn_about_unsupported(hass, entry, manager)

    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data["runtime"] = runtime
    if not domain_data.get("views"):
        for view in VIEWS:
            hass.http.register_view(view())
        domain_data["views"] = True
    await async_register_websocket(hass)
    await async_register_panel(hass)

    _remove_unused_entities(hass, entry, manager)
    _register_services(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload; a running session keeps running (its timer is restored on setup)."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.manager.async_unload()
        hass.data.get(DOMAIN, {}).pop("runtime", None)
        hass.services.async_remove(DOMAIN, SERVICE_STOP)
        hass.services.async_remove(DOMAIN, SERVICE_SHOW_LINK)
        await async_unregister_panel(hass)
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _warn_about_unsupported(
    hass: HomeAssistant, entry: ConfigEntry, manager: SessionManager
) -> None:
    """Tell the owner about a heater that is left out because it could not be switched off."""
    from homeassistant.components import persistent_notification

    for unit in UNITS:
        entity_id = entry.options.get(UNIT_ENTITY_KEYS[unit])
        note = f"{DOMAIN}_unsupported_{unit}"
        if entity_id and unit not in manager.units:
            persistent_notification.async_create(
                hass,
                f"{UNIT_LABELS[unit]} er taget ud af drift: {entity_id} kan tænde varmen, men "
                "ikke slukke den igen. Vælg en kontakt under Configure.",
                title="Sauna Pay",
                notification_id=note,
            )
        else:
            persistent_notification.async_dismiss(hass, note)


def _remove_unused_entities(
    hass: HomeAssistant, entry: ConfigEntry, manager: SessionManager
) -> None:
    """Drop entities of a heater the owner has removed from the setup."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        for unit in UNITS:
            if item.unique_id.startswith(f"{entry.entry_id}_{unit}_") and unit not in manager.units:
                registry.async_remove(item.entity_id)


def _register_services(hass: HomeAssistant, entry: ConfigEntry) -> None:
    async def stop(call: ServiceCall) -> None:
        try:
            await entry.runtime_data.manager.async_stop_unit(call.data["unit"], "admin")
        except SessionError as err:
            raise HomeAssistantError(err.message) from err

    async def show_link(call: ServiceCall) -> None:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass,
            f"Link til gæsterne:\n\n{guest_url(hass, entry)}",
            title="Sauna Pay",
            notification_id=f"{DOMAIN}_link",
        )

    # admins only: otherwise any login (a house guest too) could stop a paying guest
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_STOP,
        stop,
        schema=vol.Schema({vol.Required("unit"): vol.In(UNITS)}),
    )
    async_register_admin_service(hass, DOMAIN, SERVICE_SHOW_LINK, show_link)
