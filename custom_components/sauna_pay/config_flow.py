"""Setup screens: Stripe keys first, then which switches run the heaters."""

from __future__ import annotations

import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_ACCESS_KEY,
    CONF_FIXED_PRICE,
    CONF_INFRARED_ENERGY_ENTITY,
    CONF_INFRARED_ENTITY,
    CONF_INFRARED_MIN_LOAD,
    CONF_INFRARED_POWER,
    CONF_INFRARED_TEMP_ENTITY,
    CONF_MARKUP,
    CONF_MAX_MINUTES,
    CONF_PRICE_ADDITION,
    CONF_PRICE_AREA,
    CONF_PRICE_ENTITY,
    CONF_PRICE_VAT,
    CONF_PUBLIC_URL,
    CONF_PUBLISHABLE_KEY,
    CONF_SAUNA_ENERGY_ENTITY,
    CONF_SAUNA_ENTITY,
    CONF_SAUNA_MIN_LOAD,
    CONF_SAUNA_POWER,
    CONF_SAUNA_TEMP_ENTITY,
    CONF_SECRET_KEY,
    CONF_WEBHOOK_SECRET,
    DEFAULT_MARKUP,
    DEFAULT_MAX_MINUTES,
    DEFAULT_MIN_LOAD,
    DOMAIN,
    MAX_MINUTES_LIMIT,
    MIN_MAX_MINUTES,
    OFF_MEANS_STOPPED,
    PRICE_AREAS,
    UNIT_ENTITY_KEYS,
    UNIT_POWER_KEYS,
    UNITS,
)
from .stripe_api import StripeClient, StripeError

ENTITY_DOMAINS = list(OFF_MEANS_STOPPED)
UNIT_FIELDS = (
    CONF_PRICE_ENTITY,
    CONF_PRICE_AREA,
    CONF_PRICE_VAT,
    CONF_PRICE_ADDITION,
    CONF_FIXED_PRICE,
    CONF_MARKUP,
    CONF_SAUNA_ENTITY,
    CONF_SAUNA_POWER,
    CONF_SAUNA_TEMP_ENTITY,
    CONF_SAUNA_ENERGY_ENTITY,
    CONF_SAUNA_MIN_LOAD,
    CONF_INFRARED_ENTITY,
    CONF_INFRARED_POWER,
    CONF_INFRARED_TEMP_ENTITY,
    CONF_INFRARED_ENERGY_ENTITY,
    CONF_INFRARED_MIN_LOAD,
    CONF_MAX_MINUTES,
    CONF_PUBLIC_URL,
    CONF_WEBHOOK_SECRET,
)


def _number(minimum: float, maximum: float, step: float, unit: str) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=step,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _entity(domains: list[str]) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domains))


def _text(password: bool = False) -> selector.TextSelector:
    return selector.TextSelector(
        selector.TextSelectorConfig(
            type=selector.TextSelectorType.PASSWORD
            if password
            else selector.TextSelectorType.TEXT
        )
    )


KEYS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SECRET_KEY): _text(True),
        vol.Required(CONF_PUBLISHABLE_KEY): _text(),
    }
)
UNITS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_PRICE_ENTITY): _entity(["sensor", "input_number"]),
        vol.Optional(CONF_PRICE_AREA): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(PRICE_AREAS), mode=selector.SelectSelectorMode.DROPDOWN
            )
        ),
        vol.Optional(CONF_PRICE_VAT): _number(0, 100, 1, "%"),
        vol.Optional(CONF_PRICE_ADDITION): _number(0, 20, 0.01, "kr/kWh"),
        vol.Optional(CONF_FIXED_PRICE): _number(0, 50, 0.01, "kr/kWh"),
        vol.Required(CONF_MARKUP, default=DEFAULT_MARKUP): _number(0, 500, 1, "%"),
        vol.Optional(CONF_SAUNA_ENTITY): _entity(ENTITY_DOMAINS),
        vol.Optional(CONF_SAUNA_POWER): _number(0.1, 50, 0.1, "kW"),
        vol.Optional(CONF_SAUNA_TEMP_ENTITY): _entity(["number", "input_number"]),
        vol.Optional(CONF_SAUNA_ENERGY_ENTITY): _entity(["sensor"]),
        vol.Required(CONF_SAUNA_MIN_LOAD, default=DEFAULT_MIN_LOAD): _number(1, 100, 1, "%"),
        vol.Optional(CONF_INFRARED_ENTITY): _entity(ENTITY_DOMAINS),
        vol.Optional(CONF_INFRARED_POWER): _number(0.1, 50, 0.1, "kW"),
        vol.Optional(CONF_INFRARED_TEMP_ENTITY): _entity(["number", "input_number"]),
        vol.Optional(CONF_INFRARED_ENERGY_ENTITY): _entity(["sensor"]),
        vol.Required(CONF_INFRARED_MIN_LOAD, default=DEFAULT_MIN_LOAD): _number(1, 100, 1, "%"),
        vol.Required(CONF_MAX_MINUTES, default=DEFAULT_MAX_MINUTES): _number(
            MIN_MAX_MINUTES, MAX_MINUTES_LIMIT, 5, "min"
        ),
        vol.Optional(CONF_PUBLIC_URL): _text(),
        vol.Optional(CONF_WEBHOOK_SECRET): _text(True),
    }
)


