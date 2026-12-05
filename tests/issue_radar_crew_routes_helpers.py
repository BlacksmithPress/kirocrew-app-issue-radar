"""Shared fixtures for the Issue Radar crew route tests (``test_issue_radar_crew_routes*.py``).

``_CrewRouteCase`` is the base every test class extends: a temp data root behind one
``routes._scope`` patch, an enabled app, one connected repo, an isolated crew log, and the
host's real ``ctx.chat_slots`` over a real dashboard state
(``crew_slot_helpers.CrewLogSlots``), which every request carries as ``app["state"]``. A
crew made by :meth:`_CrewRouteCase.crew` has its slot opened through that seam and served
on a real session crew log, so the write route records into it. Beside it: the route prefix
and the repo identity, the registered-handler lookup ``_registered``, the request builder
``_request``, the response decoder ``_payload``, ``_sync`` (a ledger coroutine run to
completion off the test's event loop) and ``_tick``.
"""

import json
import os
import time
import unittest
import warnings
from unittest import mock
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from crew_slot_helpers import CrewLogSlots, ledger_entries, pin_this_app, run
from dashboard_owner_helpers import NoConfiguredOwner
from off_loop_helpers import off_loop

from backend import crew_routes, crew_store, routes, store
from kiro_crew.apps import builtin_adoption_pins, chat_slot_crew_log
from kiro_crew.crew_log import emit as crew_log_emit

BASE = "/api/apps/issue-radar"
OWNER, REPO = "kirodotdev", "KiroCrew"  # brand-ok: the repository name


def _registered() -> dict[tuple[str, str], object]:
    """Every crew route the registrar installs, keyed by (method, sub-path)."""
    app = web.Application()
    crew_routes.register_crew_routes(app)
    return {
        (route.method, str(route.resource.canonical)[len(BASE) :]): route.handler
        for route in app.router.routes()
    }


def _request(
    method: str,
    path: str,
    *,
    query: dict | None = None,
    body: object = "",
    app: web.Application | None = None,
    headers: dict | None = None,
    internal_auth: bool = False,
) -> web.Request:
    """A real (mocked) aiohttp request for a handler under test.

    ``body=None`` models a malformed payload (``request.json()`` raises -> 400).
    ``internal_auth`` sets the key ``token_auth_middleware`` sets for an agent; on a
    ``MagicMock`` ``request.get("internal_auth")`` would be truthy for every request.
    """
    full = f"{BASE}{path}"
    if query:
        full = full + "?" + "&".join(f"{k}={v}" for k, v in query.items())
    kwargs: dict = {"app": app} if app is not None else {}
    if headers:
        kwargs["headers"] = headers
    req = make_mocked_request(method, full, **kwargs)  # type: ignore[arg-type]
    if "state" not in req.app:
        req.app["state"] = NoConfiguredOwner()
    req["user"] = "local-app"
    req["app"] = ""
    if internal_auth:
        req["internal_auth"] = True
    if body is None:
        req.json = AsyncMock(side_effect=ValueError("not json"))  # type: ignore[method-assign]
    elif body != "":
        req.json = AsyncMock(return_value=body)  # type: ignore[method-assign]
    return req


def _payload(response: web.Response) -> dict:
    raw = response.body
    assert isinstance(raw, bytes)
    return json.loads(raw.decode("utf-8"))


def _sync(fn, /, *args, **kwargs):
    """``await fn(*args, **kwargs)``, run to completion on a worker thread's own loop.

    The ledger reads and writes are coroutines; a test seeds and reads them from its
    ``async def`` body, whose own loop is running, so they run beside it, as a second
    caller of the store would.
    """
    return off_loop(lambda: run(fn(*args, **kwargs)))


def _tick() -> None:
    """Let the crew log's millisecond clock move between two stamps."""
    # flake-ok: pre-existing 4 ms sleep that lets the crew log's millisecond clock move between two stamps, moved verbatim; tracked for a de-flake pass
    time.sleep(0.004)


