import asyncio
import json
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import aiohttp
import pytest


class OldClient:
    """A 2024-11-05 client, in as few lines as the transport allows."""

    def __init__(self, base: str, *, headers: dict[str, str] | None = None) -> None:
        self.base = base
        self.http = aiohttp.ClientSession(headers=headers)
        self.stream = None
        self.post_to = ""
        self.seen: asyncio.Queue = asyncio.Queue()
        self.reading: asyncio.Task | None = None

    async def open(self) -> str:
        self.stream = await self.http.get(
            f"{self.base}/sse", headers={"Accept": "text/event-stream"}
        )
        event, data = await self.next_event()
        assert event == "endpoint", f"the first event must be `endpoint`, not {event}"
        self.post_to = data
        self.reading = asyncio.ensure_future(self.read())
        return data

    async def next_event(self) -> tuple[str, str]:
        event = ""
        async for raw in self.stream.content:
            line = raw.decode().strip()
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                return event, line[5:].strip()
        raise AssertionError("the stream ended")

    async def read(self) -> None:
        while True:
            event, data = await self.next_event()
            await self.seen.put(json.loads(data))

    async def send(self, method: str, params: dict, request_id: int | None = 1) -> None:
        envelope = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            envelope["id"] = request_id
        async with self.http.post(f"{self.base}{self.post_to}", json=envelope) as response:
            assert response.status == 202, await response.text()

    async def raw(self, envelope: dict) -> None:
        """Post an envelope as it is, which is how an answer to a question is sent."""
        async with self.http.post(f"{self.base}{self.post_to}", json=envelope) as response:
            assert response.status == 202, await response.text()

    async def call(self, method: str, params: dict, request_id: int = 1) -> dict:
        await self.send(method, params, request_id)
        while True:
            message = await asyncio.wait_for(self.seen.get(), 5)
            if message.get("id") == request_id:
                return message

    async def close(self) -> None:
        if self.reading is not None:
            self.reading.cancel()
        if self.stream is not None:
            self.stream.close()
        await self.http.close()


@contextmanager
def docker(*, image: str, publish: int, **options: str | tuple[str, ...]) -> Iterator[int]:
    """Run a test container and yield its local TCP port."""
    name = f"mcp-test-{uuid.uuid4().hex}"

    def run(*args: str, timeout: int = 5) -> str:
        try:
            result = subprocess.run(
                ["docker", *args], capture_output=True, text=True, timeout=timeout, check=True
            )
        except (OSError, subprocess.SubprocessError) as exc:
            pytest.skip(f"Docker {args[0]} failed for {image}: {exc}")
        return result.stdout.strip()

    run("info", "--format", "{{.ServerVersion}}")
    flags = []
    for key, values in options.items():
        for value in (values,) if isinstance(values, str) else values:
            flags.append(f"--{key.replace('_', '-')}={value}")
    started = False
    try:
        run(
            "run",
            "--detach",
            "--rm",
            "--name",
            name,
            "--publish",
            f"127.0.0.1::{publish}",
            *flags,
            image,
            timeout=120,
        )
        started = True
        address = run("port", name, f"{publish}/tcp")
        yield int(address.rsplit(":", 1)[1])
    finally:
        subprocess.run(
            ["docker", "rm", "--force", "--volumes", name],
            capture_output=True,
            timeout=10,
            check=started,
        )


def wait_for_service(probe: Callable[[], object], error: type[Exception], service: str) -> None:
    """Wait for a test database to accept a request."""
    deadline = time.monotonic() + 15
    while True:
        try:
            probe()
            return
        except error as exc:
            if time.monotonic() >= deadline:
                pytest.skip(f"{service} did not become ready: {exc}")
        time.sleep(0.1)
