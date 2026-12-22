"""Shortcut REST v3 transport for Issue Radar.

Shortcut has no vendor CLI the way GitHub (``gh``), GitLab (``glab``) and Azure
DevOps (``az``) do, so this is the one provider that speaks HTTPS itself. It
keeps the same safety properties the CLI clients get from their CLIs:

* **One pinned host.** Every request goes to ``https://api.app.shortcut.com``;
  the path is built here from validated parts, never taken from a caller or a
  response. A ``next`` page link from the search API is reduced to its query
  string and re-joined onto the pinned search path.
* **No redirects.** A 3xx is refused, never followed: urllib's default handler
  would copy the ``Shortcut-Token`` header to wherever the redirect points.
* **The token never leaves the header.** The owner enters it in the Connect
  panel; it is kept in the app's own data directory, in an owner-only file under
  ``secrets/``, which ``app.json`` declares in ``credentialMasks`` so no agent
  sandbox can read it (:func:`save_token`). Beside it sits the workspace the token
  answered for when it was saved, so a connection naming another workspace is
  refused rather than acted on (see ``shortcut_client._workspace``). It is read
  once per client call (see :func:`one_token`), sent only as the ``Shortcut-Token`` header, and never
  logged, returned, cached elsewhere or put in an error. A missing token is a
  :class:`ProviderSetupError` (``not_authenticated``), which the Connect panel
  turns into the token field.
* **Audit-or-deny.** Like a ``glab`` or ``az`` spawn, every request writes an
  ``invoked`` row through ``ctx.audit.record_or_raise`` first (method and path,
  never the query or the token) and is refused when the row does not land.
* **Errors are the shared taxonomy.** 401 -> setup, 403 -> permission, 404 ->
  not found, 400/422 -> invalid input, 429 -> one bounded retry, then
  :class:`ProviderCliError`.
"""

from __future__ import annotations

import contextvars
import functools
import json
import logging
import os
import stat
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from . import _host
from . import provider_cli as _provider_cli
from .errors import (
    ProviderCliError,
    ProviderInvalidInputError,
    ProviderNotFoundError,
    ProviderPermissionError,
    ProviderSetupError,
)

logger = logging.getLogger("kirocrew.app.issue-radar")

API_HOST = "api.app.shortcut.com"
API_ROOT = f"https://{API_HOST}/api/v3"

TIMEOUT_SEC = 25.0
PAGINATE_TIMEOUT_SEC = 150.0

#: Search API page size cap (documented maximum 250).
SEARCH_PAGE_SIZE = 250
#: The search API refuses to page past its first 1000 matches.
SEARCH_RESULT_CAP = 1000

#: How long one 429 may make us wait before the single retry.
_RETRY_AFTER_CAP_SEC = 10.0

#: The token file, under the app's data directory. ``secrets/`` is declared in
#: ``app.json`` ``credentialMasks``, so every agent sandbox has it masked.
#: shortcut: the app keeps the token itself because App Kit has no seam to read a
#: vault secret an owner granted; move to that seam once Kiro Crew offers one.
TOKEN_DIR = "secrets"
TOKEN_FILE = "shortcut-token"
#: Shortcut tokens are UUIDs; anything far longer is not one.
_TOKEN_MAX_BYTES = 512
#: The token file: the token, then its workspace slug.
_FILE_MAX_BYTES = 1024


def _token_path():
    return _host.app_data_dir() / TOKEN_DIR / TOKEN_FILE


def is_valid_token(token: str) -> bool:
    # A header value holds no whitespace or control character.
    return bool(token) and token.isascii() and token.isprintable() and " " not in token \
        and len(token) <= _TOKEN_MAX_BYTES


