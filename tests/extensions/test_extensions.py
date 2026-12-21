from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import BaseModel, ConfigDict

from aiohttp_tiny_mcp import (
    ClientError,
    Endpoint,
    Exchange,
    Extension,
    NeedInput,
    Registry,
    elicit,
)
from aiohttp_tiny_mcp.protocol.models import CacheableResult
from aiohttp_tiny_mcp.testing import connect, over_http


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


class Nothing(BaseModel):
    pass


class Result(CacheableResult):
    doubled: int


@pytest.mark.parametrize("transport", [connect, over_http])
async def test_extension_methods_use_metadata_validation_and_dependencies(transport):
    registry = Registry("extensions", "1")
    released = []

    async def provide(ex):
        try:
            yield "dependency"
        finally:
            released.append(True)

    registry.provide(str, provide)
    extension = Extension("example.org/arithmetic", capabilities={"feature": True})

    @extension.method("arithmetic/double")
    async def double(args: Input, ex: Exchange, dependency: str) -> Result:
        assert ex.client_info.name == "aiohttp-tiny-mcp-client"
        assert dependency == "dependency"
        return Result(doubled=args.value * 2)

    registry.extension(extension)
    async with transport(registry, adapter="2026-07-28") as client:
        discovery = await client.initialize()
        assert discovery["capabilities"]["extensions"] == {
            "example.org/arithmetic": {"feature": True}
        }
        assert "resources" not in discovery["capabilities"]
        result = await client.request_method("arithmetic/double", {"value": 7})
        assert result["doubled"] == 14
        assert result["resultType"] == "complete"
        assert result["ttlMs"] == 0
        assert result["cacheScope"] == "private"
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "extensions"
        assert released == [True]
        with pytest.raises(ClientError) as bad:
            await client.request_method("arithmetic/double", {"value": "bad"})
        assert bad.value.code == -32602
        with pytest.raises(ClientError) as unknown:
            await client.request_method("arithmetic/unknown")
        assert unknown.value.code == -32601


@pytest.mark.parametrize("transport", [connect, over_http])
@pytest.mark.parametrize("version", ["2025-03-26", "2026-07-28"])
async def test_inbound_notification(transport, version):
    registry = Registry("test", "1")
    extension = Extension("example.org/events")
    method = "notifications/events/ack"
    seen = []

    @extension.on_notification(method)
    async def acknowledge(args: Input, ex: Exchange):
        seen.append((args.value, ex.call.id))

    registry.extension(extension)
    extension.inbound.clear()
    async with transport(registry, adapter=version) as client:
        await client.notify(method, {"value": "invalid"})
        await client.notify(method, {"value": 7})
        with pytest.raises(ClientError) as error:
            await client.request_method(method, {"value": 8})
        assert error.value.code == -32601
        assert seen == [(7, None)]

    duplicate = Extension("example.org/other")
    duplicate.on_notification(method, acknowledge)
    with pytest.raises(ValueError, match="duplicate inbound"):
        registry.extension(duplicate)
    with pytest.raises(ValueError, match="protocol notification"):
        duplicate.on_notification("notifications/progress", acknowledge)


def test_registration_is_atomic_and_reserves_protocol_methods():
    registry = Registry("registration", "1")

    async def read(args: Nothing):
        return {}

    for name in ("tools/list", "initialize", "notifications/cancelled"):
        extension = Extension("example.org/conflict")
        extension.method(name, read)
        with pytest.raises(ValueError, match="protocol method"):
            registry.extension(extension)
        assert not registry.extensions
        assert not registry.resources_fixed

    first = Extension("example.org/first")
    first.method("custom/read", read)
    registry.extension(first)
    second = Extension("example.org/second")
    second.method("custom/read", read)
    with pytest.raises(ValueError, match="duplicate extension method"):
        registry.extension(second)
    with pytest.raises(ValueError, match="duplicate extension:"):
        registry.extension(first)


