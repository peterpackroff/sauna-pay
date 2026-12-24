"""The "Sauna Pay" sidebar panel (admins only): history and "Match forbrug"."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Not "sauna-pay": the guest page lives at /sauna-pay/<key>, and Home Assistant's
# frontend answers every path whose first part is a panel, so it would swallow it.
PANEL_URL_PATH = "sauna-pay-admin"
PANEL_ELEMENT = "sauna-pay-panel"
PANEL_TITLE = "Sauna Pay"
PANEL_ICON = "mdi:sauna"
STATIC_URL = "/sauna_pay_static/panel.js"
PANEL_FILE = Path(__file__).parent / "frontend" / "panel.js"

FLAG_STATIC = "panel_static_registered"
FLAG_PANEL = "panel_registered"


async def async_register_panel(hass: HomeAssistant) -> None:
    """Add the admin-only sidebar panel; safe to call again (for instance after a reload)."""
    domain_data = hass.data.setdefault(DOMAIN, {})

    # A static path cannot be removed again, so it is registered once per start.
    if not domain_data.get(FLAG_STATIC):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(PANEL_FILE), cache_headers=False)]
        )
        domain_data[FLAG_STATIC] = True

    if domain_data.get(FLAG_PANEL):
        return

    module_url = STATIC_URL
    try:
        integration = await async_get_integration(hass, DOMAIN)
        if integration.version is not None:
            module_url = f"{STATIC_URL}?v={integration.version}"
    except Exception:  # noqa: BLE001 - the version is only there to refresh the browser cache
        _LOGGER.debug("Could not read the integration version", exc_info=True)

    try:
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_URL_PATH,
            webcomponent_name=PANEL_ELEMENT,
            sidebar_title=PANEL_TITLE,
            sidebar_icon=PANEL_ICON,
            module_url=module_url,
            embed_iframe=False,
            require_admin=True,
            config={},
        )
    except ValueError:
        # Already there (for instance left over from a failed unload): nothing to do.
        _LOGGER.debug("The %s panel was already registered", PANEL_URL_PATH)
    domain_data[FLAG_PANEL] = True


async def async_unregister_panel(hass: HomeAssistant) -> None:
    """Remove the sidebar panel; safe to call when it is not there."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get(FLAG_PANEL):
        return
    frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
    domain_data[FLAG_PANEL] = False
