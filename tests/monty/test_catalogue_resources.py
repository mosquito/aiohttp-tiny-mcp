import json
import re
from enum import Enum
from typing import Annotated, Literal
from unittest.mock import patch

import pytest
from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from aiohttp_tiny_mcp import (
    Authorization,
    Client,
    ClientError,
    Principal,
    Registry,
    StaticVerifier,
    Text,
)
from aiohttp_tiny_mcp.testing import connect, serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode, catalogue  # noqa: E402


class Empty(BaseModel):
    pass


class Reading(BaseModel):
    sensor: str


async def test_catalogue_keeps_the_full_description():
    registry = Registry("test", "1", extensions=[CodeMode()])
    description = "Read the sensor. " * 40 + "Check the timestamp before use."

    @registry.tool(description=description)
    async def read(args: Reading):
        return args.sensor

    async with connect(registry) as client:
        resource = await client.read_resource("code-mode://tools")
        code = 'import sandbox\n[sandbox.describe("tools.read"), sandbox.search("timestamp")]'
        reply = await client.call_tool("code_mode", {"code": code})

    entry, matches = reply.structured_content
    assert entry["description"] == description
    assert matches == [entry] == json.loads(resource.contents[0].text)


async def test_tool_signatures_and_results():
    class Status(str, Enum):
        OPEN = "open"
        DONE = "done"

    class Update(BaseModel):
        volumes: list[Annotated[str, StringConstraints(pattern="^[a-z]+$")]] = Field(
            default_factory=list
        )
        expected: Annotated[str, Field(pattern="^[a-z]+$"), AfterValidator(str.strip)] | None
        body: Text | None = None
        status: Status | None = None
        mode: Literal["check", "apply"] = "check"

    class Item(BaseModel):
        id: int
        status: Status
        reading: Reading

    class Result(BaseModel):
        items: list[Item]
        cursor: int | None

    registry = Registry("test", "1", extensions=[CodeMode()])

    @registry.tool
    async def update(args: Update) -> Result:
        return Result(items=[], cursor=None)

    @registry.tool
    async def echo(args: Reading) -> str:
        return args.sensor

    @registry.tool
    async def clear(args: Reading) -> None:
        return None

    async with connect(registry) as client:
        code = "import tools\n[await tools.clear(sensor='north')]"
        cleared = await client.call_tool("code_mode", {"code": code})
        assert json.loads(cleared.content[0].text) == ["null"]
        with patch.object(catalogue, "return_type", wraps=catalogue.return_type) as render:
            resource = await client.read_resource("code-mode://tools")
            code = 'import sandbox\nsandbox.describe("tools.update")'
            reply = await client.call_tool("code_mode", {"code": code})
            render.assert_called_once()

    entries = {item["name"]: item for item in json.loads(resource.contents[0].text)}
    assert reply.structured_content == entries["update"]
    assert entries["update"]["signature"] == (
        "await tools.update(volumes: list[str] = ..., expected: str | None, "
        "body: str | None = None, status: Literal['open', 'done'] | None = None, "
        "mode: Literal['check', 'apply'] = 'check')"
    )
    assert entries["update"]["returns"] == (
        "{items: list[{id: int, status: Literal['open', 'done'], reading: {sensor: str}}], "
        "cursor: int | None}"
    )
    assert entries["echo"]["returns"] == "str"
    assert entries["clear"]["returns"] == "Literal['null']"


async def test_shared_and_recursive_result_types():
    class Task(BaseModel):
        id: int
        title: str

    class Section(BaseModel):
        count: int
        items: list[Task]

    class Board(BaseModel):
        ready: Section
        claimed: Section

    Key = Annotated[str, StringConstraints(pattern="^[a-z]+$")]

    class Tree(BaseModel):
        value: tuple[int, dict[Key, Reading]]
        children: list["Tree"]

    registry = Registry("test", "1", extensions=[CodeMode()])

    @registry.tool
    async def board(args: Empty) -> Board:
        section = Section(count=0, items=[])
        return Board(ready=section, claimed=section)

    @registry.tool
    async def tree(args: Empty) -> Tree:
        return Tree(value=(1, {"site": Reading(sensor="north")}), children=[])

    async with connect(registry) as client:
        resource = await client.read_resource("code-mode://tools")
        code = 'import sandbox\n[sandbox.describe("tools.board"), sandbox.describe("tools.tree")]'
        reply = await client.call_tool("code_mode", {"code": code})

    assert reply.structured_content == json.loads(resource.contents[0].text)
    board_entry, tree_entry = reply.structured_content
    assert board_entry["returns"] == (
        "{ready: Section, claimed: Section}\n"
        "type Section = {count: int, items: list[{id: int, title: str}]}"
    )
    assert tree_entry["returns"] == (
        "Tree\ntype Tree = {value: [int, dict[str, {sensor: str}]], children: list[Tree]}"
    )


