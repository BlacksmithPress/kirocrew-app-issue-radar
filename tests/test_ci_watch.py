"""Tests for Issue Radar's own-PR CI-failure alerts (backend/ci_watch.py).

Nothing here reaches the network: ``gh`` is replaced at the client's two
chokepoints (``_gh_run`` for the GraphQL search, ``_run_gh_api`` for the runs
read) or at the client functions, and the per-repo record lives in memory. The
note goes the way it goes in the gateway: through ``gateway_rest`` over HTTP to
the gateway's REAL ``POST /api/notifications/push`` handler, served on a loopback
test server whose dashboard state carries a REAL bus and REAL channel settings,
with the app's token checked by a stand-in for the token middleware.

Covered:
  * with the setting off the watcher makes no CI call and sends no notification;
  * a failed run on the viewer's own PR raises exactly one notification, and a
    teammate's PR in the same repo never does;
  * a re-run attempt that fails notifies again, a repeated read does not;
  * success, in-flight runs and the first (seeding) read stay silent;
  * a ``gh`` error skips the repo and keeps its record;
  * the channel's mute and priority settings apply to the note;
  * a note the gateway defers (rate limit, delivery or persistence failure, a
    transport error) is retried, one it refuses (undeclared channel, a disabled
    or unadmitted app, no token or origin) is recorded and not retried;
  * the setting defaults off and round-trips through the store.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from kiro_crew.dashboard.handlers import notifications_push
from kiro_crew.notifications.bus import NotificationBus
from kiro_crew.notifications.settings import ChannelSettings

from backend import (
    _host,
    azure_client,
    ci_watch,
    github_client,
    provider,
    store,
    watch,
)
from harness import make_ctx

_KEY = provider.key_from_parts("o", "r")
_CHANNEL = "issue-radar.ci-failure"
_APP_JSON = Path(ci_watch.__file__).resolve().parents[1] / "app.json"
_TOKEN = "app-token-for-issue-radar"


class _Limiter:
    """The per-app rate limiter's surface the push route uses."""

    def __init__(self) -> None:
        self.allowed = True
        self.asked: list[str] = []

    def allow(self, app_name: str) -> bool:
        self.asked.append(app_name)
        return self.allowed

    def refund(self, app_name: str) -> None:
        pass


class _State:
    """A gateway-state stand-in with a REAL bus and REAL channel settings.

    The sink applies the channel settings exactly as ``DashboardState`` does, so
    a mute or a priority override set below reaches the delivered note.
    """

    def __init__(self, channel_settings: ChannelSettings) -> None:
        self.notes: list[dict[str, Any]] = []
        self.notification_channel_settings = channel_settings
        self.notification_bus = NotificationBus(self._sink)
        self.notification_rate_limiter = _Limiter()
        # When set, each delivered note leaves a resolved persistence future with
        # this outcome, as the dashboard's notification coordinator does.
        self.persist_ok: bool | None = None
        self.last_notification_persist: asyncio.Future[bool] | None = None

    def _sink(self, note: dict[str, Any]) -> None:
        self.notification_channel_settings.apply(note)
        self.notes.append(note)
        self.last_notification_persist = None
        if self.persist_ok is not None:
            fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            fut.set_result(self.persist_ok)
            self.last_notification_persist = fut


def _gateway(state: _State) -> web.Application:
    """The gateway's push route behind a stand-in for its token middleware."""

    @web.middleware
    async def _token_auth(request: web.Request, handler: Any) -> web.StreamResponse:
        port = request.url.port
        if request.cookies.get(f"mc_token_{port}") != _TOKEN:
            return web.json_response({"error": "unauthorized"}, status=401)
        request["app"] = "issue-radar"
        return await handler(request)

    app = web.Application(middlewares=[_token_auth])
    app["state"] = state
    app.router.add_post("/api/notifications/push", notifications_push.api_push_notification)
    return app


async def _admitted(check=None, *, timeout=5.0):
    return SimpleNamespace(admitted=True, timed_out=False)


def _graphql_stdout(viewer: str, nodes: list[Any]) -> str:
    return json.dumps({"viewer": {"login": viewer}, "search": {"nodes": nodes}})


def _pr_node(number: int, author: str, sha: str, repo: str = "o/r") -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "headRefOid": sha,
        "author": {"login": author},
        "repository": {"nameWithOwner": repo},
    }


def _run(run_id: int, conclusion: str | None, *, attempt: int = 1, status: str = "completed"):
    return {
        "id": run_id,
        "name": f"wf{run_id}",
        "status": status,
        "conclusion": conclusion,
        "url": f"https://github.com/o/r/actions/runs/{run_id}",
        "attempt": attempt,
    }


class _Base(unittest.IsolatedAsyncioTestCase):
    """Shared fixtures: temp notification settings, in-memory CI record, gh fakes,
    and the gateway's push route on a loopback server the bound context names."""

    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand ``setUp`` pytest's per-test directory for the notification settings."""
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        config = self._tmp_path
        patcher = mock.patch("kiro_crew.notifications.settings.config_dir", lambda: config)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.channel_settings = ChannelSettings()
        self.state = _State(self.channel_settings)
        ci_watch._settled.clear()
        self.addCleanup(ci_watch._settled.clear)
        ci_watch._head_failed.clear()
        self.addCleanup(ci_watch._head_failed.clear)
        # The in-memory per-repo record, seeded unless a test says otherwise.
        self.record: dict[str, Any] = {"seeded": True, "notified": {}}
        self.writes: list[dict[str, int]] = []
        for name, fake in (
            ("read_ci_watch_record", self._read_record),
            ("write_ci_watch_state", self._write_record),
        ):
            p = mock.patch.object(ci_watch.store, name, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)
        # The route's own manifest read: this app, enabled, declaring its channels.
        p = mock.patch.object(
            notifications_push,
            "_resolve_app_channels",
            return_value={"ci-failure": "default", "new-issues": "default"},
        )
        p.start()
        self.addCleanup(p.stop)
        # Search results and runs per head sha, consumed by the gh fakes.
        self.viewer = "me"
        self.nodes: list[dict[str, Any]] = []
        self.runs: dict[str, list[dict[str, Any]]] = {}
        self.runs_reads: list[str] = []

    async def asyncSetUp(self) -> None:
        self.server = TestServer(_gateway(self.state), host="127.0.0.1")
        await self.server.start_server()
        origin = f"http://127.0.0.1:{self.server.port}"

        async def _token() -> str:
            return _TOKEN

        self.ctx = make_ctx(
            app_token=_token,
            gateway_origin=lambda: origin,
            lifecycle=SimpleNamespace(admit=_admitted, is_enabled=lambda: True),
        )
        _host.bind(self.ctx)

    async def asyncTearDown(self) -> None:
        await self.server.close()

    def _read_record(self, owner: str, repo: str, root: Any = None) -> tuple[dict[str, Any], int]:
        record = {"seeded": self.record["seeded"], "notified": dict(self.record["notified"])}
        return record, ci_watch.store.ci_watch_generation(owner, repo, root)

    def _write_record(
        self, owner: str, repo: str, notified: dict[str, int], root: Any = None, **_kw: Any
    ) -> bool:
        self.record = {"seeded": True, "notified": dict(notified)}
        self.writes.append(dict(notified))
        return True

    def _gh_run(self, argv: list[str], *, timeout: float, input_text: str | None = None):
        assert argv[:3] == ["gh", "api", "graphql"], argv
        return subprocess.CompletedProcess(
            argv, 0, stdout=_graphql_stdout(self.viewer, self.nodes), stderr=""
        )

    def _run_gh_api(self, path: str, jq: str, **_kw: Any) -> list[dict]:
        sha = path.split("head_sha=")[1].split("&")[0]
        self.runs_reads.append(sha)
        return list(self.runs.get(sha, []))

    async def _cycle(self) -> None:
        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=self._run_gh_api),
        ):
            await ci_watch.poll_ci_failures([_KEY])


