"""Sauna Pay: guests pay by card to run the sauna and the infrared panels."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
from pathlib import Path
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started

from .const import (
    CONF_ACCESS_KEY,
    CONF_FIXED_PRICE,
    CONF_GUESTS_OPEN,
    CONF_MARKUP,
    CONF_MAX_MINUTES,
    CONF_PRICE_ADDITION,
    CONF_PRICE_AREA,
    CONF_PRICE_ENTITY,
    CONF_PRICE_VAT,
    CONF_PUBLIC_URL,
    CONF_PUBLISHABLE_KEY,
    CONF_SECRET_KEY,
    CONF_SELLER_ADDRESS,
    CONF_SELLER_CVR,
    CONF_SELLER_EMAIL,
    CONF_SELLER_MIN_AGE,
    CONF_SELLER_NAME,
    CONF_SELLER_PHONE,
    CONF_SELLER_VAT,
    CONF_SENSOR_PRICE_FINAL,
    CONF_STOP_ON_SHUTDOWN,
    CONF_STRIPE_API,
    CONF_WEBHOOK_SECRET,
    CURRENCY,
    DEFAULT_MARKUP,
    DEFAULT_MAX_MINUTES,
    DEFAULT_MIN_LOAD,
    DOMAIN,
    HISTORY_LIMIT,
    SERVICE_SHOW_LINK,
    SERVICE_STOP,
    SIGNAL_UPDATE,
    STRIPE_API,
    MAX_MINUTES_LIMIT,
    OFF_MEANS_STOPPED,
    SELLER_REQUIRED,
    SELLER_TEXTS,
    UNIT_ENERGY_KEYS,
    UNIT_ENTITY_KEYS,
    UNIT_LABELS,
    UNIT_LOAD_KEYS,
    UNIT_MAX_TEMP_KEYS,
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

PLATFORMS = ["sensor", "button", "switch"]
PAGE_FILE = Path(__file__).parent / "frontend" / "guest.html"
# Errors an administrator can meet that have a text of their own in the translations.
ADMIN_ERRORS = ("not_active", "not_loaded")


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
    # The settings as they were when this was set up, without the two that are applied
    # at once (the guest link and "open for guests"): a change to the rest means a reload.
    settings: tuple[dict[str, Any], dict[str, Any]]
    # Who sells, for the guest page; None until the owner has filled it in.
    seller: dict[str, Any] | None = None


def seller_info(options: Mapping[str, Any]) -> dict[str, Any] | None:
    """The seller as the guest page shows it, or None while something needed is missing."""
    texts = {key: str(options.get(key) or "").strip() for key in SELLER_TEXTS}
    if not all(texts[key] for key in SELLER_REQUIRED):
        return None
    age = options.get(CONF_SELLER_MIN_AGE)
    return {
        "name": texts[CONF_SELLER_NAME],
        "address": texts[CONF_SELLER_ADDRESS],
        "cvr": texts[CONF_SELLER_CVR],
        "email": texts[CONF_SELLER_EMAIL],
        "phone": texts[CONF_SELLER_PHONE],
        "min_age": int(age) if age else None,
        "vat": bool(options.get(CONF_SELLER_VAT)),
        "history": HISTORY_LIMIT,
    }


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
        if any(other.entity_id == entity_id for other in units.values()):
            # two heaters on one switch: stopping one would switch the other guest's heat off
            _LOGGER.error("%s is already used by another heater; %s is not offered", entity_id, unit)
            continue
        ceiling = options.get(UNIT_MAX_TEMP_KEYS[unit])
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
            max_temperature=float(ceiling) if ceiling not in (None, "") else None,
        )
    return units


def build_manager(hass: HomeAssistant, entry: ConfigEntry) -> SessionManager:
    """The session manager with the entry's settings (not yet loaded or started)."""
    options = entry.options
    max_minutes = max(
        10, min(int(options.get(CONF_MAX_MINUTES, DEFAULT_MAX_MINUTES)), MAX_MINUTES_LIMIT)
    )
    stripe = StripeClient(
        async_get_clientsession(hass),
        entry.data[CONF_SECRET_KEY],
        options.get(CONF_STRIPE_API, STRIPE_API),
    )
    return SessionManager(
        hass,
        stripe,
        build_units(dict(options)),
        currency=CURRENCY,
        max_minutes=max_minutes,
        price_entity=options.get(CONF_PRICE_ENTITY) or None,
        fixed_price=(
            float(options[CONF_FIXED_PRICE])
            if options.get(CONF_FIXED_PRICE) is not None
            else None
        ),
        price_addition=float(options.get(CONF_PRICE_ADDITION) or 0),
        price_vat=float(options.get(CONF_PRICE_VAT) or 0),
        sensor_price_final=bool(options.get(CONF_SENSOR_PRICE_FINAL, False)),
        price_feed=(
            SpotPriceFeed(async_get_clientsession(hass), options[CONF_PRICE_AREA])
            if options.get(CONF_PRICE_AREA)
            else None
        ),
        markup_percent=float(options.get(CONF_MARKUP, DEFAULT_MARKUP)),
        guests_open=bool(options.get(CONF_GUESTS_OPEN, True)),
    )


