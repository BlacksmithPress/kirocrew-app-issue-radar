"""Every place Issue Radar reaches into the Kiro Crew gateway, in one module.

An external app's Python runs inside the gateway process, and a private gateway name
moves with the wheel, so a pinned tree that reaches one breaks on the first release
that moves it. Issue Radar reaches the gateway through two public surfaces only:

1. **The App Kit context** handed to its hooks (``ctx``), bound here by
   ``register_routes`` (:func:`bind`) so the watcher, the crews and the CI watch,
   which run in tasks no request passes through, reach it too: the data directory
   and data home, the owner gate (``ctx.require_owner``), outbound redaction
   (``ctx.scrub``), the audit log (``ctx.audit``), health (``ctx.health``), the app's
   own enabled switch and lifecycle admission (``ctx.lifecycle``), the crews' chat
   slots, models, nudge loops, close hooks and crew log (``ctx.chat_slots``), their
   auto-approve grant (``ctx.auto_approve``), the AI one-shots (``ctx.turns``), the
   gateway-run ``gh`` (``ctx.github_cli``), the dashboard's model list and agent
   roster (``ctx.model_list``, ``ctx.agent_roster``), and the app token and gateway
   origin the notification push and the usage read use. :func:`seam` answers ``None``
   for an unbound context or one below :data:`REQUIRED_SDK_LEVEL`, and every caller
   refuses its operation then.

2. **The backend SDK**, ``kiro_crew.apps.backend_sdk`` (App Kit ``api-reference.md``,
   "Backend SDK"): the gateway's own atomic and retrying file helpers, its file
   locks and link checks, its no-follow reads, its local-path redaction, the minimal
   child environment, the provider-CLI lookup and provenance check for ``glab`` and
   ``az``, the session-bus pin for their environment, the GitLab host list, the UI
   language and the model picker's id shape. Each is a delegate to the control the
   gateway itself enforces. :func:`sdk` looks a name up by its spelling; on a gateway
   whose SDK is older than :data:`REQUIRED_SDK_LEVEL`, or that has no such name, it
   answers ``None`` and :func:`require_sdk` raises :class:`HostCapabilityMissing`, so
   the operation that needed it is refused, never run some other way.

The dashboard state a route is handed (``request.app["state"]``, and
``ctx.http_app["state"]`` for the background tasks) is passed to ``ctx.chat_slots``
as the opaque handle that seam takes, through :func:`dashboard_state`, and nothing
here or elsewhere reads anything off it.

This module names one host module, the backend SDK, lazily and by name through
``importlib``, so a missing one never breaks the load.
``tests/test_no_host_imports.py`` pins that no other module of this repository names
``kiro_crew``, that every SDK name used is published at or below the required level,
and that nothing reads the dashboard state or a private slot attribute.
"""

from __future__ import annotations

import importlib
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

logger = logging.getLogger("kirocrew.app.issue-radar")

APP_NAME = "issue-radar"

#: The public backend SDK package, the one host module this app names.
SDK = "kiro_crew.apps.backend_sdk"

#: The App Kit seam level that publishes every host name this app relies on. Level 53
#: added the crew log's legacy entry read (``read_log(..., legacy=True)``), and level 52
#: the provider-CLI lookup and session-bus pin (``provider_executable_candidates``,
#: ``apply_session_bus_address``) and the model pick, withheld and queued-retry fields
#: of ``ctx.chat_slots.status``; every other name used here is older
#: (``ctx.chat_slots`` 7 to 37, ``ctx.github_cli`` 32, ``ctx.turns.run_oneshot`` with
#: ``on_behalf_of`` 26, ``ctx.model_list``, ``ctx.agent_roster`` and ``ctx.data_home``
#: 26, the SDK's ``read_prefix_nofollow`` and ``vetted_executable`` 46, its
#: ``pinned_parent_replace_supported`` 27, its config views 26, ``read_json_or`` 22,
#: ``read_bytes_with_retry`` and ``redact_local_paths`` 21, ``minimal_env`` and the
#: audit's ``record_or_raise`` 17, and the rest of the SDK 7).
REQUIRED_SDK_LEVEL = 53


