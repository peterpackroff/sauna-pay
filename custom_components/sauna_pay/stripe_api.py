"""A very small Stripe client (only what Sauna Pay needs) and webhook check."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import aiohttp

from .const import STRIPE_API


class StripeError(Exception):
    """Stripe refused a request or could not be reached."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _flatten(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    """Turn nested dicts and lists into Stripe's bracketed form fields."""
    out: list[tuple[str, str]] = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if value is None:
            continue
        if isinstance(value, dict):
            out.extend(_flatten(value, name))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                out.append((f"{name}[{index}]", str(item)))
        elif isinstance(value, bool):
            out.append((name, "true" if value else "false"))
        else:
            out.append((name, str(value)))
    return out


class StripeClient:
    """Calls the Stripe REST API with the secret key."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        secret_key: str,
        base_url: str = STRIPE_API,
    ) -> None:
        self._session = session
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")

    async def _request(
        self,
        method: str,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._secret_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with self._session.request(
                method,
                f"{self._base_url}{path}",
                data=_flatten(data) if data and method != "GET" else None,
                params=_flatten(data) if data and method == "GET" else None,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                try:
                    body = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    body = {}
                if response.status >= 400:
                    error = (body or {}).get("error", {}) if isinstance(body, dict) else {}
                    raise StripeError(
                        error.get("message") or f"Stripe answered {response.status}",
                        code=error.get("code") or error.get("type"),
                        status=response.status,
                    )
                return body if isinstance(body, dict) else {}
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StripeError(f"Could not reach Stripe: {err}") from err

    async def check_key(self) -> None:
        """Raise StripeError if the key is not accepted."""
        await self._request("GET", "/v1/payment_intents", {"limit": 1})

    async def create_intent(
        self,
        *,
        amount: int,
        currency: str,
        description: str,
        metadata: dict[str, str],
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create a card payment that only reserves (holds) the amount."""
        return await self._request(
            "POST",
            "/v1/payment_intents",
            {
                "amount": amount,
                "currency": currency,
                "capture_method": "manual",
                "payment_method_types": ["card"],
                "description": description,
                "metadata": metadata,
            },
            idempotency_key=idempotency_key,
        )

    async def get_intent(self, intent_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/payment_intents/{intent_id}")

    async def capture(
        self, intent_id: str, amount: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """Take `amount` from the reservation; Stripe releases the rest."""
        return await self._request(
            "POST",
            f"/v1/payment_intents/{intent_id}/capture",
            {"amount_to_capture": amount},
            idempotency_key=idempotency_key,
        )

    async def cancel(self, intent_id: str, *, idempotency_key: str) -> dict[str, Any]:
        """Release the whole reservation."""
        return await self._request(
            "POST",
            f"/v1/payment_intents/{intent_id}/cancel",
            idempotency_key=idempotency_key,
        )


def verify_webhook_signature(
    payload: bytes,
    header: str | None,
    secret: str,
    *,
    tolerance: int = 300,
    now: float | None = None,
) -> bool:
    """Check Stripe's `Stripe-Signature` header (HMAC-SHA256 of `t.payload`)."""
    if not header or not secret:
        return False
    timestamp: str | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        signed_at = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - signed_at) > tolerance:
        return False
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return any(
        hmac.compare_digest(expected.encode(), sig.encode("utf-8", "replace"))
        for sig in signatures
    )
