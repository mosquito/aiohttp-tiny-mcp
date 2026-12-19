import asyncio
import os
import signal

import pytest

from aiohttp_tiny_mcp import Registry
from aiohttp_tiny_mcp.testing import connect, over_http

monty = pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


def server(**settings):
    return Registry("test", "1", extensions=[CodeMode(**settings)])


@pytest.mark.parametrize("transport", [connect, over_http])
async def test_worker_lifetime(transport):
    registry = server(max_processes=1)
    runtime = registry.code_mode
    for _ in range(2):
        async with transport(registry):
            module = monty.ExternalModule({"value": lambda: 42})
            async with runtime.session(modules={"app": module}) as first:
                pid = first.worker_pid
                assert await first.feed_run("import app\nx = 1\napp.value()") == 42
            async with runtime.session() as second:
                assert second.worker_pid == pid
                with pytest.raises(monty.MontyRuntimeError, match="NameError"):
                    await second.feed_run("x")
                with pytest.raises(monty.MontyRuntimeError, match="ModuleNotFoundError"):
                    await second.feed_run("import app")
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        await registry.aclose()


async def test_queue_and_cancellation():
    registry = server(max_processes=2, timeout=1)
    runtime = registry.code_mode
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold():
        async with runtime.session() as session:
            started.set()
            await release.wait()
            return session.worker_pid

    try:
        # Keep two workers busy without charging the time to a program.
        pool = await runtime.pool()
        async with pool.checkout() as first, pool.checkout() as second:
            assert first.worker_pid != second.worker_pid
            with pytest.raises(TimeoutError):
                await hold()
            assert not started.is_set()
        task = asyncio.create_task(hold())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        a, b = await asyncio.gather(hold(), hold())
        assert a and b
    finally:
        await registry.aclose()


async def test_another_principal_can_use_the_pool():
    registry = server(max_processes=2, timeout=2)
    runtime = registry.code_mode

    async def checkout(identity):
        async with runtime.session(identity=identity) as session:
            return session.worker_pid

    async with connect(registry):
        async with runtime.session(identity="alice") as first:
            queued = asyncio.create_task(checkout("alice"))
            await asyncio.sleep(0)
            assert await checkout("bob") != first.worker_pid
            assert not queued.done()
        assert await queued
        assert not runtime.slots


def test_separate_loops():
    registry = server(max_processes=1)

    async def run():
        try:
            async with registry.code_mode.session() as session:
                assert await session.feed_run("6*7") == 42
        finally:
            await registry.aclose()

    asyncio.run(run())
    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="Uses POSIX signals.")
async def test_worker_failure():
    registry = server(max_processes=1)
    runtime = registry.code_mode
    try:
        with pytest.raises(monty.MontyError):
            async with runtime.session() as session:
                # Stop only the worker of this test.
                os.kill(session.worker_pid, signal.SIGTERM)
                await session.feed_run("1")
        async with runtime.session() as replacement:
            assert await replacement.feed_run("6*7") == 42
    finally:
        await registry.aclose()