class TestSettingOff(_Base):
    async def _sweep(self, settings: dict[str, Any]) -> mock.MagicMock:
        with (
            mock.patch.object(watch, "is_app_enabled", return_value=True),
            mock.patch.object(
                watch.store, "list_connected_repos", return_value=[{"owner": "o", "repo": "r"}]
            ),
            mock.patch.object(watch.store, "read_repo_settings", return_value=settings),
            mock.patch.object(watch.crew_runtime, "sweep_repo", new=mock.AsyncMock()),
            mock.patch.object(github_client, "_gh_run") as gh_run,
            mock.patch.object(github_client, "_run_gh_api") as gh_api,
        ):
            await watch._poll_once()
        self.assertEqual(gh_api.call_count, 0)
        return gh_run

    async def test_default_settings_make_no_ci_call(self) -> None:
        gh_run = await self._sweep(dict(store.DEFAULT_REPO_SETTINGS))
        gh_run.assert_not_called()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.writes, [])

    async def test_setting_off_makes_no_ci_call_with_new_issue_alerts_on(self) -> None:
        settings = {**store.DEFAULT_REPO_SETTINGS, "notify_on_new_issue": True}
        with mock.patch.object(
            provider.client_for(_KEY), "list_recent_open_issues", return_value=[]
        ) as recent:
            gh_run = await self._sweep(settings)
        recent.assert_called_once()  # the new-issue pass is untouched
        gh_run.assert_not_called()
        self.assertEqual(self.state.notes, [])

    async def test_setting_on_runs_the_ci_pass(self) -> None:
        settings = {**store.DEFAULT_REPO_SETTINGS, "notify_on_own_pr_ci_failure": True}
        with mock.patch.object(watch.ci_watch, "poll_ci_failures", new=mock.AsyncMock()) as poll:
            await self._sweep(settings)
        poll.assert_awaited_once()
        self.assertEqual(poll.await_args_list[0].args[0], [_KEY])

    async def test_non_github_repo_is_never_ci_polled(self) -> None:
        gl = provider.key_from_parts("g", "p", "gitlab", "gitlab.com")
        self.assertFalse(ci_watch.opted_in({"notify_on_own_pr_ci_failure": True}, gl))
        with mock.patch.object(github_client, "_gh_run") as gh_run:
            await ci_watch.poll_ci_failures([gl])
        gh_run.assert_not_called()


