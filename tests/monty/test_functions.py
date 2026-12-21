import pytest

from aiohttp_tiny_mcp import Registry

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


def double(n: int) -> int:
    """Return twice the input."""
    return n * 2


async def test_modules(run_code):
    mode = CodeMode(modules={"stats": {"twice": double}})

    @mode.function(module="stats")
    async def plus(n: int, step: int = 1) -> int:
        return n + step

    registry = Registry("test", "1", extensions=[mode])
    assert await plus(1) == 2
    assert (
        await run_code(
            registry,
            """
import stats
await stats.twice(await stats.plus(20, step=1))
""",
        )
        == 42
    )
    fn = mode.functions["stats"]["twice"]
    assert fn.signature == "(n: int) -> int" and "twice" in fn.description
    for expr in ("stats.double", "stats.twice.__globals__", "stats.plus.__class__"):
        assert "AttributeError" in await run_code(registry, "import stats\n" + expr, error=True)
    other = Registry("test", "1", extensions=[CodeMode()])
    assert "ModuleNotFoundError" in await run_code(other, "import stats", error=True)


async def test_validation(run_code):
    mode = CodeMode(modules={"stats": {"double": double}})

    @mode.function(module="stats")
    async def broken() -> int:
        return "unexpected"

    @mode.function(module="stats")
    def fail():
        raise ValueError("Host data")

    registry = Registry("test", "1", extensions=[mode])
    for expr in ("double('3')", "double()", "broken()", "fail()"):
        error = await run_code(registry, "import stats\nawait stats." + expr, error=True)
        assert "RuntimeError" in error and "Host data" not in error
        assert "unexpected" not in error


def test_conflicts():
    for name in (
        "tools",
        "resources",
        "prompts",
        "sandbox",
        "tasks",
        "statistics",
        "bad.name",
        "import",
    ):
        with pytest.raises(ValueError):
            CodeMode(modules={name: {"double": double}})
    mode = CodeMode(modules={"stats": {"double": double}})
    with pytest.raises(ValueError, match="Duplicate"):
        mode.function(module="stats")(double)
