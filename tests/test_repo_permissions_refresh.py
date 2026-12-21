"""A connected repo's stored permissions are read again once they are old.

The permissions object is written at connect and was then trusted for as long as
the repo stayed connected, so a role granted (or removed) later never reached the
Read Only badge or the write gate. These tests pin the refresh: when it happens,
that it is limited to one provider read per repo per window (shared by the repo
list and the write gate, and by requests that arrive together), and that a failed
read keeps the provider's last answer rather than inventing one.

Everything runs against the per-test data home (``conftest._isolated_home``); the
provider client is a stand-in, so nothing spawns ``gh``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from backend import github_client as gh
from backend import provider, routes, store

KEY = provider.key_from_parts("o", "r")
READ = {"admin": False, "maintain": False, "push": False, "triage": False, "pull": True}
TRIAGE = {**READ, "triage": True}


class _Clock:
    """Stands in for ``time.time``: the store's stamp and the route's age check read it."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _RefreshCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        patcher = mock.patch("time.time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _stored(self) -> dict:
        entry = store.find_connected_repo("o", "r")
        assert entry is not None
        return entry

    def _client(self, **methods: object) -> mock.Mock:
        client = mock.Mock(spec_set=list(methods), **methods)
        patcher = mock.patch.object(provider, "client_for", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)
        return client


