"""Shortcut TRANSPORT: the pinned host, the token header, errors, search paging.

Everything here sits on ``shortcut_transport._open``, the one network seam, which
``FakeShortcut`` replaces. No test reaches the network or reads a real secret.
"""

from __future__ import annotations

import os
import stat
import sys
import urllib.error
from pathlib import Path

import pytest

from backend import _host, shortcut_transport as transport
from backend.errors import (
    ProviderCliError,
    ProviderInvalidInputError,
    ProviderNotFoundError,
    ProviderPermissionError,
    ProviderSetupError,
)
from shortcut_fake import TOKEN, FakeResponse, FakeShortcut


@pytest.fixture
def fake(monkeypatch):
    shortcut = FakeShortcut()
    monkeypatch.setattr(transport, "_open", shortcut)
    monkeypatch.setattr(transport, "stored_credentials", lambda: (TOKEN, "acme"))
    monkeypatch.setattr(transport.time, "sleep", lambda _s: None)
    return shortcut


# ── token ─────────────────────────────────────────────────────────────────


def test_the_token_rides_only_in_the_shortcut_token_header(fake):
    transport.request("GET", "/member")
    call = fake.calls[0]
    assert call["headers"]["shortcut-token"] == TOKEN
    assert TOKEN not in str(call["query"])
    assert "authorization" not in call["headers"]


def test_a_missing_token_is_a_setup_error_before_any_request(monkeypatch, fake):
    monkeypatch.setattr(transport, "stored_credentials", lambda: ("", ""))
    with pytest.raises(ProviderSetupError) as exc:
        transport.request("GET", "/member")
    assert exc.value.reason == "not_authenticated"
    assert "Connect panel" in str(exc.value)
    assert fake.calls == []


@pytest.mark.parametrize("bad", ["has space", "tab\there", "née-ünicode", "line\nbreak"])
def test_a_malformed_token_is_refused_without_echoing_it(monkeypatch, fake, bad):
    monkeypatch.setattr(transport, "stored_credentials", lambda: (bad, "acme"))
    with pytest.raises(ProviderSetupError) as exc:
        transport.request("GET", "/member")
    assert bad not in str(exc.value)
    assert fake.calls == []


# ── the token file ────────────────────────────────────────────────────────


@pytest.fixture
def member_api(monkeypatch):
    """Shortcut answers ``GET /member`` (workspace ``acme``) for a token being saved."""
    shortcut = FakeShortcut()
    monkeypatch.setattr(transport, "_open", shortcut)
    return shortcut


def test_a_saved_token_is_read_back(member_api):
    assert transport.shortcut_token() == ""
    assert transport.save_token("  tok-123  ") == "acme"
    assert transport.shortcut_token() == "tok-123"
    assert transport.stored_credentials() == ("tok-123", "acme")
    assert transport.has_token()
    assert transport._token_path().parent.name == "secrets"  # app.json credentialMasks covers it
    assert member_api.calls[0]["headers"]["shortcut-token"] == "tok-123"


def test_a_saved_token_is_read_back_with_this_app_installed(member_api, _isolated_home):
    # An installed app.json declares secrets/ in credentialMasks, which the gateway's
    # read gate refuses even to this app: the app must read its own file itself.
    installed = _isolated_home / "apps" / "issue-radar"
    installed.mkdir(parents=True, exist_ok=True)
    (installed / "app.json").write_bytes((Path(__file__).resolve().parents[1] / "app.json").read_bytes())
    transport.save_token("tok-123")
    assert transport.stored_credentials() == ("tok-123", "acme")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_link_at_the_token_file_is_not_followed(member_api, tmp_path):
    transport.save_token("tok-123")
    path = transport._token_path()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("tok-evil\nacme\n")
    path.unlink()
    path.symlink_to(elsewhere)
    assert transport.stored_credentials() == ("", "")


def test_a_token_shortcut_refuses_is_not_saved(member_api):
    member_api.overrides[("GET", "/member")] = FakeResponse(401, {"message": "Unauthorized"})
    with pytest.raises(ProviderSetupError):
        transport.save_token("tok-bad")
    assert transport.shortcut_token() == ""


def test_a_token_whose_workspace_is_unnamed_is_not_saved(member_api):
    member_api.overrides[("GET", "/member")] = {"mention_name": "riley"}
    with pytest.raises(ProviderCliError, match="not saved"):
        transport.save_token("tok-123")
    assert transport.shortcut_token() == ""


