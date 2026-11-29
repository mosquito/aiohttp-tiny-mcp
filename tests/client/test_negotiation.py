"""A client that selected no revision negotiates one with the server."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Registry, StdioClient, TransportError
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.protocol.v2024_11_05 import Adapter2024_11_05
from aiohttp_tiny_mcp.protocol.v2025_03_26 import Adapter2025_03_26
from aiohttp_tiny_mcp.protocol.v2025_06_18 import Adapter2025_06_18
from aiohttp_tiny_mcp.protocol.v2025_11_25 import Adapter2025_11_25
from aiohttp_tiny_mcp.protocol.v2026_07_28 import Adapter2026_07_28
from aiohttp_tiny_mcp.server.stdio import serve_stdio
from aiohttp_tiny_mcp.testing import Pipe, connect, serving

pytestmark = pytest.mark.timeout(15)

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
STDIO_SCRIPT = str(Path(__file__).parent / "stdio_server_script.py")
SDK_STDIO_SCRIPT = str(Path(__file__).parent / "mcp_sdk_stdio_server_script.py")


class Nothing(BaseModel):
    pass


def registry() -> Registry:
    built = Registry("negotiation", "1")

    @built.tool
    async def work(args: Nothing) -> str:
        return "done"

    return built


def modern_only() -> AdapterSet:
    return AdapterSet([Adapter2026_07_28()])


def handshake_only() -> AdapterSet:
    return AdapterSet([Adapter2025_11_25(), Adapter2025_06_18()])


def recording(methods: list[str]):
    """An aiohttp middleware that records the method of each MCP request."""

    @web.middleware
    async def middleware(request: web.Request, handler):
        if request.method == "POST":
            methods.append(json.loads(await request.read()).get("method"))
        return await handler(request)

    return middleware


@asynccontextmanager
async def scripted(
    answer: Callable[[dict[str, Any], web.Request], web.StreamResponse],
) -> AsyncIterator[tuple[str, list[str]]]:
    """A server that answers each request from `answer` and records the methods."""
    methods: list[str] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        methods.append(body["method"])
        if "id" not in body:
            return web.Response(status=202)
        return answer(body, request)

    server = TestServer(web.Application())
    server.app.router.add_post("/mcp", handler)
    await server.start_server()
    try:
        yield str(server.make_url("/mcp")), methods
    finally:
        await server.close()


def result(body: dict[str, Any], value: dict[str, Any], **kwargs: Any) -> web.Response:
    return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": value}, **kwargs)


def error(
    body: dict[str, Any], code: int, data: Any = None, *, status: int = 400, **kwargs: Any
) -> web.Response:
    failure = {"code": code, "message": "refused", "data": data}
    return web.json_response(
        {"jsonrpc": "2.0", "id": body["id"], "error": failure}, status=status, **kwargs
    )


DISCOVERED = {"supportedVersions": [MODERN], "capabilities": {}, "serverInfo": {"name": "s"}}
INITIALIZED = {"protocolVersion": LEGACY, "capabilities": {}, "serverInfo": {"name": "s"}}


def test_an_adapter_set_separates_the_two_kinds_of_revision():
    adapters = AdapterSet.default()
    assert [adapter.version for adapter in adapters.modern] == [MODERN]
    assert [adapter.version for adapter in adapters.handshake] == [
        "2025-11-25",
        "2025-06-18",
        "2025-03-26",
        "2024-11-05",
    ]


# --- the local server over HTTP ---------------------------------------------------------


async def test_a_modern_only_server_is_reached_in_one_request():
    methods: list[str] = []
    async with serving(registry(), adapters=modern_only(), middlewares=[recording(methods)]) as url:
        async with Client(url) as client:
            assert client.negotiated is None
            await client.initialize()
            assert methods == ["server/discover"]
            result = await client.call_tool("work", {})

    assert client.negotiated == MODERN
    assert client.adapter.version == MODERN
    assert result.content[0].text == "done"


async def test_a_handshake_only_server_gets_the_handshake_after_one_refused_probe():
    methods: list[str] = []
    async with serving(
        registry(), adapters=handshake_only(), middlewares=[recording(methods)]
    ) as url:
        async with Client(url) as client:
            await client.initialize()
            assert methods == ["server/discover", "initialize", "notifications/initialized"]
            result = await client.call_tool("work", {})

    assert client.negotiated == LEGACY
    assert result.content[0].text == "done"


async def test_a_server_of_both_kinds_is_reached_in_one_request():
    methods: list[str] = []
    async with serving(registry(), middlewares=[recording(methods)]) as url:
        async with Client(url) as client:
            await client.initialize()

    assert methods == ["server/discover"]
    assert client.negotiated == MODERN


async def test_a_second_initialize_does_not_probe_again():
    methods: list[str] = []
    async with serving(
        registry(), adapters=handshake_only(), middlewares=[recording(methods)]
    ) as url:
        async with Client(url) as client:
            await client.initialize()
            del methods[:]
            await client.initialize()

    assert methods == ["initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY


async def test_an_explicit_adapter_skips_the_probe():
    methods: list[str] = []
    async with serving(
        registry(), adapters=handshake_only(), middlewares=[recording(methods)]
    ) as url:
        async with Client(url, LEGACY) as named:
            await named.initialize()
        assert methods == ["initialize", "notifications/initialized"]
        assert named.negotiated == LEGACY
        assert named.adapters is None

        # An explicit revision that the server does not serve fails as before.
        async with Client(url, AdapterSet.default().by_version[MODERN]) as explicit:
            with pytest.raises(ClientError) as raised:
                await explicit.initialize()
    assert raised.value.data["supported"] == ["2025-11-25", "2025-06-18"]


async def test_a_set_narrows_the_negotiation():
    methods: list[str] = []
    async with serving(registry(), middlewares=[recording(methods)]) as url:
        # The set has no revision without a handshake, thus the client sends no probe.
        async with Client(url, handshake_only()) as client:
            await client.initialize()
    assert methods == ["initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY

    async with serving(registry(), adapters=handshake_only()) as url:
        # The set has no handshake revision, thus the client cannot fall back.
        async with Client(url, modern_only()) as client:
            with pytest.raises(ClientError):
                await client.initialize()
    assert client.negotiated is None


OLDER = {
    "2025-06-18": Adapter2025_06_18,
    "2025-03-26": Adapter2025_03_26,
    "2024-11-05": Adapter2024_11_05,
}


@pytest.mark.parametrize("version", OLDER)
async def test_a_server_with_one_older_revision_is_reached_over_http(version: str):
    offered: list[str] = []

    @web.middleware
    async def middleware(request: web.Request, handler):
        body = json.loads(await request.read())
        if body.get("method") == "initialize":
            offered.append(body["params"]["protocolVersion"])
        return await handler(request)

    adapters = AdapterSet([OLDER[version]()])
    async with serving(registry(), adapters=adapters, middlewares=[middleware]) as url:
        async with Client(url) as client:
            described = await client.initialize()
            result = await client.call_tool("work", {})

    # The refusal of the probe names the revision, thus one handshake is enough.
    assert offered == [version]
    assert described["protocolVersion"] == version
    assert client.negotiated == version
    assert result.content[0].text == "done"


@pytest.mark.parametrize("version", OLDER)
async def test_a_server_with_one_older_revision_is_reached_over_stdio(version: str):
    async with over_pipes(AdapterSet([OLDER[version]()])) as client:
        described = await client.initialize()
        result = await client.call_tool("work", {})

    assert described["protocolVersion"] == version
    assert client.negotiated == version
    assert result.content[0].text == "done"


# --- scripted servers --------------------------------------------------------------------


async def test_a_server_with_no_shared_revision_is_an_error_and_not_a_downgrade():
    def answer(body, request):
        return error(body, -32022, {"supported": ["2027-01-01"], "requested": MODERN})

    async with scripted(answer) as (url, methods):
        async with Client(url) as client:
            with pytest.raises(ClientError) as raised:
                await client.initialize()

    assert raised.value.code == -32022
    assert methods == ["server/discover"]


async def test_a_refusal_that_names_a_shared_revision_gets_one_more_probe():
    def answer(body, request):
        if len(seen) == 1:
            return error(body, -32022, {"supported": [MODERN], "requested": MODERN})
        return result(body, DISCOVERED)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "server/discover"]
    assert client.negotiated == MODERN


async def test_a_handshake_refused_with_a_shared_revision_gets_one_more_probe():
    def answer(body, request):
        if body["method"] == "initialize":
            return error(body, -32022, {"supported": [MODERN], "requested": LEGACY})
        if seen.count("server/discover") == 1:
            return error(body, -32601)
        return result(body, DISCOVERED)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "server/discover"]
    assert client.negotiated == MODERN


async def test_a_probe_answer_that_lists_only_handshake_revisions_gets_the_handshake():
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return result(body, {**DISCOVERED, "supportedVersions": [LEGACY]})

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY


async def test_a_4xx_reply_without_json_gets_the_handshake(caplog):
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return web.Response(status=405, text="secret-token-in-the-body")

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY
    # The log names the status, because a wrong address gives the same reply.
    assert "HTTP 405" in caplog.text
    # The body can hold a credential, thus the log does not quote it.
    assert "secret-token" not in caplog.text


async def test_a_4xx_json_reply_that_is_not_json_rpc_gets_the_handshake(caplog):
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return web.json_response({"detail": "secret-token-in-the-body"}, status=405)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY
    assert "HTTP 405" in caplog.text
    assert "secret-token" not in caplog.text


async def test_a_json_rpc_refusal_is_logged_by_its_code_only(caplog):
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        failure = {"code": -32601, "message": "secret-token-in-the-message"}
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "error": failure})

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert "JSON-RPC error -32601" in caplog.text
    assert "secret-token" not in caplog.text


async def test_a_5xx_json_reply_that_is_not_json_rpc_keeps_its_status():
    def answer(body, request):
        return web.json_response({"detail": "Bad Gateway"}, status=502)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            with pytest.raises(TransportError) as raised:
                await client.initialize()

    assert raised.value.data == {"status": 502}
    assert seen == ["server/discover"]


async def test_a_4xx_json_reply_with_an_error_that_has_no_code_gets_the_handshake():
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return web.json_response({"error": {"message": "Method Not Allowed"}}, status=405)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY


async def test_a_5xx_json_reply_with_a_text_error_code_propagates(caplog):
    def answer(body, request):
        failure = {"code": "secret-token-in-the-code", "message": "Bad Gateway"}
        return web.json_response({"error": failure}, status=502)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            with pytest.raises(TransportError) as raised:
                await client.initialize()

    assert raised.value.data == {"status": 502}
    assert seen == ["server/discover"]
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize("answered", [None, [], "text", 7])
async def test_a_probe_result_that_is_not_an_object_gets_the_handshake(answered):
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return result(body, answered)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY


async def test_a_supported_list_of_another_error_is_not_a_list_of_revisions():
    offered: list[str] = []

    def answer(body, request):
        if body["method"] == "initialize":
            offered.append(body["params"]["protocolVersion"])
            return result(body, INITIALIZED)
        # This refusal is not about the revision. Its list names methods.
        return error(body, -32601, {"supported": ["initialize", "tools/list"]}, status=200)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert offered == [LEGACY]
    assert client.negotiated == LEGACY


async def test_a_method_list_with_a_requested_field_is_not_a_list_of_revisions():
    offered: list[str] = []

    def answer(body, request):
        if body["method"] == "initialize":
            offered.append(body["params"]["protocolVersion"])
            return result(body, INITIALIZED)
        refused = {"supported": ["initialize"], "requested": "server/discover"}
        return error(body, -32601, refused, status=200)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert offered == [LEGACY]
    assert client.negotiated == LEGACY


@pytest.mark.parametrize(
    ("code", "requested"),
    [
        # The code is not the code of an older refusal of a revision.
        (-32602, MODERN),
        # The refusal is about a revision that the client did not offer.
        (-32600, "2099-01-01"),
    ],
)
async def test_an_older_refusal_needs_its_code_and_the_offered_revision(code: int, requested: str):
    offered: list[str] = []

    def answer(body, request):
        if body["method"] == "initialize":
            offered.append(body["params"]["protocolVersion"])
            return result(body, INITIALIZED)
        return error(body, code, {"supported": ["2027-01-01"], "requested": requested})

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert offered == [LEGACY]


@pytest.mark.parametrize(
    "reply",
    [
        {"error": {"code": 502, "message": "Bad Gateway"}},
        {"id": None, "error": {"code": 502, "message": "Bad Gateway"}},
        {"jsonrpc": "2.0", "error": {"code": 502, "message": "Bad Gateway"}},
        {"jsonrpc": "1.0", "id": 1, "result": {}},
    ],
)
async def test_a_5xx_json_reply_without_the_json_rpc_envelope_propagates(reply):
    def answer(body, request):
        return web.json_response(reply, status=502)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            with pytest.raises(TransportError) as raised:
                await client.initialize()

    assert raised.value.data == {"status": 502}
    assert seen == ["server/discover"]


async def test_a_refusal_with_a_null_id_is_a_json_rpc_error():
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        failure = {"code": -32600, "message": "refused"}
        return web.json_response({"jsonrpc": "2.0", "id": None, "error": failure}, status=502)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]


async def test_a_reply_with_a_malformed_error_is_a_transport_error_over_stdio():
    to_server, to_client = Pipe(), Pipe()
    client = StdioClient(to_client.reader, to_server, LEGACY)
    to_client.write(b'{"jsonrpc": "2.0", "id": 1, "error": {"message": "no code"}}\n')

    with pytest.raises(TransportError, match="malformed"):
        await client.initialize()


async def test_a_5xx_reply_propagates_and_is_not_a_downgrade():
    def answer(body, request):
        return web.Response(status=502, text="Bad Gateway")

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            with pytest.raises(TransportError) as raised:
                await client.initialize()

    assert raised.value.data == {"status": 502}
    assert seen == ["server/discover"]
    assert client.negotiated is None


async def test_a_connection_error_propagates_and_is_not_a_downgrade():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]

    async with Client(f"http://127.0.0.1:{port}/mcp") as client:
        with pytest.raises(aiohttp.ClientConnectionError):
            await client.initialize()
    assert client.negotiated is None


async def test_the_session_of_the_probe_does_not_go_to_the_handshake():
    sessions: dict[str, str | None] = {}

    def answer(body, request):
        sessions.setdefault(body["method"], request.headers.get("Mcp-Session-Id"))
        if body["method"] == "initialize":
            return result(body, INITIALIZED, headers={"Mcp-Session-Id": "handshake"})
        return error(body, -32601, headers={"Mcp-Session-Id": "probe"})

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()
            assert client.session_id == "handshake"

    assert sessions == {"server/discover": None, "initialize": None}


async def test_the_session_of_a_refused_probe_does_not_go_to_the_next_probe():
    sessions: list[str | None] = []

    def answer(body, request):
        sessions.append(request.headers.get("Mcp-Session-Id"))
        if len(sessions) == 1:
            data = {"supported": [MODERN], "requested": MODERN}
            return error(body, -32022, data, headers={"Mcp-Session-Id": "refused"})
        return result(body, DISCOVERED)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "server/discover"]
    assert sessions == [None, None]


async def test_the_session_of_a_refused_handshake_does_not_go_to_the_next_probe():
    sessions: list[str | None] = []

    def answer(body, request):
        sessions.append(request.headers.get("Mcp-Session-Id"))
        if body["method"] == "initialize":
            data = {"supported": [MODERN], "requested": LEGACY}
            return error(body, -32022, data, headers={"Mcp-Session-Id": "refused"})
        if seen.count("server/discover") == 1:
            return error(body, -32601)
        return result(body, DISCOVERED)

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "server/discover"]
    assert sessions == [None, None, None]


async def test_a_handshake_refusal_that_names_an_older_revision_gets_that_revision():
    offered: list[str] = []

    def answer(body, request):
        if body["method"] == "initialize":
            offered.append(body["params"]["protocolVersion"])
            if offered[-1] != "2025-03-26":
                refused = {"supported": ["2025-03-26"], "requested": offered[-1]}
                return error(body, -32600, refused)
            return result(body, {**INITIALIZED, "protocolVersion": "2025-03-26"})
        # The probe refusal names no revision.
        return web.Response(status=405, text="Method Not Allowed")

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert offered == [LEGACY, "2025-03-26"]
    assert client.negotiated == "2025-03-26"


@pytest.mark.parametrize("listed", [[{}], [None, 7], "2026-07-28", None])
async def test_a_probe_answer_with_a_malformed_revision_list_gets_the_handshake(listed):
    def answer(body, request):
        if body["method"] == "initialize":
            return result(body, INITIALIZED)
        return result(body, {**DISCOVERED, "supportedVersions": listed})

    async with scripted(answer) as (url, seen):
        async with Client(url) as client:
            await client.initialize()

    assert seen == ["server/discover", "initialize", "notifications/initialized"]
    assert client.negotiated == LEGACY


async def test_a_probe_answer_with_no_shared_revision_is_an_error_and_not_a_success():
    def answer(body, request):
        return result(body, {**DISCOVERED, "supportedVersions": [LEGACY]})

    async with scripted(answer) as (url, seen):
        async with Client(url, modern_only()) as client:
            with pytest.raises(ClientError) as raised:
                await client.initialize()

    assert raised.value.code == -32022
    assert raised.value.data == {"supported": [LEGACY], "requested": MODERN}
    assert client.negotiated is None


# --- stdio ------------------------------------------------------------------------------


@asynccontextmanager
async def over_pipes(adapters: AdapterSet | None) -> AsyncIterator[StdioClient]:
    """A negotiating client and a server with `adapters`, joined in memory."""
    to_server, to_client = Pipe(), Pipe()

    def send(payload) -> None:
        to_client.write((json.dumps(payload) + "\n").encode())

    served = asyncio.ensure_future(
        serve_stdio(registry(), to_server.reader, send, adapters=adapters)
    )
    try:
        yield StdioClient(to_client.reader, to_server)
    finally:
        to_server.close()
        served.cancel()
        await asyncio.gather(served, return_exceptions=True)


@pytest.mark.parametrize(
    ("adapters", "expected"),
    [(modern_only, MODERN), (handshake_only, LEGACY), (AdapterSet.default, MODERN)],
    ids=["modern-only", "handshake-only", "both"],
)
async def test_stdio_negotiates_with_each_kind_of_server(adapters, expected: str):
    async with over_pipes(adapters()) as client:
        await client.initialize()
        result = await client.call_tool("work", {})

    assert client.negotiated == expected
    assert result.content[0].text == "done"


async def test_the_testing_helper_can_request_negotiation():
    async with connect(registry(), adapter=AdapterSet.default()) as client:
        assert client.negotiated == MODERN


async def test_a_spawned_server_is_negotiated_without_an_adapter():
    async with StdioClient.spawn(sys.executable, STDIO_SCRIPT) as client:
        await client.initialize()
        tools = await client.list_tools()

    assert client.negotiated == MODERN
    assert tools


# --- the official SDK -------------------------------------------------------------------


async def test_the_sdk_http_server_is_negotiated(mcp_sdk_server_url):
    async with Client(mcp_sdk_server_url) as client:
        await client.initialize()
        result = await client.call_tool("add", {"a": 2, "b": 3})

    assert client.negotiated == MODERN
    assert result.structured_content == {"result": 5}


async def test_the_sdk_stdio_server_is_negotiated():
    async with StdioClient.spawn(sys.executable, SDK_STDIO_SCRIPT) as client:
        await client.initialize()
        result = await client.call_tool("add", {"a": 2, "b": 3})

    assert client.negotiated == MODERN
    assert result.structured_content == {"result": 5}