class WriteGateRefreshTests(_RefreshCase):
    def test_a_fresh_stored_answer_is_served_without_asking_the_provider(self):
        store.add_connected_repo("o", "r", permissions=READ)
        client = self._client(get_repo_permissions=mock.Mock(return_value=TRIAGE))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC - 1
        self.assertIs(routes._repo_can_write(KEY), False)
        client.get_repo_permissions.assert_not_called()

    def test_a_role_granted_after_connect_lets_the_write_through(self):
        store.add_connected_repo("o", "r", permissions=READ)
        client = self._client(get_repo_permissions=mock.Mock(return_value=TRIAGE))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        self.assertIs(routes._repo_can_write(KEY), True)
        self.assertEqual(self._stored()["permissions"], TRIAGE)
        # The refreshed answer starts a new window: no second provider read.
        self.assertIs(routes._repo_can_write(KEY), True)
        client.get_repo_permissions.assert_called_once()

    def test_a_role_removed_after_connect_closes_the_gate(self):
        store.add_connected_repo("o", "r", permissions=TRIAGE)
        self._client(get_repo_permissions=mock.Mock(return_value=READ))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        self.assertIs(routes._repo_can_write(KEY), False)
        self.assertEqual(self._stored()["permissions"], READ)

    def test_an_entry_stored_before_the_stamp_existed_is_read_again(self):
        store.add_connected_repo("o", "r", permissions=READ)
        config = store.read_config()
        del config["repos"][0]["permissions_checked_at"]
        store.write_config(config)
        client = self._client(get_repo_permissions=mock.Mock(return_value=TRIAGE))
        self.assertIs(routes._repo_can_write(KEY), True)
        client.get_repo_permissions.assert_called_once()

    def test_a_stamp_from_the_future_is_not_trusted(self):
        store.add_connected_repo("o", "r", permissions=READ)
        self._client(get_repo_permissions=mock.Mock(return_value=TRIAGE))
        self.clock.now -= 3600  # the clock was set back after the stamp was written
        self.assertIs(routes._repo_can_write(KEY), True)

    def test_a_failed_refresh_keeps_the_last_answer_and_waits_a_window(self):
        for stored, expected in ((READ, False), (TRIAGE, True)):
            with self.subTest(stored=stored):
                store.add_connected_repo("o", "r", permissions=stored)
                client = self._client(
                    get_repo_permissions=mock.Mock(side_effect=gh.GhCliError("gh: timed out"))
                )
                self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
                self.assertIs(routes._repo_can_write(KEY), expected)
                self.assertIs(routes._repo_can_write(KEY), expected)
                # One attempt per window, not one per write, while the provider is down.
                client.get_repo_permissions.assert_called_once()
                self.assertEqual(self._stored()["permissions"], stored)
                # The window over, it is asked again.
                self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
                self.assertIs(routes._repo_can_write(KEY), expected)
                self.assertEqual(client.get_repo_permissions.call_count, 2)

    def test_no_stored_answer_and_a_failed_read_is_still_unknown(self):
        store.add_connected_repo("o", "r")
        client = self._client(
            get_repo_permissions=mock.Mock(side_effect=gh.GhCliError("gh: timed out"))
        )
        self.assertIsNone(routes._repo_can_write(KEY))
        self.assertIsNone(routes._repo_can_write(KEY))
        self.assertIsNone(self._stored()["permissions"])
        client.get_repo_permissions.assert_called_once()

    def test_an_unexpected_error_keeps_a_stored_answer_and_raises_without_one(self):
        store.add_connected_repo("o", "r", permissions=TRIAGE)
        self._client(get_repo_permissions=mock.Mock(side_effect=RuntimeError("boom")))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        with self.assertLogs(routes.logger, "WARNING") as logs:
            self.assertIs(routes._repo_can_write(KEY), True)
        self.assertIn("RuntimeError", logs.output[0])
        self.assertNotIn("boom", logs.output[0])
        other = provider.key_from_parts("o", "unconnected")
        with self.assertRaises(RuntimeError):
            routes._repo_can_write(other)

    def test_an_empty_answer_is_stored_and_denies(self):
        # GitHub left ``permissions`` out: that grants nothing, and is an answer.
        store.add_connected_repo("o", "r", permissions=TRIAGE)
        client = self._client(get_repo_permissions=mock.Mock(return_value={}))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        self.assertIs(routes._repo_can_write(KEY), False)
        self.assertIs(routes._repo_can_write(KEY), False)
        self.assertEqual(self._stored()["permissions"], {})
        client.get_repo_permissions.assert_called_once()

    def test_writes_that_arrive_together_share_one_read(self):
        store.add_connected_repo("o", "r", permissions=READ)
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        reading, release = threading.Event(), threading.Event()

        def _read(owner, repo, **kwargs):
            reading.set()
            assert release.wait(30)
            return TRIAGE

        client = self._client(get_repo_permissions=mock.Mock(side_effect=_read))
        answers: list[object] = []
        writes = [
            threading.Thread(target=lambda: answers.append(routes._repo_can_write(KEY)))
            for _ in range(4)
        ]
        for write in writes:
            write.start()
        assert reading.wait(30)
        release.set()
        for write in writes:
            write.join(30)
        self.assertEqual(answers, [True] * 4)
        client.get_repo_permissions.assert_called_once()

    def test_a_slow_read_for_one_repo_does_not_hold_up_another(self):
        store.add_connected_repo("o", "r", permissions=READ)
        store.add_connected_repo("o", "other", permissions=READ)
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        reading, release = threading.Event(), threading.Event()

        def _read(owner, repo, **kwargs):
            if repo == "r":
                reading.set()
                assert release.wait(30)
            return TRIAGE

        self._client(get_repo_permissions=mock.Mock(side_effect=_read))
        slow = threading.Thread(target=routes._repo_can_write, args=(KEY,))
        slow.start()
        self.addCleanup(slow.join, 30)
        self.addCleanup(release.set)
        assert reading.wait(30)
        # Answers while the other repo's read is still open.
        self.assertIs(routes._repo_can_write(provider.key_from_parts("o", "other")), True)