# ── route records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """One route record for the gateway's ``RouteRegistry``.

    The registry accepts any record with a str ``method``, a str ``path`` and a
    callable ``handler`` from App Kit level 1. ``path`` is relative to
    ``/api/apps/issue-radar``; ``handler`` is called as ``handler(request, ctx)``.
    """

    method: str
    path: str
    handler: Callable[..., Any]


# ── the bound context ───────────────────────────────────────────────────────

_bound_lock = threading.Lock()
_bound_ctx: Any | None = None


def bind(ctx: Any) -> None:
    """Make *ctx* the context every host read below consults.

    A later context replaces an earlier one: an update or a re-enable hands a fresh one.
    """
    global _bound_ctx
    with _bound_lock:
        _bound_ctx = ctx


def unbind(ctx: Any | None = None) -> None:
    """Forget the bound context (only *ctx*, when given)."""
    global _bound_ctx
    with _bound_lock:
        if ctx is None or _bound_ctx is ctx:
            _bound_ctx = None


def bound() -> Any | None:
    """The context :func:`bind` installed, or ``None`` before ``register_routes``."""
    with _bound_lock:
        return _bound_ctx


def _int_level(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def sdk_level(ctx: Any | None = None) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    ctx = bound() if ctx is None else ctx
    return _int_level(getattr(ctx, "sdk_level", 0))


class HostCapabilityMissing(RuntimeError):
    """The gateway does not provide a service this operation requires."""


def seam(name: str) -> Any | None:
    """``ctx.<name>`` of the bound context, or ``None`` below :data:`REQUIRED_SDK_LEVEL`.

    ``None`` too for an unbound context and for a seam the context does not carry
    (``ctx.chat_slots`` without ``permissions.chatSlots``, ``ctx.turns`` without
    ``permissions.agentTurns``), so every caller refuses its operation the same way.
    """
    ctx = bound()
    if ctx is None or sdk_level(ctx) < REQUIRED_SDK_LEVEL:
        return None
    try:
        return getattr(ctx, name, None)
    except Exception:  # noqa: BLE001 - a property that raises means "not provided"
        return None


def require_seam(name: str) -> Any:
    """``ctx.<name>``; raise :class:`HostCapabilityMissing` when :func:`seam` has none."""
    value = seam(name)
    if value is None:
        raise HostCapabilityMissing(
            f"this Kiro Crew gateway does not provide ctx.{name} to issue-radar (App Kit "
            f"level {REQUIRED_SDK_LEVEL} or later, with the manifest's permission, is needed)"
        )
    return value


# ── the backend SDK ─────────────────────────────────────────────────────────


def _sdk_module() -> Any | None:
    try:
        return importlib.import_module(SDK)
    except Exception:  # noqa: BLE001 - any import failure means "not provided"
        return None


def sdk_package_level() -> int:
    """The backend SDK's own ``SDK_LEVEL``; 0 when the package is absent."""
    return _int_level(getattr(_sdk_module(), "SDK_LEVEL", 0))


def sdk(name: str) -> Any | None:
    """The backend SDK's *name*, or ``None`` when the gateway does not provide it.

    ``None`` also for an SDK older than :data:`REQUIRED_SDK_LEVEL`, so a name is never
    taken from a build whose other seams this app cannot use. A name whose binding
    fails is not provided.
    """
    module = _sdk_module()
    if module is None or _int_level(getattr(module, "SDK_LEVEL", 0)) < REQUIRED_SDK_LEVEL:
        return None
    try:
        return getattr(module, name, None)
    except Exception:  # noqa: BLE001 - a failed lazy binding means "not provided"
        return None


def require_sdk(name: str) -> Any:
    """The backend SDK's *name*; raise :class:`HostCapabilityMissing` when absent."""
    value = sdk(name)
    if value is None:
        raise HostCapabilityMissing(
            f"this Kiro Crew does not provide {SDK}.{name} (App Kit level "
            f"{REQUIRED_SDK_LEVEL} or later is needed)"
        )
    return value


class _SdkFunction:
    """An SDK function looked up by name on every call.

    Raises :class:`HostCapabilityMissing` when the SDK has no such name, so the
    operation that needed it is refused. Attribute reads go to the resolved object.
    """

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return require_sdk(self._name)(*args, **kwargs)

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        return getattr(require_sdk(self._name), attr)

    def __repr__(self) -> str:
        return f"<backend sdk {self._name}>"