class TestFailureAlerts(_Base):
    async def test_failed_run_on_own_pr_notifies_once(self) -> None:
        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(11, "failure"), _run(12, "success")]}
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        note = self.state.notes[0]
        self.assertEqual(note["channel"], _CHANNEL)
        self.assertEqual(note["source"], "app:issue-radar")
        self.assertEqual(note["priority"], "default")
        self.assertIn("o/r#7", note["title"])
        self.assertIn("wf11", note["body"])
        self.assertNotIn("wf12", note["body"])
        self.assertEqual(note["url"], "/issue-radar")
        self.assertEqual(note["run_url"], "https://github.com/o/r/actions/runs/11")
        # The same failure read again on the next cycle stays quiet.
        ci_watch._settled.clear()
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)

    async def test_teammates_pr_never_notifies(self) -> None:
        self.nodes = [_pr_node(8, "teammate", "b" * 40)]
        self.runs = {"b" * 40: [_run(21, "failure")]}
        await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.runs_reads, [])  # its runs are never even read

    async def test_own_pr_alerts_beside_a_teammates_failing_pr(self) -> None:
        self.nodes = [_pr_node(8, "teammate", "b" * 40), _pr_node(9, "me", "c" * 40)]
        self.runs = {"b" * 40: [_run(21, "failure")], "c" * 40: [_run(31, "timed_out")]}
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("o/r#9", self.state.notes[0]["title"])

    async def test_failed_rerun_attempt_notifies_again(self) -> None:
        sha = "d" * 40
        self.nodes = [_pr_node(5, "me", sha)]
        self.runs = {sha: [_run(41, "failure", attempt=1)]}
        await self._cycle()
        self.runs = {sha: [_run(41, "failure", attempt=2)]}
        ci_watch._settled.clear()
        await self._cycle()
        self.assertEqual(len(self.state.notes), 2)
        self.assertEqual(self.record["notified"], {"41": 2})

    async def test_success_and_in_flight_runs_stay_quiet(self) -> None:
        sha = "e" * 40
        self.nodes = [_pr_node(6, "me", sha)]
        self.runs = {
            sha: [_run(51, "success"), _run(52, None, status="in_progress"), _run(53, "cancelled")]
        }
        await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.writes, [])

    async def test_first_read_seeds_without_notifying(self) -> None:
        self.record = {"seeded": False, "notified": {}}
        sha = "f" * 40
        self.nodes = [_pr_node(3, "me", sha)]
        self.runs = {sha: [_run(61, "failure")]}
        await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.record, {"seeded": True, "notified": {"61": 1}})

    async def test_gh_error_on_runs_keeps_the_record(self) -> None:
        self.nodes = [_pr_node(4, "me", "1" * 40)]
        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(
                github_client, "_run_gh_api", side_effect=github_client.GhCliError("net")
            ),
        ):
            await ci_watch.poll_ci_failures([_KEY])
        self.assertEqual(self.writes, [])
        self.assertEqual(self.state.notes, [])

    async def test_cut_short_unseeded_cycle_still_seeds_every_head(self) -> None:
        sha_a, sha_b = "a" * 40, "b" * 40
        self.record = {"seeded": False, "notified": {}}
        self.nodes = [_pr_node(1, "me", sha_a), _pr_node(2, "me", sha_b)]
        self.runs = {sha_a: [_run(21, "failure")], sha_b: [_run(22, "success")]}
        real = self._run_gh_api

        def flaky(path: str, jq: str, **kw: Any) -> list[dict]:
            if sha_b in path:
                raise github_client.GhCliError("net")
            return real(path, jq, **kw)

        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=flaky),
        ):
            await ci_watch.poll_ci_failures([_KEY])
        self.assertEqual(self.writes, [])
        await self._cycle()  # head A settled last cycle, but the repo is not seeded
        self.assertEqual(self.record, {"seeded": True, "notified": {"21": 1}})
        ci_watch._settled.clear()
        await self._cycle()
        self.assertEqual(self.state.notes, [])

    async def test_channel_lookup_runs_off_the_event_loop(self) -> None:
        loop_thread = threading.get_ident()
        threads: list[int] = []

        def resolve(app_name: str) -> dict[str, str]:
            threads.append(threading.get_ident())
            return {"ci-failure": "default"}

        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(11, "failure")]}
        with mock.patch.object(notifications_push, "_resolve_app_channels", side_effect=resolve):
            await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertTrue(threads)
        self.assertNotIn(loop_thread, threads)

    async def test_reset_during_a_pass_stops_its_notes_and_writes(self) -> None:
        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(11, "failure")]}
        generation = {"value": 0}
        real = self._run_gh_api

        def runs_then_reset(path: str, jq: str, **kw: Any) -> list[dict]:
            rows = real(path, jq, **kw)
            generation["value"] += 1  # the setting turned off and on mid-read
            return rows

        with (
            mock.patch.object(
                ci_watch.store, "ci_watch_generation", side_effect=lambda *a: generation["value"]
            ),
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=runs_then_reset),
        ):
            await ci_watch.poll_ci_failures([_KEY])
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.writes, [])

    async def test_truncated_search_skips_the_repo(self) -> None:
        self.record = {"seeded": False, "notified": {}}
        found = {"pulls": [], "truncated": [("o", "r")]}
        with (
            mock.patch.object(github_client, "search_viewer_open_pull_heads", return_value=found),
            mock.patch.object(github_client, "_run_gh_api", side_effect=self._run_gh_api),
            self.assertLogs("kirocrew.app.issue-radar", level="WARNING") as logs,
        ):
            await ci_watch.poll_ci_failures([_KEY])
        self.assertEqual(self.runs_reads, [])
        self.assertEqual(self.writes, [])
        self.assertIn("o/r", "\n".join(logs.output))

    async def test_record_keeps_only_failures_on_open_heads(self) -> None:
        self.record = {"seeded": True, "notified": {"99": 1, "11": 1}}
        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(11, "failure"), _run(12, "failure")]}
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertEqual(self.record["notified"], {"11": 1, "12": 1})

    async def test_more_live_failures_than_the_cap_skips_the_repo(self) -> None:
        self.record = {"seeded": False, "notified": {}}
        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(i, "failure") for i in (1, 2, 3)]}
        with (
            mock.patch.object(ci_watch.store, "CI_WATCH_MAX_RUNS", 2),
            self.assertLogs("kirocrew.app.issue-radar", level="WARNING") as logs,
        ):
            await self._cycle()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.state.notes, [])
        self.assertIn("exceed", "\n".join(logs.output))

    async def test_search_error_makes_no_runs_read(self) -> None:
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 502")
        with (
            mock.patch.object(github_client, "_gh_run", return_value=failed),
            mock.patch.object(github_client, "_run_gh_api") as gh_api,
        ):
            await ci_watch.poll_ci_failures([_KEY])
        gh_api.assert_not_called()
        self.assertEqual(self.writes, [])

    async def test_settled_head_is_not_reread_every_cycle(self) -> None:
        sha = "2" * 40
        self.nodes = [_pr_node(2, "me", sha)]
        self.runs = {sha: [_run(71, "success")]}
        await self._cycle()
        await self._cycle()
        self.assertEqual(self.runs_reads, [sha])


class TestChannelControls(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.nodes = [_pr_node(7, "me", "a" * 40)]
        self.runs = {"a" * 40: [_run(11, "failure")]}

    async def test_muted_channel_delivers_silenced_and_passive(self) -> None:
        self.channel_settings.update(_CHANNEL, muted=True)
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertTrue(self.state.notes[0].get("silenced"))
        self.assertEqual(self.state.notes[0]["priority"], "passive")

    async def test_priority_override_applies(self) -> None:
        self.channel_settings.update(_CHANNEL, priority="critical")
        await self._cycle()
        self.assertEqual(self.state.notes[0]["priority"], "critical")
        self.assertFalse(self.state.notes[0].get("silenced", False))

    async def test_rate_limiter_is_shared(self) -> None:
        self.state.notification_rate_limiter.allowed = False
        await self._cycle()
        self.assertEqual(self.state.notification_rate_limiter.asked, ["issue-radar"])
        self.assertEqual(self.state.notes, [])

    async def test_rate_limited_note_is_retried_next_cycle(self) -> None:
        self.state.notification_rate_limiter.allowed = False
        await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.record["notified"], {})
        self.state.notification_rate_limiter.allowed = True
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_push_error_is_retried_next_cycle(self) -> None:
        with mock.patch.object(self.state.notification_bus, "push", side_effect=RuntimeError):
            await self._cycle()
        self.assertEqual(self.record["notified"], {})
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)

    async def test_unpersisted_note_is_retried_next_cycle(self) -> None:
        self.state.persist_ok = False
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertEqual(self.record["notified"], {})
        self.state.persist_ok = True
        await self._cycle()
        self.assertEqual(len(self.state.notes), 2)
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_unavailable_channel_is_recorded_not_retried(self) -> None:
        with mock.patch.object(notifications_push, "_resolve_app_channels", return_value=None):
            await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_an_undeclared_channel_is_recorded_not_retried(self) -> None:
        with mock.patch.object(
            notifications_push, "_resolve_app_channels", return_value={"other": "default"}
        ):
            await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_an_unadmitted_app_pushes_nothing_and_records_it(self) -> None:
        async def _refused(check=None, *, timeout=5.0):
            return SimpleNamespace(admitted=False, timed_out=False)

        self.ctx.lifecycle = SimpleNamespace(admit=_refused, is_enabled=lambda: False)
        await self._cycle()
        self.assertEqual(self.state.notes, [])
        self.assertEqual(self.state.notification_rate_limiter.asked, [])
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_no_token_or_origin_sends_nothing(self) -> None:
        for seams in ({"app_token": None}, {"gateway_origin": lambda: ""}):
            with self.subTest(seams=sorted(seams)):
                for name, value in seams.items():
                    setattr(self.ctx, name, value)
                ci_watch._settled.clear()
                self.record = {"seeded": True, "notified": {}}
                await self._cycle()
                self.assertEqual(self.state.notification_rate_limiter.asked, [])
                self.assertEqual(self.record["notified"], {"11": 1})
        self.assertEqual(self.state.notes, [])

    async def test_a_non_loopback_origin_is_never_called(self) -> None:
        self.ctx.gateway_origin = lambda: "http://gateway.example:5476"
        with mock.patch("aiohttp.ClientSession") as session:
            await self._cycle()
        session.assert_not_called()
        self.assertEqual(self.record["notified"], {"11": 1})

    async def test_a_transport_failure_is_retried_next_cycle(self) -> None:
        await self.server.close()
        await self._cycle()
        self.assertEqual(self.record["notified"], {})
        self.server = TestServer(_gateway(self.state), host="127.0.0.1")
        await self.server.start_server()
        origin = f"http://127.0.0.1:{self.server.port}"
        self.ctx.gateway_origin = lambda: origin
        await self._cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertEqual(self.record["notified"], {"11": 1})

    def test_manifest_declares_the_channel(self) -> None:
        manifest = json.loads(_APP_JSON.read_text(encoding="utf-8"))
        ids = [c["id"] for c in manifest["notifications"]["channels"]]
        self.assertIn(ci_watch.CHANNEL_CI_FAILURE, ids)


