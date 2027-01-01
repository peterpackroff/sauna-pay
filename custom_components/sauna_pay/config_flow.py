"""Setup screens: Stripe keys first, then which switches run the heaters."""

from __future__ import annotations

import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store

from .const import (
    CONF_ACCESS_KEY,
    CONF_FIXED_PRICE,
    CONF_INFRARED_ENERGY_ENTITY,
    CONF_INFRARED_ENTITY,
    CONF_INFRARED_MAX_TEMP,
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
    CONF_SAUNA_MAX_TEMP,
    CONF_SAUNA_MIN_LOAD,
    CONF_SAUNA_POWER,
    CONF_SAUNA_TEMP_ENTITY,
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
    DEFAULT_MARKUP,
    DEFAULT_MAX_MINUTES,
    DEFAULT_MIN_LOAD,
    DOMAIN,
    MAX_MINUTES_LIMIT,
    MIN_MAX_MINUTES,
    OFF_MEANS_STOPPED,
    PRICE_AREAS,
    SELLER_TEXTS,
    STATUS_ACTIVE,
    STATUS_PENDING,
    STORAGE_KEY,
    STORAGE_VERSION,
    STRIPE_API,
    UNIT_ENTITY_KEYS,
    UNIT_POWER_KEYS,
    UNITS,
)
from .stripe_api import StripeClient, StripeError

