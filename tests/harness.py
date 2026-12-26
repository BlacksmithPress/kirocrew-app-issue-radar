"""Serve the backend the way the gateway's RouteRegistry and lifecycle do.

The registry mounts one catch-all at ``/api/apps/{app_name}/{path}``, matches the
remainder against each route record and calls ``handler(request, ctx)``; the
lifecycle dispatcher calls ``on_startup(ctx)`` and ``on_shutdown(ctx)``.
:func:`mount` does the same on a test's own ``web.Application``, under the same
prefix, so a test request uses the URL a dashboard request uses and
``ctx.http_app`` is that application, as the gateway's is.

:func:`make_ctx` builds the context at the pinned host's App Kit level with the
host's real seams, each built the way ``build_app_context`` builds it from this
app's manifest (Kiro Crew is a pinned test dependency): ``ScrubSDK``, ``AuditSDK``,
the worker auto-approve seam (``auto_approve``), the lifecycle seam, the chat slot
seam (``chat_slots``, over the dashboard state of ``http_app`` once :func:`mount`
sets it), the gateway-run ``gh`` (``github_cli``) and an owner gate that is the
host's own. ``ctx.turns``, ``model_list``, ``agent_roster``, ``app_token`` and
``gateway_origin`` need a running gateway, so a test that reaches them passes its
own stand-in; without one they are absent and the operation is refused, as on a
gateway that does not offer them. Its ``data_dir`` and ``data_home`` follow the
data home the way the gateway's do: resolved when read, so a test that moves
``KIROCREW_HOME`` moves the app's data with it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web

APP_NAME = "issue-radar"
PREFIX = f"/api/apps/{APP_NAME}"


class FakeHealth:
    def __init__(self) -> None:
        self.status = "healthy"
        self.issues: list[str] = []

    def mark_degraded(self, issue: str) -> None:
        self.status = "degraded"
        self.issues.append(issue)

    def mark_error(self, issue: str) -> None:
        self.status = "error"
        self.issues.append(issue)


class FakeCtx:
    """The parts of ``kiro_crew.apps.context.AppContext`` this app reads."""

    name = APP_NAME

    def __init__(
        self, *, data_dir: Path | None = None, sdk_level: int | None = None, **seams: Any
    ) -> None:
        from kiro_crew.apps.app_sdk_level import APP_SDK_LEVEL
        from kiro_crew.apps.audit_sdk import AuditSDK
        from kiro_crew.apps.scrub_sdk import ScrubSDK

        self._data_dir = data_dir
        self.sdk_level = APP_SDK_LEVEL if sdk_level is None else sdk_level
        self.scrub = seams.pop("scrub", ScrubSDK())
        # ``build_app_context`` names the app itself, which is what lets
        # ``record_or_raise`` write the fail-closed row the glab/az spawns need.
        self.audit = seams.pop("audit", AuditSDK(APP_NAME, named_by_gateway=True))
        self.http_app = seams.pop("http_app", None)
        self.health = seams.pop("health", FakeHealth())
        self.logger = seams.pop("logger", None)
        # The manifest declares ``permissions.workerAutoApprove``, so the gateway's
        # context carries the host's seam; a test modelling an older gateway, or an
        # owner who has not approved the permission, passes ``auto_approve=None``.
        self.auto_approve = seams.pop("auto_approve", _host_worker_grants())
        self.lifecycle = seams.pop("lifecycle", _host_lifecycle())
        # ``permissions.chatSlots``: the host's seam, which reads the dashboard state
        # it is handed (``request.app["state"]``, or ``http_app["state"]``).
        self.chat_slots = seams.pop("chat_slots", _host_chat_slots())
        # ``permissions.githubCli``: the host's seam. It runs the real ``gh``, so a
        # test that reaches GitHub replaces it with a recording stand-in.
        self.github_cli = seams.pop("github_cli", _host_github_cli())
        owner_gate = seams.pop("require_owner", _host_owner_gate)
        if owner_gate is not None:
            self.require_owner = owner_gate
        for key, value in seams.items():
            setattr(self, key, value)

    @property
    def data_dir(self) -> Path:
        if self._data_dir is not None:
            return self._data_dir
        from kiro_crew.config.paths import data_home

        return data_home() / "apps" / APP_NAME / "data"

    @data_dir.setter
    def data_dir(self, value: Path) -> None:
        self._data_dir = value

    @property
    def data_home(self) -> Path:
        from kiro_crew.config.paths import data_home

        return data_home()


def _host_lifecycle() -> Any:
    """``ctx.lifecycle``: the host's ``AppLifecycleSDK`` for this app."""
    from kiro_crew.apps.lifecycle_sdk import AppLifecycleSDK

    return AppLifecycleSDK(APP_NAME)


def _host_chat_slots() -> Any:
    """``ctx.chat_slots``: the host's ``ChatSlotSDK`` for this app."""
    from kiro_crew.apps.chat_slot_sdk import ChatSlotSDK

    return ChatSlotSDK(APP_NAME)


def _host_github_cli() -> Any:
    """``ctx.github_cli``: the host's ``GithubCliSDK`` for this app."""
    from kiro_crew.apps.github_cli_sdk import GithubCliSDK

    return GithubCliSDK(APP_NAME)


def _host_worker_grants() -> Any:
    """``ctx.auto_approve``: the host's ``WorkerAutoApprove`` for this app."""
    from kiro_crew.apps.worker_auto_approve import WorkerAutoApprove

    return WorkerAutoApprove(APP_NAME)


async def _host_owner_gate(request: Any, operation: str, **scope: bool) -> Any | None:
    """``AppContext.require_owner``: the host's gate, audited as ``issue-radar.<op>``."""
    from kiro_crew.apps.context import AppContext

    probe = AppContext(name=APP_NAME, data_dir=Path("."))
    return await probe.require_owner(request, operation, **scope)


def make_ctx(home: Path | None = None, **overrides: Any) -> FakeCtx:
    """A context at the pinned host's level. *home* is accepted for symmetry and
    ignored: ``data_dir`` follows ``KIROCREW_HOME`` unless an override pins it."""
    return FakeCtx(**overrides)


def register(ctx: Any | None = None) -> list[Any]:
    """``register_routes(ctx)`` the way the registry calls it."""
    from backend import _host, app_hooks

    if ctx is None:
        ctx = _host.bound()
    return app_hooks.register_routes(ctx)


def mount(app: web.Application, ctx: Any = None, *, lifecycle: bool = False) -> Any:
    """Register the app's routes on *app*, as the gateway's catch-all would serve them.

    Returns the context, whose ``http_app`` is *app*. With *lifecycle*, the
    ``on_startup`` / ``on_shutdown`` hooks run on *app*'s own signals.
    """
    from backend import _host, app_hooks

    if ctx is None:
        ctx = _host.bound()
    ctx.http_app = app
    for route in app_hooks.register_routes(ctx):

        async def _dispatch(request: web.Request, _route: Any = route) -> web.StreamResponse:
            return await _route.handler(request, ctx)

        app.router.add_route(route.method, PREFIX + route.path, _dispatch)

    if lifecycle:

        async def _start(_app: web.Application) -> None:
            await app_hooks.on_startup(ctx)

        async def _stop(_app: web.Application) -> None:
            await app_hooks.on_shutdown(ctx)

        app.on_startup.append(_start)
        app.on_cleanup.append(_stop)
    return ctx
