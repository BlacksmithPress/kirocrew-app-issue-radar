"""Tests for the Issue Radar in-process new-issue watcher (backend/watch.py).

Locks in the watcher's contract without touching the network or the real app
data dir: the provider fetch, the per-repo settings, and the watch-state
read/write are all patched, and the gateway's push route is replaced by a
recorder (``gateway_rest.push_notification``).

Covered:
  * first observation seeds the high-water mark WITHOUT notifying (no backlog
    announcement);
  * an issue whose number exceeds the mark notifies on the ``new-issues`` channel
    and advances the mark;
  * nothing new → no write, no notify;
  * single- vs multi-issue notification body;
  * a push the gateway refuses is logged, never raised into the poll loop;
  * the sweep is silent when the app is disabled and skips repos that have not
    opted in, and hands the crews the dashboard state handle.
"""
import unittest
from unittest import mock

from aiohttp import web

from backend import _host, gateway_rest, provider, store, watch
from harness import make_ctx

# The watcher is provider-dispatched, so every poll needs an explicit repo
# key. GitHub is used here so these tests keep asserting the ORIGINAL
# behaviour (legacy storage layout, github.com links) unchanged.
_KEY = provider.key_from_parts("o", "r")

_DELIVERED = gateway_rest.GatewayAnswer(status=200, body={"ok": True, "note": {}})


class _Pushes:
    """Records each note pushed through the gateway's push route."""

    def __init__(self, answer: gateway_rest.GatewayAnswer = _DELIVERED):
        self.notes: list[dict] = []
        self.answer = answer

    async def __call__(self, channel, **note):
        self.notes.append({"channel": channel, **note})
        return self.answer


def _pushes(answer: gateway_rest.GatewayAnswer = _DELIVERED):
    recorder = _Pushes(answer)
    return recorder, mock.patch.object(watch.gateway_rest, "push_notification", recorder)


class TestPollRepo(unittest.IsolatedAsyncioTestCase):
    async def test_seed_first_observation_no_notify(self):
        state, pushes = _pushes()
        recent = [
            {"number": 5, "title": "e", "url": "u5"},
            {"number": 3, "title": "c", "url": "u3"},
        ]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={}), \
             mock.patch.object(watch.store, "write_watch_state") as wws, pushes:
            await watch._poll_repo(_KEY)
        wws.assert_called_once_with(
                "o", "r", 5, root=store.provider_root(root=None)
            )  # seeded to current max
        self.assertEqual(state.notes, [])          # but nothing announced

    async def test_notify_on_new_issues(self):
        state, pushes = _pushes()
        recent = [
            {"number": 102, "title": "new B", "url": "u102"},
            {"number": 101, "title": "new A", "url": "u101"},
            {"number": 100, "title": "old", "url": "u100"},
        ]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={"last_seen_number": 100}), \
             mock.patch.object(watch.store, "write_watch_state") as wws, pushes:
            await watch._poll_repo(_KEY)
        wws.assert_called_once_with(
                "o", "r", 102, root=store.provider_root(root=None)
            )  # mark advanced before notify
        self.assertEqual(len(state.notes), 1)
        note = state.notes[0]
        self.assertEqual(note["channel"], "new-issues")
        self.assertEqual(note["channel"], watch.CHANNEL_NEW_ISSUES)
        # Path-only: the bus refuses an external link, so the list URL rides in meta.
        self.assertEqual(note["url"], "/issue-radar")
        self.assertEqual(note["meta"]["count"], 2)
        self.assertEqual(note["meta"]["issue_url"], provider.tracked_items_url(_KEY))
        self.assertEqual(note["title"], "Issue Radar · o/r")
        self.assertIn("2 new issues", note["body"])
        self.assertIn("#101", note["body"])
        self.assertIn("#102", note["body"])

    async def test_no_notify_when_nothing_new(self):
        state, pushes = _pushes()
        recent = [{"number": 100, "title": "x", "url": "u"}]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={"last_seen_number": 100}), \
             mock.patch.object(watch.store, "write_watch_state") as wws, pushes:
            await watch._poll_repo(_KEY)
        wws.assert_not_called()
        self.assertEqual(state.notes, [])

    async def test_single_new_issue_body(self):
        state, pushes = _pushes()
        recent = [{"number": 7, "title": "Solo", "url": "u7"}]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={"last_seen_number": 6}), \
             mock.patch.object(watch.store, "write_watch_state"), pushes:
            await watch._poll_repo(_KEY)
        self.assertEqual(len(state.notes), 1)
        self.assertIn("New issue #7", state.notes[0]["body"])
        self.assertEqual(state.notes[0]["meta"]["issue_url"], "u7")

    async def test_a_refused_push_is_logged_not_raised(self):
        refused = gateway_rest.GatewayAnswer(
            status=400, body={"error": "x", "code": "push_channel_not_declared"}
        )
        state, pushes = _pushes(refused)
        recent = [{"number": 7, "title": "Solo", "url": "u7"}]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={"last_seen_number": 6}), \
             mock.patch.object(watch.store, "write_watch_state") as wws, pushes, \
             self.assertLogs("kirocrew.app.issue-radar", "WARNING") as logs:
            await watch._poll_repo(_KEY)
        # The mark advanced before the push, so the refused note is not re-offered.
        wws.assert_called_once()
        self.assertEqual(len(state.notes), 1)
        self.assertIn("push_channel_not_declared", "\n".join(logs.output))

    async def test_without_a_token_nothing_is_sent(self):
        recent = [{"number": 7, "title": "Solo", "url": "u7"}]
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=recent), \
             mock.patch.object(watch.store, "read_watch_state", return_value={"last_seen_number": 6}), \
             mock.patch.object(watch.store, "write_watch_state"), \
             mock.patch("aiohttp.ClientSession") as session, \
             self.assertLogs("kirocrew.app.issue-radar", "WARNING") as logs:
            await watch._poll_repo(_KEY)
        session.assert_not_called()
        self.assertIn("no_origin", "\n".join(logs.output))

    async def test_empty_fetch_is_noop(self):
        state, pushes = _pushes()
        with mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=[]), \
             mock.patch.object(watch.store, "read_watch_state", return_value={}) as rws, \
             mock.patch.object(watch.store, "write_watch_state") as wws, pushes:
            await watch._poll_repo(_KEY)
        rws.assert_not_called()
        wws.assert_not_called()
        self.assertEqual(state.notes, [])


