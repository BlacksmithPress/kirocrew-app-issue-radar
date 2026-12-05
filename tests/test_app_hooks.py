"""The App Kit hooks: ``routes``, ``on_startup``, ``on_shutdown`` (``backend/app_hooks.py``).

``register_routes(ctx)`` returns structural route records (relative paths, one
per route the built-in mounted, plus the reads the built-in page took from the
dashboard itself), binds the context, reports what the gateway lacks through
``ctx.health`` and touches no file. Handlers are called ``handler(request, ctx)``
by the registry. The lifecycle hooks start and stop the watcher, each callback
awaited with no argument, and cancel in-flight dependency refreshes.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from backend import _host, app_hooks, gitlab_client, routes, watch
from harness import PREFIX, make_ctx, mount


def _records(ctx=None):
    return app_hooks.register_routes(ctx or make_ctx())


def test_records_are_relative_and_match_the_built_in_table():
    built_in = web.Application()
    with mock.patch.object(routes, "watch"):
        routes._register_on(built_in)
    expected = [
        (r.method, r.resource.canonical[len(PREFIX):])
        for r in built_in.router.routes()
        if r.method != "HEAD"
    ]
    got = [(r.method, r.path) for r in _records()]
    # The built-in table plus the ``agentTools`` route the manifest declares.
    assert got == [*expected, ("POST", "/agent-tools")]
    assert all(p.startswith("/") and not p.startswith("/api/") for _, p in got)
    assert all(callable(r.handler) for r in _records())


def test_registering_binds_the_context_and_writes_nothing(tmp_path):
    ctx = make_ctx(data_dir=tmp_path / "data")
    app_hooks.register_routes(ctx)
    assert _host.bound() is ctx
    assert not (tmp_path / "data").exists()


def _every_seam():
    """A context carrying the seams that need a running gateway too."""

    async def _oneshot(prompt, *, label, on_behalf_of=None):
        return ""

    return make_ctx(turns=SimpleNamespace(run_oneshot=_oneshot))


def test_health_names_an_older_gateway():
    ctx = make_ctx(sdk_level=0)
    app_hooks.register_routes(ctx)
    assert ctx.health.status == "degraded"
    assert any(f"needs level {_host.REQUIRED_SDK_LEVEL}" in issue for issue in ctx.health.issues)


def test_health_is_clean_on_the_pinned_host():
    ctx = _every_seam()
    app_hooks.register_routes(ctx)
    assert ctx.health.issues == []


def test_health_names_a_missing_seam():
    ctx = make_ctx()
    app_hooks.register_routes(ctx)
    assert ctx.health.issues == ["ctx.turns: the gateway does not provide it to issue-radar"]


def test_health_names_a_missing_backend_sdk():
    ctx = _every_seam()
    with mock.patch.object(_host, "_sdk_module", return_value=None):
        app_hooks.register_routes(ctx)
    assert any(i.startswith(f"{_host.SDK}: level 0") for i in ctx.health.issues)


def test_a_record_dispatches_with_the_registrys_call_shape():
    ctx = make_ctx()
    record = next(r for r in _records(ctx) if r.path == "/repos" and r.method == "GET")
    with mock.patch.object(routes, "is_app_enabled", return_value=True):
        resp = asyncio.run(record.handler(make_mocked_request("GET", PREFIX + "/repos"), ctx))
    assert resp.status == 200
    assert json.loads(resp.body)["repos"] == []


@pytest.mark.asyncio
async def test_the_routes_serve_under_the_registry_prefix():
    app = web.Application()
    mount(app, make_ctx())
    with mock.patch.object(routes, "is_app_enabled", return_value=True):
        async with TestClient(TestServer(app)) as client:
            resp = await client.get(PREFIX + "/repos")
            assert resp.status == 200
            assert (await resp.json())["repos"] == []


def test_a_disabled_app_still_answers_403():
    ctx = make_ctx()
    record = next(r for r in _records(ctx) if r.path == "/repos")
    with mock.patch.object(routes, "is_app_enabled", return_value=False):
        resp = asyncio.run(record.handler(make_mocked_request("GET", PREFIX + "/repos"), ctx))
    assert resp.status == 403


class TestLifecycle:
    def test_startup_without_the_dashboard_state_is_degraded_not_fatal(self):
        ctx = make_ctx(http_app=None)
        with mock.patch.object(watch, "start_watcher", mock.AsyncMock()) as start:
            app_hooks.register_routes(ctx)
            asyncio.run(app_hooks.on_startup(ctx))
        # The new-issue and CI-failure passes need no dashboard state; the crews do.
        start.assert_awaited_once_with()
        assert any("no dashboard state" in issue for issue in ctx.health.issues)

    def test_startup_and_shutdown_run_each_callback_with_no_argument(self):
        gateway = web.Application()
        gateway["state"] = object()
        ctx = make_ctx(http_app=gateway)
        calls = []

        async def _start():
            calls.append("start")

        async def _stop():
            calls.append("stop")

        with mock.patch.object(watch, "start_watcher", _start), mock.patch.object(watch, "stop_watcher", _stop):
            app_hooks.register_routes(ctx)
            asyncio.run(app_hooks.on_startup(ctx))
            asyncio.run(app_hooks.on_shutdown(ctx))
        assert calls == ["start", "stop"]
        assert ctx.health.issues == ["ctx.turns: the gateway does not provide it to issue-radar"]

    def test_startup_binds_the_context_it_is_handed(self):
        first, second = make_ctx(), make_ctx()
        app_hooks.register_routes(first)
        with mock.patch.object(watch, "start_watcher", mock.AsyncMock()):
            asyncio.run(app_hooks.on_startup(second))
        assert _host.bound() is second

    def test_shutdown_cancels_outstanding_deps_refreshes(self):
        gateway = web.Application()
        ctx = make_ctx(http_app=gateway)
        with mock.patch.object(watch, "start_watcher"), mock.patch.object(watch, "stop_watcher", mock.AsyncMock()):
            app_hooks.register_routes(ctx)

        async def _run():
            task = asyncio.ensure_future(asyncio.sleep(3600))
            routes._deps_refresh_registry(gateway)["k"] = task
            await app_hooks.on_shutdown(ctx)
            return task

        task = asyncio.run(_run())
        assert task.cancelled()

    def test_one_failing_callback_does_not_stop_the_others(self):
        ctx = make_ctx(http_app=web.Application())
        app_hooks.register_routes(ctx)
        good = mock.AsyncMock()
        bad = mock.AsyncMock(side_effect=RuntimeError("boom"))
        routes._lifecycle["cleanup"] = [bad, good]
        asyncio.run(app_hooks.on_shutdown(ctx))
        good.assert_awaited_once()

    def test_the_gateway_application_is_never_written(self):
        gateway = web.Application()
        gateway.freeze()
        ctx = make_ctx(http_app=gateway)
        app_hooks.register_routes(ctx)
        routes._deps_refresh_registry(gateway)
        routes._deps_rebuild_lock(gateway, SimpleNamespace(provider="github", host="github.com", owner="o", repo="r"))
        assert dict(gateway) == {}


class TestTheReadsTheBuiltInTookFromTheDashboard:
    def test_gitlab_hosts_is_the_allowlist_connect_enforces(self):
        with mock.patch.object(gitlab_client, "allowed_hosts", return_value=frozenset({"b.example", "a.example"})):
            resp = asyncio.run(routes._handle_gitlab_hosts(make_mocked_request("GET", "/x")))
        assert json.loads(resp.body) == {"gitlab_hosts": ["a.example", "b.example"]}

    @pytest.mark.parametrize("seam,handler", [("model_list", "_handle_models"), ("agent_roster", "_handle_agents")])
    def test_models_and_agents_are_the_seams_answer_to_the_request(self, seam, handler):
        request = make_mocked_request("GET", "/x")
        answer = mock.AsyncMock(return_value=web.json_response({"ok": seam}))
        _host.bind(make_ctx(**{seam: answer}))
        resp = asyncio.run(getattr(routes, handler)(request))
        answer.assert_awaited_once_with(request)
        assert json.loads(resp.body) == {"ok": seam}

    @pytest.mark.parametrize("handler", ["_handle_models", "_handle_agents"])
    def test_without_the_seam_the_read_is_refused(self, handler):
        resp = asyncio.run(getattr(routes, handler)(make_mocked_request("GET", "/x")))
        assert resp.status == 503
        assert json.loads(resp.body)["code"] == "host_unavailable"

    def test_the_pinned_hosts_context_provides_both_seams(self):
        from kiro_crew.apps.context import AppContext

        assert callable(getattr(AppContext, "model_list", None))
        assert callable(getattr(AppContext, "agent_roster", None))


class TestLiveSlots:
    """``/pipeline/live-slots`` answers through ``ctx.chat_slots`` for this app's own keys."""

    def _call(self, query, state, *, live=()):
        from backend import pipeline_routes

        app = web.Application()
        if state is not None:
            app["state"] = state
        request = make_mocked_request("GET", f"/x?{query}", app=app)
        return asyncio.run(pipeline_routes._handle_live_slots(request))

    @staticmethod
    def _seam(live=()):
        return SimpleNamespace(
            is_own_key=lambda key: key.startswith("issue-radar-"),
            get=lambda state, key: object() if key in live else None,
        )

    def test_answers_which_of_the_given_keys_are_live(self):
        _host.bind(make_ctx(chat_slots=self._seam(live={"issue-radar-a", "issue-radar-b"})))
        resp = self._call("key=issue-radar-a&key=issue-radar-gone&key=issue-radar-a", object())
        assert json.loads(resp.body) == {"live": ["issue-radar-a"]}

    def test_reveals_no_slot_the_caller_did_not_name(self):
        _host.bind(make_ctx(chat_slots=self._seam(live={"issue-radar-secret"})))
        resp = self._call("key=issue-radar-mine", object())
        assert json.loads(resp.body) == {"live": []}

    def test_a_key_that_is_not_this_apps_is_unknown_not_retired(self):
        _host.bind(make_ctx(chat_slots=self._seam(live={"chat:a"})))
        resp = self._call("key=chat:a", object())
        assert resp.status == 503
        assert json.loads(resp.body)["code"] == "unavailable"

    def test_no_session_list_is_unknown_not_retired(self):
        _host.bind(make_ctx(chat_slots=self._seam()))
        assert self._call("key=issue-radar-a", None).status == 503
        _host.bind(make_ctx(chat_slots=None))
        assert self._call("key=issue-radar-a", object()).status == 503

    def test_the_hosts_seam_answers_for_a_slot_stamped_with_this_app(self):
        slots = {
            "issue-radar-a": SimpleNamespace(key="issue-radar-a", _app="issue-radar"),
            "issue-radar-b": SimpleNamespace(key="issue-radar-b", _app="other-app"),
        }
        state = SimpleNamespace(get_slot=slots.get)
        resp = self._call("key=issue-radar-a&key=issue-radar-b&key=issue-radar-c", state)
        assert json.loads(resp.body) == {"live": ["issue-radar-a"]}

    def test_too_many_keys_is_a_400(self):
        from backend import pipeline_routes

        query = "&".join(f"key=k{i}" for i in range(pipeline_routes.LIVE_SLOTS_MAX_KEYS + 1))
        resp = self._call(query, object())
        assert resp.status == 400
