from pathlib import Path

import pytest

from aiohttp_tiny_mcp import Registry

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402
from aiohttp_tiny_mcp.monty.lib import DESCRIPTIONS, SOURCES  # noqa: E402

TESTS = Path(__file__).parent / "lib"
# These modules call the host. test_jobs.py and test_paged_tools.py cover them.
HOST_BOUND = {"tasks", "_cursor"}


def test_each_module_has_tests_and_a_description():
    tested = {path.stem.removeprefix("test_") for path in TESTS.glob("test_*.py")}
    assert tested == set(SOURCES) - HOST_BOUND
    assert all(DESCRIPTIONS.values())
    assert DESCRIPTIONS.keys() == {name for name in SOURCES if not name.startswith("_")}


async def test_catalogue(run_code):
    code = "import sandbox\n[sandbox.modules(), sandbox.describe('uri')]"
    listed, entry = await run_code(Registry("test", "1", extensions=[CodeMode()]), code)
    assert "uri" in listed
    assert "tasks" not in listed
    assert "_cursor" not in listed
    assert entry["description"] == DESCRIPTIONS["uri"]


async def test_url_in_output(run_code):
    code = """
from uri import URL
base = URL("https://user:p:a@ss@example.com/v1?tag=a&tag=b")
{
    "url": (base / "items") % {"n": 2},
    "nested": [(base, 1)],
    "password": base.password,
    "query": base.query,
    "not UTF-8": URL("http://host/%ff?x=%ff#%ff"),
}
"""
    assert await run_code(Registry("test", "1", extensions=[CodeMode()]), code) == {
        "url": "https://user:p%3Aa%40ss@example.com/v1/items?n=2",
        "nested": [["https://user:p%3Aa%40ss@example.com/v1?tag=a&tag=b", 1]],
        "password": "p:a@ss",
        "query": [["tag", "a"], ["tag", "b"]],
        "not UTF-8": "http://host/%FF?x=%FF#%FF",
    }


async def test_documented_example(run_code):
    code = """
from uri import URL

url = URL("https://user:p%40ss@api.example.com/v1?tag=a&tag=b")
{
    "password": url.password,
    "tags": url.query.getall("tag"),
    "next": (url / "items") % {"page": 2},
}
"""
    assert await run_code(Registry("test", "1", extensions=[CodeMode()]), code) == {
        "password": "p@ss",
        "tags": ["a", "b"],
        "next": "https://user:p%40ss@api.example.com/v1/items?page=2",
    }


async def test_other_url_class_in_output(run_code):
    code = "class URL:\n    def __init__(self):\n        self.scheme = 'x'\nURL()"
    registry = Registry("test", "1", extensions=[CodeMode()])
    assert await run_code(registry, code, error=True) == "Output must be a JSON value."


@pytest.mark.parametrize("name", DESCRIPTIONS)
def test_reserved_module_name(name):
    with pytest.raises(ValueError, match=name):
        CodeMode(modules={name: {"parse": lambda text: text}})