class _SdkNamespace:
    """A few SDK names under one attribute, each looked up when read.

    The built-in reached these through a private module (``platform_compat``,
    ``atomic_write``, ``hooks``); every name here is the SDK's spelling of the same
    control. A test patches an attribute on the namespace itself.
    """

    def __init__(self, label: str, names: dict[str, str]) -> None:
        object.__setattr__(self, "_label", label)
        object.__setattr__(self, "_names", dict(names))

    def __getattr__(self, attr: str) -> Any:
        names = object.__getattribute__(self, "_names")
        if attr not in names:
            raise AttributeError(f"{object.__getattribute__(self, '_label')} has no {attr!r}")
        return require_sdk(names[attr])

    def __repr__(self) -> str:
        return f"<backend sdk namespace {object.__getattribute__(self, '_label')}>"


#: The surfaces this app needs, named in ``ctx.health`` when the gateway lacks one.
#: Context seams first (``ctx.<name>``), then backend SDK names.
REQUIRED_SEAMS: tuple[str, ...] = (
    "data_dir",
    "data_home",
    "require_owner",
    "scrub",
    "audit",
    "lifecycle",
    "chat_slots",
    "auto_approve",
    "turns",
    "github_cli",
)
REQUIRED_SDK_NAMES: tuple[str, ...] = (
    "atomic_write",
    "read_json_or",
    "read_bytes_with_retry",
    "pinned_parent_replace_supported",
    "file_lock",
    "open_file_no_reparse",
    "is_link_or_junction",
    "first_linked_ancestor",
    "ensure_owner_only_dir",
    "read_bytes_nofollow",
    "read_prefix_nofollow",
    "FileTooLargeError",
    "redact_local_paths",
    "minimal_env",
    "provider_executable_candidates",
    "vetted_executable",
    "apply_session_bus_address",
    "gitlab_hosts",
    "ui_language",
    "normalize_ui_language_tag",
    "is_model_picker_id",
)


def capability_issues() -> list[str]:
    """One line per public surface the running gateway does not provide this app."""
    issues: list[str] = []
    ctx = bound()
    if ctx is None:
        return ["no App Kit context is bound (register_routes has not run)"]
    level = sdk_level(ctx)
    if level < REQUIRED_SDK_LEVEL:
        issues.append(
            f"this Kiro Crew is at App Kit level {level}; issue-radar needs level "
            f"{REQUIRED_SDK_LEVEL} or later"
        )
        return issues
    for name in REQUIRED_SEAMS:
        if seam(name) is None:
            issues.append(f"ctx.{name}: the gateway does not provide it to issue-radar")
    package = sdk_package_level()
    if package < REQUIRED_SDK_LEVEL:
        issues.append(f"{SDK}: level {package}, issue-radar needs {REQUIRED_SDK_LEVEL}")
        return issues
    missing = [name for name in REQUIRED_SDK_NAMES if sdk(name) is None]
    if missing:
        issues.append(f"{SDK} lacks {', '.join(missing)}")
    return issues


# ── public seams with a fail-closed stand-in ────────────────────────────────


def _owner_denied() -> web.Response:
    return web.json_response(
        {"error": "owner authorization required", "code": "owner_only"}, status=403
    )


#: The built-in named its owner-gate operations ``issue_radar.<verb>``; the host's
#: ``ctx.require_owner`` prefixes the app's own name (``issue-radar.<verb>``), so
#: the operation passed to it is the bare verb.
_LEGACY_OPERATION_PREFIX = "issue_radar."

#: The level from which ``ctx.require_owner`` takes ``host_only``. The app runs below it.
HOST_ONLY_SDK_LEVEL = 115


async def require_owner_dashboard_request(
    request: web.Request, operation: str, *, host_only: bool = False
) -> Any | None:
    """``None`` when *request* comes from the dashboard owner; else the refusal.

    Same name and shape as the host helper the built-in imported, so each handler
    keeps its call. It goes through ``ctx.require_owner`` (App Kit level 1), the
    same host gate, which audits a denial as ``issue-radar.<verb>``. A gateway
    without the seam refuses every caller, the owner included (fail closed).

    *host_only* asks for the machine's owner alone. A gateway below
    :data:`HOST_ONLY_SDK_LEVEL` does not know the argument and gets the plain call. That
    is on purpose: Kiro Crew 0.17.0's own routes ask no more for a credential, and a
    refusal there would take the setting from its owner too.
    """
    ctx = bound()
    gate = getattr(ctx, "require_owner", None)
    if not callable(gate):
        return _owner_denied()
    verb = operation
    if isinstance(verb, str) and verb.startswith(_LEGACY_OPERATION_PREFIX):
        verb = verb[len(_LEGACY_OPERATION_PREFIX) :]
    if host_only and sdk_level(ctx) >= HOST_ONLY_SDK_LEVEL:
        return await gate(request, verb, host_only=True)
    return await gate(request, verb)