def _read_own_file(path) -> bytes:
    """The bytes of the app's own token file; ``b""`` when absent or refused.

    Opened directly, not through ``read_bytes_nofollow``: that gate refuses every
    path an installed app declares in ``credentialMasks``, this app's own included.
    A link at the final name, a second hard link or a non-regular file is refused.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and os.path.islink(path):  # Windows has no O_NOFOLLOW
        return b""
    try:
        fd = os.open(path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return b""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _FILE_MAX_BYTES:
            return b""
        return os.read(fd, _FILE_MAX_BYTES)
    finally:
        os.close(fd)


def stored_credentials() -> tuple[str, str]:
    """``(token, workspace slug)`` as saved, each ``""`` when absent or unreadable.

    Never logged.
    """
    try:
        raw = _read_own_file(_token_path())
    except Exception:  # noqa: BLE001 - no data dir: "not provided"
        logger.debug("Shortcut token unavailable")
        return "", ""
    try:
        lines = raw.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return "", ""
    token = lines[0].strip()
    workspace = lines[1].strip().lower() if len(lines) > 1 else ""
    return token, workspace


def shortcut_token() -> str:
    """The stored Shortcut API token, or ``""`` when none is stored or it cannot be read."""
    return stored_credentials()[0]


def has_token() -> bool:
    return bool(shortcut_token())


def workspace_slug(me: object) -> str:
    """The workspace URL slug a ``GET /member`` answer names, or ``""``."""
    workspace = me.get("workspace2") if isinstance(me, dict) else None
    return str((workspace or {}).get("url_slug") or "").lower() if isinstance(workspace, dict) else ""


def save_token(token: str) -> str:
    """Ask Shortcut which workspace *token* is for, then store both owner-only.

    Replaces any earlier token. Returns the workspace slug. Blocking.
    Raises :class:`ProviderInvalidInputError` for a value that cannot be a header,
    and the transport's errors (401 -> :class:`ProviderSetupError`) when Shortcut
    refuses it; nothing is stored then.
    """
    token = token.strip() if isinstance(token, str) else ""
    if not is_valid_token(token):
        raise ProviderInvalidInputError("That is not a Shortcut API token.")
    handle = _CALL_TOKEN.set({"creds": (token, "")})
    try:
        workspace = workspace_slug(request("GET", "/member"))
    finally:
        _CALL_TOKEN.reset(handle)
    if not workspace:
        raise ProviderCliError("Shortcut did not name the token's workspace; the token was not saved")
    path = _token_path()
    _host.require_sdk("ensure_owner_only_dir")(path.parent)
    _host.atomic_write(path, f"{token}\n{workspace}\n", restrict_to_owner=True)
    return workspace


def clear_token() -> None:
    """Forget the stored token. Blocking; absent is fine."""
    try:
        _token_path().unlink()
    except FileNotFoundError:
        pass


SETUP_MESSAGE = (
    "No Shortcut API token: enter one in Issue Radar's Connect panel "
    "(Shortcut: Settings -> API Tokens)."
)


#: The token read for the client call in progress (see :func:`one_token`).
_CALL_TOKEN: contextvars.ContextVar[dict | None] = contextvars.ContextVar("shortcut_call_token", default=None)


def one_token(fn):
    """Read the token at most once for one whole client call.

    The read stays lazy (first request), so a call that fails validation first
    never touches the token file, and a missing token raises where it always did.
    Nested client calls share the outer call's token.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if _CALL_TOKEN.get() is not None:
            return fn(*args, **kwargs)
        handle = _CALL_TOKEN.set({})
        try:
            return fn(*args, **kwargs)
        finally:
            _CALL_TOKEN.reset(handle)

    return wrapper


def _credentials() -> tuple[str, str]:
    """The stored ``(token, workspace)``, read once per client call."""
    cell = _CALL_TOKEN.get()
    if cell and "creds" in cell:
        return cell["creds"]
    creds = stored_credentials()
    if cell is not None:
        cell["creds"] = creds
    return creds


def _token() -> str:
    token = _credentials()[0]
    if not token:
        raise ProviderSetupError(SETUP_MESSAGE, reason="not_authenticated")
    # Refuse a bad token rather than let the HTTP client raise with it in hand.
    if not is_valid_token(token):
        raise ProviderSetupError(
            "The stored Shortcut token is not a Shortcut API token.",
            reason="not_authenticated",
        )
    return token


def token_workspace() -> str:
    """The workspace slug the stored token was saved for.

    Raises :class:`ProviderSetupError` when there is no usable token, or the
    token was stored without its workspace (save it again).
    """
    _token()
    workspace = _credentials()[1]
    if not workspace:
        raise ProviderSetupError(
            "The stored Shortcut token does not say which workspace it is for: "
            "enter it again in Issue Radar's Connect panel.",
            reason="not_authenticated",
        )
    return workspace


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so the token header is never re-sent elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None  # urllib then raises the 3xx as an HTTPError


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(request: urllib.request.Request, timeout: float) -> tuple[int, bytes, dict[str, str]]:
    """Send one request. The single network seam tests replace."""
    try:
        with _OPENER.open(request, timeout=timeout) as response:  # noqa: S310 - pinned https host
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b"", dict(exc.headers or {})
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderCliError(f"could not reach Shortcut: {reason}") from None


