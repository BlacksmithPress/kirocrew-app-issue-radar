"""The Shortcut API token: whether one is stored, and storing or forgetting it.

Shortcut has no vendor CLI to own the credential, and App Kit has no seam to read
a vault secret, so the owner enters the token in the Connect panel and the app
keeps it (``shortcut_transport.save_token``: owner-only, under a directory
``app.json`` declares in ``credentialMasks``), with the workspace Shortcut says it
is for. A token Shortcut refuses is not stored. Every route is owner only, and storing
or forgetting the token, a credential, is the machine owner's alone. The token is never
answered, logged or audited; a change is audit-or-deny, its row written before the file
changes.
"""

from __future__ import annotations

import asyncio

from aiohttp import web

from .. import _host, shortcut_transport
from ..errors import ProviderCliError


def _token_state(configured: bool) -> web.Response:
    return web.json_response({"configured": configured})


async def _token_owner(request: web.Request, *, change: bool) -> web.Response | None:
    return await _host.require_owner_dashboard_request(
        request, "issue_radar.shortcut_token", host_only=change
    )


def _token_change_audited(outcome: str) -> web.Response | None:
    try:
        _host.audit_or_raise("shortcut_token", outcome)
    except _host.AuditUnavailable:
        return web.json_response(
            {"error": "the change could not be audited", "code": "audit_unavailable"}, status=503
        )
    return None


async def _handle_get_shortcut_token(request: web.Request) -> web.Response:
    """GET /shortcut/token -> ``{"configured": bool}``; never the token."""
    if (denied := await _token_owner(request, change=False)) is not None:
        return denied
    return _token_state(await asyncio.to_thread(shortcut_transport.has_token))


async def _handle_put_shortcut_token(request: web.Request) -> web.Response:
    """PUT /shortcut/token ``{"token": str}`` -> store it, replacing any earlier one."""
    if (denied := await _token_owner(request, change=True)) is not None:
        return denied
    try:
        body = await request.json()
    except Exception:
        return web.json_response(
            {"error": "request body must be JSON", "code": "invalid_json"}, status=400
        )
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token.strip():
        return web.json_response({"error": "missing 'token'", "code": "token_required"}, status=400)
    if not shortcut_transport.is_valid_token(token.strip()):
        return web.json_response(
            {"error": "That is not a Shortcut API token.", "code": "token_invalid"}, status=400
        )
    if (refused := await asyncio.to_thread(_token_change_audited, "saved")) is not None:
        return refused
    try:
        await asyncio.to_thread(shortcut_transport.save_token, token)
    except ProviderCliError as exc:
        # Shortcut refused it or did not answer; nothing was stored.
        return web.json_response({"error": str(exc), "code": "token_rejected"}, status=400)
    return _token_state(True)


async def _handle_delete_shortcut_token(request: web.Request) -> web.Response:
    """DELETE /shortcut/token -> forget the stored token."""
    if (denied := await _token_owner(request, change=True)) is not None:
        return denied
    if (refused := await asyncio.to_thread(_token_change_audited, "cleared")) is not None:
        return refused
    await asyncio.to_thread(shortcut_transport.clear_token)
    return _token_state(False)
