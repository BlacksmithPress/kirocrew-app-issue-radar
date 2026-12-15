"""A detail refresh must not put back an issue's labels or state from before a write.

``GET /issue?refresh=1`` (the open pane's poll every 30 s, a window-focus refetch,
the header's Refresh) reads the issue and its whole paginated timeline from the
forge, then writes the detail cache. A label change or a close made in the app
during that read patches the same cache file (``apply_label_change_to_caches``,
``apply_state_change_to_caches``). The refresh's detail was read BEFORE the write,
so storing it afterwards put the removed state back on disk, and the next open of
the issue painted it (issue-radar #33). The route now takes a stamp before the
fetch and ``store.store_fetched_issue_detail`` skips the write when an in-app
write came after it. An in-app comment, which drops the cache, counts as one too:
otherwise the read would write the pre-comment timeline back.

The forge read is held on a ``threading.Event`` inside ``get_issue_detail`` and
released only once the write has patched the cache, so the two writers land in the
same order on every run. The write finishing while the read is held also proves no
lock is held across the fetch: if it were, the write would wait and the bounded
wait would fail the test.
"""

import asyncio
import contextlib
import threading
import unittest
from unittest import mock

from issue_radar_routes_coverage_helpers import _connected, _get, _json_request, _key, _writable

from backend import github_client as gh
from backend import routes, store
from backend import store_issues
from backend.http_routes import comments, issue_writes

OWNER, REPO, NUMBER = "acme", "widget", 7
# Long enough never to fire on a healthy run; bounds a broken one.
WAIT_S = 60


def _detail(state: str, labels: list[str]) -> dict:
    return {
        "number": NUMBER,
        "title": "crash on save",
        "state": state,
        "state_reason": None,
        "labels": [{"name": n, "color": "ededed"} for n in labels],
        "assignees": [],
    }


