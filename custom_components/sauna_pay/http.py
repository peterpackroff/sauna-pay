"""The guest's phone talks to Home Assistant through these web endpoints.

None of them use Home Assistant's login: the guest has no account. Access is
protected by a long random key in the link (so strangers cannot use the page to
test stolen cards), by a per-address rate limit, and by session ids that are
unguessable. Money is only ever moved by the server after it has asked Stripe.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Coroutine
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN, STATUS_ACTIVE, STATUS_PENDING, STRIPE_MINIMUM_MINOR
from .manager import SessionError, SessionManager
from .stripe_api import verify_webhook_signature

if TYPE_CHECKING:
    from . import SaunaPayRuntime

_LOGGER = logging.getLogger(__name__)

# For answers that are only data: nothing may be loaded or shown inside a frame.
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
}
# What the page itself may load: its own script (by nonce), Stripe's script and frames,
# and calls to this server and to Stripe. The hosts are the ones Stripe lists for
# Stripe.js and Link. The page's styles are inline, and Stripe.js sets styles on its frames.
PAGE_POLICY = (
    "default-src 'none'",
    "script-src 'nonce-{nonce}' https://js.stripe.com https://*.js.stripe.com",
    "style-src 'unsafe-inline'",
    "connect-src 'self' https://api.stripe.com https://link.com https://*.link.com",
    "frame-src https://js.stripe.com https://*.js.stripe.com https://hooks.stripe.com"
    " https://link.com https://*.link.com",
    "img-src 'self' data: https://*.stripe.com https://*.link.com",
    "base-uri 'none'",
    "frame-ancestors 'none'",
)
STATUS_FOR_CODE = {
    "busy": 409,
    "one_at_a_time": 409,
    "closed": 503,
    "not_loaded": 503,
    "price_unavailable": 503,
    "device_unavailable": 503,
    "not_found": 404,
    "payment_unavailable": 502,
    "start_failed": 502,
}


class RateLimiter:
    """Allow at most `limit` calls per `window` seconds for each key."""

    def __init__(
        self, limit: int, window: float, now=time.monotonic, max_keys: int = 10_000
    ) -> None:
        self._limit = limit
        self._window = window
        self._now = now
        self._max_keys = max_keys
        # ordered by each key's latest allowed call, oldest first
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = self._now()
        hits = self._hits.get(key) or deque()
        while hits and now - hits[0] > self._window:
            hits.popleft()
        if len(hits) >= self._limit:
            return False
        hits.append(now)
        self._hits.pop(key, None)
        self._hits[key] = hits
        while self._hits:
            oldest = next(iter(self._hits))
            fresh = now - self._hits[oldest][-1] <= self._window
            if fresh and len(self._hits) <= self._max_keys:
                break
            del self._hits[oldest]
        return True


def page_headers(nonce: str) -> dict[str, str]:
    """Headers for the page itself, with the rules for what it may load."""
    return {
        **SECURITY_HEADERS,
        "Content-Security-Policy": "; ".join(PAGE_POLICY).format(nonce=nonce),
    }


def link_fingerprint(key: str) -> str:
    """What is kept of a guest link on the sessions made with it (never the key itself)."""
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8", "replace"), right.encode("utf-8", "replace")
    )


def _json(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=SECURITY_HEADERS)


def _error(code: str, message: str, status: int | None = None) -> web.Response:
    return _json(
        {"error": code, "message": message}, status or STATUS_FOR_CODE.get(code, 400)
    )


def _runtime(
    hass: HomeAssistant,
    key: str,
    session_id: str | None = None,
    *,
    look: bool = False,
) -> SaunaPayRuntime | None:
    """The loaded integration, if `key` opens it.

    The current guest link opens everything. A link the owner has replaced still opens
    the sessions that were started with it, so a guest who is in the sauna can still
    press SLUK. While such a session runs, the old link also opens the page itself
    (`look`), because a phone often loads the page again when it wakes up. It opens
    nothing else: no new reservation and no start.
    """
    runtime = hass.data.get(DOMAIN, {}).get("runtime")
    if runtime is None:
        return None
    if _same(runtime.access_key, key):
        return runtime
    mark = link_fingerprint(key)
    if look:
        sessions = [s for s in runtime.manager.history() if s.status == STATUS_ACTIVE]
    else:
        session = runtime.manager.get(session_id) if session_id else None
        sessions = [session] if session is not None and session.status != STATUS_PENDING else []
    if any(s.link and _same(s.link, mark) for s in sessions):
        return runtime
    return None


def _client(request: web.Request) -> str:
    return request.remote or "unknown"


def _whole(value: Any) -> int:
    """A whole number from the request, or ValueError."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("not a number")
    return int(value)  # refuses NaN; infinity raises OverflowError


async def _finish(hass: HomeAssistant, work: Coroutine[Any, Any, Any]) -> Any:
    """Run `work` to the end even if the guest's phone drops the connection.

    Home Assistant cancels a request the moment its connection is lost. A start that was
    cut in half there could leave the heater on with nobody paying for it.
    """
    task = hass.async_create_task(work)
    # if nobody is left to hear the answer, a refusal must not be logged as a crash
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(task)


class _GuestView(HomeAssistantView):
    requires_auth = False
    cors_allowed = False

    async def _guard(
        self,
        request: web.Request,
        key: str,
        *,
        create: bool = False,
        session_id: str | None = None,
        look: bool = False,
    ) -> tuple[SaunaPayRuntime | None, web.Response | None]:
        hass: HomeAssistant = request.app["hass"]
        runtime = _runtime(hass, key, session_id, look=look)
        if runtime is None:
            return None, web.Response(status=404, headers=SECURITY_HEADERS)
        if not runtime.limiter.allow(_client(request)):
            return None, _error("rate_limited", "For mange forsøg. Vent lidt.", 429)
        if create and not runtime.create_limiter.allow(_client(request)):
            return None, _error("rate_limited", "For mange forsøg. Vent lidt.", 429)
        return runtime, None