class TestPollSweep(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The crew sweep is the crew modules' own contract; here it only records.
        patcher = mock.patch.object(watch.crew_runtime, "sweep_repo", mock.AsyncMock(return_value={}))
        self.sweep = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_disabled_app_is_silent(self):
        with mock.patch.object(watch, "is_app_enabled", return_value=False), \
             mock.patch.object(watch.crew_runtime, "suspend_crews", mock.AsyncMock(return_value=0)), \
             mock.patch.object(watch.store, "list_connected_repos") as lcr:
            await watch._poll_once()
        lcr.assert_not_called()
        self.sweep.assert_not_called()

    async def test_optout_repo_not_polled(self):
        with mock.patch.object(watch, "is_app_enabled", return_value=True), \
             mock.patch.object(watch.store, "list_connected_repos", return_value=[{"owner": "o", "repo": "r"}]), \
             mock.patch.object(watch.store, "read_repo_settings", return_value={"notify_on_new_issue": False}), \
             mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues") as lri:
            await watch._poll_once()
        lri.assert_not_called()

    async def test_optin_repo_is_polled(self):
        with mock.patch.object(watch, "is_app_enabled", return_value=True), \
             mock.patch.object(watch.store, "list_connected_repos", return_value=[{"owner": "o", "repo": "r"}]), \
             mock.patch.object(watch.store, "read_repo_settings", return_value={"notify_on_new_issue": True}), \
             mock.patch.object(provider.client_for(_KEY), "list_recent_open_issues", return_value=[]) as lri:
            await watch._poll_once()
        lri.assert_called_once()

    async def test_the_crews_get_the_dashboard_state_handle(self):
        state = object()
        app = web.Application()
        app["state"] = state
        _host.bind(make_ctx(http_app=app))
        with mock.patch.object(watch, "is_app_enabled", return_value=True), \
             mock.patch.object(watch.store, "list_connected_repos", return_value=[{"owner": "o", "repo": "r"}]), \
             mock.patch.object(watch.store, "read_repo_settings", return_value={}):
            await watch._poll_once()
        self.sweep.assert_awaited_once_with(state, _KEY)

    async def test_a_disable_suspends_the_crews_once_with_the_state_handle(self):
        state = object()
        app = web.Application()
        app["state"] = state
        _host.bind(make_ctx(http_app=app))
        suspend = mock.AsyncMock(return_value=0)
        with mock.patch.object(watch, "is_app_enabled", return_value=False), \
             mock.patch.object(watch.crew_runtime, "suspend_crews", suspend), \
             mock.patch.object(watch, "_crews_suspended", False):
            await watch._poll_once()
            await watch._poll_once()
        suspend.assert_awaited_once_with(state)


class TestTheLoopsLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_start_and_stop_take_no_argument(self):
        with mock.patch.object(watch.crew_runtime, "install_slot_close_hook"), \
             mock.patch.object(watch, "poll_interval_secs", return_value=3600):
            await watch.start_watcher()
            task = watch._watch_task
            self.assertIsNotNone(task)
            await watch.start_watcher()  # idempotent
            self.assertIs(watch._watch_task, task)
            await watch.stop_watcher()
        self.assertTrue(task.done())
        self.assertIsNone(watch._watch_task)


if __name__ == "__main__":
    unittest.main()
