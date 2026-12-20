import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Authorization, Exchange, Registry, StaticVerifier, elicit
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


class Item(BaseModel):
    name: str


def server(**settings):
    auth = Authorization(verifier=StaticVerifier({}), resource="https://example.org/mcp")
    registry = Registry("test", "1", auth=auth, extensions=[CodeMode(**settings)])

    @registry.resource("data://config")
    async def config(args: Empty):
        return {"lang": "en"}

    @registry.resource("data://items/{name}")
    async def item(args: Item):
        return args.name

    @registry.resource("data://items/private", scopes={"private"})
    async def private(args: Empty):
        pytest.fail("A restricted resource was read.")

    @registry.prompt
    async def hello(args: Item):
        return f"Hello {args.name}"

    @registry.prompt
    async def interactive(args: Empty, ex: Exchange):
        return (await ex.ask("answer", elicit("Prompt?"))).action.value

    @registry.resource("data://ask")
    async def ask(args: Empty, ex: Exchange):
        return (await ex.ask("answer", elicit("Resource?"))).action.value

    return registry


async def test_resource_to_prompt(run_code):
    result = await run_code(
        server(),
        """
import resources, prompts
config = (await resources.read("data://config"))["contents"][0]
item = (await resources.read("data://items/book"))["contents"][0]
prompt = await prompts.get("hello", name=item["text"])
[config, item, prompt["messages"]]
""",
    )
    config, item, messages = result
    assert config["mimeType"] == "application/json"
    assert json.loads(config["text"]) == {"lang": "en"}
    assert item == {"uri": "data://items/book", "mimeType": "text/plain", "text": "book"}
    assert messages == [{"role": "user", "content": {"type": "text", "text": "Hello book"}}]


async def test_access_and_limits(run_code):
    read = 'import resources\nawait resources.read("data://items/book")'
    prompt = 'import prompts\nawait prompts.get("hello", name="world")'
    assert await run_code(server(resources={"data://items/{name}"}, prompts=set()), read)
    assert await run_code(server(resources=set()), prompt)
    for mode, code, message in (
        ({}, read.replace("book", "private"), "unavailable"),
        ({"resources": set()}, read, "unavailable"),
        ({"resources": {"data://items/book"}}, read, "unavailable"),
        ({"prompts": set()}, prompt, "unavailable"),
        (
            {"prompts": set()},
            read.replace("data://items/book", "prompt://hello?name=a"),
            "unavailable",
        ),
        (
            {"resources": set()},
            'import tools\nawait tools.call("mcp_resources_read", uri="data://config")',
            "unavailable",
        ),
        ({"max_calls": 1}, read + "\n" + prompt, "call limit"),
    ):
        assert message in await run_code(server(**mode), code, error=True)


async def test_prompt_and_resource_input():
    code = """
import prompts, resources
p = await prompts.get("interactive")
r = await resources.read("data://ask")
[p["messages"][0]["content"]["text"], r["contents"][0]["text"]]
"""
    async with connect(server(), answers={"Prompt": {}, "Resource": None}) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content == ["accept", "decline"]