async def test_function_signature():
    class Status(str, Enum):
        OPEN = "open"
        DONE = "done"

    mode = CodeMode()

    @mode.function(module="stats")
    def select(
        values: list[Annotated[str, AfterValidator(str.strip)]],
        /,
        *,
        status: Status,
        token: str = "hidden-default",
    ) -> Annotated[str, Field(min_length=1)]:
        return values[0]

    registry = Registry("test", "1", extensions=[mode])
    async with connect(registry) as client:
        resource = await client.read_resource("code-mode://modules")
        code = 'import sandbox\nsandbox.describe("stats.select")'
        reply = await client.call_tool("code_mode", {"code": code})

    assert reply.structured_content in json.loads(resource.contents[0].text)
    assert reply.structured_content["signature"] == (
        "await stats.select(values: list[str], /, *, "
        "status: Literal['open', 'done'], token: str = ...) -> str"
    )


async def test_guide_from_tool_and_resource():
    class Sensors(CodeMode):
        GUIDE = CodeMode.GUIDE + "\nUse the north and south sensors.\n"

    registry = Registry("test", "1", extensions=[Sensors(resources=set())])

    @registry.tool
    async def read(args: Reading):
        return {"value": {"north": 12, "south": 18}[args.sensor]}

    async with serving(registry) as url:
        async with Client(url + "?tools=code") as client:
            await client.initialize()
            (tool,) = await client.list_tools()
            assert tool.name == "code_mode"
            assert "code-mode://guide" in tool.description
            code = "import sandbox; sandbox.guide()"
            assert code in tool.description
            result = await client.call_tool(tool.name, {"code": code})
            guide = (await client.read_resource("code-mode://guide")).contents[0].text
            assert result.structured_content == guide == Sensors.GUIDE

            discover, analyze, combine, _ = re.findall(r"```python\n(.*?)```", guide, re.DOTALL)
            catalogue = await client.call_tool(tool.name, {"code": discover})
            assert catalogue.structured_content["tools"] == ["read"]
            assert catalogue.structured_content["resources"] == []
            summary = await client.call_tool(tool.name, {"code": analyze})
            assert summary.structured_content == {"counts": {"ok": 2, "error": 1}, "median_ms": 18}
            answer = await client.call_tool(tool.name, {"code": combine})
            assert answer.structured_content == {"mean": 15}


async def test_resource_visibility():
    mode = CodeMode(tools={"private"}, resources=set(), prompts=set())

    @mode.function(module="stats")
    def score(value: int) -> int:
        return value

    auth = Authorization(
        verifier=StaticVerifier(
            {
                "a": Principal(subject="a", scopes=frozenset({"read"})),
                "b": Principal(subject="b"),
            }
        ),
        resource="https://example.org/mcp",
    )
    registry = Registry("test", "1", auth=auth, extensions=[mode])

    @registry.tool(scopes={"read"})
    async def private(args: Empty):
        return "ok"

    registry.tool(private, name="excluded")
    registry.prompt(private, name="excluded")

    async with serving(registry) as url:
        for user in ("a", "b"):
            headers = {"Authorization": "Bearer " + user}
            async with Client(url + "?tools=code", headers=headers) as client:
                await client.initialize()
                assert [t.name for t in await client.list_tools()] == ["code_mode"]
                resources = await client.list_resources()
                assert {r.uri for r in resources} == {
                    "code-mode://" + group
                    for group in ("modules", "tools", "resources", "prompts", "guide")
                }
                assert all(r.icons for r in resources)
                guide = (await client.read_resource("code-mode://guide")).contents[0]
                assert guide.mime_type == "text/markdown" and "sandbox.budget()" in guide.text
                groups = {}
                for name in ("tools", "resources", "prompts", "modules"):
                    reply = await client.read_resource("code-mode://" + name)
                    assert reply.cache_scope == "private" and reply.ttl_ms == 0
                    groups[name] = [e["name"] for e in json.loads(reply.contents[0].text)]
                assert {"stats.score", "statistics", "csv"} <= set(groups["modules"])
                assert groups["tools"] == (["private"] if user == "a" else [])
                assert groups["resources"] == groups["prompts"] == []
                result = await client.call_tool(
                    "code_mode", {"code": "import sandbox\nsandbox.tools()"}
                )
                assert result.structured_content == groups["tools"]


async def test_native_mode_hides_guide_and_catalogue():
    registry = Registry("test", "1", extensions=[CodeMode()])
    async with serving(registry) as url:
        async with Client(url + "?tools=native&resources=native&resources=tool") as client:
            await client.initialize()
            assert await client.list_resources() == []
            with pytest.raises(ClientError, match="not found"):
                await client.read_resource("code-mode://guide")
            listed = await client.call_tool("mcp_resources_list", {})
            assert listed.structured_content["items"] == []
            reply = await client.call_tool("mcp_resources_read", {"uri": "code-mode://tools"})
            assert reply.is_error