async def test_extension_is_reusable_and_declarations_are_snapshots():
    extension = Extension("example.org/snapshot", capabilities={"settings": {"v": 1}})

    @extension.method("snapshot/read")
    async def read(args: Nothing):
        return {"value": "original"}

    one, two = Registry("one", "1"), Registry("two", "1")
    one.extension(extension)
    two.extension(extension)
    extension.capabilities["settings"]["v"] = 2
    extension.methods.clear()
    for registry in (one, two):
        async with connect(registry, adapter="2026-07-28") as client:
            discovery = await client.initialize()
            assert discovery["capabilities"]["extensions"][extension.name]["settings"]["v"] == 1
            assert (await client.request_method("snapshot/read"))["value"] == "original"


async def test_unregistered_and_future_extensions_remain_unavailable():
    registry = Registry("future", "1")
    extension = Extension("example.org/future", min_revision="2027-01-01")

    @extension.method("future/read")
    async def read(args: Nothing):
        return {}

    registry.extension(extension)
    async with connect(registry, adapter="2026-07-28") as client:
        assert "extensions" not in (await client.initialize())["capabilities"]
        with pytest.raises(ClientError) as missing:
            await client.request_method("future/read")
        assert missing.value.code == -32601


async def test_extensions_keep_modern_http_header_and_metadata_checks():
    registry = Registry("headers", "1")
    extension = Extension("example.org/headers")
    calls = []

    @extension.method("headers/read")
    async def read(args: Nothing):
        calls.append(True)
        return {}

    registry.extension(extension)
    async with TestClient(TestServer(Endpoint(registry).app())) as client:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "headers/read",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        }
        headers = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "wrong"}
        result = await client.post("/mcp", json=body, headers=headers)
        assert result.status == 400
        assert (await result.json())["error"]["code"] == -32020
        headers["Mcp-Method"] = "headers/read"
        body["params"]["_meta"].pop("io.modelcontextprotocol/clientCapabilities")
        result = await client.post("/mcp", json=body, headers=headers)
        assert (await result.json())["error"]["code"] == -32600
        assert not calls


def test_resource_conflicts_and_missing_providers_leave_registry_unchanged():
    async def read(args: Nothing):
        return ""

    registry = Registry("conflicts", "1")
    registry.resource("data://file", read)
    extension = Extension("example.org/data")
    extension.resource("data://file", read)
    with pytest.raises(ValueError, match="duplicate resource"):
        registry.extension(extension)
    assert not registry.extensions

    other = Extension("example.org/deps")

    @other.method("deps/read")
    async def missing(args: Nothing, dependency: str):
        return {}

    with pytest.raises(TypeError, match="no provider"):
        registry.extension(other)
    assert not registry.extensions


class Step(BaseModel):
    job: str


@pytest.mark.parametrize("transport", [connect, over_http])
async def test_an_extension_call_resumes_with_the_state_the_server_issued(transport):
    extension = Extension("example.org/steps")
    seen = []

    @extension.method("steps/run")
    async def run(args: Step, ex: Exchange):
        if not ex.answered("confirm"):
            raise NeedInput({"confirm": elicit(f"Run {args.job}?")}, state={"job": args.job})
        seen.append((ex.state, ex.answers))
        return {"done": args.job}

    registry = Registry("steps", "1")
    registry.extension(extension)
    answer = {"confirm": {"action": "accept", "content": {}}}

    async with transport(registry, adapter="2026-07-28") as client:

        async def asked(job: str) -> str:
            first = await client.request_method("steps/run", {"job": job})
            assert first["resultType"] == "input_required"
            return first["requestState"]

        state = await asked("build")
        retry = {"job": "build", "requestState": state, "inputResponses": answer}
        done = await client.request_method("steps/run", retry)
        assert done["done"] == "build"
        assert seen == [({"job": "build"}, {"confirm": {}})]

        with pytest.raises(ClientError, match="invalid requestState") as spent:
            await client.request_method("steps/run", retry)
        assert spent.value.code == -32602

        state = await asked("build")
        with pytest.raises(ClientError, match="invalid requestState"):
            await client.request_method(
                "steps/run", {"job": "deploy", "requestState": state, "inputResponses": answer}
            )
        with pytest.raises(ClientError, match="invalid requestState"):
            await client.request_method(
                "steps/run", {"job": "build", "requestState": "unknown", "inputResponses": answer}
            )
        assert len(seen) == 1