class TestIssueDetailRefreshAfterWrite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.key = _key(OWNER, REPO)
        self.root = routes._scope(self.key)
        # An earlier read cached the issue open with one label.
        store.write_issue_detail_cache(
            OWNER, REPO, NUMBER, _detail("open", ["bug"]), [], root=self.root
        )
        self.fetch_started = threading.Event()
        self.release_fetch = threading.Event()
        # Set when the write has patched the caches.
        self.write_settled = threading.Event()

    def _slow_detail(self, owner, repo, number, **_kw):
        self.fetch_started.set()
        assert self.release_fetch.wait(WAIT_S), "test never released the fetch"
        # What the forge answered when the read started: before the write.
        return _detail("open", ["bug"])

    def _settle_after(self, name: str):
        real = getattr(store, name)
        settled = self.write_settled

        def spy(*args, **kwargs):
            try:
                return real(*args, **kwargs)
            finally:
                settled.set()

        return mock.patch.object(store, name, spy)

    @contextlib.contextmanager
    def _forge(self):
        with (
            _connected(),
            mock.patch.object(gh, "get_issue_detail", side_effect=self._slow_detail),
            mock.patch.object(gh, "list_issue_timeline", return_value=[]),
        ):
            yield

    async def _start_refresh(self) -> asyncio.Task:
        request = _get("issue", {"owner": OWNER, "repo": REPO, "number": NUMBER, "refresh": "1"})
        refresh = asyncio.create_task(routes._handle_issue_detail(request))
        self.assertTrue(await asyncio.to_thread(self.fetch_started.wait, WAIT_S))
        return refresh

    def _cached(self) -> dict | None:
        return store.read_issue_detail_cache(OWNER, REPO, NUMBER, root=self.root)

    def _cached_detail(self) -> dict:
        cached = self._cached()
        assert cached is not None
        return cached["detail"]

    async def _label_during_refresh(self):
        added = [{"name": "bug", "color": "ededed"}, {"name": "needs-info", "color": "ededed"}]
        with (
            self._forge(),
            mock.patch.object(gh, "add_issue_labels", return_value=added),
            self._settle_after("apply_label_change_to_caches"),
        ):
            refresh = await self._start_refresh()
            # The person applies a label while the pane's poll is still reading.
            write = asyncio.create_task(
                asyncio.to_thread(
                    issue_writes._apply_label_change, self.key, NUMBER, ["needs-info"], []
                )
            )
            self.assertTrue(await asyncio.to_thread(self.write_settled.wait, WAIT_S))
            self.release_fetch.set()
            resp = await refresh
            await write
        self.assertEqual(resp.status, 200)

    async def test_a_label_applied_during_a_refresh_stays_in_the_detail_cache(self):
        await self._label_during_refresh()
        names = [lab["name"] for lab in self._cached_detail()["labels"]]
        self.assertIn("needs-info", names, "the refresh removed the label the person just applied")

    async def test_a_cold_read_does_not_cache_an_issue_from_before_a_label(self):
        store.issue_detail_cache_path(OWNER, REPO, NUMBER, self.root).unlink()
        await self._label_during_refresh()
        # Nothing was cached for the label to patch; the read's pre-label detail
        # must not become the cache either. The next open reads the forge again.
        self.assertIsNone(self._cached())

    async def test_an_issue_closed_during_a_refresh_stays_closed_in_the_detail_cache(self):
        with (
            self._forge(),
            _writable(),
            mock.patch.object(
                gh, "set_issue_state", return_value={"state": "closed", "state_reason": "completed"}
            ),
            self._settle_after("apply_state_change_to_caches"),
        ):
            refresh = await self._start_refresh()
            # The person closes the issue while the pane's poll is still reading.
            body = {"owner": OWNER, "repo": REPO, "number": NUMBER, "state": "closed"}
            write = asyncio.create_task(
                routes._handle_issue_state(_json_request("POST", "issue/state", body))
            )
            self.assertTrue(await asyncio.to_thread(self.write_settled.wait, WAIT_S))
            self.release_fetch.set()
            resp = await refresh
            close = await write

        self.assertEqual(resp.status, 200)
        self.assertEqual(close.status, 200)
        self.assertEqual(
            self._cached_detail()["state"], "closed", "the refresh reopened the issue on disk"
        )

    async def test_a_comment_during_a_refresh_does_not_bring_back_the_old_timeline(self):
        def comment_landed() -> None:
            try:
                comments._drop_detail_cache(self.key, "issue", NUMBER)
            finally:
                self.write_settled.set()

        with self._forge():
            refresh = await self._start_refresh()
            # A comment posted in the app while the pane's poll is still reading
            # drops the cache; the poll's timeline is from before the comment.
            drop = asyncio.create_task(asyncio.to_thread(comment_landed))
            self.assertTrue(await asyncio.to_thread(self.write_settled.wait, WAIT_S))
            self.release_fetch.set()
            resp = await refresh
            await drop

        self.assertEqual(resp.status, 200)
        self.assertIsNone(self._cached(), "the refresh wrote the pre-comment timeline back")

    async def test_a_refresh_after_a_write_caches_the_new_detail(self):
        # A write that finished before the read started is in the forge's answer,
        # so that read is stored as usual.
        with store.issue_write_lock(OWNER, REPO, NUMBER, self.root):
            store.apply_label_change_to_caches(
                OWNER, REPO, NUMBER, [{"name": "bug", "color": "ededed"}], root=self.root
            )
        with (
            _connected(),
            mock.patch.object(gh, "get_issue_detail", return_value=_detail("closed", ["wontfix"])),
            mock.patch.object(gh, "list_issue_timeline", return_value=[]),
        ):
            request = _get(
                "issue", {"owner": OWNER, "repo": REPO, "number": NUMBER, "refresh": "1"}
            )
            resp = await routes._handle_issue_detail(request)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self._cached_detail(), _detail("closed", ["wontfix"]))


class TestIssueWriteStamp(unittest.TestCase):
    def setUp(self) -> None:
        self.root = routes._scope(_key(OWNER, REPO))

    def _mark(self) -> int | None:
        with store.issue_write_lock(OWNER, REPO, NUMBER, self.root):
            store_issues._mark_issue_write(OWNER, REPO, NUMBER, self.root)
        return store.issue_detail_fetch_stamp(OWNER, REPO, NUMBER, root=self.root)

    def test_two_writes_in_one_clock_tick_get_different_stamps(self):
        with mock.patch.object(store_issues.time, "time_ns", return_value=1_000):
            first = self._mark()
            second = self._mark()
        self.assertIsNotNone(first)
        self.assertGreater(second, first)

    def test_a_lost_record_starts_again_above_every_earlier_stamp(self):
        with mock.patch.object(store_issues.time, "time_ns", return_value=1_000):
            before = self._mark()
        store_issues._issue_writes_path(OWNER, REPO, NUMBER, self.root).unlink()
        self.assertIsNone(store.issue_detail_fetch_stamp(OWNER, REPO, NUMBER, root=self.root))
        with mock.patch.object(store_issues.time, "time_ns", return_value=2_000):
            self.assertGreater(self._mark(), before)

    def test_a_damaged_record_is_replaced_by_the_next_write(self):
        path = store_issues._issue_writes_path(OWNER, REPO, NUMBER, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        damaged = store.issue_detail_fetch_stamp(OWNER, REPO, NUMBER, root=self.root)
        self.assertNotEqual(self._mark(), damaged)


if __name__ == "__main__":
    unittest.main()