def test_a_token_stored_without_its_workspace_asks_for_it_again(monkeypatch):
    monkeypatch.setattr(transport, "stored_credentials", lambda: (TOKEN, ""))
    with pytest.raises(ProviderSetupError, match="Connect panel"):
        transport.token_workspace()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="asserts POSIX file mode bits, which Windows does not carry",
)
def test_a_saved_token_is_owner_only_on_disk(member_api):
    transport.save_token("tok-123")
    path = transport._token_path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_a_saved_token_is_written_owner_only(monkeypatch, member_api):
    # Every platform: Windows carries no mode bits, so check the request itself.
    calls = []
    monkeypatch.setattr(_host, "atomic_write", lambda *a, **kw: calls.append((a, kw)))
    transport.save_token("tok-123")
    assert calls == [((transport._token_path(), "tok-123\nacme\n"), {"restrict_to_owner": True})]


def test_saving_again_replaces_and_clearing_forgets(member_api):
    transport.save_token("first")
    transport.save_token("second")
    assert transport.shortcut_token() == "second"
    transport.clear_token()
    transport.clear_token()  # absent is fine
    assert transport.shortcut_token() == ""


@pytest.mark.parametrize("bad", ["", "   ", "has space", "line\nbreak", "née", "x" * 600, 12])
def test_a_malformed_token_is_never_saved(bad, member_api):
    with pytest.raises(ProviderInvalidInputError) as exc:
        transport.save_token(bad)
    assert not isinstance(bad, str) or not bad.strip() or bad.strip() not in str(exc.value)
    assert transport.shortcut_token() == ""
    assert member_api.calls == []


def test_the_token_file_is_in_the_masked_directory():
    import json

    manifest = json.loads((Path(__file__).resolve().parents[1] / "app.json").read_text("utf-8"))
    assert f"{transport.TOKEN_DIR}/" in manifest["credentialMasks"]


def test_no_data_dir_reads_as_no_token(monkeypatch):
    monkeypatch.setattr(_host, "app_data_dir", lambda: (_ for _ in ()).throw(_host.HostCapabilityMissing("x")))
    assert transport.shortcut_token() == ""


# ── audit-or-deny, as a glab / az spawn ───────────────────────────────────


def test_every_request_is_audited_without_query_or_token(monkeypatch, fake):
    rows = []
    monkeypatch.setattr(_host, "audit_or_raise", lambda op, outcome, **kw: rows.append((op, outcome, kw)))
    monkeypatch.setattr(_host, "audit", lambda op, outcome, **kw: rows.append((op, outcome, kw)))
    transport.request("GET", "/search/stories", params={"query": "secret-words"})
    assert [(r[0], r[1]) for r in rows] == [("shortcut_api", "invoked"), ("shortcut_api", "ok")]
    assert rows[0][2]["resources"] == "GET /search/stories"
    assert TOKEN not in str(rows) and "secret-words" not in str(rows)


def test_a_request_whose_audit_row_fails_is_refused(monkeypatch, fake):
    def refuse(*_a, **_k):
        raise _host.AuditUnavailable("no audit")

    monkeypatch.setattr(_host, "audit_or_raise", refuse)
    with pytest.raises(ProviderCliError):
        transport.request("GET", "/member")
    assert fake.calls == []


# ── host pinning ──────────────────────────────────────────────────────────


def test_every_request_goes_to_the_pinned_api_host(fake):
    transport.request("GET", "/workflows")
    assert fake.calls[0]["host"] == "api.app.shortcut.com"


@pytest.mark.parametrize(
    "path", ["member", "//evil.example/x", "/stories/../admin", "/a//b", "https://evil.example/"]
)
def test_a_path_that_could_leave_the_api_root_is_refused(fake, path):
    with pytest.raises(ProviderCliError):
        transport.request("GET", path)
    assert fake.calls == []


def test_params_are_url_encoded_and_none_dropped(fake):
    transport.request("GET", "/labels", params={"slim": "true", "skip": None})
    assert fake.calls[0]["query"] == {"slim": "true"}