class _CrewRouteCase(unittest.IsolatedAsyncioTestCase):
    """Base: a temp data root, an enabled app, a connected repo, an isolated crew log,
    and the dashboard state every request carries, whose slots the crews run on."""

    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand ``setUp`` pytest's per-test directory for the radar store root.

        Background writers (the crew-log writer, the store's ``mkdir`` on read) can
        re-create a self-removed directory after cleanup; pytest owns ``tmp_path``.
        """
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        home = self._tmp_path / "crew-home"
        home.mkdir()
        dash = self._tmp_path / "dashboard"
        dash.mkdir()
        # _scope is the single place that decides which data root a request's store
        # calls land in, so this one patch keeps every request's store writes in self.root.
        for patcher in (
            mock.patch.object(routes, "_scope", return_value=self.root),
            mock.patch.object(routes, "is_app_enabled", return_value=True),
            mock.patch.object(store, "is_repo_connected", return_value=True),
            # Session -> crew resolution searches the connected repos, and the real
            # reader parses the developer's own config.json, which is empty in CI
            # and arbitrary locally. Pinned to the one repo these tests use so the
            # search is deterministic on both.
            mock.patch.object(
                store,
                "list_connected_repos",
                return_value=[
                    {"owner": OWNER, "repo": REPO, "provider": "github", "host": "github.com"}
                ],
            ),
            mock.patch.dict(
                os.environ, {"KIROCREW_HOME": str(home), crew_log_emit.CREW_LOG_ENV: "1"}
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        mp = pytest.MonkeyPatch()
        self.addCleanup(mp.undo)
        self.addCleanup(builtin_adoption_pins.load_adoption_pins.cache_clear)
        pin_this_app(dash, mp)
        crew_log_emit.reset_caches()
        chat_slot_crew_log.reset_budgets_for_tests()
        crew_store.forget_folds()
        self.addCleanup(crew_store.forget_folds)
        self.addCleanup(chat_slot_crew_log.reset_budgets_for_tests)
        self.addCleanup(crew_log_emit.reset_caches)
        self.addCleanup(crew_log_emit.drain_for_shutdown, 2.0)
        # The app every request carries unless a test builds its own: its state holds
        # each crew's slot, which serves on the crew log unit the crew records into.
        self.slots = CrewLogSlots(dash)
        self.state = self.slots.state
        self.app = web.Application()
        with warnings.catch_warnings():
            # The route reads the string key ``"state"`` the dashboard sets, so the
            # test must set that key; aiohttp's AppKey advice does not apply here.
            warnings.simplefilter("ignore", UserWarning)
            self.app["state"] = self.state
        self._units: dict[str, str] = {}

    async def call(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        body: object = "",
        app: web.Application | None = None,
        session: str | None = None,
        internal_auth: bool = False,
    ) -> web.Response:
        handler = _registered()[(method, path)]
        headers = {"X-Session-Key": session} if session is not None else None
        return await handler(  # type: ignore[operator]
            _request(
                method,
                path,
                query=query,
                body=body,
                app=app if app is not None else self.app,
                headers=headers,
                internal_auth=internal_auth,
            )
        )

    # ── fixtures written straight through the store ──────────────────────────

    def crew(self, name: str = "Andromeda", **spec) -> dict:
        """A crew, its slot opened through ``ctx.chat_slots``, and the crew log unit
        the slot serves on. ``live=False`` makes a crew whose slot was never opened,
        so a write has nowhere to record."""
        live = spec.pop("live", True)
        # Off the loop, as the write route runs it.
        crew = off_loop(crew_store.create_crew, OWNER, REPO, {"name": name, **spec}, self.root)
        if live:
            self.unit(crew)
        return crew

    def unit(self, crew: dict, session_id: str = "") -> str:
        """Serve *crew*'s slot on a new crew log unit (opening the slot first); its id."""
        key = crew_store.crew_slot_key(crew)
        if self.slots.slot(key) is None:
            unit = off_loop(lambda: self.slots.open(key, unit=session_id or None))
        else:
            unit = self.slots.roll(key, unit=session_id or None)
        self._units[crew["id"]] = unit
        return unit

    def entries(self, crew: dict) -> list:
        """The ledger entries the crew's current unit holds, oldest first."""
        return ledger_entries(self._units[crew["id"]])

    def work(self, crew_id: str, number: int, phase: str, **patch) -> dict:
        return _sync(
            crew_store.commit_work_progress,
            OWNER,
            REPO,
            crew_id,
            number,
            {"phase": phase, **patch},
            "claim",
            "seeded",
            root=self.root,
            state=self.state,
        )["item"]

    def progress(
        self, crew_id: str, number: int, kind: str = "ci", text: str = "progress", **patch
    ) -> dict:
        """A write that carries no phase: progress on an existing item."""
        return _sync(
            crew_store.commit_work_progress,
            OWNER,
            REPO,
            crew_id,
            number,
            patch,
            kind,
            text,
            root=self.root,
            state=self.state,
        )["item"]

    def read(self, fn, /, *args, **kwargs):
        """A ledger read (``crew_store.read_work_item`` and the like) over this state."""
        kwargs.setdefault("state", self.state)
        return _sync(fn, *args, **kwargs)

    def ledger(self, crew_id: str = "") -> list[dict]:
        return self.read(crew_store.read_events, OWNER, REPO, self.root, crew_id=crew_id)
