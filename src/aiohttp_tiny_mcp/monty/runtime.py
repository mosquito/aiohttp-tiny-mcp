"""Each registry owns its workers. Only idle workers pass between programs."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

try:
    import pydantic_monty as monty
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_monty":
        raise
    raise ImportError("Install aiohttp-tiny-mcp[monty] on Python 3.11 or later.") from exc


class Runtime:
    def __init__(self, max_processes: int, timeout: float) -> None:
        self.max_processes = max_processes
        self.timeout = timeout
        self._pools: dict[asyncio.AbstractEventLoop, monty.AsyncMonty] = {}
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}

    async def pool(self) -> monty.AsyncMonty:
        loop = asyncio.get_running_loop()
        async with self._locks.setdefault(loop, asyncio.Lock()):
            if loop not in self._pools:
                pool = monty.AsyncMonty(
                    max_processes=self.max_processes,
                    checkout_timeout=self.timeout,
                    request_timeout=self.timeout,
                )
                self._pools[loop] = await pool.__aenter__()
            return self._pools[loop]

    @asynccontextmanager
    async def session(
        self,
        *,
        limits: monty.ResourceLimits | None = None,
        modules: dict[str, monty.ExternalModule] | None = None,
    ) -> AsyncGenerator[monty.AsyncMontySession, None]:
        if sys.version_info < (3, 11):
            raise RuntimeError("Code Mode requires Python 3.11 or later.")
        async with asyncio.timeout(self.timeout):
            pool = await self.pool()
            async with pool.checkout(limits=limits, external_modules=modules) as session:
                yield session

    async def aclose(self) -> None:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            return
        async with lock:
            pool = self._pools.pop(loop, None)
            if pool is not None:
                await pool.__aexit__(None, None, None)
            self._locks.pop(loop, None)