def test_a_json_body_is_sent_for_writes(fake):
    fake.overrides[("POST", "/labels")] = {"id": 1, "name": "x"}
    transport.request("POST", "/labels", body={"name": "x"})
    assert fake.calls[0]["body"] == {"name": "x"}
    assert fake.calls[0]["headers"]["content-type"] == "application/json"


def test_an_empty_success_body_is_none(fake):
    fake.overrides[("DELETE", "/labels/1")] = FakeResponse(204)
    assert transport.request("DELETE", "/labels/1") is None


def test_a_non_json_success_body_is_an_error(fake):
    fake.overrides[("GET", "/member")] = FakeResponse(200, b"<html>")
    with pytest.raises(ProviderCliError):
        transport.request("GET", "/member")


# ── error taxonomy ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, ProviderSetupError),
        (403, ProviderPermissionError),
        (404, ProviderNotFoundError),
        (400, ProviderInvalidInputError),
        (422, ProviderInvalidInputError),
        (500, ProviderCliError),
        (503, ProviderCliError),
    ],
)
def test_http_status_maps_to_the_shared_error_class(fake, status, error):
    fake.overrides[("GET", "/member")] = FakeResponse(status, {"message": "nope"})
    with pytest.raises(error) as exc:
        transport.request("GET", "/member")
    assert "nope" in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_a_401_tells_the_connect_dialog_to_set_up(fake):
    fake.overrides[("GET", "/member")] = FakeResponse(401, {})
    with pytest.raises(ProviderSetupError) as exc:
        transport.request("GET", "/member")
    assert exc.value.reason == "not_authenticated"


def test_one_429_is_retried_once(fake):
    answers = [FakeResponse(429, {}, {"Retry-After": "1"}), FakeResponse(200, {"ok": True})]
    fake.overrides[("GET", "/member")] = lambda _call: answers.pop(0)
    assert transport.request("GET", "/member") == {"ok": True}
    assert len(fake.calls) == 2


def test_two_429s_give_up_with_a_rate_limit_error(fake):
    fake.overrides[("GET", "/member")] = FakeResponse(429, {})
    with pytest.raises(ProviderCliError, match="rate limit"):
        transport.request("GET", "/member")
    assert len(fake.calls) == 2


@pytest.mark.parametrize(("header", "expected"), [("3", 3.0), ("999", 10.0), ("soon", 2.0)])
def test_retry_after_is_bounded(header, expected):
    assert transport._retry_after({"Retry-After": header}) == expected


def test_a_network_failure_is_a_provider_error(monkeypatch):
    def boom(request, timeout=0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(transport._OPENER, "open", boom)
    monkeypatch.setattr(transport, "stored_credentials", lambda: (TOKEN, "acme"))
    with pytest.raises(ProviderCliError, match="could not reach Shortcut"):
        transport.request("GET", "/member")


def test_error_text_is_clipped():
    assert len(transport._error_text(b'{"message": "' + b"x" * 1000 + b'"}')) == 300


def test_error_text_of_garbage_is_empty():
    assert transport._error_text(b"not json") == ""


# ── search paging ─────────────────────────────────────────────────────────


def test_search_follows_next_until_it_ends(fake):
    stories, truncated = transport.search_stories("!is:done")
    assert [s["id"] for s in stories] == [101, 102, 103, 104, 105]
    assert truncated is False
    assert len(fake.paths()) == 2


def test_the_next_link_only_contributes_its_query(fake):
    fake.overrides[("GET", "/search/stories")] = lambda call: (
        {"data": [{"id": 1}], "next": "https://evil.example/api/v3/x?next=tok2&query=q", "total": 2}
        if "next" not in call["query"]
        else {"data": [{"id": 2}], "next": None, "total": 2}
    )
    stories, _ = transport.search_stories("q")
    assert [s["id"] for s in stories] == [1, 2]
    assert all(c["host"] == "api.app.shortcut.com" and c["path"] == "/search/stories" for c in fake.calls)
    assert fake.calls[1]["query"]["next"] == "tok2"


def test_a_bare_next_token_keeps_the_original_query(fake):
    fake.overrides[("GET", "/search/stories")] = lambda call: (
        {"data": [{"id": 1}], "next": "tok2", "total": 2}
        if "next" not in call["query"]
        else {"data": [{"id": 2}], "next": None, "total": 2}
    )
    transport.search_stories("team:eng")
    assert fake.calls[1]["query"]["query"] == "team:eng"
    assert fake.calls[1]["query"]["next"] == "tok2"


def test_search_asks_for_slim_pages_of_the_maximum_size(fake):
    transport.search_stories("q")
    query = fake.calls[0]["query"]
    assert query["detail"] == "slim"
    assert query["page_size"] == "250"


def test_search_stops_at_the_limit_and_reports_truncation(fake):
    stories, truncated = transport.search_stories("q", limit=2)
    assert len(stories) == 2
    assert truncated is True
    assert fake.calls[0]["query"]["page_size"] == "2"


def test_search_stops_on_an_empty_page(fake):
    fake.overrides[("GET", "/search/stories")] = {"data": [], "next": "tok", "total": 9}
    stories, truncated = transport.search_stories("q")
    assert stories == []
    assert truncated is True
    assert len(fake.calls) == 1


def test_search_refuses_an_unexpected_shape(fake):
    fake.overrides[("GET", "/search/stories")] = [1, 2]
    with pytest.raises(ProviderCliError):
        transport.search_stories("q")


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        (None, None),
        ("", None),
        ("tok", {"next": "tok"}),
        ("/api/v3/search/stories?next=a&query=b", {"next": "a", "query": "b"}),
    ],
)
def test_next_params(link, expected):
    assert transport._next_params(link) == expected