async def _check_keys(hass, secret: str, publishable: str) -> str | None:
    """Return an error key, or None when the keys look right and Stripe accepts them."""
    secret, publishable = secret.strip(), publishable.strip()
    if not secret.startswith(("sk_", "rk_")) or not publishable.startswith("pk_"):
        return "invalid_keys"
    if ("_test_" in secret) != ("_test_" in publishable):
        return "mode_mismatch"
    try:
        await StripeClient(async_get_clientsession(hass), secret).check_key()
    except StripeError as err:
        return "invalid_auth" if err.status in (401, 403) else "cannot_connect"
    return None


def _check_units(user_input: dict[str, Any], publishable: str) -> str | None:
    if not any(user_input.get(UNIT_ENTITY_KEYS[unit]) for unit in UNITS):
        return "no_unit"
    for unit in UNITS:
        entity_id = user_input.get(UNIT_ENTITY_KEYS[unit])
        if entity_id and entity_id.split(".")[0] not in OFF_MEANS_STOPPED:
            return "unsupported_entity"
        if entity_id and not user_input.get(UNIT_POWER_KEYS[unit]):
            return "power_required"
    if (
        not user_input.get(CONF_PRICE_ENTITY)
        and not user_input.get(CONF_PRICE_AREA)
        and user_input.get(CONF_FIXED_PRICE) is None
    ):
        return "no_price"
    url = (user_input.get(CONF_PUBLIC_URL) or "").strip()
    if url:
        if not url.startswith(("http://", "https://")):
            return "invalid_url"
        if "_live_" in publishable and not url.startswith("https://"):
            return "https_required"
    return None


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in user_input.items() if v not in (None, "")}
    for key in (CONF_PUBLIC_URL, CONF_WEBHOOK_SECRET):
        if key in out:
            out[key] = out[key].strip()
    out[CONF_MAX_MINUTES] = int(out.get(CONF_MAX_MINUTES, DEFAULT_MAX_MINUTES))
    return out


class SaunaPayConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for the Stripe keys, then for the switches."""

    VERSION = 1

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await _check_keys(
                self.hass, user_input[CONF_SECRET_KEY], user_input[CONF_PUBLISHABLE_KEY]
            )
            if error is None:
                self._keys = {
                    CONF_SECRET_KEY: user_input[CONF_SECRET_KEY].strip(),
                    CONF_PUBLISHABLE_KEY: user_input[CONF_PUBLISHABLE_KEY].strip(),
                }
                return await self.async_step_units()
            errors["base"] = error
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(KEYS_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_units(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _check_units(user_input, self._keys[CONF_PUBLISHABLE_KEY])
            if error is None:
                return self.async_create_entry(
                    title="Sauna Pay",
                    data={**self._keys, CONF_ACCESS_KEY: secrets.token_urlsafe(24)},
                    options=_clean(user_input),
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="units",
            data_schema=self.add_suggested_values_to_schema(UNITS_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the Stripe keys (the guest link stays the same)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await _check_keys(
                self.hass, user_input[CONF_SECRET_KEY], user_input[CONF_PUBLISHABLE_KEY]
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_SECRET_KEY: user_input[CONF_SECRET_KEY].strip(),
                        CONF_PUBLISHABLE_KEY: user_input[CONF_PUBLISHABLE_KEY].strip(),
                    },
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                KEYS_SCHEMA, user_input or {CONF_PUBLISHABLE_KEY: entry.data[CONF_PUBLISHABLE_KEY]}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SaunaPayOptionsFlow:
        return SaunaPayOptionsFlow()


class SaunaPayOptionsFlow(OptionsFlow):
    """Change switches, prices, maximum time, public address and webhook secret."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            error = _check_units(user_input, self.config_entry.data[CONF_PUBLISHABLE_KEY])
            if error is None:
                # Fields the owner emptied are simply absent from `user_input`.
                kept = {
                    k: v for k, v in self.config_entry.options.items() if k not in UNIT_FIELDS
                }
                return self.async_create_entry(data={**kept, **_clean(user_input)})
            errors["base"] = error
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                UNITS_SCHEMA, user_input or dict(self.config_entry.options)
            ),
            errors=errors,
        )
