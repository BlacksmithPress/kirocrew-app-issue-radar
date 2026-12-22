"""An offline Shortcut API for the ``test_shortcut*`` suites.

Replaces ``shortcut_transport._open`` -- the one network seam -- and serves the
hand-written payloads in ``tests/fixtures/shortcut``. Every request is recorded
(method, path, query, headers, JSON body) so a test can assert what was sent.
No test using this reaches the network.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "shortcut"
TOKEN = "fake-shortcut-token-0123456789"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status: int, body: object = None, headers: dict | None = None):
        self.status = status
        self.body = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = headers or {}


class FakeShortcut:
    """A router over the fixtures. ``overrides[(METHOD, path)]`` wins."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.overrides: dict[tuple[str, str], object] = {}
        self.stories = {101: load("story_101.json")}
        self.states = {
            s["id"]: s for w in load("workflows.json") for s in w["states"]
        }
        self.next_comment_id = 9100

    # The seam: same contract as shortcut_transport._open.
    def __call__(self, request, timeout):
        parsed = urlparse(request.full_url)
        path = parsed.path.removeprefix("/api/v3")
        body = json.loads(request.data) if request.data else None
        self.calls.append(
            {
                "method": request.get_method(),
                "host": parsed.hostname,
                "path": path,
                "query": {k: v[0] for k, v in parse_qs(parsed.query).items()},
                "headers": {k.lower(): v for k, v in request.header_items()},
                "body": body,
                "timeout": timeout,
            }
        )
        response = self._route(request.get_method(), path, self.calls[-1]["query"], body)
        if callable(response):
            response = response(self.calls[-1])
        if not isinstance(response, FakeResponse):
            response = FakeResponse(200, response)
        return response.status, response.body, response.headers

    def paths(self, method: str | None = None) -> list[str]:
        return [c["path"] for c in self.calls if method is None or c["method"] == method]

    def _route(self, method: str, path: str, query: dict, body):
        if (method, path) in self.overrides:
            return self.overrides[(method, path)]
        if method == "GET":
            if path == "/member":
                return load("member.json")
            if path == "/members":
                return load("members.json")
            if path in ("/workflows", "/groups", "/labels"):
                return load(path.strip("/") + ".json")
            if path == "/search/stories":
                if query.get("next"):
                    return load("search_page2.json")
                return load("search_page1.json")
            if path.startswith("/stories/"):
                number = int(path.rsplit("/", 1)[1])
                if number in self.stories:
                    return copy.deepcopy(self.stories[number])
                return FakeResponse(404, {"message": "Resource not found."})
        if method == "POST" and path == "/stories/search":
            return load("search_closed.json")["data"]
        if method == "PUT" and path == "/stories/bulk":
            return self._bulk(body)
        if method == "PUT" and path.startswith("/stories/"):
            number = int(path.rsplit("/", 1)[1])
            story = self.stories.get(number)
            if story is None:
                return FakeResponse(404, {"message": "Resource not found."})
            if "labels" in body:
                story["labels"] = [
                    {"id": 1000 + i, "name": row["name"], "color": "#D73A4A" if row["name"] == "bug" else None}
                    for i, row in enumerate(body["labels"])
                ]
            if "owner_ids" in body:
                story["owner_ids"] = list(body["owner_ids"])
            if "workflow_state_id" in body:
                story["workflow_state_id"] = body["workflow_state_id"]
                story["completed"] = self.states[body["workflow_state_id"]]["type"] == "done"
            return copy.deepcopy(story)
        if method == "POST" and path.endswith("/comments"):
            self.next_comment_id += 1
            return {
                "id": self.next_comment_id,
                "text": body.get("text"),
                "parent_id": body.get("parent_id"),
                "created_at": "2026-12-04T12:00:00Z",
                "app_url": f"https://app.shortcut.com/acme/story/101#activity-{self.next_comment_id}",
            }
        if method == "POST" and path == "/labels":
            return {"id": 77, "archived": False, **body}
        return FakeResponse(404, {"message": f"fake has no {method} {path}"})


    def _bulk(self, body):
        """``PUT /stories/bulk``: apply label and owner deltas, like Shortcut."""
        out = []
        for number in body["story_ids"]:
            story = self.stories.get(number)
            if story is None:
                return FakeResponse(404, {"message": "Resource not found."})
            names = [row["name"] for row in story.get("labels") or []]
            names += [row["name"] for row in body.get("labels_add", []) if row["name"] not in names]
            gone = {row["name"] for row in body.get("labels_remove", [])}
            story["labels"] = [
                {"id": 1000 + i, "name": n, "color": "#D73A4A" if n == "bug" else None}
                for i, n in enumerate(n for n in names if n not in gone)
            ]
            owners = [i for i in story.get("owner_ids") or [] if i not in body.get("owner_ids_remove", [])]
            owners += [i for i in body.get("owner_ids_add", []) if i not in owners]
            story["owner_ids"] = owners
            out.append(copy.deepcopy(story))
        return out


def install(monkeypatch) -> FakeShortcut:
    """Serve the fixtures through the transport seam, with a fake token."""
    from backend import shortcut_transport

    shortcut = FakeShortcut()
    monkeypatch.setattr(shortcut_transport, "_open", shortcut)
    monkeypatch.setattr(shortcut_transport, "stored_credentials", lambda: (TOKEN, "acme"))
    monkeypatch.setattr(shortcut_transport.time, "sleep", lambda _s: None)
    return shortcut