_MASK = "[REDACTED]"


def scrub_text(text: str) -> str:
    """*text* through the gateway's outbound redaction (``ctx.scrub``).

    ``ctx.scrub.outbound`` runs the credential and exfiltration-URL passes the
    built-in's ``security.redact`` ran, and then the active policy. No context, no
    scrubber, a scrubber that raises or answers no text: the whole string is masked.
    """
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    scrub = getattr(bound(), "scrub", None)
    outbound = getattr(scrub, "outbound", None)
    if not callable(outbound):
        return _MASK
    try:
        result = outbound(text)
    except Exception:  # noqa: BLE001 - a failed scrub must not let the text out
        logger.warning("issue-radar: outbound scrub failed; masking the text", exc_info=True)
        return _MASK
    out = getattr(result, "text", None)
    return out if isinstance(out, str) else _MASK


def redact(text: str) -> str:
    """The built-in's ``security.redact``, served by :func:`scrub_text`."""
    return scrub_text(text)


def redact_credentials(text: str) -> tuple[str, list[str]]:
    """The built-in's ``security.redact_credentials``, served by :func:`scrub_text`."""
    return scrub_text(text), []


def redact_exfiltration_urls(text: str) -> tuple[str, list[str]]:
    """The built-in's ``security.redact_exfiltration_urls``, served by :func:`scrub_text`."""
    return scrub_text(text), []


def redact_local_paths(text: str) -> tuple[str, list[str]]:
    """The SDK's local-path redaction (level 21); the whole string is masked without it."""
    fn = sdk("redact_local_paths")
    if not callable(fn):
        return (_MASK if text else text), []
    return fn(text)


def audit(operation: str, outcome: str, *, resources: str = "", error: str = "") -> None:
    """A best-effort audit row through ``ctx.audit`` (caller ``app:issue-radar``).

    No audit seam is a logged warning, as a failed SEL write was.
    """
    sink = getattr(bound(), "audit", None)
    record = getattr(sink, "record", None)
    if not callable(record):
        logger.warning("issue-radar: no audit seam; %s %s not recorded", operation, outcome)
        return
    try:
        record(operation, outcome, resources=resources, error=error)
    except Exception:  # noqa: BLE001 - best-effort, like the seam itself
        logger.warning("issue-radar: audit write failed for %s", operation, exc_info=True)


class AuditUnavailable(RuntimeError):
    """The audit row an action must not run without could not be written."""


def audit_or_raise(operation: str, outcome: str, *, resources: str = "", error: str = "") -> None:
    """The row :func:`audit` writes, written synchronously, or :class:`AuditUnavailable`.

    ``ctx.audit.record_or_raise`` (level 17): for a spawn that must not run unrecorded
    (``glab`` and ``az`` with the person's own login). No context, no seam, or a write
    that failed raises, and the caller refuses the action.
    """
    sink = getattr(bound(), "audit", None)
    record = getattr(sink, "record_or_raise", None)
    if not callable(record):
        raise AuditUnavailable("the gateway offers no fail-closed audit to issue-radar")
    try:
        record(operation, outcome, resources=resources, error=error)
    except Exception as exc:
        raise AuditUnavailable(f"the audit row for {operation} could not be written") from exc


def app_data_dir(name: str = APP_NAME) -> Path:
    """The app's data directory, ``ctx.data_dir``, created owner-only on first use.

    The built-in resolved ``<data home>/apps/issue-radar/data``; the gateway hands an
    app's hooks the same path as ``ctx.data_dir``, so a user's existing data is read
    as is.
    """
    if name != APP_NAME:
        raise ValueError(f"issue-radar has no data directory for app {name!r}")
    data_dir = getattr(bound(), "data_dir", None)
    if data_dir is None:
        raise HostCapabilityMissing(
            "issue-radar has no data directory yet (register_routes has not run)"
        )
    path = Path(data_dir)
    require_sdk("ensure_owner_only_dir")(path)
    return path


