"""A full PR-list fetch must not put back a pull request closed while it was reading.

``GET /pulls?refresh=1`` (and a poll whose probe moved, and a cold open) pages the
whole list and runs the GraphQL enrichment before it writes the list cache, which
takes seconds on a busy repository. A close, reopen or merge made in the app during
that read removes the PR from the list it left
(``apply_pr_state_change_to_caches``). The fetch's rows were read BEFORE the
change, so writing them as-is afterwards puts the PR back in that list.

The fetch is held on a ``threading.Event`` inside the provider call and released
only after the action has returned, so the action always lands mid-fetch. That the
action returns at all while the fetch is held is part of the contract: it must not
wait behind the network read. The waits are bounded only as a deadlock guard.
"""

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import make_mocked_request

from backend import github_client as gh
from backend import routes, store

# A deadlock guard, never part of the ordering: every wait below is released by an
# event the test sets, and this only turns a hang into a failure.
_GUARD_SEC = 30.0


def _row(number: int) -> dict:
    return {"number": number, "title": f"pr {number}", "labels": [], "checks_counts": {}}


class TestPullsRefreshAfterStateChange(unittest.IsolatedAsyncioTestCase):
    async def _action_during_refresh(
        self, action: str, *, list_state: str = "open", warm: bool = True
    ) -> tuple[list[int], list[int]]:
        """Run a forced refresh of ``list_state``, ``action`` #7 while it reads, and
        return the cached and the served row numbers once both have finished."""
        fetch_started = threading.Event()
        release_fetch = threading.Event()

        def slow_list(owner, repo, **_kw):
            fetch_started.set()
            if not release_fetch.wait(_GUARD_SEC):
                raise AssertionError("the test never released the fetch")
            # The rows the provider returned when the read started: #7 still listed.
            return [_row(7), _row(8)]

        new_state = "open" if action == "reopen" else "closed"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if warm:
                # An earlier fetch cached #7 and #8 in this list.
                store.write_pulls_cache(
                    "acme", "widget", [_row(7), _row(8)], root=root, state=list_state
                )
            with (
                mock.patch.object(routes, "_scope", return_value=root),
                mock.patch.object(routes, "_connected", return_value=True),
                mock.patch.object(gh, "list_open_pulls", side_effect=slow_list),
                mock.patch.object(gh, "list_closed_pulls", side_effect=slow_list),
                mock.patch.object(gh, "enrich_pulls", side_effect=lambda o, r, rows, s, **k: rows),
                mock.patch.object(gh, "enrichment_complete", return_value=True),
                mock.patch.object(gh, "set_pr_state", return_value={"state": new_state}),
                mock.patch.object(gh, "merge_pull_request", return_value={"merged": True}),
            ):
                request = make_mocked_request(
                    "GET",
                    "/api/apps/issue-radar/pulls?owner=acme&repo=widget"
                    f"&state={list_state}&refresh=1",
                )
                refresh = asyncio.create_task(routes._handle_pulls(request))
                try:
                    started = await asyncio.to_thread(fetch_started.wait, _GUARD_SEC)
                    self.assertTrue(started, "the refresh never reached the provider")
                    # The person acts on #7 while the list is still being read. The
                    # action must finish without waiting for that read.
                    key = routes._key_from_request(request)
                    await asyncio.wait_for(
                        routes._run_pr_action(key, action, 7), timeout=_GUARD_SEC
                    )
                finally:
                    release_fetch.set()
                resp = await asyncio.wait_for(refresh, timeout=_GUARD_SEC)

            self.assertEqual(resp.status, 200)
            served = [row["number"] for row in _json(resp)["pulls"]]
            cached = store.read_pulls_cache("acme", "widget", root=root, state=list_state)
            return [row["number"] for row in cached or []], served

    async def test_closed_pr_stays_out_of_the_open_list_after_a_slower_refresh(self):
        cached, served = await self._action_during_refresh("close")
        self.assertNotIn(7, cached, "the refresh put the closed PR back in the open list")
        self.assertNotIn(7, served, "the refresh served the closed PR as open")
        self.assertIn(8, cached)

    async def test_merged_pr_stays_out_of_the_open_list_after_a_slower_refresh(self):
        cached, served = await self._action_during_refresh("merge")
        self.assertNotIn(7, cached, "the refresh put the merged PR back in the open list")
        self.assertNotIn(7, served)
        self.assertIn(8, cached)

    async def test_reopened_pr_stays_out_of_the_closed_list_after_a_slower_refresh(self):
        cached, served = await self._action_during_refresh("reopen", list_state="closed")
        self.assertNotIn(7, cached, "the refresh put the reopened PR back in the closed list")
        self.assertNotIn(7, served)
        self.assertIn(8, cached)

    async def test_pr_closed_during_a_cold_first_fetch_stays_out_of_the_open_list(self):
        # A cold open paints the first page uncached and runs the full fetch behind
        # it, so a close from that first page lands while no cache file exists yet.
        cached, served = await self._action_during_refresh("close", warm=False)
        self.assertNotIn(7, cached, "the first fetch cached the closed PR as open")
        self.assertNotIn(7, served)
        self.assertIn(8, cached)


def _json(resp) -> dict:
    return json.loads(resp.body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
