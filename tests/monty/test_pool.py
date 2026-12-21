import asyncio
import os
import signal
import sys

import pytest

from aiohttp_tiny_mcp import Authorization, Principal, Registry, StaticVerifier
from aiohttp_tiny_mcp.testing import connect, over_http

monty = pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402
from aiohttp_tiny_mcp.monty.runtime import Runtime  # noqa: E402


def server(**settings):
    return Registry("test", "1", extensions=[CodeMode(**settings)])


def test_pool_settings():
    pool = monty.AsyncMonty(max_processes=1)
    with pytest.raises(TypeError, match="pool_owner"):
        server(pool=pool, pool_owner="false")
    with pytest.raises(ValueError, match="pool or max_processes"):
        CodeMode(pool=pool, max_processes=32)
    with pytest.raises(ValueError):
        CodeMode(max_processes=0)
    with pytest.raises(ValueError, match="pool or time_source"):
        CodeMode(pool=pool, time_source="wall")
    with pytest.raises(ValueError):
        CodeMode(time_source="disk")
    mode = CodeMode(pool=pool, timeout=5)
    assert mode.limits.budget()["timeout"] == 5
    assert "max_processes" not in mode.limits.budget()
    assert "time_source" not in mode.limits.budget()


@pytest.mark.parametrize(
    ("platform", "option", "expected"),
    [
        ("linux", None, "cpu"),
        ("darwin", None, "wall"),
        ("win32", None, "wall"),
        ("linux", "wall", "wall"),
        ("darwin", "wall", "wall"),
    ],
)
def test_time_source(monkeypatch, platform, option, expected):
    monkeypatch.setattr("sys.platform", platform)
    mode = CodeMode(time_source=option)
    assert mode.limits.time_source == mode.limits.budget()["time_source"] == expected
    registry = Registry("test", "1", extensions=[mode])
    assert registry.code_mode.time_source == expected


@pytest.mark.parametrize(("platform", "expected"), [("linux", "cpu"), ("darwin", "wall")])
def test_runtime_defaults(monkeypatch, platform, expected):
    monkeypatch.setattr("sys.platform", platform)
    registry = Registry("test", "1")
    runtime = Runtime(32, 60, frozenset(), registry.request_state, pool=None, pool_owner=True)
    assert runtime.user_concurrency == 4
    assert runtime.time_source == expected


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Monty measures CPU time only on Linux."
)
async def test_cpu_time_stops_a_loop():
    registry = server(time_source="cpu", timeout=10, turn_timeout=0.2)
    async with connect(registry) as client:
        result = await client.call_tool("code_mode", {"code": "while True:\n    pass\n"})
    assert result.is_error
    assert result.content[0].text.startswith("TimeoutError: turn time limit exceeded")


async def test_borrowed_pool():
    async with monty.AsyncMonty(max_processes=1) as pool:
        async with pool.checkout() as first:
            pid = first.worker_pid
        for _ in range(2):
            registry = server(pool=pool)
            async with connect(registry) as client:
                assert await registry.code_mode.pool() is pool
                result = await client.call_tool("code_mode", {"code": "6 * 7"})
                assert result.structured_content == 42
        async with pool.checkout() as last:
            assert last.worker_pid == pid


async def test_owned_pool():
    pool = monty.AsyncMonty(max_processes=1)
    registry = server(pool=pool, pool_owner=True)
    async with connect(registry):
        assert await registry.code_mode.pool() is pool
        async with registry.code_mode.session() as session:
            pid = session.worker_pid
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    await registry.aclose()


async def test_run_resources(tmp_path):
    (tmp_path / "input").write_text("mounted")
    calls = []

    async def handler(*, name, args, **kwargs):
        calls.append((name, str(args[0])))
        return "virtual"

    class FileMode(CodeMode):
        async def run(self, ex, program_id, execute):
            with monty.MountDir(
                host_path=tmp_path, virtual_path="/data", mode="read-only"
            ) as mount:
                return await execute(pool=pool, mount=mount, os=handler)

    registry = Registry("test", "1", extensions=[FileMode()])
    async with monty.AsyncMonty(max_processes=1) as pool:
        async with connect(registry) as client:
            program = """
from pathlib import Path
import sandbox
import tools
[Path("/data/input").read_text(), Path("/out").read_text(), "max_processes" in sandbox.budget()]
"""
            result = await client.call_tool("code_mode", {"code": program})
            assert result.structured_content == ["mounted", "virtual", False]
            result = await client.call_tool("code_mode", {"code": "import time\ntime.sleep(1)"})
            assert result.is_error
            assert "sleep" in result.content[0].text
            assert calls == [("Path.read_text", "/out")]
        async with pool.checkout() as session:
            assert await session.feed_run("42") == 42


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
    registry = server(max_processes=2, timeout=2, user_concurrency=1)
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


async def test_user_concurrency():
    mode = CodeMode(max_processes=4, timeout=2, user_concurrency=2)
    registry = Registry("test", "1", extensions=[mode])
    runtime = registry.code_mode
    assert mode.limits.budget()["user_concurrency"] == 2
    assert CodeMode().limits.user_concurrency == 4

    async def third():
        async with runtime.session(identity="alice") as session:
            return await session.feed_run("6*7")

    async with connect(registry):
        async with runtime.session(identity="alice"), runtime.session(identity="alice"):
            task = asyncio.create_task(third())
            await asyncio.sleep(0.1)
            assert not task.done()
        assert await task == 42


async def test_user_concurrency_without_principal():
    registry = server(max_processes=3, timeout=2, user_concurrency=1)
    runtime = registry.code_mode
    async with connect(registry):
        async with runtime.session(), runtime.session(), runtime.session() as third:
            assert await third.feed_run("6*7") == 42
        assert not runtime.slots


async def test_user_concurrency_with_application_pool():
    pool = monty.AsyncMonty(max_processes=2)
    registry = server(pool=pool, pool_owner=True, timeout=1, user_concurrency=1)
    runtime = registry.code_mode
    try:
        async with runtime.session(identity="alice"):
            with pytest.raises(TimeoutError):
                async with runtime.session(
                    identity="alice", deadline=asyncio.get_running_loop().time() + 0.2
                ):
                    pass
            async with runtime.session(identity="bob") as other:
                assert await other.feed_run("6*7") == 42
    finally:
        await registry.aclose()


async def test_user_concurrency_waits_within_timeout():
    auth = Authorization(
        verifier=StaticVerifier(
            {"alice": Principal(subject="alice"), "bob": Principal(subject="bob")}
        ),
        resource="https://example.org/mcp",
    )
    registry = Registry(
        "test", "1", auth=auth, extensions=[CodeMode(timeout=1, user_concurrency=1)]
    )

    async def run(user):
        async with over_http(registry, headers={"Authorization": "Bearer " + user}) as client:
            return await client.call_tool("code_mode", {"code": "6*7"})

    async with connect(registry):
        # Hold the only place of alice, as a running program does.
        hold = registry.code_mode.session(
            identity=Principal(subject="alice").identity,
            deadline=asyncio.get_running_loop().time() + 30,
        )
        async with hold:
            assert (await run("bob")).structured_content == 42
            waiting = await run("alice")
            assert waiting.is_error and "timed out" in waiting.content[0].text
        assert (await run("alice")).structured_content == 42