def app_dir(name: str = APP_NAME) -> Path:
    """The parent of :func:`app_data_dir`, without creating anything."""
    if name != APP_NAME:
        raise ValueError(f"issue-radar has no app directory for app {name!r}")
    data_dir = getattr(bound(), "data_dir", None)
    if data_dir is None:
        raise HostCapabilityMissing(
            "issue-radar has no data directory yet (register_routes has not run)"
        )
    return Path(data_dir).parent


def data_home() -> Path:
    """The gateway's data home, ``ctx.data_home`` (level 26)."""
    ctx = bound()
    if ctx is None or sdk_level(ctx) < REQUIRED_SDK_LEVEL:
        raise HostCapabilityMissing("issue-radar has no data home yet (register_routes has not run)")
    return Path(ctx.data_home)


def string_field_error(field: str, value: object) -> web.Response | None:
    """The 400 for a body field that should be text but is not, or ``None``."""
    if isinstance(value, str):
        return None
    return web.json_response(
        {"error": f"{field} must be a string", "code": "invalid_field_type"}, status=400
    )


def is_app_enabled(name: str = APP_NAME) -> bool:
    """The owner's enabled switch for this app (``ctx.lifecycle.is_enabled``).

    ``False`` when the gateway cannot say, or for any other name: every caller treats
    ``False`` as "stand down" (a route answers 403, a crew takes no turn and its grants
    are revoked, the CI watch skips). Blocking (it reads the record): call it off the
    event loop.
    """
    if name != APP_NAME:
        return False
    lifecycle = seam("lifecycle")
    is_enabled = getattr(lifecycle, "is_enabled", None)
    if not callable(is_enabled):
        return False
    try:
        return bool(is_enabled())
    except Exception:  # noqa: BLE001 - an unreadable switch reads as off
        logger.warning("issue-radar: the enabled switch could not be read", exc_info=True)
        return False


async def admitted(check: Callable[[], bool] | None = None, *, timeout: float = 5.0) -> bool:
    """Whether this app is enabled, under its own lifecycle lock (``ctx.lifecycle.admit``).

    The lock a disable holds across its stop hook and its ``enabled`` write, taken and
    released inside one bounded deadline, so work admitted here cannot start after the
    stop hook ran. *check* runs off the loop under the lock when the app is enabled.
    ``False`` without the seam, on a timeout and on any failure.
    """
    lifecycle = seam("lifecycle")
    admit = getattr(lifecycle, "admit", None)
    if not callable(admit):
        return False
    try:
        result = await admit(check, timeout=timeout)
    except Exception:  # noqa: BLE001 - an admission that fails admits nothing
        logger.warning("issue-radar: lifecycle admission failed", exc_info=True)
        return False
    return bool(getattr(result, "admitted", False))


# ── the dashboard handle the chat slot seam takes ───────────────────────────


def dashboard_state(request: Any | None = None) -> Any | None:
    """The dashboard state ``ctx.chat_slots`` takes, as an opaque handle, or ``None``.

    ``request.app["state"]`` for a route, ``ctx.http_app["state"]`` for a task no
    request passes through. It is only ever handed back to ``ctx.chat_slots``.
    """
    holder = getattr(request, "app", None) if request is not None else None
    if holder is None:
        holder = getattr(bound(), "http_app", None)
    if holder is None:
        return None
    try:
        return holder.get("state")
    except Exception:  # noqa: BLE001 - an application without the key holds no state
        return None


def chat_slots() -> Any | None:
    """``ctx.chat_slots`` (needs ``permissions.chatSlots``), or ``None``."""
    return seam("chat_slots")


def turns() -> Any | None:
    """``ctx.turns`` (needs ``permissions.agentTurns``), or ``None``."""
    return seam("turns")


def github_cli() -> Any | None:
    """``ctx.github_cli`` (needs a declared ``permissions.githubCli`` command), or ``None``."""
    return seam("github_cli")


async def model_list(request: web.Request) -> web.StreamResponse:
    """The dashboard's own model list for *request* (``ctx.model_list``), or a 503."""
    fn = seam("model_list")
    if not callable(fn):
        return _unavailable("the model list")
    return await fn(request)


async def agent_roster(request: web.Request) -> web.StreamResponse:
    """The dashboard's own agent roster for *request* (``ctx.agent_roster``), or a 503."""
    fn = seam("agent_roster")
    if not callable(fn):
        return _unavailable("the agent roster")
    return await fn(request)