def _error_text(body: bytes) -> str:
    """Shortcut's own message from an error body, short and token-free."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return ""
    if isinstance(data, dict):
        text = data.get("message") or data.get("error") or ""
        return str(text)[:300]
    return ""


def _retry_after(headers: dict[str, str]) -> float:
    for name, value in headers.items():
        if name.lower() == "retry-after":
            try:
                return max(0.0, min(float(value), _RETRY_AFTER_CAP_SEC))
            except ValueError:
                break
    return 2.0


def request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: Any = None,
    timeout: float = TIMEOUT_SEC,
) -> Any:
    """``method`` ``API_ROOT + path`` and return the decoded JSON body.

    ``path`` must start with ``/`` and is joined onto the pinned root, so no
    caller can steer the request to another host.
    """
    if not path.startswith("/") or "//" in path or ".." in path:
        raise ProviderCliError(f"refusing Shortcut path {path!r}")
    url = API_ROOT + path
    if params:
        url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Shortcut-Token": _token(),
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "kirocrew-issue-radar",
    }
    target = f"{method} {path}"
    try:
        _provider_cli.audit_spawn("shortcut_api", target, "invoked")
    except _host.AuditUnavailable as exc:
        raise ProviderCliError(f"refusing to call Shortcut unaudited: {exc}") from exc
    for attempt in (1, 2):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            status, raw, response_headers = _open(req, timeout)
        except ProviderCliError as exc:
            _provider_cli.audit_spawn("shortcut_api", target, "failure", error=str(exc))
            raise
        if status == 429 and attempt == 1:
            time.sleep(_retry_after(response_headers))
            continue
        break
    _provider_cli.audit_spawn(
        "shortcut_api", target, "ok" if 200 <= status < 300 else "failure",
        error="" if 200 <= status < 300 else f"HTTP {status}",
    )
    if 300 <= status < 400:
        raise ProviderCliError(f"Shortcut redirected the request (HTTP {status}); refusing to follow")
    if 200 <= status < 300:
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise ProviderCliError("Shortcut returned a body that is not JSON") from None
    detail = _error_text(raw)
    suffix = f": {detail}" if detail else ""
    if status == 401:
        raise ProviderSetupError(
            f"Shortcut refused the API token (HTTP 401){suffix}", reason="not_authenticated"
        )
    if status == 403:
        raise ProviderPermissionError(f"Shortcut denied access (HTTP 403){suffix}")
    if status == 404:
        raise ProviderNotFoundError(f"Shortcut has no such resource (HTTP 404){suffix}")
    if status in (400, 422):
        raise ProviderInvalidInputError(f"Shortcut rejected the request (HTTP {status}){suffix}")
    if status == 429:
        raise ProviderCliError("Shortcut rate limit reached (HTTP 429); try again in a minute")
    raise ProviderCliError(f"Shortcut API error (HTTP {status}){suffix}")


def _next_params(next_link: object) -> dict[str, str] | None:
    """The query parameters of a search ``next`` link, or None at the end.

    Only the QUERY is taken from the link; its host and path are ignored, so a
    response cannot redirect the next request anywhere but the pinned search path.
    """
    if not next_link or not isinstance(next_link, str):
        return None
    query = urlparse(next_link).query if ("?" in next_link or "://" in next_link) else ""
    if not query:
        # A bare token rather than a path+query.
        return {"next": next_link}
    return dict(parse_qsl(query))


def search_stories(
    query: str, *, timeout: float = PAGINATE_TIMEOUT_SEC, limit: int = SEARCH_RESULT_CAP
) -> tuple[list[dict], bool]:
    """Every story matching Shortcut search ``query``, up to ``limit``.

    Returns ``(stories, truncated)``. ``truncated`` is True when Shortcut holds
    more matches than were returned (its own 1000 cap, or ``limit``).
    shortcut: capped at Shortcut's 1000-result search window; switch to a
    narrower query per state if a team ever has more open stories than that.
    """
    deadline = time.monotonic() + timeout
    base: dict[str, Any] = {
        "query": query,
        "page_size": min(SEARCH_PAGE_SIZE, max(1, int(limit))),
        "detail": "slim",
    }
    params: dict[str, Any] | None = base
    stories: list[dict] = []
    total = 0
    while params is not None and len(stories) < limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderCliError("Shortcut story search timed out")
        page = request("GET", "/search/stories", params=params, timeout=min(TIMEOUT_SEC, remaining))
        if not isinstance(page, dict):
            raise ProviderCliError("Shortcut search returned an unexpected shape")
        rows = [row for row in page.get("data") or [] if isinstance(row, dict)]
        stories.extend(rows)
        total = int(page.get("total") or len(stories))
        if not rows:
            break
        following = _next_params(page.get("next"))
        # A bare token rides on the original query; a path+query carries its own.
        params = None if following is None else (
            {**base, **following} if set(following) == {"next"} else following
        )
    truncated = total > len(stories) or len(stories) > limit
    return stories[:limit], truncated
