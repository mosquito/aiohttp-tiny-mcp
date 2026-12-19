"""Runnable demo server exercising every registration kind.

    uv run python examples/demo.py
    uv run python examples/demo.py --stdio

For manual model completions, open http://127.0.0.1:8080/console. Select
"Can answer for a model", connect, and call "summarize". Enter the model
completion in the dialog. Decline the request to test a refusal.

The server installs two extensions. Skills: the directory examples/skills holds
one skill. Each client finds it in the resource skills://list and reads its
instructions at skill://demo-server/SKILL.md. Tasks: call "build_report" to get
a task that takes some seconds, then read it with tasks/get or with the tool
"mcp_task_get".

Then, for a 2026-07-28 client:
    curl localhost:8080/mcp -H 'Content-Type: application/json' \\
        -H 'Accept: application/json, text/event-stream' \\
        -H 'MCP-Protocol-Version: 2026-07-28' \\
        -H 'Mcp-Method: server/discover' \\
        -d '{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{
             "io.modelcontextprotocol/protocolVersion":"2026-07-28",
             "io.modelcontextprotocol/clientCapabilities":{}}}}'

Or a legacy client:
    curl localhost:8080/mcp -H 'Content-Type: application/json' \\
        -H 'Accept: application/json, text/event-stream' \\
        -d '{"jsonrpc":"2.0","id":1,"method":"initialize",
             "params":{"protocolVersion":"2025-11-25"}}'
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from pathlib import Path

from aiohttp import web
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Endpoint,
    Exchange,
    Icons,
    MemoryHub,
    MemorySessionStore,
    Registry,
    TaskHandle,
    TaskMaybe,
    Text,
    elicit,
    namespace,
    run_stdio,
)
from aiohttp_tiny_mcp.console import Console
from aiohttp_tiny_mcp.extensions.skills import Skills
from aiohttp_tiny_mcp.extensions.tasks import Tasks
from aiohttp_tiny_mcp.protocol.models import CompleteParams
from aiohttp_tiny_mcp.storage.hub import NOTIFICATIONS, topic


class Pool:
    async def query(self, sql: str) -> str:
        return f"rows for {sql!r}"


POOL = web.AppKey("pool", Pool)


async def pool_ctx(app: web.Application) -> AsyncIterator[None]:
    app[POOL] = Pool()
    yield


class User:
    def __init__(self, name: str) -> None:
        self.name = name


USER: web.RequestKey[str] = web.RequestKey("user", str)


async def current_user(ex: Exchange) -> User:
    name = ex.request.get(USER, "anon") if isinstance(ex.request, web.Request) else "anon"
    return User(name)


hub = MemoryHub()
registry = Registry(
    "demo",
    "0.1.0",
    hub=hub,
    instructions="Toy server. Speaks every revision this package supports.",
    session_store=MemorySessionStore(),
    icons=[Icons.CODE],
    website_url="https://mosquito.github.io/aiohttp-tiny-mcp/",
)
registry.provide(Pool, POOL)
registry.provide(User, current_user)
registry.extension(Skills.from_directory(Path(__file__).parent / "skills"))
# Install Tasks before the tool that returns a task.
registry.extension(Tasks())


class Add(BaseModel):
    a: int
    b: int


class Sum(BaseModel):
    result: int


@registry.tool(icons=[Icons.PLUS])
async def add(args: Add) -> Sum:
    """Add two integers."""
    return Sum(result=args.a + args.b)


class Nothing(BaseModel):
    pass


class Passage(BaseModel):
    text: Text


@registry.tool(icons=[Icons.FILE])
async def summarize(args: Passage, ex: Exchange) -> str:
    """Ask the client's model to summarize text in one sentence."""
    completed = await ex.completion(
        messages=[{"role": "user", "content": {"type": "text", "text": args.text}}],
        max_tokens=128,
        system_prompt="Summarize the text in one sentence.",
        model_preferences={"speedPriority": 1.0},
        include_context="none",
        temperature=0.2,
    )
    return f"{completed.model}: {completed.text}"


SETTINGS: dict[str, bool] = {"debug": False}


@registry.resource("config://app", mime_type="application/json", icons=[Icons.GEAR])
async def config(args: Nothing) -> dict:
    """Application configuration."""
    return dict(SETTINGS)


class Debug(BaseModel):
    debug: bool


@registry.tool(icons=[Icons.GEAR])
async def set_debug(args: Debug) -> str:
    """Change the configuration and notify subscribers."""
    SETTINGS["debug"] = args.debug
    await hub.publish(
        topic(NOTIFICATIONS),
        {
            "jsonrpc": "2.0",
            "method": "notifications/resources/updated",
            "params": {"uri": "config://app"},
        },
    )
    return f"debug is now {args.debug}"


class UserRef(BaseModel):
    id: int


@registry.resource("db://users/{id}", name="user", mime_type="application/json", icons=[Icons.USER])
async def user_row(args: UserRef, pool: Pool) -> str:
    """One user by id. Template variables arrive as the args model."""
    return await pool.query(f"select * from users where id={args.id}")


class Review(BaseModel):
    language: str


@registry.prompt(icons=[Icons.CODE])
async def review(args: Review) -> str:
    """Ask for a code review."""
    return f"Please review this {args.language} code."


@registry.completions
async def completions(args: CompleteParams) -> list[str]:
    if args.ref.type == "ref/prompt" and args.argument.name == "language":
        return [x for x in ("python", "rust", "go") if x.startswith(args.argument.value)]
    return []