ENTITY_DOMAINS = list(OFF_MEANS_STOPPED)
UNIT_FIELDS = (
    CONF_PRICE_ENTITY,
    CONF_SENSOR_PRICE_FINAL,
    CONF_PRICE_AREA,
    CONF_PRICE_VAT,
    CONF_PRICE_ADDITION,
    CONF_FIXED_PRICE,
    CONF_MARKUP,
    CONF_SAUNA_ENTITY,
    CONF_SAUNA_POWER,
    CONF_SAUNA_TEMP_ENTITY,
    CONF_SAUNA_MAX_TEMP,
    CONF_SAUNA_ENERGY_ENTITY,
    CONF_SAUNA_MIN_LOAD,
    CONF_INFRARED_ENTITY,
    CONF_INFRARED_POWER,
    CONF_INFRARED_TEMP_ENTITY,
    CONF_INFRARED_MAX_TEMP,
    CONF_INFRARED_ENERGY_ENTITY,
    CONF_INFRARED_MIN_LOAD,
    CONF_MAX_MINUTES,
    CONF_STOP_ON_SHUTDOWN,
    CONF_PUBLIC_URL,
    CONF_WEBHOOK_SECRET,
    *SELLER_TEXTS,
    CONF_SELLER_MIN_AGE,
    CONF_SELLER_VAT,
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
        vol.Optional(CONF_SENSOR_PRICE_FINAL, default=False): selector.BooleanSelector(),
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
        vol.Optional(CONF_SAUNA_MAX_TEMP): _number(1, 150, 1, "°C"),
        vol.Optional(CONF_SAUNA_ENERGY_ENTITY): _entity(["sensor"]),
        vol.Required(CONF_SAUNA_MIN_LOAD, default=DEFAULT_MIN_LOAD): _number(1, 100, 1, "%"),
        vol.Optional(CONF_INFRARED_ENTITY): _entity(ENTITY_DOMAINS),
        vol.Optional(CONF_INFRARED_POWER): _number(0.1, 50, 0.1, "kW"),
        vol.Optional(CONF_INFRARED_TEMP_ENTITY): _entity(["number", "input_number"]),
        vol.Optional(CONF_INFRARED_MAX_TEMP): _number(1, 150, 1, "°C"),
        vol.Optional(CONF_INFRARED_ENERGY_ENTITY): _entity(["sensor"]),
        vol.Required(CONF_INFRARED_MIN_LOAD, default=DEFAULT_MIN_LOAD): _number(1, 100, 1, "%"),
        vol.Required(CONF_MAX_MINUTES, default=DEFAULT_MAX_MINUTES): _number(
            MIN_MAX_MINUTES, MAX_MINUTES_LIMIT, 5, "min"
        ),
        vol.Optional(CONF_STOP_ON_SHUTDOWN, default=False): selector.BooleanSelector(),
        vol.Optional(CONF_PUBLIC_URL): _text(),
        vol.Optional(CONF_WEBHOOK_SECRET): _text(True),
        vol.Optional(CONF_SELLER_NAME): _text(),
        vol.Optional(CONF_SELLER_ADDRESS): _text(),
        vol.Optional(CONF_SELLER_CVR): _text(),
        vol.Optional(CONF_SELLER_EMAIL): _text(),
        vol.Optional(CONF_SELLER_PHONE): _text(),
        vol.Optional(CONF_SELLER_MIN_AGE): _number(1, 99, 1, "år"),
        vol.Optional(CONF_SELLER_VAT, default=False): selector.BooleanSelector(),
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


def _own_url(hass: HomeAssistant) -> str:
    """Home Assistant's own address, used for the guest link when none is typed in."""
    try:
        return get_url(hass, prefer_external=True, allow_internal=True)
    except NoURLAvailableError:
        return ""


def _check_units(
    user_input: dict[str, Any], publishable: str, own_url: str = ""
) -> str | None:
    chosen = [user_input.get(UNIT_ENTITY_KEYS[unit]) for unit in UNITS]
    chosen = [entity_id for entity_id in chosen if entity_id]
    if not chosen:
        return "no_unit"
    if len(set(chosen)) != len(chosen):
        # one switch for two heaters: stopping one guest would switch the other one's heat off
        return "same_entity"
    for unit in UNITS:
        entity_id = user_input.get(UNIT_ENTITY_KEYS[unit])
        if entity_id and entity_id.split(".")[0] not in OFF_MEANS_STOPPED:
            return "unsupported_entity"
        if entity_id and not user_input.get(UNIT_POWER_KEYS[unit]):
            return "power_required"
    if (
        not user_input.get(CONF_PRICE_ENTITY)
        and not user_input.get(CONF_PRICE_AREA)
        and not user_input.get(CONF_FIXED_PRICE)
    ):
        return "no_price"
    url = (user_input.get(CONF_PUBLIC_URL) or "").strip()
    if url and not url.startswith(("http://", "https://")):
        return "invalid_url"
    if "_live_" in publishable and not (url or own_url).startswith("https://"):
        # real cards: the link the guests get must be encrypted, typed in or not
        return "https_required"
    return None


async def _other_account(hass: HomeAssistant, entry: ConfigEntry, secret: str) -> str | None:
    """An error key when the new key cannot finish what is still open.

    A reservation can only be taken or released by the Stripe account that made it. With
    another account's key every attempt would fail, and the money would be lost when the
    reservation runs out. A new key for the same account is fine.
    """
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        sessions = [
            {"status": s.status, "settled": s.settled, "payment_intent_id": s.payment_intent_id}
            for s in runtime.manager.history()
        ]
    else:
        data = await Store(hass, STORAGE_VERSION, STORAGE_KEY).async_load() or {}
        sessions = [s for s in data.get("sessions", []) if isinstance(s, dict)]
    open_ones = [
        s
        for s in sessions
        if s.get("status") in (STATUS_PENDING, STATUS_ACTIVE) or not s.get("settled")
    ]
    if not open_ones:
        return None
    client = StripeClient(
        async_get_clientsession(hass), secret, entry.options.get(CONF_STRIPE_API, STRIPE_API)
    )
    try:
        await client.get_intent(open_ones[0]["payment_intent_id"])
    except StripeError as err:
        return "sessions_unfinished" if err.status == 404 else "cannot_connect"
    return None


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in user_input.items() if v not in (None, "")}
    for key in (CONF_PUBLIC_URL, CONF_WEBHOOK_SECRET, *SELLER_TEXTS):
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
            error = _check_units(
                user_input, self._keys[CONF_PUBLISHABLE_KEY], _own_url(self.hass)
            )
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
            secret = user_input[CONF_SECRET_KEY].strip()
            publishable = user_input[CONF_PUBLISHABLE_KEY].strip()
            error = await _check_keys(self.hass, secret, publishable)
            if error is None and secret != entry.data[CONF_SECRET_KEY]:
                error = await _other_account(self.hass, entry, secret)
            if error is None and "_live_" in publishable:
                url = (entry.options.get(CONF_PUBLIC_URL) or "").strip() or _own_url(self.hass)
                if not url.startswith("https://"):
                    error = "https_required"
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_SECRET_KEY: secret,
                        CONF_PUBLISHABLE_KEY: publishable,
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
            error = _check_units(
                user_input, self.config_entry.data[CONF_PUBLISHABLE_KEY], _own_url(self.hass)
            )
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
