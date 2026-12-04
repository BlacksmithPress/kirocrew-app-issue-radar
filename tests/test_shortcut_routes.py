"""Shortcut through the routes: crews refused, connect parses a Shortcut URL."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from issue_radar_crew_routes_helpers import _CrewRouteCase, _payload
from issue_radar_routes_coverage_helpers import _json_request

from backend import routes, shortcut_client, store


class TestCrewsAreOffForShortcut(_CrewRouteCase):
    async def test_creating_a_crew_on_a_shortcut_scope_is_400(self):
        res = await self.call(
            "POST",
            "/crews",
            body={"owner": "acme", "repo": "all", "provider": "shortcut", "name": "Andromeda"},
        )
        self.assertEqual(res.status, 400)
        self.assertEqual(_payload(res)["code"], "crews_unsupported")
        self.assertIn("Shortcut", _payload(res)["error"])


class TestConnectAShortcutScope(unittest.IsolatedAsyncioTestCase):
    async def _call(self, url: str):
        return await routes._handle_connect(_json_request("POST", "connect", {"url": url}))

    async def test_connect_stores_the_workspace_and_team(self):
        summary = {"full_name": "acme/engineering", "private": True, "open_issues_count": 1,
                   "permissions": {"pull": True, "triage": True}}
        with mock.patch.object(shortcut_client, "verify_repo_access", return_value=summary) as verify, \
                mock.patch.object(store, "add_connected_repo") as add:
            res = await self._call("https://app.shortcut.com/acme/team/engineering")
        self.assertEqual(res.status, 200, res.text)
        verify.assert_called_once_with("acme", "engineering")
        self.assertEqual(add.call_args.kwargs["provider"], "shortcut")
        self.assertEqual(add.call_args.kwargs["host"], "app.shortcut.com")
        self.assertEqual(json.loads(res.text)["open_issues_count"], 1)

    async def test_connect_without_a_token_is_a_502_naming_the_secret(self):
        with mock.patch("backend._host.shortcut_token", return_value=""), \
                mock.patch.object(store, "add_connected_repo") as add:
            res = await self._call("https://app.shortcut.com/acme")
        self.assertEqual(res.status, 502)
        self.assertIn("SHORTCUT_API_TOKEN", res.text)
        add.assert_not_called()