class RepoListRefreshTests(_RefreshCase):
    async def _repos(self) -> list[dict]:
        request = make_mocked_request("GET", "/api/apps/issue-radar/repos", app=web.Application())
        response = await routes._handle_repos(request)
        return json.loads(response.body)["repos"]

    async def test_the_list_shows_a_role_granted_after_connect(self):
        store.add_connected_repo("o", "r", permissions=READ)
        client = self._client(verify_repo_access=mock.Mock(return_value={"permissions": TRIAGE}))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        (row,) = await self._repos()
        self.assertEqual(row["permissions"], TRIAGE)
        self.assertEqual(self._stored()["permissions"], TRIAGE)
        # Reloading again inside the window costs no provider read.
        (row,) = await self._repos()
        self.assertEqual(row["permissions"], TRIAGE)
        client.verify_repo_access.assert_called_once()

    async def test_a_fresh_row_is_listed_without_asking_the_provider(self):
        store.add_connected_repo("o", "r", permissions=READ)
        client = self._client(verify_repo_access=mock.Mock(return_value={"permissions": TRIAGE}))
        (row,) = await self._repos()
        self.assertEqual(row["permissions"], READ)
        client.verify_repo_access.assert_not_called()

    async def test_a_failed_refresh_lists_the_last_answer_and_waits_a_window(self):
        store.add_connected_repo("o", "r", permissions=TRIAGE)
        client = self._client(
            verify_repo_access=mock.Mock(side_effect=gh.GhCliError("gh: timed out"))
        )
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        for _ in range(2):
            (row,) = await self._repos()
            self.assertEqual(row["permissions"], TRIAGE)
        client.verify_repo_access.assert_called_once()

    async def test_a_row_with_no_answer_is_not_read_on_every_load_while_reads_fail(self):
        store.add_connected_repo("o", "r")
        client = self._client(
            verify_repo_access=mock.Mock(side_effect=gh.GhCliError("gh: timed out"))
        )
        for _ in range(3):
            (row,) = await self._repos()
            self.assertIsNone(row["permissions"])
        client.verify_repo_access.assert_called_once()

    async def test_a_reply_without_permissions_keeps_the_last_answer(self):
        store.add_connected_repo("o", "r", permissions=TRIAGE)
        client = self._client(verify_repo_access=mock.Mock(return_value={"permissions": None}))
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        for _ in range(2):
            (row,) = await self._repos()
            self.assertEqual(row["permissions"], TRIAGE)
        self.assertEqual(self._stored()["permissions"], TRIAGE)
        client.verify_repo_access.assert_called_once()

    async def test_the_list_and_the_write_gate_share_one_read(self):
        # The list's read is open when a write arrives. The write waits for it and
        # takes its answer: it does not start a second read whose answer the list's
        # later one could then replace.
        store.add_connected_repo("o", "r", permissions=READ)
        self.clock.now += routes._PERMISSIONS_MAX_AGE_SEC
        reading, release = threading.Event(), threading.Event()

        def _verify(owner, repo, **kwargs):
            reading.set()
            assert release.wait(30)
            return {"permissions": TRIAGE}

        client = self._client(
            verify_repo_access=mock.Mock(side_effect=_verify),
            get_repo_permissions=mock.Mock(side_effect=AssertionError("a second read")),
        )
        listing = asyncio.ensure_future(self._repos())
        await asyncio.to_thread(reading.wait, 30)
        write = asyncio.ensure_future(asyncio.to_thread(routes._repo_can_write, KEY))
        await asyncio.sleep(0)
        release.set()
        (row,) = await listing
        self.assertEqual(row["permissions"], TRIAGE)
        self.assertIs(await write, True)
        client.verify_repo_access.assert_called_once()


class StampTests(_RefreshCase):
    def test_connect_and_each_stored_answer_carry_the_time_they_were_read(self):
        store.add_connected_repo("o", "r", permissions=READ)
        self.assertEqual(self._stored()["permissions_checked_at"], self.clock.now)
        self.clock.now += 5
        store.set_repo_permissions("o", "r", TRIAGE)
        self.assertEqual(self._stored()["permissions_checked_at"], self.clock.now)
        self.clock.now += 5
        store.add_connected_repo("o", "r", permissions=READ)  # connecting again
        self.assertEqual(self._stored()["permissions_checked_at"], self.clock.now)

    def test_an_entry_with_no_answer_carries_no_stamp(self):
        store.add_connected_repo("o", "r")
        self.assertNotIn("permissions_checked_at", self._stored())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