class TestSettingStore(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand the test pytest's per-test directory for the radar store root.

        A reader thread joined with a timeout can outlive the test body and
        ``mkdir`` the root again; pytest owns ``tmp_path``.
        """
        self._tmp_path = tmp_path

    def test_defaults_off_and_round_trips(self) -> None:
        self.assertIs(store.DEFAULT_REPO_SETTINGS["notify_on_own_pr_ci_failure"], False)
        self.assertIs(store._normalize_settings({})["notify_on_own_pr_ci_failure"], False)
        for raw in ("false", "true", 1, "yes"):
            normalized = store._normalize_settings({"notify_on_own_pr_ci_failure": raw})
            self.assertIs(normalized["notify_on_own_pr_ci_failure"], False, raw)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store.write_config({"repos": [{"owner": "o", "repo": "r"}]}, root)
            saved = store.write_repo_settings(
                "o", "r", {"notify_on_own_pr_ci_failure": True}, expected_revision=0, root=root
            )
            self.assertIs(saved["notify_on_own_pr_ci_failure"], True)
            self.assertIs(
                store.read_repo_settings("o", "r", root)["notify_on_own_pr_ci_failure"], True
            )
            with self.assertRaises(store.SettingsConflict):
                store.write_repo_settings(
                    "o",
                    "r",
                    {"notify_on_own_pr_ci_failure": False},
                    expected_revision=0,
                    root=root,
                )

    def test_turning_alerts_on_clears_the_ci_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store.write_config({"repos": [{"owner": "o", "repo": "r"}]}, root)
            store.write_ci_watch_state("o", "r", {"5": 1}, root=root)
            store.write_repo_settings(
                "o", "r", {"notify_on_own_pr_ci_failure": True}, expected_revision=0, root=root
            )
            self.assertEqual(
                store.read_ci_watch_state("o", "r", root), {"seeded": False, "notified": {}}
            )
            # Staying on (any other settings save) keeps the record.
            store.write_ci_watch_state("o", "r", {"6": 1}, root=root)
            store.write_repo_settings(
                "o", "r", {"notify_on_own_pr_ci_failure": True}, expected_revision=1, root=root
            )
            self.assertEqual(store.read_ci_watch_state("o", "r", root)["notified"], {"6": 1})

    def test_a_write_from_before_a_reset_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = store.ci_watch_generation("o", "r", root)
            store.reset_ci_watch_state("o", "r", root)
            self.assertFalse(
                store.write_ci_watch_state("o", "r", {"7": 1}, root, generation=before)
            )
            self.assertEqual(
                store.read_ci_watch_state("o", "r", root), {"seeded": False, "notified": {}}
            )
            now = store.ci_watch_generation("o", "r", root)
            self.assertTrue(store.write_ci_watch_state("o", "r", {"7": 1}, root, generation=now))
            self.assertEqual(store.read_ci_watch_state("o", "r", root)["notified"], {"7": 1})

    def test_the_paired_read_waits_for_a_reset_in_progress(self) -> None:
        root = self._tmp_path
        store.write_ci_watch_state("o", "r", {"8": 1}, root)
        before = store.ci_watch_generation("o", "r", root)
        pairs: list[tuple[dict[str, Any], int]] = []
        with store._ci_watch_lock:  # a reset holding the lock mid-way
            reader = threading.Thread(
                target=lambda: pairs.append(store.read_ci_watch_record("o", "r", root)),
                daemon=True,
            )
            reader.start()
            key = (str(root), "o", "r")
            store._ci_watch_generations[key] = before + 1
            store.ci_watch_state_path("o", "r", root).unlink()
        reader.join(timeout=30)
        self.assertFalse(reader.is_alive(), "the paired read never returned")
        self.assertEqual(pairs, [({"seeded": False, "notified": {}}, before + 1)])

    def test_ci_record_round_trips_and_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                store.read_ci_watch_state("o", "r", root), {"seeded": False, "notified": {}}
            )
            many = {str(i): 1 for i in range(store.CI_WATCH_MAX_RUNS + 5)}
            store.write_ci_watch_state("o", "r", many, root)
            back = store.read_ci_watch_state("o", "r", root)
            self.assertTrue(back["seeded"])
            self.assertEqual(len(back["notified"]), store.CI_WATCH_MAX_RUNS)
            self.assertNotIn("0", back["notified"])  # the oldest are dropped
            store.ci_watch_state_path("o", "r", root).write_text("[1]", encoding="utf-8")
            self.assertEqual(
                store.read_ci_watch_state("o", "r", root), {"seeded": False, "notified": {}}
            )


class TestOwnPullSearch(unittest.TestCase):
    def test_query_is_scoped_to_the_viewer_and_the_repos(self) -> None:
        seen: list[list[str]] = []

        def fake(argv: list[str], *, timeout: float, input_text: str | None = None):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=_graphql_stdout("me", []), stderr="")

        repos = [(f"o{i}", "r") for i in range(7)] + [("bad owner", "r")]
        with mock.patch.object(github_client, "_gh_run", side_effect=fake):
            out = github_client.search_viewer_open_pull_heads(repos)
        self.assertEqual(out, {"pulls": [], "truncated": []})
        self.assertEqual(len(seen), 2)  # 7 valid repos, five per query
        query = next(a for a in seen[0] if a.startswith("q="))
        self.assertIn("author:@me", query)
        self.assertIn("is:open", query)
        self.assertIn("repo:o0/r", query)
        self.assertNotIn("bad owner", " ".join(" ".join(a) for a in seen))

    def test_teammate_and_malformed_nodes_are_dropped(self) -> None:
        nodes = [
            _pr_node(1, "Me", "a" * 40),
            _pr_node(2, "teammate", "b" * 40),
            {**_pr_node(3, "me", "c" * 40), "headRefOid": "not-a-sha"},
            None,
        ]
        proc = subprocess.CompletedProcess([], 0, stdout=_graphql_stdout("me", nodes), stderr="")
        with mock.patch.object(github_client, "_gh_run", return_value=proc):
            out = github_client.search_viewer_open_pull_heads([("o", "r")])
        self.assertEqual([p["number"] for p in out["pulls"]], [1])

    def test_search_follows_pages_and_reports_a_capped_one(self) -> None:
        calls: list[list[str]] = []

        def page(number: int, sha: str, repo: str, more: bool, cursor: str | None) -> str:
            return json.dumps(
                {
                    "viewer": {"login": "me"},
                    "search": {
                        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                        "nodes": [_pr_node(number, "me", sha, repo=repo)],
                    },
                }
            )

        def paged(argv: list[str], *, timeout: float, input_text: str | None = None):
            calls.append(argv)
            q = next(a for a in argv if a.startswith("q="))
            after = next((a for a in argv if a.startswith("after=")), None)
            if "repo:o/many" in q:  # never ends: always one more page
                out = page(len(calls), "d" * 40, "o/many", True, f"c{len(calls)}")
            elif after is None:
                out = page(1, "a" * 40, "o/r", True, "p2")
            else:
                self.assertEqual(after, "after=p2")
                out = page(2, "b" * 40, "o/r", False, None)
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with mock.patch.object(github_client, "_gh_run", side_effect=paged):
            two = github_client.search_viewer_open_pull_heads([("o", "r")])
        self.assertEqual([p["number"] for p in two["pulls"]], [1, 2])
        self.assertEqual(two["truncated"], [])
        calls.clear()
        with mock.patch.object(github_client, "_gh_run", side_effect=paged):
            capped = github_client.search_viewer_open_pull_heads([("o", "many")])
        self.assertEqual(capped, {"pulls": [], "truncated": [("o", "many")]})
        self.assertEqual(len(calls), github_client.CI_SEARCH_MAX_PAGES)

    def test_recent_run_fields_are_bounded(self) -> None:
        raw = [
            {
                "id": 9,
                "name": "n" * 5000,
                "status": "completed",
                "conclusion": "failure",
                "url": "u" * 5000,
                "branch": "b" * 5000,
                "pull_requests": [*range(1, 500), "x", True],
                "created_at": "2026-01-01T00:00:00Z",
                "extra": "y" * 5000,
            }
        ]
        with mock.patch.object(github_client, "_run_gh_api", return_value=raw):
            (row,) = github_client.list_recent_workflow_runs("o", "r")
        self.assertNotIn("extra", row)
        self.assertLessEqual(len(row["name"]), 300)
        self.assertLessEqual(len(row["url"]), 500)
        self.assertLessEqual(len(row["branch"]), 300)
        self.assertEqual(row["pull_requests"], list(range(1, 11)))

    def test_recent_runs_carry_duration(self) -> None:
        raw = [
            {
                "id": 1,
                "status": "completed",
                "conclusion": "failure",
                "started_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:02:30Z",
            },
            {"id": 2, "status": "queued", "created_at": "2026-01-01T00:00:00Z"},
            {"no_id": True},
        ]
        with mock.patch.object(github_client, "_run_gh_api", return_value=raw) as api:
            rows = github_client.list_recent_workflow_runs("o", "r")
        self.assertIn("per_page=20", api.call_args.args[0])
        self.assertEqual([r["duration_sec"] for r in rows], [150, None])


class TestCiRunsRoute(unittest.IsolatedAsyncioTestCase):
    async def test_lists_github_repos_with_a_per_repo_error_row(self) -> None:
        from backend.http_routes import ci_runs

        repos = [
            {"owner": "o", "repo": "r"},
            {"owner": "g", "repo": "p", "provider": "gitlab", "host": "gitlab.com"},
            {"owner": "o", "repo": "down"},
        ]

        def fake_runs(owner: str, repo: str) -> list[dict]:
            if repo == "down":
                raise github_client.GhCliError("gh: HTTP 404 /private/path")
            return [{"id": 1, "status": "completed", "conclusion": "failure"}]

        def fake_settings(owner: str, repo: str, **_kw: Any) -> dict[str, Any]:
            return {"notify_on_own_pr_ci_failure": repo == "r"}

        with (
            mock.patch.object(ci_runs.store, "list_connected_repos", return_value=repos),
            mock.patch.object(ci_runs.store, "read_repo_settings", side_effect=fake_settings),
            mock.patch.object(
                ci_runs.github_client, "list_recent_workflow_runs", side_effect=fake_runs
            ),
        ):
            resp = await ci_runs._handle_ci_runs(cast(web.Request, mock.Mock()))
        body = json.loads(cast(bytes, resp.body))
        self.assertEqual(body["truncated"], False)
        rows = {r["repo"]: r for r in body["repos"]}
        self.assertEqual(set(rows), {"r", "down"})  # the GitLab repo is not listed
        self.assertTrue(rows["r"]["alerts"])
        self.assertEqual(rows["r"]["runs"][0]["id"], 1)
        self.assertIsNone(rows["r"]["error"])
        self.assertEqual(rows["down"]["error"], "provider_error")
        self.assertEqual(rows["down"]["runs"], [])
        self.assertNotIn("private", resp.text or "")

    async def test_repo_count_is_bounded(self) -> None:
        from backend.http_routes import ci_runs

        repos = [{"owner": "o", "repo": f"r{i}"} for i in range(ci_runs.CI_RUNS_MAX_REPOS + 3)]
        with (
            mock.patch.object(ci_runs.store, "list_connected_repos", return_value=repos),
            mock.patch.object(ci_runs.store, "read_repo_settings", return_value={}),
            mock.patch.object(
                ci_runs.github_client, "list_recent_workflow_runs", return_value=[]
            ) as runs,
        ):
            resp = await ci_runs._handle_ci_runs(cast(web.Request, mock.Mock()))
        body = json.loads(cast(bytes, resp.body))
        self.assertEqual(len(body["repos"]), ci_runs.CI_RUNS_MAX_REPOS)
        self.assertTrue(body["truncated"])
        self.assertEqual(runs.call_count, ci_runs.CI_RUNS_MAX_REPOS)


_AZ_KEY = provider.key_from_parts("contoso/Widgets", "api", "azure", "dev.azure.com")
_AZ_GUID = "11111111-2222-3333-4444-555555555555"


class TestAzureFailureAlerts(_Base):
    """Azure DevOps repos run through the same watch, with builds as runs."""

    async def _az_cycle(self, pulls, runs_by_sha, truncated=()):
        search = mock.Mock(return_value={"pulls": pulls, "truncated": list(truncated)})
        runs = mock.Mock(side_effect=lambda o, r, sha, **kw: list(runs_by_sha.get(sha, [])))
        with (
            mock.patch.object(azure_client, "search_viewer_open_pull_heads", search),
            mock.patch.object(azure_client, "list_pr_workflow_runs", runs),
            mock.patch.object(github_client, "_gh_run") as gh_run,
        ):
            await ci_watch.poll_ci_failures([_AZ_KEY])
        gh_run.assert_not_called()
        return search, runs

    def _pull(self, number: int, sha: str) -> dict[str, Any]:
        return {
            "owner": "contoso/Widgets",
            "repo": "api",
            "number": number,
            "title": f"PR {number}",
            "url": f"https://dev.azure.com/contoso/Widgets/_git/api/pullrequest/{number}",
            "head_sha": sha,
        }

    async def test_azure_repo_is_opted_in(self) -> None:
        self.assertTrue(ci_watch.opted_in({"notify_on_own_pr_ci_failure": True}, _AZ_KEY))

    async def test_failed_build_on_own_pr_notifies_with_the_azure_host(self) -> None:
        sha = "b" * 40
        search, runs = await self._az_cycle(
            [self._pull(9, sha)], {sha: [_run(31, "failure"), _run(32, "success")]}
        )
        self.assertEqual(search.call_args.kwargs, {"host": "dev.azure.com"})
        self.assertEqual(search.call_args.args[0], [("contoso/Widgets", "api")])
        self.assertEqual(runs.call_args.kwargs, {"host": "dev.azure.com"})
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("contoso/Widgets/api#9", self.state.notes[0]["title"])

    async def test_a_github_search_failure_does_not_skip_azure_repos(self) -> None:
        sha = "c" * 40
        search = mock.Mock(return_value={"pulls": [self._pull(4, sha)], "truncated": []})
        runs = mock.Mock(return_value=[_run(41, "failure")])
        with (
            mock.patch.object(
                github_client,
                "search_viewer_open_pull_heads",
                side_effect=github_client.GhCliError("gh down"),
            ),
            mock.patch.object(azure_client, "search_viewer_open_pull_heads", search),
            mock.patch.object(azure_client, "list_pr_workflow_runs", runs),
        ):
            await ci_watch.poll_ci_failures([_KEY, _AZ_KEY])
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("contoso/Widgets/api#4", self.state.notes[0]["title"])


_HEAD = "a" * 40
_MERGE = "b" * 40  # the PR's current merge commit
_OLD_MERGE = "c" * 40  # the merge commit of an earlier push to the same PR


def _az_build(build_id: int, source_version: str, result: str, *, pr: bool = True) -> dict[str, Any]:
    """An Azure build row as the build list returns it."""
    row: dict[str, Any] = {
        "id": build_id,
        "status": "completed",
        "result": result,
        "definition": {"name": f"ci{build_id}"},
        "sourceVersion": source_version,
        "queueTime": "2026-01-01T00:00:00Z",
    }
    if pr:
        row["reason"] = "pullRequest"
        row["sourceBranch"] = "refs/pull/9/merge"
        row["triggerInfo"] = {"pr.number": "9"}
    else:
        row["reason"] = "individualCI"
        row["sourceBranch"] = "refs/heads/feat/x"
    return row


class TestAzureAlertsThroughTheRealLookup(_Base):
    """The watch with only ``az`` mocked, so the real build lookup runs."""

    def setUp(self) -> None:
        super().setUp()
        azure_client._repo_id_cache.clear()
        self.addCleanup(azure_client._repo_id_cache.clear)
        azure_client._repo_id_cache[("contoso", "Widgets", "api")] = _AZ_GUID
        self.az_calls: list[dict[str, Any]] = []
        self.builds: list[dict[str, Any]] = []
        self.pull_rows: dict[str, list[dict[str, Any]]] = {}
        self.pull_errors: dict[str, Exception] = {}

    def _pr_row(self, number: int, head: str, merge: str | None) -> dict[str, Any]:
        row: dict[str, Any] = {
            "pullRequestId": number,
            "status": "active",
            "title": f"PR {number}",
            "createdBy": {"id": _AZ_GUID, "uniqueName": "ada@contoso.com"},
            "sourceRefName": "refs/heads/feat/x",
            "targetRefName": "refs/heads/main",
            "lastMergeSourceCommit": {"commitId": head},
        }
        if merge:
            row["lastMergeCommit"] = {"commitId": merge}
        return row

    def _invoke(self, **kwargs: Any) -> Any:
        self.az_calls.append(kwargs)
        if kwargs["resource"] == "pullRequests":
            repo = kwargs["route"]["repositoryId"]
            if repo in self.pull_errors:
                raise self.pull_errors[repo]
            return {"value": self.pull_rows.get(repo, [])}
        if kwargs["resource"] == "builds":
            return {"value": list(self.builds)}
        raise AssertionError(kwargs["resource"])

    async def _az_cycle(self, keys=None) -> None:
        with (
            mock.patch.object(azure_client, "_az_invoke", side_effect=self._invoke),
            mock.patch.object(
                azure_client, "_current_identity", return_value={"id": _AZ_GUID, "login": "ada"}
            ),
        ):
            await ci_watch.poll_ci_failures(keys or [_AZ_KEY])

    async def test_a_failed_pr_validation_build_notifies(self) -> None:
        # Azure runs a PR's validation build against the PR's MERGE commit, so the
        # build's sourceVersion is never the head commit the watch asks about.
        self.pull_rows["api"] = [self._pr_row(9, _HEAD, _MERGE)]
        self.builds = [_az_build(31, _MERGE, "failed")]
        await self._az_cycle()
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("contoso/Widgets/api#9", self.state.notes[0]["title"])
        self.assertIn("ci31", self.state.notes[0]["body"])

    async def test_a_build_of_an_older_push_does_not_count_for_the_current_head(self) -> None:
        self.pull_rows["api"] = [self._pr_row(9, _HEAD, _MERGE)]
        self.builds = [_az_build(32, _OLD_MERGE, "failed"), _az_build(33, _MERGE, "succeeded")]
        await self._az_cycle()
        self.assertEqual(self.state.notes, [])

    async def test_a_build_of_the_source_branch_head_still_notifies(self) -> None:
        self.pull_rows["api"] = [self._pr_row(9, _HEAD, None)]  # no merge commit yet
        self.builds = [_az_build(34, _HEAD, "failed", pr=False)]
        await self._az_cycle()
        self.assertEqual(len(self.state.notes), 1)

    async def test_one_failing_repository_does_not_stop_the_others(self) -> None:
        azure_client._repo_id_cache[("contoso", "Widgets", "web")] = _AZ_GUID
        web_key = provider.key_from_parts("contoso/Widgets", "web", "azure", "dev.azure.com")
        self.pull_rows["web"] = [self._pr_row(9, _HEAD, _MERGE)]
        self.pull_errors["api"] = azure_client.ProviderCliError("api unreadable")
        self.builds = [_az_build(35, _MERGE, "failed")]
        await self._az_cycle([_AZ_KEY, web_key])
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("contoso/Widgets/web#9", self.state.notes[0]["title"])

    async def test_a_failed_repository_keeps_its_record_and_its_settled_state(self) -> None:
        # Reading it as "no open PRs" would clear its saved record, and the old
        # failures would be announced again once it came back.
        tag = ci_watch._head_tag(_AZ_KEY, _HEAD)
        ci_watch._settled[tag] = 123.0
        ci_watch._head_failed[tag] = {"31"}
        self.record = {"seeded": True, "notified": {"31": 1}}
        self.pull_errors["api"] = azure_client.ProviderCliError("api unreadable")
        await self._az_cycle()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.record["notified"], {"31": 1})
        self.assertEqual(ci_watch._settled.get(tag), 123.0)
        self.assertEqual(ci_watch._head_failed.get(tag), {"31"})
        self.assertEqual(self.state.notes, [])

    async def test_an_unresolvable_identity_fails_the_organization_not_the_group(self) -> None:
        other = provider.key_from_parts("fabrikam/Ops", "infra", "azure", "dev.azure.com")
        azure_client._repo_id_cache[("fabrikam", "Ops", "infra")] = _AZ_GUID
        self.pull_rows["api"] = [self._pr_row(9, _HEAD, _MERGE)]
        self.builds = [_az_build(36, _MERGE, "failed")]

        def identity(org: str, **_kw: Any) -> dict[str, Any]:
            if org == "fabrikam":
                raise azure_client.ProviderCliError("identity unreadable")
            return {"id": _AZ_GUID, "login": "ada"}

        with (
            mock.patch.object(azure_client, "_az_invoke", side_effect=self._invoke),
            mock.patch.object(azure_client, "_current_identity", side_effect=identity),
        ):
            await ci_watch.poll_ci_failures([other, _AZ_KEY])
        self.assertEqual(len(self.state.notes), 1)
        self.assertIn("contoso/Widgets/api#9", self.state.notes[0]["title"])


class TestBothProvidersKeepTheirSettledState(_Base):
    """With GitHub and Azure both on, one provider's cleanup must not clear the other's."""

    async def test_finished_heads_are_not_re_read_on_the_next_cycle(self) -> None:
        gh_sha, az_sha = "d" * 40, "e" * 40
        self.nodes = [_pr_node(7, "me", gh_sha)]
        self.runs = {gh_sha: [_run(11, "success")]}
        az_pull = {
            "owner": "contoso/Widgets",
            "repo": "api",
            "number": 9,
            "title": "PR 9",
            "url": "u",
            "head_sha": az_sha,
            "merge_sha": "",
        }
        az_search = mock.Mock(return_value={"pulls": [az_pull], "truncated": [], "failed": []})
        az_runs = mock.Mock(return_value=[_run(21, "success")])
        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=self._run_gh_api),
            mock.patch.object(azure_client, "search_viewer_open_pull_heads", az_search),
            mock.patch.object(azure_client, "list_pr_workflow_runs", az_runs),
        ):
            await ci_watch.poll_ci_failures([_KEY, _AZ_KEY])
            await ci_watch.poll_ci_failures([_KEY, _AZ_KEY])
        # Each head's runs were read once: the second cycle was inside the settled
        # window for both providers' heads.
        self.assertEqual(self.runs_reads, [gh_sha])
        self.assertEqual(az_runs.call_count, 1)
        self.assertIn(ci_watch._head_tag(_KEY, gh_sha), ci_watch._settled)
        self.assertIn(ci_watch._head_tag(_AZ_KEY, az_sha), ci_watch._settled)

    async def test_a_head_that_is_gone_is_still_cleaned_up(self) -> None:
        stale = ci_watch._head_tag(_AZ_KEY, "f" * 40)
        ci_watch._settled[stale] = 1.0
        ci_watch._head_failed[stale] = set()
        az_search = mock.Mock(return_value={"pulls": [], "truncated": [], "failed": []})
        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=self._run_gh_api),
            mock.patch.object(azure_client, "search_viewer_open_pull_heads", az_search),
        ):
            await ci_watch.poll_ci_failures([_KEY, _AZ_KEY])
        self.assertNotIn(stale, ci_watch._settled)
        self.assertNotIn(stale, ci_watch._head_failed)

    async def test_a_group_whose_search_failed_keeps_its_entries(self) -> None:
        kept = ci_watch._head_tag(_AZ_KEY, "f" * 40)
        ci_watch._settled[kept] = 1.0
        ci_watch._head_failed[kept] = set()
        with (
            mock.patch.object(github_client, "_gh_run", side_effect=self._gh_run),
            mock.patch.object(github_client, "_run_gh_api", side_effect=self._run_gh_api),
            mock.patch.object(
                azure_client, "search_viewer_open_pull_heads", side_effect=RuntimeError("az down")
            ),
        ):
            await ci_watch.poll_ci_failures([_KEY, _AZ_KEY])
        self.assertIn(kept, ci_watch._settled)
        self.assertIn(kept, ci_watch._head_failed)


class TestAzureCiReads(unittest.TestCase):
    """The Azure client returns the GitHub-shaped rows the route and watch read."""

    def setUp(self) -> None:
        azure_client._repo_id_cache.clear()
        azure_client._identity_cache.clear()
        self.addCleanup(azure_client._repo_id_cache.clear)
        self.addCleanup(azure_client._identity_cache.clear)
        azure_client._repo_id_cache[("contoso", "Widgets", "api")] = _AZ_GUID

    def test_recent_builds_are_normalized(self) -> None:
        builds = {
            "value": [
                {
                    "id": 7,
                    "status": "completed",
                    "result": "failed",
                    "definition": {"name": "api-ci"},
                    "sourceBranch": "refs/pull/12/merge",
                    "triggerInfo": {"pr.number": "12", "pr.sourceBranch": "refs/heads/feat/x"},
                    "queueTime": "2026-01-01T00:00:00.1234567Z",
                    "startTime": "2026-01-01T00:00:10.5Z",
                    "finishTime": "2026-01-01T00:02:40.5Z",
                    "_links": {"web": {"href": "https://dev.azure.com/contoso/Widgets/_build/results?buildId=7"}},
                },
                {"id": 8, "status": "inProgress", "sourceBranch": "refs/heads/main",
                 "queueTime": "2026-01-01T00:05:00Z"},
                {"id": "nope"},
            ]
        }
        invoke = mock.Mock(return_value=builds)
        with mock.patch.object(azure_client, "_az_invoke", invoke):
            rows = azure_client.list_recent_workflow_runs(
                "contoso/Widgets", "api", host="dev.azure.com"
            )
        query = invoke.call_args.kwargs["query"]
        self.assertEqual(query["repositoryId"], _AZ_GUID)
        self.assertEqual(query["$top"], azure_client.CI_RECENT_RUNS_PER_REPO)
        self.assertEqual([r["id"] for r in rows], [7, 8])
        first, second = rows
        self.assertEqual((first["status"], first["conclusion"]), ("completed", "failure"))
        self.assertEqual(first["name"], "api-ci")
        self.assertEqual(first["branch"], "feat/x")
        self.assertEqual(first["pull_requests"], [12])
        self.assertEqual(first["duration_sec"], 150)
        self.assertEqual((second["status"], second["conclusion"]), ("in_progress", None))
        self.assertEqual(second["branch"], "main")
        self.assertIsNone(second["duration_sec"])

    def _pr(self, number: int, creator: str, sha: str | None) -> dict[str, Any]:
        row: dict[str, Any] = {
            "pullRequestId": number,
            "status": "active",
            "title": f"PR {number}",
            "createdBy": {"id": creator, "uniqueName": "ada@contoso.com"},
            "sourceRefName": "refs/heads/x",
            "targetRefName": "refs/heads/main",
        }
        if sha:
            row["lastMergeSourceCommit"] = {"commitId": sha}
        return row

    def test_own_pull_heads_filter_by_creator(self) -> None:
        other = "99999999-2222-3333-4444-555555555555"
        prs = {"value": [self._pr(1, _AZ_GUID, "a" * 40), self._pr(2, other, "b" * 40),
                         self._pr(3, _AZ_GUID, None)]}
        invoke = mock.Mock(return_value=prs)
        with (
            mock.patch.object(azure_client, "_az_invoke", invoke),
            mock.patch.object(azure_client, "_current_identity", return_value={"id": _AZ_GUID}),
        ):
            found = azure_client.search_viewer_open_pull_heads(
                [("contoso/Widgets", "api")], host="dev.azure.com"
            )
        self.assertEqual(invoke.call_args.kwargs["query"]["searchCriteria.creatorId"], _AZ_GUID)
        self.assertEqual([p["number"] for p in found["pulls"]], [1])
        self.assertEqual(found["pulls"][0]["owner"], "contoso/Widgets")
        self.assertEqual(found["truncated"], [])
        self.assertEqual(found["failed"], [])
        self.assertEqual(found["pulls"][0]["merge_sha"], "")

    def test_a_full_page_of_own_pulls_is_reported_truncated(self) -> None:
        prs = {"value": [self._pr(n, _AZ_GUID, "a" * 40)
                         for n in range(azure_client.CI_OWN_PULLS_TOP)]}
        with (
            mock.patch.object(azure_client, "_az_invoke", return_value=prs),
            mock.patch.object(azure_client, "_current_identity", return_value={"id": _AZ_GUID}),
        ):
            found = azure_client.search_viewer_open_pull_heads(
                [("contoso/Widgets", "api")], host="dev.azure.com"
            )
        self.assertEqual(found["pulls"], [])
        self.assertEqual(found["truncated"], [("contoso/Widgets", "api")])


class TestCiRunsRouteAzure(unittest.IsolatedAsyncioTestCase):
    async def test_azure_repos_are_listed_through_the_azure_client(self) -> None:
        from backend.http_routes import ci_runs

        repos = [
            {"owner": "o", "repo": "r"},
            {"owner": "contoso/Widgets", "repo": "api", "provider": "azure",
             "host": "dev.azure.com"},
        ]
        az_runs = mock.Mock(return_value=[{"id": 5, "status": "completed",
                                           "conclusion": "success"}])
        with (
            mock.patch.object(ci_runs.store, "list_connected_repos", return_value=repos),
            mock.patch.object(ci_runs.store, "read_repo_settings", return_value={}),
            mock.patch.object(ci_runs.github_client, "list_recent_workflow_runs",
                              return_value=[]),
            mock.patch.object(ci_runs.azure_client, "list_recent_workflow_runs", az_runs),
        ):
            resp = await ci_runs._handle_ci_runs(cast(web.Request, mock.Mock()))
        body = json.loads(cast(bytes, resp.body))
        rows = {r["provider"]: r for r in body["repos"]}
        self.assertEqual(set(rows), {"github", "azure"})
        self.assertEqual(rows["azure"]["runs"][0]["id"], 5)
        self.assertEqual(az_runs.call_args.kwargs, {"host": "dev.azure.com"})


if __name__ == "__main__":
    unittest.main()