# ── redirects: the REAL opener, against a local server ───────────────────


@pytest.fixture
def redirecting_server():
    """A 127.0.0.1 server whose /api/v3/* answers 302 -> /landed on itself.

    ``hits`` records every path served and the token header it carried, so a
    followed redirect would show up as a hit on /landed.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append((self.path, self.headers.get("Shortcut-Token")))
            if self.path.startswith("/landed"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
                return
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/landed")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, hits
    finally:
        server.shutdown()
        server.server_close()


def test_the_real_opener_does_not_follow_a_redirect(redirecting_server):
    server, hits = redirecting_server
    url = f"http://127.0.0.1:{server.server_port}/api/v3/member"
    req = transport.urllib.request.Request(url, headers={"Shortcut-Token": TOKEN})
    status, _body, headers = transport._open(req, 5)
    assert status == 302
    assert headers.get("Location", "").endswith("/landed")
    assert [path for path, _ in hits] == ["/api/v3/member"]


def test_a_redirect_is_a_provider_error_and_the_token_goes_nowhere(monkeypatch, redirecting_server):
    server, hits = redirecting_server
    monkeypatch.setattr(transport, "API_ROOT", f"http://127.0.0.1:{server.server_port}/api/v3")
    monkeypatch.setattr(transport, "stored_credentials", lambda: (TOKEN, "acme"))
    with pytest.raises(ProviderCliError, match="redirected"):
        transport.request("GET", "/member")
    assert hits == [("/api/v3/member", TOKEN)]


def test_the_no_redirect_handler_refuses_every_code():
    handler = transport._NoRedirect()
    req = transport.urllib.request.Request("https://api.app.shortcut.com/api/v3/member")
    for code in (301, 302, 303, 307, 308):
        assert handler.redirect_request(req, None, code, "", {}, "https://evil.example/x") is None


# ── one token read per client call ───────────────────────────────────────


def test_one_client_call_reads_the_token_once(monkeypatch, fake):
    from backend import shortcut_client

    reads = []
    monkeypatch.setattr(transport, "stored_credentials", lambda: reads.append(1) or (TOKEN, "acme"))
    shortcut_client.list_open_issues("acme", "all")
    assert len(fake.calls) >= 3  # members, workflows, search pages
    assert len(reads) == 1


def test_separate_client_calls_read_the_token_again(monkeypatch, fake):
    from backend import shortcut_client

    reads = []
    monkeypatch.setattr(transport, "stored_credentials", lambda: reads.append(1) or (TOKEN, "acme"))
    shortcut_client.list_repo_labels("acme", "all")
    shortcut_client.list_repo_labels("acme", "all")
    assert len(reads) == 2
    assert transport._CALL_TOKEN.get() is None


def test_a_call_that_fails_validation_never_reads_the_token(monkeypatch, fake):
    from backend import shortcut_client

    reads = []
    monkeypatch.setattr(transport, "stored_credentials", lambda: reads.append(1) or (TOKEN, "acme"))
    with pytest.raises(Exception):
        shortcut_client.list_open_issues("../x", "all")
    assert reads == []
