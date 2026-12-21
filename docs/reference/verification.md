# How this is verified

The checks below cover protocol revisions, transports, shared state, and
extensions. Executable documentation examples run in the same test suite.

## The parametrized suite

- **Method map.** Every operation an adapter exposes round-trips:
  `operation_for(method_for(op)) is op`.
- **Failure map.** Every `FailureKind` produces the code and status its revision
  defines, and the mapping is total.
- **Projection.** Legacy tool definitions omit fields the revision lacks.
  A tool with a newer minimum revision has no legacy definition.
- **Header rules.** Required headers are enforced or ignored exactly as
  specified, and encoded values are decoded before comparison.
- **Selection.** Tests cover version hints, fallback, and refusal.
- **Listings and cache hints.** Listings reflect current declarations. Cacheable
  results carry revision-specific freshness fields.
- **Against the published types.** Each adapter's method map is compared, per
  revision, with the client-to-server methods of the `mcp-types` distribution,
  and the advertised capabilities are compared with the `2025-11-25` and
  `2026-07-28` capability models. A method this package does not decode is listed
  with its reason, and the comparison uses set equality, so a reason that stops
  applying also fails. A revision the source adds fails the suite until the
  adapters follow. `mcp-types` is a test dependency; nothing in `src` imports it.

Cross-adapter, the same registry called through every revision produces
semantically equivalent results, and batch input is accepted by exactly the
adapters that allow it. On `2025-03-26`, stdio and Streamable HTTP return
one array per batch. A batch of notifications has no response.

## Our client against our server

The bundled `Client` exercises tool calls, progress, and change notifications
over real sockets across revisions.

## Independent implementations

Our own client agreeing with our own server proves only that they agree. The
suite therefore also drives the server with the official `mcp` SDK's
`ClientSession`, and drives a real SDK server with our client.

Those checks are where several assumptions were corrected. The SDK opens the
`GET` notification stream only once a session id has been issued; it delivers a
parsed notification rather than an envelope; it sets the `elicitation`
capability only when a callback is actually configured; and its HTTP+SSE client
posts one message at a time, which is why the message endpoint answers before
its handler runs. None of that is in the specification, and all of it matters.

The rules this package applies to a declaration are checked against the SDK's
implementation of the same rule, so a divergence is either caught or declared.
A tool name is refused here exactly where the SDK calls it invalid. Every
resource URI this package serves also parses in the SDK's RFC 6570 parser,
because this syntax is a subset of it. A URI that is structurally wrong is
refused by both. The three forms the SDK accepts and this package does not
are listed with their reason, and a change on either side fails the suite.

## Two stacks in four processes

Every check above runs inside one process, where a shared store is indistinguishable
from a Python dictionary. The claim that a request can land on any worker needs
more than that, so one suite starts four servers in four processes -- two of
this package and two of the official SDK -- over one SQLite file, and plugs it
into each stack through that stack's own extension points: `SessionStore` and
`Hub` here, `RequestStateSecurity(keys=...)`, `SubscriptionBus` and `EventStore`
there. It confirms by PID that each pair really is two processes, then begins
work on one node and finishes it on the other. A fifth SDK node shares the file
but not the key, to separate what the store carries from what the client does.

This is also what measures the comparison in
[deployment design](../pieces.md#why-store-and-hub-exist) rather than asserting it:
round-trip state and change events cross processes on both stacks, and a
session with a handshake crosses on this one only. It found the defect that
made the difference visible in the first place -- an SSE `data:` line with no
payload, which the SDK writes to prime a stream and this package's client read
as JSON.

## Official server conformance suite

The [conformance job](https://github.com/mosquito/aiohttp-tiny-mcp/blob/master/.github/workflows/tests.yml)
runs the [official suite](https://github.com/modelcontextprotocol/conformance)
against a local HTTP server on each pull request. It runs the active scenarios
for `2025-11-25` and `2026-07-28` separately. Each revision has a list of
expected failures in `tests/protocol/conformance/`. A new failure or a pass
on that list fails the job. The artifacts contain the individual checks.

To run the same checks locally, install Node.js with `npx` and select a revision.

```bash
uv run --locked --no-dev tests/protocol/conformance/server.py 2025-11-25
uv run --locked --no-dev tests/protocol/conformance/server.py 2026-07-28
```

The Python script starts the server on a free loopback port and stops it
when the suite exits. It writes reports to `build/conformance/<revision>/` and
returns the exit code of the suite.

## The documentation

The executable Python examples run under
[markdown-pytest](https://pypi.org/project/markdown-pytest/).
See [Testing a server](../guide/testing.md) for the test setup.

That is not only a guard against rot. Writing this documentation found three
real defects: a client that never returned the session id a server issued, a
client that could not read a JSON-RPC error carrying `id: null`, and a `listen`
that yielded one extra message on `2026-07-28` and nothing equivalent elsewhere.

## Running it

Tests are grouped by subsystem under `tests/`. The root `conftest.py` provides
fixtures shared across groups.
Console browser tests run in `tests/browser/`, with one Chromium process per
session and a separate browser context for each test.

```bash
uv sync --all-groups --all-extras
uv run playwright install chromium
uv run pytest          # tests, documentation and README
uv run ruff format --check .
uv run ruff check .
uv run ty check src/ examples/
uv run sphinx-build -W --keep-going -b html docs docs/_build
```

## Not implemented

**Roots.** The `file://` model does not provide access to a remote client's
filesystem. See [why roots are omitted](parity.md#deliberate-omissions).

**A built-in MCP Apps implementation.** The generic extension API and the
Skills loader are available; see [Extensions and skills](../guide/extensions.md).
That API does not implement MCP Apps rendering.

**Parts of the Tasks extension.** Clients can create, poll and cancel tasks
and [listen for task changes](../guide/tasks.md#listen-for-the-state-of-a-task).
Clients can also [answer task questions](../guide/tasks.md#ask-a-question-during-a-task).
The experimental Tasks of `2025-11-25` are not implemented.

**Inbound progress notifications.** The server emits `notifications/progress`
and never consumes one. A client reports progress only against a request that
carried a progress token, and the completion and elicitation requests this server
sends carry none, so a conforming client has nothing to report against. See
[Notifications](../guide/notifications.md).
It is a declared difference in the comparison against the published types, and so
is `notifications/cancelled`, which stdio handles before adapter dispatch.

## Extension coverage

`tests/extensions/test_extensions.py` checks method dispatch over HTTP and stdio,
dependency cleanup, metadata checks, and registration conflicts.
`tests/extensions/test_skills.py` checks file bytes against manifests, nested
skills, pagination, startup validation, and snapshots. It also checks that
`resources/directory/read` lists only direct children in the snapshot.

`tests/extensions/test_extension_forms.py` checks, on every revision, that a
method is callable by its name, that a resource keeps its declared address, and
that the tools of an extension follow the visibility rule.
See [Extensions for each client](../guide/extension-compatibility.md).
