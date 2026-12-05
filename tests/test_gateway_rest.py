"""This app's own calls to the gateway's REST API (``backend/gateway_rest.py``).

Driven against the gateway's REAL handlers (``GET /api/usage/turns``,
``POST /api/notifications/push`` is covered with the CI watch) on a loopback test
server, behind a stand-in for the token middleware that admits only the app's own
token as the port's session cookie. Covered: the token travels only to a loopback
``http`` origin, the usage read answers only the rows stamped with this app, and
every answer that is not what the caller expected is a refusal, never a guess.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from kiro_crew.config.paths import data_home
from kiro_crew.dashboard.handlers import telemetry

from backend import _host, gateway_rest
from harness import make_ctx

_TOKEN = "app-token-for-issue-radar"


def _token_auth(app_name: str = "issue-radar"):
    @web.middleware
    async def middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.cookies.get(f"mc_token_{request.url.port}") != _TOKEN:
            return web.json_response({"error": "unauthorized"}, status=401)
        request["app"] = app_name
        return await handler(request)

    return middleware


async def _serve(*routes: tuple[str, str, Any]) -> TestServer:
    app = web.Application(middlewares=[_token_auth()])
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


def _bind(origin: str, token: str = _TOKEN) -> None:
    async def _app_token() -> str:
        return token

    _host.bind(make_ctx(app_token=_app_token, gateway_origin=lambda: origin))


def _plant_turns(rows: list[dict[str, Any]]) -> None:
    """Rows in today's per-turn usage shard, as the gateway's recorder writes them."""
    shard_dir = data_home() / "usage" / "tokens"
    shard_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    shard = shard_dir / f"{now.astimezone().strftime('%Y-%m-%d')}.jsonl"
    stamp = now.isoformat()
    shard.write_text(
        "\n".join(json.dumps({"_type": "tokens", "ts": stamp, **row}) for row in rows) + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "origin,ok",
    [
        ("http://127.0.0.1:5476", True),
        ("http://[::1]:5476", True),
        ("http://127.0.0.1:5476/", True),
        ("http://localhost:5476", False),
        ("https://127.0.0.1:5476", False),
        ("http://10.0.0.5:5476", False),
        ("http://127.0.0.1", False),
        ("http://user:pw@127.0.0.1:5476", False),
        ("http://127.0.0.1:5476/api", False),
        ("http://127.0.0.1:5476?x=1", False),
        ("", False),
        ("not a url", False),
    ],
)
def test_only_a_loopback_http_origin_with_a_port_is_called(origin, ok):
    assert (gateway_rest._loopback_origin(origin) is not None) is ok


@pytest.mark.parametrize(
    "answer,outcome",
    [
        (gateway_rest.GatewayAnswer(status=200, body={"ok": True}), gateway_rest.DELIVERED),
        (gateway_rest.GatewayAnswer(status=200, body={"ok": False}), gateway_rest.DEFERRED),
        (
            gateway_rest.GatewayAnswer(status=429, body={"code": "push_rate_limited"}),
            gateway_rest.DEFERRED,
        ),
        (gateway_rest.GatewayAnswer(status=401, body={}), gateway_rest.DEFERRED),
        (
            gateway_rest.GatewayAnswer(status=500, body={"code": "push_persistence_failed"}),
            gateway_rest.DEFERRED,
        ),
        (
            gateway_rest.GatewayAnswer(status=403, body={"code": "push_app_not_enabled"}),
            gateway_rest.DROPPED,
        ),
        (
            gateway_rest.GatewayAnswer(status=400, body={"code": "push_channel_not_declared"}),
            gateway_rest.DROPPED,
        ),
        (gateway_rest.GatewayAnswer(refused=gateway_rest.NO_TOKEN), gateway_rest.DROPPED),
        (gateway_rest.GatewayAnswer(refused=gateway_rest.NO_ORIGIN), gateway_rest.DROPPED),
        (gateway_rest.GatewayAnswer(refused=gateway_rest.TRANSPORT), gateway_rest.DEFERRED),
        (gateway_rest.GatewayAnswer(refused=gateway_rest.NOT_JSON), gateway_rest.DEFERRED),
    ],
)
def test_a_pushs_answer_decides_whether_it_is_retried(answer, outcome):
    assert gateway_rest.push_outcome(answer) == outcome


@pytest.mark.asyncio
async def test_the_usage_read_answers_only_this_apps_rows():
    _plant_turns(
        [
            {"slot": "issue-radar-crew-1", "app": "issue-radar", "credits": 2.5, "model": "m"},
            {"slot": "issue-radar-crew-1", "app": "other-app", "credits": 99.0},
            {"slot": "issue-radar-crew-1", "credits": 50.0},
            {"slot": "chat-elsewhere", "app": "issue-radar", "credits": 7.0},
        ]
    )
    server = await _serve(("GET", "/api/usage/turns", telemetry.api_usage_turns))
    try:
        _bind(f"http://127.0.0.1:{server.port}")
        with mock.patch.object(telemetry, "_app_is_enabled", return_value=True):
            answer = await gateway_rest.usage_turns("issue-radar-crew-1", days=90)
    finally:
        await server.close()
    assert answer.refused == ""
    assert answer.status == 200
    assert answer.body["slot"] == "issue-radar-crew-1"
    assert [t["credits"] for t in answer.body["turns"]] == [2.5]
    assert answer.body["turns"][0]["model"] == "m"


@pytest.mark.asyncio
async def test_a_disabled_app_is_answered_404():
    server = await _serve(("GET", "/api/usage/turns", telemetry.api_usage_turns))
    try:
        _bind(f"http://127.0.0.1:{server.port}")
        with mock.patch.object(telemetry, "_app_is_enabled", return_value=False):
            answer = await gateway_rest.usage_turns("issue-radar-crew-1", days=90)
    finally:
        await server.close()
    assert (answer.status, answer.code) == (404, "not_found")


@pytest.mark.asyncio
async def test_no_token_and_no_origin_send_nothing():
    _bind("http://127.0.0.1:5", token="")
    with mock.patch("aiohttp.ClientSession") as session:
        assert (await gateway_rest.usage_turns("s", days=1)).refused == gateway_rest.NO_TOKEN
        _bind("")
        assert (await gateway_rest.usage_turns("s", days=1)).refused == gateway_rest.NO_ORIGIN
        _bind("http://gateway.example:5476")
        assert (await gateway_rest.usage_turns("s", days=1)).refused == gateway_rest.NO_ORIGIN
    session.assert_not_called()


@pytest.mark.asyncio
async def test_an_unexpected_answer_is_refused_not_guessed():
    async def text(request):
        return web.Response(text="not json")

    async def array(request):
        return web.json_response([1, 2])

    async def huge(request):
        return web.Response(body=b"{" + b" " * (gateway_rest.MAX_BODY_BYTES + 10) + b"}")

    server = await _serve(("GET", "/text", text), ("GET", "/array", array), ("GET", "/huge", huge))
    try:
        _bind(f"http://127.0.0.1:{server.port}")
        for path in ("/text", "/array", "/huge"):
            answer = await gateway_rest._call("GET", path)
            assert answer.refused == gateway_rest.NOT_JSON, path
            assert answer.body is None
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_gateway_that_is_not_listening_is_a_transport_refusal():
    server = await _serve()
    port = server.port
    await server.close()
    _bind(f"http://127.0.0.1:{port}")
    answer = await gateway_rest.usage_turns("s", days=1)
    assert answer.refused == gateway_rest.TRANSPORT


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed():
    async def bounce(request):
        raise web.HTTPFound("http://127.0.0.1:1/elsewhere")

    server = await _serve(("GET", "/api/usage/turns", bounce))
    try:
        _bind(f"http://127.0.0.1:{server.port}")
        answer = await gateway_rest.usage_turns("s", days=1)
    finally:
        await server.close()
    # The redirect's own body is not a JSON object, so nothing is read from it.
    assert answer.refused == gateway_rest.NOT_JSON
