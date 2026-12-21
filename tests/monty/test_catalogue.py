import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Authorization, Principal, Registry, StaticVerifier
from aiohttp_tiny_mcp.testing import over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Item(BaseModel):
    name: str


async def test_catalogue(run_code):
    mode = CodeMode(prompts={"hello"}, resources={"data://{name}"})

    @mode.function(module="stats")
    def score(value: int, token: str = "hidden-default") -> int:
        """Calculate a score."""
        return value

    registry = Registry("test", "1", page_size=1, extensions=[mode])

    @registry.tool
    async def search(args: Item):
        """Find a book."""
        return args.name

    registry.tool(search, name="find-book")
    registry.prompt(search, name="hello")
    registry.prompt(search, name="private")
    registry.resource("data://{name}", search)
    registry.resource("private://{name}", search)
    data = await run_code(
        registry,
        """
import sandbox, tools
[sandbox.modules(), sandbox.tools(), sandbox.resources(), sandbox.prompts(),
 sandbox.describe("tools.find-book"), sandbox.search("STATISTICS"),
 sandbox.describe("stats.score"), sandbox.describe("prompts.private"),
 sandbox.search("private"), await tools.search(name="book"), sandbox.describe("prompts.hello")]
""",
    )
    modules, tools, resources, prompts, tool, stats, fn, hidden, hits, answer, prompt = data
    assert {"stats", "statistics", "csv", "sandbox", "tools", "resources", "prompts"} <= set(
        modules
    )
    assert tools == ["find-book", "search"]
    assert resources == ["data://{name}"]
    assert prompts == ["hello"]
    assert "tools.call('find-book', name: str)" in tool["signature"]
    assert prompt["signature"] == "await prompts.get('hello', name: str)"
    assert "book" in tool["description"]
    assert "median(" in stats[0]["description"]
    assert "value: int" in fn["signature"] and "hidden-default" not in str(fn)
    assert hidden is None and not hits
    assert answer == "book"


async def test_catalogue_and_tools_share_the_call_limit(run_code):
    registry = Registry("test", "1", extensions=[CodeMode(max_calls=2)])

    @registry.tool
    async def echo(args: Item):
        return args.name

    for last in ("sandbox.search('echo')", "await tools.echo(name='a')"):
        code = f"import sandbox, tools\nsandbox.budget()\nsandbox.tools()\n{last}"
        assert "call limit" in await run_code(registry, code, error=True)


async def test_principal_isolation():
    auth = Authorization(
        verifier=StaticVerifier(
            {
                "a": Principal(subject="a", scopes=frozenset({"read"})),
                "b": Principal(subject="b"),
            }
        ),
        resource="https://example.org/mcp",
    )
    registry = Registry("test", "1", auth=auth, extensions=[CodeMode()])

    @registry.tool(scopes={"read"})
    async def secret(args: Item):
        return args.name

    registry.resource("secret://{name}", secret, scopes={"read"})
    code = """
import sandbox
[sandbox.tools(), sandbox.resources(), sandbox.search("secret"), sandbox.describe("secret")]
"""
    for user in ["a", "b"]:
        async with over_http(registry, headers={"Authorization": "Bearer " + user}) as client:
            tools = {t.name: t for t in await client.list_tools()}
            assert "code_search" not in tools
            description = tools["code_mode"].description
            assert "import sandbox" in description and "sandbox.search(query)" in description
            assert "secret" not in description
            result = await client.call_tool("code_mode", {"code": code})
            assert not result.is_error, result
            if user == "a":
                assert all(result.structured_content)
            else:
                names, addresses, matches, description = result.structured_content
                assert (names, matches, description) == ([], [], None)
                assert all(uri.startswith("code-mode://") for uri in addresses)
