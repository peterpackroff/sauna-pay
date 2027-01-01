"""Constants for Sauna Pay."""

from __future__ import annotations

DOMAIN = "sauna_pay"

STRIPE_API = "https://api.stripe.com"
PRICE_AREAS = ("DK1", "DK2")

# Config entry data (set once, changed only through "Reconfigure").
CONF_SECRET_KEY = "stripe_secret_key"
CONF_PUBLISHABLE_KEY = "stripe_publishable_key"
CONF_ACCESS_KEY = "access_key"

# Config entry options (editable at any time).
CONF_WEBHOOK_SECRET = "webhook_secret"
CONF_PUBLIC_URL = "public_url"
CONF_MAX_MINUTES = "max_minutes"
CONF_PRICE_ENTITY = "price_entity"  # sensor with the current electricity price, kr/kWh incl. tax
# The sensor already holds VAT and tariffs: VAT and the fixed addition go on the spot price only.
CONF_SENSOR_PRICE_FINAL = "sensor_price_final"
CONF_MARKUP = "markup_percent"
CONF_PRICE_AREA = "price_area"  # built-in Danish spot price (DK1 or DK2)
CONF_PRICE_VAT = "price_vat_percent"  # VAT added on top of the sensor or spot price
CONF_PRICE_ADDITION = "price_addition_kwh"  # kr/kWh added to the sensor price (grid tariff, taxes)
CONF_FIXED_PRICE = "fixed_price_kwh"  # used when there is no price sensor, kr/kWh incl. tax
CONF_SAUNA_ENTITY = "sauna_entity"
CONF_SAUNA_POWER = "sauna_power_kw"
CONF_SAUNA_TEMP_ENTITY = "sauna_temperature_entity"
CONF_SAUNA_ENERGY_ENTITY = "sauna_energy_entity"
CONF_SAUNA_MIN_LOAD = "sauna_min_load_percent"
CONF_SAUNA_MAX_TEMP = "sauna_max_temperature"  # highest degrees a guest may choose
CONF_INFRARED_ENTITY = "infrared_entity"
CONF_INFRARED_POWER = "infrared_power_kw"
CONF_INFRARED_TEMP_ENTITY = "infrared_temperature_entity"
CONF_INFRARED_ENERGY_ENTITY = "infrared_energy_entity"
CONF_INFRARED_MIN_LOAD = "infrared_min_load_percent"
CONF_INFRARED_MAX_TEMP = "infrared_max_temperature"
# Switch the heat off (and take payment for the minutes used) when Home Assistant shuts down.
CONF_STOP_ON_SHUTDOWN = "stop_on_shutdown"
# Who sells: shown on the guest page as seller, terms, privacy and receipt.
CONF_SELLER_NAME = "seller_name"
CONF_SELLER_ADDRESS = "seller_address"
CONF_SELLER_CVR = "seller_cvr"
CONF_SELLER_EMAIL = "seller_email"
CONF_SELLER_PHONE = "seller_phone"
CONF_SELLER_MIN_AGE = "seller_min_age"
CONF_SELLER_VAT = "seller_vat_registered"
# The texts appear only when all of these are filled in.
SELLER_REQUIRED = (CONF_SELLER_NAME, CONF_SELLER_ADDRESS, CONF_SELLER_EMAIL, CONF_SELLER_PHONE)
SELLER_TEXTS = (*SELLER_REQUIRED, CONF_SELLER_CVR)
# Set by the switch "Åben for gæster", not by the options screen.
CONF_GUESTS_OPEN = "guests_open"
# Hidden, for tests only: point the Stripe client at a stand-in server.
CONF_STRIPE_API = "stripe_api_base"

