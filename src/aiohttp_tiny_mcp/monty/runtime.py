"""Use a fresh session from the configured pool for each program or continuation."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from typing import Any, Literal
from weakref import WeakValueDictionary

from aiohttp_tiny_mcp.server.request_state import RequestStates

from .snapshots import SnapshotStates

try:
    import pydantic_monty as monty
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_monty":
        raise
    if sys.version_info < (3, 11):
        raise ImportError("aiohttp-tiny-mcp[monty] requires Python 3.11 or later.") from exc
    raise ImportError("Install aiohttp-tiny-mcp[monty] on Python 3.11 or later.") from exc


TIMEOUT = "The program timed out. Changes may persist. Check the result before you retry."


def error_message(error: Exception, limit: int) -> str:
    text = str(error)
    if len(text) > limit or len(text.encode()) > limit:
        return f"Error message exceeds {limit} bytes."
    return text


def check_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings.")
            check_keys(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            check_keys(item)


def bounded_json(value: Any, limit: int, label: str) -> str:
    encoder = json.JSONEncoder(allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    data = bytearray()
    try:
        for part in encoder.iterencode(value):
            data.extend(part.encode())
            if len(data) > limit:
                break
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError(f"{label} must be a JSON value.") from None
    if len(data) > limit:
        raise ValueError(f"{label} exceeds {limit} bytes.")
    # Check keys only after the encoder has rejected cycles and bounded the work.
    check_keys(value)
    return data.decode()


def default_time_source() -> Literal["wall", "cpu"]:
    # Monty supports CPU time only on Linux.
    return "cpu" if sys.platform.startswith("linux") else "wall"


class Runtime:
    def __init__(
        self,
        max_processes: int | None,
        timeout: float,
        addresses: frozenset[str],
        states: RequestStates,
        *,
        pool: monty.AsyncMonty | None,
        pool_owner: bool,
        user_concurrency: int = 4,
        time_source: Literal["wall", "cpu"] | None = None,
    ) -> None:
        self.states = SnapshotStates(states.store, min(states.ttl_seconds, 60))
        self.addresses = addresses
        self.max_processes = max_processes
        self.user_concurrency = user_concurrency
        self.time_source = time_source or default_time_source()
        self.timeout = timeout
        self.supplied_pool = pool
        self.pool_owner = pool_owner
        self._pools: dict[asyncio.AbstractEventLoop, monty.AsyncMonty] = {}
        self._locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self.slots = WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Semaphore]()

    async def pool(self) -> monty.AsyncMonty:
        if not self.pool_owner:
            assert self.supplied_pool is not None
            return self.supplied_pool
        loop = asyncio.get_running_loop()
        async with self._locks.setdefault(loop, asyncio.Lock()):
            if loop not in self._pools:
                pool = self.supplied_pool
                if pool is None:
                    pool = monty.AsyncMonty(
                        max_processes=self.max_processes,
                        checkout_timeout=self.timeout,
                        request_timeout=self.timeout,
                        execution_clock=self.time_source,
                    )
                elif self._pools:
                    raise ValueError("Use the supplied pool on one event loop.")
                self._pools[loop] = await pool.__aenter__()
            return self._pools[loop]

    @asynccontextmanager
    async def session(
        self,
        *,
        pool: monty.AsyncMonty | None = None,
        limits: monty.ResourceLimits | None = None,
        modules: dict[str, monty.ExternalModule] | None = None,
        identity: str | None = None,
        deadline: float | None = None,
    ) -> AsyncGenerator[monty.AsyncMontySession, None]:
        if sys.version_info < (3, 11):
            raise RuntimeError("Code Mode requires Python 3.11 or later.")
        # Limit the programs of one principal in this process, whoever owns the pool.
        # A caller without a principal has no reliable identity and gets no limit.
        gate = (
            self.slots.setdefault(
                (asyncio.get_running_loop(), identity),
                asyncio.Semaphore(self.user_concurrency),
            )
            if identity is not None
            else nullcontext()
        )
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + self.timeout
        async with asyncio.timeout_at(deadline), gate:
            if pool is None:
                pool = await self.pool()
            async with pool.checkout(
                limits=limits, external_modules=modules, os_policy={"sleep": "call_host"}
            ) as session:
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