def guest_url(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """The link guests open (and the QR code should point to)."""
    base = (entry.options.get(CONF_PUBLIC_URL) or "").strip()
    if not base:
        try:
            base = get_url(hass, prefer_external=True, allow_internal=True)
        except NoURLAvailableError:
            base = ""
    return f"{base.rstrip('/')}/sauna-pay/{entry.data[CONF_ACCESS_KEY]}"


def _settings(entry: ConfigEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        {k: v for k, v in entry.data.items() if k != CONF_ACCESS_KEY},
        {k: v for k, v in entry.options.items() if k != CONF_GUESTS_OPEN},
    )


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    """Refuse what a logged-in user who is not an administrator tries to do.

    Automations and Home Assistant itself (no user) are let through.
    """
    if context is None or context.user_id is None:
        return
    user = await hass.auth.async_get_user(context.user_id)
    if user is None or not user.is_admin:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="admin_only")


def admin_error(err: SessionError) -> HomeAssistantError:
    """A refusal in the administrator's own language (from the translation files)."""
    if err.code in ADMIN_ERRORS:
        return HomeAssistantError(translation_domain=DOMAIN, translation_key=err.code)
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="failed",
        translation_placeholders={"reason": err.code},
    )


@callback
def async_new_link(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Replace the guest link. The old one stops working at once."""
    from homeassistant.components import persistent_notification

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_KEY: secrets.token_urlsafe(24)}
    )
    # a link shown earlier with `show_link` is no longer true
    persistent_notification.async_dismiss(hass, f"{DOMAIN}_link")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Sauna Pay from a config entry."""
    manager = build_manager(hass, entry)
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
        settings=_settings(entry),
        seller=seller_info(entry.options),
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
    entry.async_on_unload(entry.add_update_listener(_async_updated))

    @callback
    def check_link(hass: HomeAssistant) -> None:
        _warn_about_link(hass, entry)

    entry.async_on_unload(async_at_started(hass, check_link))

    if entry.options.get(CONF_STOP_ON_SHUTDOWN):

        async def stop_all(_event: Event) -> None:
            # the owner's choice: no heat while Home Assistant is not there to watch it
            await manager.async_stop_all("shutdown")

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_all))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload. On a plain reload a running session keeps running (its timer is restored
    on setup). When the integration is switched off, every session is stopped first:
    nothing would be left to switch the heat off.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        manager: SessionManager = entry.runtime_data.manager
        hass.data.get(DOMAIN, {}).pop("runtime", None)
        if entry.disabled_by is not None:
            await manager.async_stop_all("disabled", reservations=True)
        await manager.async_unload()
        hass.services.async_remove(DOMAIN, SERVICE_STOP)
        hass.services.async_remove(DOMAIN, SERVICE_SHOW_LINK)
        await async_unregister_panel(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The integration is deleted: stop what is still running (heat off, minutes paid)."""
    manager = build_manager(hass, entry)
    await manager.async_load()
    await manager.async_stop_all("removed", reservations=True)
    await manager.async_unload()


async def _async_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Settings were saved. A new guest link and "open for guests" apply at once."""
    runtime: SaunaPayRuntime | None = getattr(entry, "runtime_data", None)
    if runtime is None or runtime.settings != _settings(entry):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    runtime.access_key = entry.data[CONF_ACCESS_KEY]
    runtime.manager.guests_open = bool(entry.options.get(CONF_GUESTS_OPEN, True))
    async_dispatcher_send(hass, SIGNAL_UPDATE)


def _warn_about_unsupported(
    hass: HomeAssistant, entry: ConfigEntry, manager: SessionManager
) -> None:
    """Tell the owner about a heater that is left out because it could not be switched off."""
    from homeassistant.components import persistent_notification

    for unit in UNITS:
        entity_id = entry.options.get(UNIT_ENTITY_KEYS[unit])
        note = f"{DOMAIN}_unsupported_{unit}"
        if entity_id and unit not in manager.units:
            if entity_id.split(".")[0] in OFF_MEANS_STOPPED:
                why = (
                    f"{entity_id} er også valgt til den anden varmekilde. "
                    "Vælg en kontakt for hver under Configure."
                )
            else:
                why = (
                    f"{entity_id} kan tænde varmen, men ikke slukke den igen. "
                    "Vælg en kontakt under Configure."
                )
            persistent_notification.async_create(
                hass,
                f"{UNIT_LABELS[unit]} er taget ud af drift: {why}",
                title="Sauna Pay",
                notification_id=note,
            )
        else:
            persistent_notification.async_dismiss(hass, note)


def _warn_about_link(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Real cards must never be entered on a page that is not encrypted."""
    from homeassistant.components import persistent_notification

    note = f"{DOMAIN}_https"
    live = "_live_" in entry.data[CONF_PUBLISHABLE_KEY]
    if live and not guest_url(hass, entry).startswith("https://"):
        persistent_notification.async_create(
            hass,
            "Gæstelinket er ikke krypteret (https), selv om der bruges rigtige kort. "
            "Skriv en adresse, der starter med https://, i Adresse gæsterne bruger under Configure.",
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
            raise admin_error(err) from err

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