def _unavailable(what: str) -> web.Response:
    return web.json_response(
        {"error": f"this Kiro Crew does not offer {what} to apps", "code": "host_unavailable"},
        status=503,
    )


async def app_token() -> str:
    """This app's own token for the gateway's REST routes (``ctx.app_token``), or ``""``."""
    fn = seam("app_token")
    if not callable(fn):
        return ""
    try:
        token = await fn()
    except Exception:  # noqa: BLE001 - no token means no call
        logger.warning("issue-radar: no app token", exc_info=True)
        return ""
    return token if isinstance(token, str) else ""


def gateway_origin() -> str:
    """The gateway's loopback origin for this app's own calls (``ctx.gateway_origin``)."""
    fn = seam("gateway_origin")
    if not callable(fn):
        return ""
    try:
        origin = fn()
    except Exception:  # noqa: BLE001 - no origin means no call
        return ""
    return origin if isinstance(origin, str) else ""


# ── backend SDK names, by the built-in's spelling ───────────────────────────

atomic_write = _SdkFunction("atomic_write")
read_json_or = _SdkFunction("read_json_or")
read_bytes_with_retry = _SdkFunction("read_bytes_with_retry")
minimal_env = _SdkFunction("minimal_env")
provider_executable_candidates = _SdkFunction("provider_executable_candidates")
vetted_executable = _SdkFunction("vetted_executable")
apply_session_bus_address = _SdkFunction("apply_session_bus_address")
read_bytes_nofollow = _SdkFunction("read_bytes_nofollow")
read_prefix_nofollow = _SdkFunction("read_prefix_nofollow")

#: The file locks and link checks the built-in took from ``platform_compat``.
platform_compat = _SdkNamespace(
    "platform_compat",
    {
        "file_lock": "file_lock",
        "open_file_no_reparse": "open_file_no_reparse",
        "is_link_or_junction": "is_link_or_junction",
        "first_linked_ancestor": "first_linked_ancestor",
        "IS_WINDOWS": "IS_WINDOWS",
    },
)

#: The pinned-parent replace probe and the tolerant read the built-in took from
#: ``atomic_write``.
atomic_write_module = _SdkNamespace(
    "atomic_write",
    {
        "pinned_parent_replace_supported": "pinned_parent_replace_supported",
        "read_json_or": "read_json_or",
    },
)


def file_too_large_error() -> type[BaseException]:
    """The SDK's ``FileTooLargeError`` class, or a stand-in nothing raises."""
    cls = sdk("FileTooLargeError")
    return cls if isinstance(cls, type) else _AbsentHostError


class _AbsentHostError(Exception):
    """Stands in for a gateway exception type the gateway does not define.

    Nothing raises it, so an ``except`` clause naming it simply never matches.
    """


def gitlab_hosts() -> frozenset[str]:
    """The operator's ``dashboard.gitlab_hosts`` allowlist (SDK, level 22); empty without it.

    Blocking (it reads the config): call it off the event loop.
    """
    fn = sdk("gitlab_hosts")
    if not callable(fn):
        return frozenset()
    try:
        return frozenset(str(h) for h in fn())
    except Exception:  # noqa: BLE001 - an unreadable list names no self-managed host
        logger.warning("issue-radar: the GitLab host list could not be read", exc_info=True)
        return frozenset()


def ui_language() -> str:
    """The dashboard's UI language as a shipped tag (SDK, level 26), ``""`` when unknown.

    Blocking (it reads the config): call it off the event loop.
    """
    fn = sdk("ui_language")
    if not callable(fn):
        return ""
    try:
        tag = fn()
    except Exception:  # noqa: BLE001 - not known, never a guess
        return ""
    return tag if isinstance(tag, str) else ""


def normalize_ui_language_tag(value: object) -> str:
    """*value* when it is a language tag the dashboard ships (SDK, level 26), else ``""``."""
    fn = sdk("normalize_ui_language_tag")
    if not callable(fn):
        return ""
    try:
        tag = fn(value)
    except Exception:  # noqa: BLE001 - an unchecked tag is never pasted into a prompt
        return ""
    return tag if isinstance(tag, str) else ""


