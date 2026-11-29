"""A `Client` adds its own headers to each request."""

from __future__ import annotations

from contextlib import AsyncExitStack

import aiohttp
import pytest
from aiohttp import web
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Registry
from aiohttp_tiny_mcp.auth import Authorization, Principal, StaticVerifier
from aiohttp_tiny_mcp.client.oauth import OAuth
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.testing import serving

pytestmark = pytest.mark.timeout(10)

ENDPOINT = "https://mcp.example.com/mcp"
TOKENS = {"work-token": Principal(subject="work"), "home-token": Principal(subject="home")}
# The revisions that the HTTP client speaks over Streamable HTTP.
VERSIONS = [
    adapter.version for adapter in AdapterSet.default().adapters if adapter.version != "2024-11-05"
]


class Nothing(BaseModel):
    pass


def registry() -> Registry:
    built = Registry(
        "notes", "1", auth=Authorization(verifier=StaticVerifier(TOKENS), resource=ENDPOINT)
    )

    @built.tool
    async def whoami(args: Nothing, principal: Principal) -> str:
        """Name the account of the caller."""
        return principal.subject

    return built


def recording(seen: list[dict[str, str]]):
    """An aiohttp middleware that records the headers of each request."""

    @web.middleware
    async def middleware(request: web.Request, handler):
        seen.append(dict(request.headers))
        return await handler(request)

    return middleware


async def whoami(client: Client) -> str:
    result = await client.call_tool("whoami", {})
    return result.content[0].text


@pytest.mark.parametrize("version", VERSIONS)
async def test_clients_with_different_credentials_share_one_session(version: str):
    async with AsyncExitStack() as stack:
        url = await stack.enter_async_context(serving(registry()))
        http_session = await stack.enter_async_context(aiohttp.ClientSession())
        clients = {}
        for label in ("work", "home"):
            headers = {"Authorization": f"Bearer {label}-token"}
            client = Client(url, version, session=http_session, headers=headers)
            clients[label] = await stack.enter_async_context(client)
            await clients[label].initialize()

        assert {label: await whoami(client) for label, client in clients.items()} == {
            "work": "work",
            "home": "home",
        }
        assert not http_session.closed


async def test_every_request_of_a_client_carries_its_headers():
    seen: list[dict[str, str]] = []
    async with serving(registry(), middlewares=[recording(seen)]) as url:
        headers = {"Authorization": "Bearer work-token", "X-Trace": "abc"}
        async with Client(url, "2025-11-25", headers=headers) as client:
            await client.initialize()
            await whoami(client)

    # The handshake, its notification and the call.
    assert len(seen) == 3
    assert all(request["X-Trace"] == "abc" for request in seen)


async def test_the_headers_of_the_session_still_apply():
    async with serving(registry()) as url:
        session_headers = {"Authorization": "Bearer work-token"}
        async with aiohttp.ClientSession(headers=session_headers) as http_session:
            async with Client(url, "2026-07-28", session=http_session) as client:
                await client.initialize()
                assert await whoami(client) == "work"


async def test_the_headers_of_the_client_take_precedence_over_the_session():
    async with serving(registry()) as url:
        session_headers = {"Authorization": "Bearer work-token"}
        async with aiohttp.ClientSession(headers=session_headers) as http_session:
            headers = {"authorization": "Bearer home-token"}
            async with Client(url, "2026-07-28", session=http_session, headers=headers) as client:
                await client.initialize()
                assert await whoami(client) == "home"


async def test_the_protocol_headers_take_precedence_over_the_client():
    seen: list[dict[str, str]] = []
    async with serving(registry(), middlewares=[recording(seen)]) as url:
        headers = {
            "Authorization": "Bearer work-token",
            "content-type": "text/plain",
            "MCP-Protocol-Version": "1999-01-01",
        }
        async with Client(url, "2026-07-28", headers=headers) as client:
            await client.initialize()
            assert await whoami(client) == "work"

    assert all(request["Content-Type"] == "application/json" for request in seen)
    assert all(request["MCP-Protocol-Version"] == "2026-07-28" for request in seen)


async def test_a_change_of_the_given_mapping_does_not_change_the_client():
    headers = {"Authorization": "Bearer work-token"}
    client = Client("http://127.0.0.1/mcp", "2026-07-28", headers=headers)
    headers["Authorization"] = "Bearer home-token"

    assert client.request_headers["Authorization"] == "Bearer work-token"
    with pytest.raises(TypeError):
        client.request_headers["Authorization"] = "Bearer home-token"  # type: ignore[index]


@pytest.mark.parametrize("name", ["Authorization", "authorization"])
async def test_oauth_cannot_be_combined_with_an_authorization_header(name: str):
    async with OAuth(ENDPOINT, redirect_uri="http://127.0.0.1/callback") as oauth:
        with pytest.raises(ValueError, match="OAuth cannot be combined"):
            Client(ENDPOINT, "2026-07-28", auth=oauth, headers={name: "Bearer work-token"})


async def test_oauth_can_be_combined_with_other_headers():
    async with OAuth(ENDPOINT, redirect_uri="http://127.0.0.1/callback") as oauth:
        client = Client(ENDPOINT, "2026-07-28", auth=oauth, headers={"X-Trace": "abc"})

    assert client.request_headers["X-Trace"] == "abc"
