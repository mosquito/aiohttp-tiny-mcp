"""Compare equivalent HTTP reads with and without a Python program."""

from __future__ import annotations

import argparse
import asyncio
import platform
from importlib.metadata import version

from pydantic import BaseModel

from aiohttp_tiny_mcp import Hint, Registry
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.protocol.models import serialized
from aiohttp_tiny_mcp.testing import over_http

from .harness import measure, table

PROGRAM = """
import asyncio
import tools
ids = await tools.sensors()
rows = await asyncio.gather(*[tools.read(sensor=i) for i in ids])
sum(row["value"] for row in rows)
"""


class Empty(BaseModel):
    pass


class Reading(BaseModel):
    sensor: int


async def measure_mode(registry: Registry, mode: str, calls: int):
    results = []
    async with over_http(registry) as client:
        await client.list_tools()
        sizes = []

        async def call(name, **args):
            result = await client.call_tool(name, args)
            if isinstance(result, dict) or result.is_error:
                raise RuntimeError(f"Unexpected result from {name}.")
            sizes.append(len(serialized(result.wire())))
            return result.structured_content

        async def workflow():
            sizes.clear()
            if mode == "direct":
                ids = await call("sensors")
                rows = await asyncio.gather(*(call("read", sensor=i) for i in ids))
                total = sum(row["value"] for row in rows)
            else:
                total = await call("code_mode", code=PROGRAM)
            if total != 56 or len(sizes) != (9 if mode == "direct" else 1):
                raise ValueError("Unexpected value or call count.")

        for label, count in (("cold", 1), ("warm", calls)):
            row = await measure(f"{mode} {label}", workflow, calls=count, concurrency=1, warmup=0)
            results.append(row)
            print(
                f"{row.name}: {row.calls} runs, {row.failed} failed, "
                f"{len(sizes)} calls and {sum(sizes)} result bytes in the last run"
            )

    return results


async def run(calls: int) -> None:
    registry = Registry("sensors", "1", extensions=[CodeMode(max_processes=1)])

    @registry.tool(annotations=Hint.READ_ONLY)
    async def sensors(args: Empty):
        return list(range(8))

    @registry.tool(annotations=Hint.READ_ONLY)
    async def read(args: Reading):
        return {"sensor": args.sensor, "value": args.sensor * 2}

    print(
        platform.platform(), "Python", platform.python_version(), "Monty", version("pydantic-monty")
    )
    results = []
    for mode in ("direct", "code"):
        results.extend(await measure_mode(registry, mode, calls))
    print(table("HTTP", results))
    if any(row.failed for row in results):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, default=100)
    args = parser.parse_args()
    if args.calls < 1:
        parser.error("--calls must be positive")
    asyncio.run(run(args.calls))
