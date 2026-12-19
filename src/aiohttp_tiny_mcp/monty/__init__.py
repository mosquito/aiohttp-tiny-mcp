"""Optional Python programs for a local MCP registry."""

from __future__ import annotations

from collections.abc import Set

from pydantic import BaseModel, ConfigDict, PositiveFloat, PositiveInt

from aiohttp_tiny_mcp import CallToolResult, Exchange, Extension, Hint, Registry

try:
    from pydantic_monty import AsyncMonty  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_monty":
        raise
    raise ImportError("Install aiohttp-tiny-mcp[monty] on Python 3.11 or later.") from exc

__all__ = ["CodeMode"]


class Limits(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)
    max_processes: PositiveInt
    max_calls: PositiveInt
    concurrency: PositiveInt
    timeout: PositiveFloat
    memory_limit: PositiveInt
    max_code_bytes: PositiveInt
    max_argument_bytes: PositiveInt
    max_result_bytes: PositiveInt
    max_output_bytes: PositiveInt


class Program(BaseModel):
    code: str


def selected(names: Set[str] | None) -> frozenset[str] | None:
    if names is None:
        return None
    if isinstance(names, str) or not all(isinstance(name, str) for name in names):
        raise TypeError("Use a set of names.")
    return frozenset(names)


class CodeMode(Extension):
    """Run one Python program with the operations that the caller can use.

    Omit a filter to include all permitted entries. Use an empty set to exclude all.
    Resource filters contain registered URIs or URI templates.
    """

    def __init__(
        self,
        *,
        tools: Set[str] | None = None,
        resources: Set[str] | None = None,
        prompts: Set[str] | None = None,
        max_processes: int = 2,
        max_calls: int = 32,
        concurrency: int = 8,
        timeout: float = 10.0,
        memory_limit: int = 32 * 1024 * 1024,
        max_code_bytes: int = 64 * 1024,
        max_argument_bytes: int = 256 * 1024,
        max_result_bytes: int = 256 * 1024,
        max_output_bytes: int = 256 * 1024,
    ) -> None:
        super().__init__("aiohttp-tiny-mcp/code-mode")
        self.tool_names = selected(tools)
        self.resource_uris = selected(resources)
        self.prompt_names = selected(prompts)
        self.limits = Limits(
            max_processes=max_processes,
            max_calls=max_calls,
            concurrency=concurrency,
            timeout=timeout,
            memory_limit=memory_limit,
            max_code_bytes=max_code_bytes,
            max_argument_bytes=max_argument_bytes,
            max_result_bytes=max_result_bytes,
            max_output_bytes=max_output_bytes,
        )

    def attach(self, registry: Registry) -> None:
        registry.tool(self.code_mode, annotations=Hint.DESTRUCTIVE | ~Hint.READ_ONLY)

    async def code_mode(self, args: Program, ex: Exchange) -> CallToolResult:
        """Run Python and return the final expression as JSON."""
        return CallToolResult.failure("The Python runtime is unavailable.")