def is_model_picker_id(value: object) -> bool:
    """Whether *value* has the model picker's id shape (SDK, level 26).

    Without the SDK no id passes, so a crew runs on its agent's own model, the
    built-in's answer to an id the picker refuses.
    """
    fn = sdk("is_model_picker_id")
    if not callable(fn):
        return False
    try:
        return bool(fn(value))
    except Exception:  # noqa: BLE001 - an unjudged id does not pass
        return False


# ── the auto-approve grant: the App Kit's worker auto-approve seam ──────────

#: A grant name, as the seam accepts it (``ctx.auto_approve``).
_GRANT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class _WorkerGrants:
    """The crews' handle on ``ctx.auto_approve``, the App Kit worker auto-approve seam.

    The same members as the seam's ``WorkerAutoApprove`` (``source``, ``scope``,
    ``hold``, ``release``, ``release_slot``, ``holds``), each forwarded to the seam on
    the context :func:`bind` installed, read on every call so a re-enable's new context
    is the one used. The seam decides every grant: it re-reads the declaration, the
    owner's approval and ``enabled``, attaches only to this app's own slots under this
    app's own scope keys, and audits fail-closed.

    Without the seam (no context yet, a gateway older than the required level, or a
    context built without ``permissions.workerAutoApprove`` because the owner has not
    approved it) nothing is granted: ``hold`` answers ``False``. ``release`` and
    ``release_slot`` answer ``False`` too: with no seam there is no grant this app could
    have held. A seam that raises on a grant fails closed the same way; a malformed
    name or TTL is the caller's bug and raises ``ValueError``, as the seam does.
    """

    @property
    def source(self) -> str:
        """The ``source`` every grant of this app is audited under."""
        return f"app:{APP_NAME}"

    @staticmethod
    def _seam() -> Any | None:
        grants = seam("auto_approve")
        return grants if callable(getattr(grants, "hold", None)) else None

    def scope(self, name: str) -> str:
        """The scope key of grant *name*: the seam's, inside this app's namespace."""
        grants = self._seam()
        if grants is not None:
            return str(grants.scope(name))
        if not isinstance(name, str) or not _GRANT_NAME_RE.fullmatch(name):
            raise ValueError(f"a grant name is 1-128 letters, digits, '_', '.' or '-', not {name!r}")
        return f"app:{APP_NAME}:grant:{name}:autoapprove"

    def hold(self, slot: Any, name: str, *, ttl_secs: float) -> bool:
        """Mint or slide grant *name* on *slot* through the seam. ``False``: no grant."""
        grants = self._seam()
        if grants is None:
            logger.info(
                "issue-radar: auto-approve grant %s not held: the gateway offers no "
                "ctx.auto_approve (permissions.workerAutoApprove not approved, or an "
                "older Kiro Crew)",
                name,
            )
            return False
        try:
            return bool(grants.hold(slot, name, ttl_secs=ttl_secs))
        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - a broken seam grants nothing
            logger.warning("issue-radar: the auto-approve seam failed on %s", name, exc_info=True)
            return False

    def holds(self, slot: Any, name: str) -> bool:
        """Whether grant *name* is still live on *slot* (``ctx.auto_approve.holds``)."""
        grants = self._seam()
        holds = getattr(grants, "holds", None)
        if not callable(holds):
            return False
        try:
            return bool(holds(slot, name))
        except Exception:  # noqa: BLE001 - an unreadable grant is not held
            return False

    def release(self, name: str, slot: Any = None) -> bool:
        """End grant *name* and clear it from *slot*. Whether anything was live or cleared."""
        grants = self._seam()
        if grants is None:
            return False
        try:
            return bool(grants.release(name, slot))
        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - a revocation must not break the caller
            logger.warning("issue-radar: could not release grant %s", name, exc_info=True)
            return False

    def release_slot(self, slot: Any) -> bool:
        """Clear whatever grant this app's own crew *slot* carries. Whether any was."""
        grants = self._seam()
        if grants is None:
            return False
        try:
            return bool(grants.release_slot(slot))
        except Exception:  # noqa: BLE001 - a revocation must not break the caller
            logger.warning("issue-radar: could not release a slot's grant", exc_info=True)
            return False


_WORKER_GRANTS = _WorkerGrants()


def worker_grants() -> _WorkerGrants:
    """The crew modules' handle on the worker auto-approve seam (see above)."""
    return _WORKER_GRANTS
