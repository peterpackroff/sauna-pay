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
import hmac
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .manager import SessionError, SessionManager
from .stripe_api import verify_webhook_signature

if TYPE_CHECKING:
    from . import SaunaPayRuntime

_LOGGER = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'self'",
}
STATUS_FOR_CODE = {
    "busy": 409,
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


def _json(data: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=SECURITY_HEADERS)


def _error(code: str, message: str, status: int | None = None) -> web.Response:
    return _json(
        {"error": code, "message": message}, status or STATUS_FOR_CODE.get(code, 400)
    )


def _runtime(hass: HomeAssistant, key: str) -> SaunaPayRuntime | None:
    runtime = hass.data.get(DOMAIN, {}).get("runtime")
    if runtime is None or not hmac.compare_digest(
        runtime.access_key.encode(), key.encode()
    ):
        return None
    return runtime


def _client(request: web.Request) -> str:
    return request.remote or "unknown"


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
        self, request: web.Request, key: str, *, create: bool = False
    ) -> tuple[SaunaPayRuntime | None, web.Response | None]:
        hass: HomeAssistant = request.app["hass"]
        runtime = _runtime(hass, key)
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
        runtime, denied = await self._guard(request, key)
        if denied:
            return denied
        config = json.dumps(
            {
                "api": f"/api/sauna_pay/{key}",
                "publishableKey": runtime.publishable_key,
            }
        ).replace("<", "\\u003c")
        html = runtime.page_template.replace("__CONFIG__", config)
        return web.Response(
            text=html, content_type="text/html", headers=SECURITY_HEADERS
        )


class StateView(_GuestView):
    """Which heaters exist, what they cost and whether they are free."""

    url = "/api/sauna_pay/{key}/state"
    name = "api:sauna_pay:state"

    async def get(self, request: web.Request, key: str) -> web.Response:
        runtime, denied = await self._guard(request, key)
        if denied:
            return denied
        manager = runtime.manager
        return _json(
            {
                "currency": manager.currency,
                "markup_percent": manager.markup_percent,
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
            unit = str(body["unit"])
            minutes = int(body["max_minutes"])
            temperature = body.get("temperature")
            temperature = int(temperature) if temperature is not None else None
        except (ValueError, KeyError, TypeError):
            return _error("bad_request", "Ugyldig forespørgsel.")
        try:
            session, client_secret = await runtime.manager.async_create(
                unit, minutes, temperature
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
        runtime, denied = await self._guard(request, key)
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
        runtime, denied = await self._guard(request, key)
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
    """Stripe tells us a card was reserved (optional, a safety net)."""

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
        hass.async_create_task(runtime.manager.async_handle_webhook(event))
        return web.Response(status=200)


VIEWS = (
    PageView,
    StateView,
    SessionsView,
    SessionView,
    SessionActionView,
    WebhookView,
)