class PageView(_GuestView):
    """The mobile page itself."""

    url = "/sauna-pay/{key}"
    name = "sauna_pay:page"

    async def get(self, request: web.Request, key: str) -> web.Response:
        runtime, denied = await self._guard(request, key, look=True)
        if denied:
            return denied
        config = json.dumps(
            {
                "api": f"/api/sauna_pay/{key}",
                "publishableKey": runtime.publishable_key,
                "seller": runtime.seller,
            }
        ).replace("<", "\\u003c")
        nonce = secrets.token_urlsafe(16)
        html = runtime.page_template.replace("__NONCE__", nonce).replace("__CONFIG__", config)
        return web.Response(
            text=html, content_type="text/html", headers=page_headers(nonce)
        )


class StateView(_GuestView):
    """Which heaters exist, what they cost and whether they are free."""

    url = "/api/sauna_pay/{key}/state"
    name = "api:sauna_pay:state"

    async def get(self, request: web.Request, key: str) -> web.Response:
        runtime, denied = await self._guard(request, key, look=True)
        if denied:
            return denied
        manager = runtime.manager
        return _json(
            {
                "currency": manager.currency,
                "markup_percent": manager.markup_percent,
                "max_minutes": manager.max_minutes,
                # the least Stripe can take: a very short use is raised to it
                "minimum_minor": STRIPE_MINIMUM_MINOR.get(manager.currency, 0),
                "open": manager.guests_open,
                "units": [manager.unit_info(unit) for unit in manager.units],
            }
        )


class SessionsView(_GuestView):
    """Start a new reservation."""

    url = "/api/sauna_pay/{key}/sessions"
    name = "api:sauna_pay:sessions"

    async def post(self, request: web.Request, key: str) -> web.Response:
        runtime, denied = await self._guard(request, key, create=True)
        if denied:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("unit"), str):
                raise ValueError("not a reservation")
            unit = body["unit"]
            minutes = _whole(body["max_minutes"])
            temperature = body.get("temperature")
            temperature = _whole(temperature) if temperature is not None else None
        except (ValueError, LookupError, TypeError, OverflowError):
            return _error("bad_request", "Ugyldig forespørgsel.")
        try:
            session, client_secret = await runtime.manager.async_create(
                unit,
                minutes,
                temperature,
                client=_client(request),
                link=link_fingerprint(key),
            )
        except SessionError as err:
            return _error(err.code, err.message)
        return _json(
            {
                **runtime.manager.public(session),
                "client_secret": client_secret,
            },
            201,
        )


class SessionView(_GuestView):
    """Look at one session."""

    url = "/api/sauna_pay/{key}/sessions/{session_id}"
    name = "api:sauna_pay:session"

    async def get(
        self, request: web.Request, key: str, session_id: str
    ) -> web.Response:
        runtime, denied = await self._guard(request, key, session_id=session_id)
        if denied:
            return denied
        session = runtime.manager.get(session_id)
        if session is None:
            return _error("not_found", "Sessionen findes ikke.")
        return _json(runtime.manager.public(session))


class SessionActionView(_GuestView):
    """Confirm (start), stop or cancel one session."""

    url = "/api/sauna_pay/{key}/sessions/{session_id}/{action}"
    name = "api:sauna_pay:session_action"

    async def post(
        self, request: web.Request, key: str, session_id: str, action: str
    ) -> web.Response:
        runtime, denied = await self._guard(request, key, session_id=session_id)
        if denied:
            return denied
        manager: SessionManager = runtime.manager
        hass: HomeAssistant = request.app["hass"]
        try:
            if action == "confirm":
                session = await _finish(hass, manager.async_confirm(session_id))
            elif action == "stop":
                session = await _finish(hass, manager.async_stop(session_id, "guest"))
            elif action == "cancel":
                session = await _finish(hass, manager.async_cancel(session_id))
            else:
                return _error("bad_request", "Ugyldig handling.", 404)
        except SessionError as err:
            return _error(err.code, err.message)
        return _json(manager.public(session))


class WebhookView(HomeAssistantView):
    """Stripe tells us a card was reserved or refused (optional, a safety net)."""

    url = "/api/sauna_pay/webhook"
    name = "api:sauna_pay:webhook"
    requires_auth = False
    cors_allowed = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        runtime: SaunaPayRuntime | None = hass.data.get(DOMAIN, {}).get("runtime")
        if runtime is None or not runtime.webhook_secret:
            return web.Response(status=404)
        payload = await request.read()
        if not verify_webhook_signature(
            payload, request.headers.get("Stripe-Signature"), runtime.webhook_secret
        ):
            return web.Response(status=400)
        try:
            event = json.loads(payload)
        except ValueError:
            return web.Response(status=400)
        # Stripe gets its answer only when the event is dealt with. If the start could
        # not even be tried, the answer is an error, and Stripe sends the event again.
        try:
            await _finish(hass, runtime.manager.async_handle_webhook(event))
        except SessionError as err:
            _LOGGER.warning("A Stripe event could not be handled yet: %s", err.code)
            return web.Response(status=503)
        return web.Response(status=200)


VIEWS = (
    PageView,
    StateView,
    SessionsView,
    SessionView,
    SessionActionView,
    WebhookView,
)