NO_SESSION = (
    "no session reached. On 2026-07-28 call session_open first and pass its "
    "handle; on a legacy revision the Mcp-Session-Id header carries one."
)


class Deploy(BaseModel):
    service: str


@registry.tool(icons=[Icons.UPLOAD])
async def deploy(args: Deploy, ex: Exchange) -> str:
    """Ask for confirmation before deploying."""
    confirm = await ex.ask("confirm", elicit(f"Deploy {args.service} to production?"))
    if not confirm.accepted:
        return f"did not deploy {args.service}: client sent {confirm.action}"
    return f"deployed {args.service}"


class SessionValue(BaseModel):
    key: str
    value: str
    handle: str | None = None


class SessionRef(BaseModel):
    handle: str | None = None


async def reach_session(ex: Exchange, handle: str | None):
    """The session this call means: the handle if given, else the request's own."""
    if handle is None:
        return ex.session
    return await ex.sessions.use(handle) if ex.sessions is not None else None


@registry.tool(icons=[Icons.PLUS])
async def session_open(args: Nothing, ex: Exchange) -> dict:
    """Create a session handle. Pass it to session_set/session_info on later calls, including on
    revisions without protocol sessions.
    """
    if ex.sessions is None:
        return {"handle": None, "reason": "this server has no session store"}
    session = await ex.sessions.open()
    return {"handle": session.id}


@registry.tool(icons=[Icons.FLOPPY_DISK])
async def session_set(args: SessionValue, ex: Exchange) -> str:
    """Store a value that outlives this request."""
    session = await reach_session(ex, args.handle)
    if session is None:
        return NO_SESSION
    await session.set(args.key, args.value)
    return f"session {session.id}: {args.key} = {args.value!r}"


@registry.tool(icons=[Icons.CIRCLE_INFO])
async def session_info(args: SessionRef, ex: Exchange) -> dict:
    """Show which session this call reaches, and what it holds."""
    session = await reach_session(ex, args.handle)
    if session is None:
        return {"session": None, "reason": NO_SESSION}
    return {"session": session.id, "values": dict(session.values)}


@registry.tool(streaming=True, icons=[Icons.PLAY])
async def slow_count(args: Add, ex: Exchange) -> str:
    """Report progress and messages before returning the count."""
    await ex.log("debug", f"counting from {args.a} to {args.b}", logger="slow_count")
    for i in range(args.a, args.b):
        await ex.progress(i - args.a, args.b - args.a)
        await asyncio.sleep(0.05)
    await ex.log("info", "done", logger="slow_count")
    return f"counted {args.b - args.a}"


class ReportRequest(BaseModel):
    pages: int = 5


class Report(BaseModel):
    pages: int
    words: int


async def write_report(pages: int) -> Report:
    """Write one page each second. This runs after the call returned."""
    for _ in range(pages):
        await asyncio.sleep(1)
    return Report(pages=pages, words=pages * 250)


@registry.tool(icons=[Icons.HOURGLASS_HALF])
async def build_report(args: ReportRequest, ex: Exchange) -> TaskHandle[Report]:
    """Write a report as a task. Read the result later with the task id."""
    return await ex.create_task(write_report(args.pages))


#: A report with more pages than this number becomes a task.
PAGES_AT_ONCE = 2


@registry.tool(icons=[Icons.HOURGLASS_HALF])
async def draft_report(args: ReportRequest, ex: Exchange) -> TaskMaybe[Report]:
    """Write a report. A report of 1 or 2 pages comes at once, a longer one as a task."""
    if args.pages <= PAGES_AT_ONCE or not ex.can_create_task:
        return Report(pages=args.pages, words=args.pages * 250)
    return await ex.create_task(write_report(args.pages))


@web.middleware
async def auth(request: web.Request, handler):
    request[USER] = request.headers.get("Authorization", "anon")
    return await handler(request)


@web.middleware
async def tenant(request: web.Request, handler):
    """Group demo callers by X-Tenant or request.remote.

    In production, use an authenticated account or token subject.
    """
    namespace.set(request.headers.get("X-Tenant") or request.remote)
    return await handler(request)


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdio", action="store_true", help="serve over stdio instead of HTTP")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.stdio:
        # stdout is reserved for the stdio protocol.
        logging.basicConfig(level=logging.INFO, stream=sys.stderr)
        asyncio.run(run_stdio(registry, app_state={POOL: Pool()}))
    else:
        logging.basicConfig(level=logging.INFO)
        # Enable protocol DEBUG logging without increasing aiohttp/asyncio verbosity.
        logging.getLogger("aiohttp_tiny_mcp").setLevel(logging.DEBUG)
        app = web.Application(middlewares=[auth, tenant])
        app.cleanup_ctx.append(pool_ctx)
        app.add_routes([web.get("/health", health)])
        Endpoint(
            registry,
            # Behind a reverse proxy, uncomment this and let the proxy check Origin.
            # trust_proxy_origin_validation=True,
        ).setup(app, "/mcp")
        Console(
            "/mcp",
            title="Demo MCP server",
            description=(
                "Every feature this package has, on one toy server: tools that ask, "
                "resources that change, sessions, progress and logging."
            ),
        ).setup(app, "/console")
        logging.info("console on http://127.0.0.1:8080/console")
        web.run_app(app, host="127.0.0.1", port=8080)
