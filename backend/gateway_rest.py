"""This app's own calls to the gateway's REST API: the notification push and the usage read.

Two gateway routes this app calls with its own app token (``ctx.app_token``), over
the gateway's loopback origin (``ctx.gateway_origin``), the way a spawned backend
calls them:

* ``POST /api/notifications/push`` -- every app token reaches it. The gateway takes
  the producer from the verified token, never from the body, holds the channel to
  the ones this app's manifest declares (``notifications.channels``), checks the
  app is enabled under its lifecycle lock, rate limits per app, and answers only
  after the note is persisted.
* ``GET /api/usage/turns?slot=<key>`` -- reached through the exact entry
  ``=/api/usage/turns`` in ``permissions.api``. The gateway answers only the rows
  stamped with this app at write time (owner ruling D10).

The token is sent as the port's session cookie (``mc_token_<port>``), the transport
the App Kit reference shows. Every call is bounded (:data:`TIMEOUT_SEC`), goes only
to a loopback ``http`` origin, and refuses anything it did not expect: no origin,
no token, a non-loopback origin, a transport error, a timeout, a non-JSON or
non-object body. Nothing here retries; each caller decides what a refusal means.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from . import _host

logger = logging.getLogger("kirocrew.app.issue-radar")

#: The longest one call may take, connect and read together.
TIMEOUT_SEC = 10.0
#: The largest answer body read, in bytes.
MAX_BODY_BYTES = 8 * 1024 * 1024

PUSH_PATH = "/api/notifications/push"
USAGE_TURNS_PATH = "/api/usage/turns"

#: Why a call was not answered (:attr:`GatewayAnswer.refused`).
NO_ORIGIN = "no_origin"
NO_TOKEN = "no_token"
TRANSPORT = "transport"
NOT_JSON = "not_json"


@dataclass(frozen=True)
class GatewayAnswer:
    """What one call got back.

    ``refused`` is ``""`` when the gateway answered with a JSON object; ``status``
    is its HTTP status then (any status, the caller judges it) and ``body`` the
    object. Otherwise ``status`` is 0 and ``body`` is empty.
    """

    status: int = 0
    body: dict[str, Any] | None = None
    refused: str = ""

    @property
    def code(self) -> str:
        """The answer's ``code`` field, ``""`` without one."""
        value = (self.body or {}).get("code")
        return value if isinstance(value, str) else ""


def _loopback_origin(origin: str) -> tuple[str, int] | None:
    """``(origin, port)`` for an ``http`` loopback origin with a port, else ``None``.

    The gateway names ``http://127.0.0.1:<port>`` or ``http://[::1]:<port>``; any
    other origin (a name, a routable address, a path, credentials) is not one this
    app sends its token to.
    """
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "http" or not port or parts.path not in ("", "/"):
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    try:
        if not ipaddress.ip_address(parts.hostname or "").is_loopback:
            return None
    except ValueError:
        return None
    return origin.rstrip("/"), port


async def _call(method: str, path: str, **request: Any) -> GatewayAnswer:
    target = _loopback_origin(_host.gateway_origin())
    if target is None:
        return GatewayAnswer(refused=NO_ORIGIN)
    origin, port = target
    token = await _host.app_token()
    if not token:
        return GatewayAnswer(refused=NO_TOKEN)
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SEC)
    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            cookies={f"mc_token_{port}": token},
            trust_env=False,
        ) as session:
            async with session.request(
                method, f"{origin}{path}", allow_redirects=False, **request
            ) as resp:
                raw = await resp.content.read(MAX_BODY_BYTES + 1)
                status = resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError):
        logger.warning("issue-radar: the gateway call %s %s failed", method, path, exc_info=True)
        return GatewayAnswer(refused=TRANSPORT)
    if len(raw) > MAX_BODY_BYTES:
        return GatewayAnswer(refused=NOT_JSON)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return GatewayAnswer(refused=NOT_JSON)
    if not isinstance(body, dict):
        return GatewayAnswer(refused=NOT_JSON)
    return GatewayAnswer(status=status, body=body)


async def push_notification(
    channel: str,
    *,
    title: str,
    body: str,
    url: str | None = None,
    group_key: str | None = None,
    meta: dict[str, Any] | None = None,
) -> GatewayAnswer:
    """``POST /api/notifications/push`` for one note on this app's *channel*."""
    payload: dict[str, Any] = {"channel": channel, "title": title, "body": body}
    if url is not None:
        payload["url"] = url
    if group_key is not None:
        payload["group_key"] = group_key
    if meta:
        payload["meta"] = meta
    return await _call("POST", PUSH_PATH, json=payload)


async def usage_turns(slot: str, *, days: float) -> GatewayAnswer:
    """``GET /api/usage/turns?slot=<slot>&days=<days>``: this app's own rows for *slot*."""
    return await _call("GET", USAGE_TURNS_PATH, params={"slot": slot, "days": f"{days:g}"})


#: What a push came to (:func:`push_outcome`).
DELIVERED = "delivered"
DROPPED = "dropped"
DEFERRED = "deferred"


def push_outcome(answer: GatewayAnswer) -> str:
    """DELIVERED, DROPPED or DEFERRED for a push's answer.

    DELIVERED only for the route's ``{"ok": true}``, which it sends after the note is
    persisted. DEFERRED when a later try may land: a transport failure or an
    unreadable answer, the rate limiter (429), an expired token (401), a delivery or
    persistence failure (5xx). DROPPED when retrying cannot help: no origin or no
    token (the app is off, or the gateway is bound where this host cannot reach
    it), an undeclared channel, a disabled app, a payload the bus refuses (4xx).
    """
    if answer.refused in (NO_ORIGIN, NO_TOKEN):
        return DROPPED
    if answer.refused:
        return DEFERRED
    if 200 <= answer.status < 300:
        return DELIVERED if (answer.body or {}).get("ok") is True else DEFERRED
    if answer.status in (401, 429) or answer.status >= 500:
        return DEFERRED
    return DROPPED