UNIT_SAUNA = "sauna"
UNIT_INFRARED = "infrared"
UNITS = (UNIT_SAUNA, UNIT_INFRARED)
UNIT_LABELS = {UNIT_SAUNA: "Sauna", UNIT_INFRARED: "Infrarød"}
UNIT_ENTITY_KEYS = {UNIT_SAUNA: CONF_SAUNA_ENTITY, UNIT_INFRARED: CONF_INFRARED_ENTITY}
UNIT_POWER_KEYS = {UNIT_SAUNA: CONF_SAUNA_POWER, UNIT_INFRARED: CONF_INFRARED_POWER}
UNIT_TEMP_KEYS = {
    UNIT_SAUNA: CONF_SAUNA_TEMP_ENTITY,
    UNIT_INFRARED: CONF_INFRARED_TEMP_ENTITY,
}
UNIT_ENERGY_KEYS = {
    UNIT_SAUNA: CONF_SAUNA_ENERGY_ENTITY,
    UNIT_INFRARED: CONF_INFRARED_ENERGY_ENTITY,
}
UNIT_LOAD_KEYS = {
    UNIT_SAUNA: CONF_SAUNA_MIN_LOAD,
    UNIT_INFRARED: CONF_INFRARED_MIN_LOAD,
}
UNIT_MAX_TEMP_KEYS = {
    UNIT_SAUNA: CONF_SAUNA_MAX_TEMP,
    UNIT_INFRARED: CONF_INFRARED_MAX_TEMP,
}

CURRENCY = "dkk"
DEFAULT_MARKUP = 25  # percent on top of what the electricity costs us
DEFAULT_MIN_LOAD = 100  # percent of full power at the lowest temperature; 100 = temperature does not change the price
MIN_MINUTES = 10
MINUTE_STEP = 5
MAX_MINUTES_LIMIT = 180  # three hours, never more
DEFAULT_MAX_MINUTES = 180
MIN_MAX_MINUTES = 10

# A session that was started but never paid is dropped after this long.
PENDING_TIMEOUT = 5 * 60
# A reservation is given up after this many cards were refused for it (told by Stripe's webhook).
MAX_PAYMENT_FAILURES = 3
# The heater is never switched off by the "device is off" rule before this.
DEVICE_OFF_GRACE = 90
DEVICE_OFF_CONFIRM = 60
# Seconds we wait for the heater itself to report that it switched on or off.
DEVICE_ON_WAIT = 15
DEVICE_OFF_WAIT = 10
TICK_SECONDS = 30
HISTORY_LIMIT = 500  # sessions that really ran
UNSTARTED_LIMIT = 50  # reservations that never started, counted on their own
# Home Assistant counts as "was away" when a running session was not looked at for this long.
AWAY_SECONDS = 90
# Taking the money is tried again with longer and longer breaks, at most this long apart.
SETTLE_RETRY_MAX = 3600
# The owner is told once this many attempts in a row have failed.
SETTLE_ALERT_AFTER = 3
# How long an unload waits for a payment that is on its way to Stripe.
SETTLE_WAIT = 35

# The only kinds of entity a heater may be wired to: their "off" state means "not heating".
# A script is not among them: switching a script off only stops the script, never what it
# switched on, so the heater could not be switched off again.
OFF_MEANS_STOPPED = ("switch", "input_boolean", "climate", "fan", "light")

# Smallest amount Stripe accepts per currency, used only as a fallback when
# Stripe refuses to capture a very small amount.
STRIPE_MINIMUM_MINOR = {"dkk": 250, "eur": 50, "usd": 50, "sek": 300, "nok": 300}

STORAGE_KEY = "sauna_pay.sessions"
STORAGE_VERSION = 1
# A small file of its own, written every tick while a heater runs: when it was last seen on.
STORAGE_KEY_SEEN = "sauna_pay.seen"

SIGNAL_UPDATE = "sauna_pay_update"
EVENT_FINISHED = "sauna_pay_session_finished"

SERVICE_STOP = "stop"
SERVICE_SHOW_LINK = "show_link"

# Session states.
STATUS_PENDING = "pending"  # card not yet reserved
STATUS_ACTIVE = "active"  # reserved and heating
STATUS_FINISHED = "finished"  # stopped; payment settled or being settled
STATUS_CANCELLED = "cancelled"  # never started; reservation released
