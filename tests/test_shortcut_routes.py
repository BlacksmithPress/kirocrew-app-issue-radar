"""Shortcut through the routes: crews refused, connect parses a Shortcut URL."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from harness import make_ctx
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

    async def test_connect_without_a_token_is_a_502_naming_the_connect_panel(self):
        with mock.patch("backend.shortcut_transport.stored_credentials", return_value=("", "")), \
                mock.patch.object(store, "add_connected_repo") as add:
            res = await self._call("https://app.shortcut.com/acme")
        self.assertEqual(res.status, 502)
        self.assertIn("Connect panel", res.text)
        add.assert_not_called()


class TestTheShortcutToken(unittest.IsolatedAsyncioTestCase):
    """The Connect panel stores the token; no route ever answers it."""

    def setUp(self):
        from backend import shortcut_transport
        from shortcut_fake import FakeShortcut

        self.shortcut = FakeShortcut()  # answers GET /member: workspace "acme"
        patcher = mock.patch.object(shortcut_transport, "_open", self.shortcut)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_put_stores_get_reports_delete_forgets(self):
        from backend import shortcut_transport

        put = await routes._handle_put_shortcut_token(
            _json_request("PUT", "shortcut/token", {"token": " tok-abc "})
        )
        self.assertEqual(put.status, 200, put.text)
        self.assertEqual(json.loads(put.text), {"configured": True})
        self.assertEqual(shortcut_transport.stored_credentials(), ("tok-abc", "acme"))
        got = await routes._handle_get_shortcut_token(_json_request("GET", "shortcut/token", {}))
        self.assertEqual(json.loads(got.text), {"configured": True})
        self.assertNotIn("tok-abc", got.text)
        gone = await routes._handle_delete_shortcut_token(
            _json_request("DELETE", "shortcut/token", {})
        )
        self.assertEqual(json.loads(gone.text), {"configured": False})
        self.assertEqual(shortcut_transport.shortcut_token(), "")

    async def test_a_bad_token_is_400_and_not_echoed(self):
        for body, code in (({}, "token_required"), ({"token": 5}, "token_required"),
                           ({"token": "a b"}, "token_invalid")):
            res = await routes._handle_put_shortcut_token(_json_request("PUT", "shortcut/token", body))
            self.assertEqual(res.status, 400)
            self.assertEqual(_payload(res)["code"], code)
            self.assertNotIn("a b", res.text)

    async def test_a_token_shortcut_refuses_is_400_and_not_stored(self):
        from backend import shortcut_transport
        from shortcut_fake import FakeResponse

        self.shortcut.overrides[("GET", "/member")] = FakeResponse(401, {"message": "Unauthorized"})
        res = await routes._handle_put_shortcut_token(
            _json_request("PUT", "shortcut/token", {"token": "tok-bad"})
        )
        self.assertEqual(res.status, 400)
        self.assertEqual(_payload(res)["code"], "token_rejected")
        self.assertNotIn("tok-bad", res.text)
        self.assertEqual(shortcut_transport.shortcut_token(), "")

    async def test_a_change_that_cannot_be_audited_is_refused(self):
        from backend import _host, shortcut_transport

        with mock.patch.object(_host, "audit_or_raise", side_effect=_host.AuditUnavailable("x")):
            res = await routes._handle_put_shortcut_token(
                _json_request("PUT", "shortcut/token", {"token": "tok-abc"})
            )
        self.assertEqual(res.status, 503)
        self.assertEqual(shortcut_transport.shortcut_token(), "")

    async def test_a_non_owner_is_refused(self):
        from backend import _host

        denied = web_denied()
        with mock.patch.object(_host, "require_owner_dashboard_request", return_value=denied):
            for handler in (routes._handle_get_shortcut_token, routes._handle_put_shortcut_token,
                            routes._handle_delete_shortcut_token):
                res = await handler(_json_request("PUT", "shortcut/token", {"token": "tok"}))
                self.assertIs(res, denied)

    async def test_a_change_asks_for_the_machines_owner_where_the_host_can(self):
        from backend import _host

        denied = web_denied()
        asked: list[dict] = []

        async def gate(_request, operation, **scope):
            asked.append({"op": operation, **scope})
            return denied

        change = {"op": "shortcut_token", "host_only": True}
        plain = {"op": "shortcut_token"}
        for level, expected in ((115, [plain, change, change]), (114, [plain, plain, plain])):
            asked.clear()
            with mock.patch.object(
                _host, "bound", return_value=make_ctx(require_owner=gate, sdk_level=level)
            ):
                for handler in (routes._handle_get_shortcut_token, routes._handle_put_shortcut_token,
                                routes._handle_delete_shortcut_token):
                    res = await handler(_json_request("PUT", "shortcut/token", {"token": "tok"}))
                    self.assertIs(res, denied)
            self.assertEqual(asked, expected, level)


def web_denied():
    from aiohttp import web

    return web.json_response({"error": "owner only"}, status=403)
