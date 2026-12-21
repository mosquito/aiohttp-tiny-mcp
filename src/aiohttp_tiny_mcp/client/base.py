"""Shared client request building, result parsing, and elicitation handling."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from aiohttp_tiny_mcp.protocol.adapter import Adapter
from aiohttp_tiny_mcp.protocol.core import (
    ClientProfile,
    InputRequest,
    Operation,
    uses_sampling_tools,
)
from aiohttp_tiny_mcp.protocol.models import (
    TASK_ID_KEY,
    CallToolParams,
    CallToolResult,
    CompleteArgument,
    CompleteParams,
    CompleteRef,
    CompleteResult,
    GetPromptParams,
    GetPromptResult,
    Implementation,
    ListenNotifications,
    ListenParams,
    ListParams,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    MethodFilter,
    Page,
    Params,
    PromptDef,
    ReadResourceParams,
    ReadResourceResult,
    ResourceDef,
    ResourceTemplateDef,
    SetLevelParams,
    SubscribeParams,
    TaskState,
    TextContent,
    ToolDef,
)
from aiohttp_tiny_mcp.protocol.selection import AdapterSet

log = logging.getLogger(__name__)

Elicitor = Callable[[InputRequest], Awaitable[Mapping[str, Any]]]

CompletionProvider = Callable[[InputRequest], Awaitable[Mapping[str, Any]]]
"""Provide a model completion for a server request."""

SAMPLING_METHOD = "sampling/createMessage"

ASK_ROUNDS = 8

ACKNOWLEDGED = "notifications/subscriptions/acknowledged"

UNSUPPORTED_VERSION = -32022
INVALID_REQUEST = -32600


class ClientError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class TransportError(ClientError):
    """The transport gave no MCP reply.

    Over HTTP, `data["status"]` holds the status of a reply that is not JSON.
    """


@dataclass(frozen=True, slots=True)
class ClientTask:
    """Use the task interface that the server selected for this call."""

    id: str
    _client: BaseClient
    _native: bool

    async def _tool(self, name: str, **arguments: Any) -> CallToolResult:
        result = await self._client.call_tool(name, {"task_id": self.id, **arguments})
        if not isinstance(result, CallToolResult):
            raise TransportError(-32000, f"Unexpected reply from {name}")
        if result.is_error:
            message = " ".join(
                block.text for block in result.content if isinstance(block, TextContent)
            )
            raise ClientError(-32000, message or f"{name} failed")
        return result

    async def get(self) -> TaskState:
        """Read the state once, including any questions or final result."""
        if self._native:
            state = await self._client.request_method("tasks/get", {"taskId": self.id})
            return TaskState.model_validate(state)
        result = await self._tool("mcp_task_get", state=True)
        if result.structured_content is not None:
            return TaskState.model_validate(result.structured_content)
        if len(result.content) == 1 and isinstance(result.content[0], TextContent):
            return TaskState.model_validate_json(result.content[0].text)
        raise TransportError(-32000, "Missing task state")

    async def update(self, answers: Mapping[str, Mapping[str, Any]]) -> None:
        """Send answers with the keys from TaskState.input_requests."""
        if self._native:
            await self._client.request_method(
                "tasks/update", {"taskId": self.id, "inputResponses": answers}
            )
        else:
            await self._tool("mcp_task_update", input_responses=answers)

    async def cancel(self) -> None:
        """Request cancellation of this task."""
        if self._native:
            await self._client.request_method("tasks/cancel", {"taskId": self.id})
        else:
            await self._tool("mcp_task_cancel")


def is_error(error: Any) -> bool:
    """Return whether `error` is a JSON-RPC error object: a mapping with an integer code."""
    return isinstance(error, Mapping) and type(error.get("code")) is int


AdapterChoice = Adapter | AdapterSet | str | None
"""How a client selects its protocol revision.

An `Adapter` or a revision string selects one revision. An `AdapterSet`
makes the client negotiate among the revisions of the set. `None` makes the
client negotiate among all revisions that this package supports.
"""


class BaseClient(ABC):
    def __init__(
        self,
        adapter: AdapterChoice = None,
        *,
        client_info: Implementation | None = None,
        on_ask: Elicitor | None = None,
        on_completion: CompletionProvider | None = None,
        completion_tools: bool = False,
        on_notification: Callable[[Mapping[str, Any]], Any] | None = None,
        log_level: str | None = None,
        extensions: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        if isinstance(adapter, str):
            adapter = AdapterSet.default().by_version[adapter]
        #: The revisions to negotiate among. `None` when the caller selected one.
        self.adapters: AdapterSet | None = None
        if not isinstance(adapter, Adapter):
            self.adapters = adapter if adapter is not None else AdapterSet.default()
            # The first request of a negotiation is the probe of the newest revision.
            adapter = (self.adapters.modern or self.adapters.handshake)[0]
        self.adapter: Adapter = adapter
        #: The revision in use after `initialize()`. `None` before that.
        self.negotiated: str | None = None
        self.client_info = client_info or Implementation(
            name="aiohttp-tiny-mcp-client", version="0.1.0"
        )
        self.log_level = log_level
        self.on_ask = on_ask
        #: Answers `sampling/createMessage` with a completion. `None` declares no
        #: `sampling` capability, so the server does not ask for one.
        self.on_completion = on_completion
        self.completion_tools = completion_tools
        self.on_notification = on_notification
        #: The extensions that this client declares, each with its settings.
        #: A revision without native extensions does not send them.
        self.extensions: Mapping[str, Mapping[str, Any]] = {
            name: dict(settings) for name, settings in (extensions or {}).items()
        }
        self.next_id_counter = 0
        self.tool_definitions: dict[str, ToolDef] = {}
        self.accepted: Mapping[str, Any] = {}

    @property
    def capabilities(self) -> Mapping[str, Any]:
        """Declare the wire capabilities that this client can answer."""
        found: dict[str, Any] = {}
        if self.on_ask is not None or self.adapter.can_ask:
            found["elicitation"] = {}
        if self.on_completion is not None:
            found["sampling"] = {"tools": {}} if self.completion_tools else {}
        if self.extensions and self.adapter.supports_extensions:
            found["extensions"] = {name: dict(item) for name, item in self.extensions.items()}
        return found

    def answerer(self, method: Any) -> Callable[[InputRequest], Awaitable[Any]] | None:
        """What answers this method, or `None` where this client cannot answer it."""
        if method == SAMPLING_METHOD:
            return self.on_completion
        if method == "elicitation/create":
            return self.on_ask
        return None

    def can_answer(self, requests: Mapping[str, InputRequest]) -> bool:
        """Whether this client can answer every request of one round."""
        return all(
            self.answerer(request.get("method")) is not None
            and (self.completion_tools or not uses_sampling_tools(request))
            for request in requests.values()
        )

    async def answer_request(self, request: InputRequest) -> Mapping[str, Any]:
        """Answer one server request with whatever this client has for that method."""
        answer = self.answerer(request.get("method"))
        assert answer is not None, request.get("method")
        return await answer(request)

    @property
    def profile(self) -> ClientProfile:
        """Client identity, capabilities, and desired log level for the adapter."""
        return ClientProfile(
            info=self.client_info, capabilities=self.capabilities, log_level=self.log_level
        )

    def next_id(self) -> int:
        self.next_id_counter += 1
        return self.next_id_counter

    @abstractmethod
    def exchange(
        self, envelope: dict[str, Any], *, method: str, name: str | None
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield messages as they arrive; waiting for EOF would deadlock pushed questions."""

    @abstractmethod
    async def send_notification(self, envelope: dict[str, Any], *, method: str) -> None:
        """Send a notification envelope (no `id`); no reply is expected."""

    @abstractmethod
    async def reply(self, envelope: dict[str, Any]) -> None:
        """Answer a request the server made. Carries no reply of its own."""

    def stream_notifications(
        self, *, last_event_id: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Open a separate legacy notification channel, if the transport supports one."""
        raise NotImplementedError(
            f"{type(self).__name__} has no separate stream to read notifications on"
        )

    def answers(self, frame: Mapping[str, Any], request_id: Any) -> bool:
        """Match the request id, accepting null for errors raised before the server read it."""
        if "result" not in frame and "error" not in frame:
            return False
        return frame.get("id") == request_id or ("error" in frame and frame.get("id") is None)

    async def incoming(self, frame: Mapping[str, Any]) -> None:
        """Handle one message that is not the reply being waited for."""
        if frame.get("id") is None:
            if self.on_notification is not None:
                await_me = self.on_notification(frame)
                if isinstance(await_me, Awaitable):
                    await await_me
            return
        pushed: InputRequest = {
            "method": frame.get("method"),
            "params": frame.get("params") or {},
        }
        if frame.get("method") is None or not self.can_answer({"": pushed}):
            await self.reply(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "error": {
                        "code": -32601,
                        "message": f"unsupported: {frame.get('method')}",
                    },
                }
            )
            return
        answer = await self.answer_request(pushed)
        await self.reply({"jsonrpc": "2.0", "id": frame["id"], "result": dict(answer)})

    async def request(
        self, operation: Operation, params: Params, *, name: str | None = None
    ) -> dict[str, Any]:
        method = self.adapter.method_for(operation)
        if method is None:
            raise ValueError(f"{self.adapter.version} does not expose {operation}")
        return await self.request_method(method, params, name=name)

    async def request_method(
        self,
        method: str,
        params: Params | Mapping[str, Any] | None = None,
        *,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Call a named method, including extensions, with protocol metadata and headers.

        Check server discovery for the extension before using its methods.
        Results are returned as wire dictionaries; RPC errors raise ClientError.
        """
        if not isinstance(params, Params):
            params = Params.model_validate(dict(params or {}))
        params = self.adapter.client_decorate_params(params, self.profile)
        envelope = {
            "jsonrpc": "2.0",
            "id": self.next_id(),
            "method": method,
            "params": params.wire(),
        }
        if name is None and method.startswith("tasks/"):
            # A task method mirrors the task id in the name header.
            task_id = envelope["params"].get("taskId")
            name = task_id if isinstance(task_id, str) else None
        body = None
        async for frame in self.exchange(envelope, method=method, name=name):
            if self.answers(frame, envelope["id"]):
                body = frame
                break
            await self.incoming(frame)
        if body is None:
            raise TransportError(-32000, f"{method} ended without a reply")
        if "error" in body:
            error = body["error"]
            if not is_error(error):
                raise TransportError(-32000, f"{method} got a malformed JSON-RPC error")
            raise ClientError(error["code"], str(error.get("message", "")), error.get("data"))
        return body["result"]

    async def notify(self, method: str, params: Params | Mapping[str, Any]) -> None:
        """Send a notification without a request id or reply."""
        if not isinstance(params, Params):
            params = Params.model_validate(dict(params))
        params = self.adapter.client_decorate_params(params, self.profile)
        envelope = {"jsonrpc": "2.0", "method": method, "params": params.wire()}
        await self.send_notification(envelope, method=method)

    def forget_session(self) -> None:  # noqa: B027 -- optional for a transport
        """Drop the session state of a revision that the client stops using."""

    async def initialize(self) -> dict[str, Any]:
        """Open the connection. Negotiate the revision first if the caller selected none.

        The negotiation runs one time. A later call uses the negotiated revision.
        """
        if self.adapters is not None and self.negotiated is None:
            result = await negotiate(self, self.adapters)
        else:
            result = await self.handshake()
        self.negotiated = self.adapter.version
        return result

    async def handshake(self) -> dict[str, Any]:
        """Open the connection with the current adapter, without negotiation."""
        params = self.adapter.client_handshake_params(self.profile)
        result = await self.request(Operation.DESCRIBE, params)
        complete_method = self.adapter.method_for(Operation.HANDSHAKE_COMPLETE)
        if complete_method is not None:
            await self.notify(complete_method, Params())
        if self.log_level is not None:
            await self.set_log_level(self.log_level)
        return result

    async def set_log_level(self, level: str) -> None:
        """Request this severity and above, via session state or per-request metadata."""
        if self.adapter.method_for(Operation.SET_LOG_LEVEL) is not None:
            await self.request(Operation.SET_LOG_LEVEL, SetLevelParams(level=level))
        self.log_level = level

    async def pages(self, operation: Operation) -> AsyncIterator[dict[str, Any]]:
        """Every page of a listing, following `nextCursor` to the end."""
        cursor: str | None = None
        while True:
            result = await self.request(operation, ListParams(cursor=cursor))
            yield result
            cursor = result.get("nextCursor")
            if not cursor:
                return

    async def list_tools(self) -> list[ToolDef]:
        tools: list[ToolDef] = []
        async for result in self.pages(Operation.LIST_TOOLS):
            tools += ListToolsResult.model_validate(result).tools
        self.tool_definitions = {tool.name: tool for tool in tools}
        return tools

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: Any = None,
        tool_definition: ToolDef | None = None,
    ) -> CallToolResult | dict[str, Any]:
        if tool_definition is not None:
            self.tool_definitions[name] = tool_definition
        result, needs_input = await self.request_with_input(
            Operation.CALL_TOOL,
            name,
            arguments,
            input_responses=input_responses,
            request_state=request_state,
        )
        if needs_input or result.get("resultType") == "task":
            # A task or a request for input is returned as it arrived.
            return result
        return CallToolResult.model_validate(result)

    async def iter_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        tool_definition: ToolDef | None = None,
    ) -> AsyncIterator[Any]:
        """Yield items from a paged tool. Request each page only when needed."""
        params = arguments.copy()
        while True:
            result = await self.call_tool(name, params, tool_definition=tool_definition)
            if self.task(result) is not None:
                raise ClientError(
                    -32000, f"Tool {name!r} returned a task instead of a page", result
                )
            if isinstance(result, dict):
                raise ClientError(
                    -32000, f"Tool {name!r} requires input with no matching callback", result
                )
            if result.is_error:
                message = " ".join(
                    block.text for block in result.content if isinstance(block, TextContent)
                )
                raise ClientError(-32000, message or f"{name} failed")
            try:
                if result.structured_content is not None:
                    page = Page.model_validate(result.structured_content)
                elif len(result.content) == 1 and isinstance(result.content[0], TextContent):
                    page = Page.model_validate_json(result.content[0].text)
                else:
                    raise ClientError(-32000, f"Tool {name!r} did not return a page")
            except ValidationError as exc:
                raise ClientError(-32000, f"Tool {name!r} returned an invalid page") from exc
            del result
            if page.next_cursor is not None and page.next_cursor == params.get("cursor"):
                raise ClientError(-32000, f"Tool {name!r} repeated the cursor")
            for item in page.items:
                yield item
            if page.next_cursor is None:
                return
            params["cursor"] = page.next_cursor
            del page

    def task(self, result: CallToolResult | dict[str, Any]) -> ClientTask | None:
        """Get the task from a tool reply. An immediate result has no task."""
        if isinstance(result, CallToolResult):
            if result.is_error or result.meta is None:
                return None
            task_id = (result.meta.model_extra or {}).get(TASK_ID_KEY)
            if isinstance(task_id, str):
                return ClientTask(task_id, self, False)
        elif result.get("resultType") == "task" and isinstance(result.get("taskId"), str):
            return ClientTask(result["taskId"], self, True)
        return None

    async def request_with_input(
        self,
        operation: Literal[Operation.CALL_TOOL, Operation.GET_PROMPT],
        name: str,
        arguments: dict[str, Any],
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: Any = None,
    ) -> tuple[dict[str, Any], bool]:
        """Return a tool or prompt result and whether it needs an answer from the caller."""
        answers = dict(input_responses or {})
        state = request_state
        params_type = CallToolParams if operation is Operation.CALL_TOOL else GetPromptParams
        for _ in range(ASK_ROUNDS):
            params = params_type(
                name=name,
                arguments=arguments,
                input_responses=answers or None,
                request_state=state,
            )
            result = await self.request(operation, params, name=name)
            if operation is Operation.GET_PROMPT and not self.adapter.can_ask:
                return result, False
            asked = self.adapter.client_input_requests(result)
            if asked is None:
                return result, False
            requests, state = asked
            if not self.can_answer(requests):
                return result, True
            # Send the previous answers again when the handler starts a new round.
            for key, request in requests.items():
                answers[key] = dict(await self.answer_request(request))
        raise ClientError(-32000, f"{name} still asking after {ASK_ROUNDS} rounds")

    async def listen(
        self,
        *,
        resources: Sequence[str] = (),
        tools_changed: bool = False,
        prompts_changed: bool = False,
        resources_changed: bool = False,
        methods: Sequence[str | MethodFilter | Mapping[str, Any]] = (),
        extra: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield changes until cancelled, via a request stream or legacy resource subscriptions.

        `methods` names the extension broadcasts to relay: a method name for
        every event of it, or `MethodFilter(method, topics)` (a mapping of
        the same shape will do) for the topics of a multicast. A legacy
        stream carries every broadcast the server declares, so there it is
        not sent.

        `extra` adds the listen keys of extensions to the request, for
        example `{"taskIds": [task_id]}` for the Tasks extension. A legacy
        stream does not carry these notifications, so there it is not sent.
        """
        wanted = ListenNotifications(
            tools_list_changed=tools_changed,
            prompts_list_changed=prompts_changed,
            resources_list_changed=resources_changed,
            resource_subscriptions=list(resources),
            methods=[
                entry if isinstance(entry, str | MethodFilter) else MethodFilter(**entry)
                for entry in methods
            ],
            **dict(extra or {}),
        )
        method = self.adapter.method_for(Operation.LISTEN)
        if method is not None:
            async for frame in self.listen_in_one_request(method, wanted):
                yield frame
            return
        for uri in resources:
            await self.request(Operation.SUBSCRIBE, SubscribeParams(uri=uri), name=uri)
        # Legacy list changes are enabled by the handshake capabilities.
        async for frame in self.stream_notifications():
            if "method" in frame and frame.get("id") is None:
                yield frame

    async def listen_in_one_request(
        self, method: str, wanted: ListenNotifications
    ) -> AsyncIterator[dict[str, Any]]:
        params = self.adapter.client_decorate_params(
            ListenParams(notifications=wanted), self.profile
        )
        envelope = {
            "jsonrpc": "2.0",
            "id": self.next_id(),
            "method": method,
            "params": params.wire(),
        }
        async for frame in self.exchange(envelope, method=method, name=None):
            if frame.get("id") == envelope["id"]:
                return  # the request answered, so the subscription is over
            if frame.get("method") == ACKNOWLEDGED:
                # Keep acknowledgment details separate from change notifications.
                self.accepted = (frame.get("params") or {}).get("notifications") or {}
                continue
            if "method" in frame:
                yield frame

    async def list_resources(self) -> list[ResourceDef]:
        found: list[ResourceDef] = []
        async for result in self.pages(Operation.LIST_RESOURCES):
            found += ListResourcesResult.model_validate(result).resources
        return found

    async def list_resource_templates(self) -> list[ResourceTemplateDef]:
        """The address templates a server offers, from every page of the listing.

        A template names its variables in RFC 6570 syntax. Fill them in, then
        read the address with `read_resource`.
        """
        found: list[ResourceTemplateDef] = []
        async for result in self.pages(Operation.LIST_RESOURCE_TEMPLATES):
            found += ListResourceTemplatesResult.model_validate(result).resource_templates
        return found

    async def read_resource(self, uri: str) -> ReadResourceResult:
        result = await self.request(Operation.READ_RESOURCE, ReadResourceParams(uri=uri), name=uri)
        return ReadResourceResult.model_validate(result)

    async def list_prompts(self) -> list[PromptDef]:
        found: list[PromptDef] = []
        async for result in self.pages(Operation.LIST_PROMPTS):
            found += ListPromptsResult.model_validate(result).prompts
        return found

    async def get_prompt(self, name: str, arguments: dict[str, str]) -> GetPromptResult:
        result, needs_input = await self.request_with_input(Operation.GET_PROMPT, name, arguments)
        if needs_input:
            raise ClientError(
                -32000, f"Prompt {name!r} requires input with no matching callback", result
            )
        return GetPromptResult.model_validate(result)

    async def complete(self, ref: dict[str, Any], argument: dict[str, str]) -> CompleteResult:
        params = CompleteParams(ref=CompleteRef(**ref), argument=CompleteArgument(**argument))
        result = await self.request(Operation.COMPLETE, params)
        return CompleteResult.model_validate(result)


def supported_versions(error: ClientError, offered: str) -> list[str] | None:
    """Return the revisions that a refusal of the `offered` revision names in `data.supported`.

    A refusal of a revision has the code `-32022`. An older revision has no
    such code: its refusal has the code `-32600` and holds `supported` together
    with the offered revision in `requested`. The `supported` field of any
    other error is not a list of revisions.
    """
    if not isinstance(error.data, Mapping):
        return None
    older = error.code == INVALID_REQUEST and error.data.get("requested") == offered
    if error.code != UNSUPPORTED_VERSION and not older:
        return None
    supported = error.data.get("supported")
    if not isinstance(supported, list) or not all(isinstance(v, str) for v in supported):
        return None
    return list(supported)


def refuses_modern(error: ClientError) -> bool:
    """Return whether `error` shows that the server does not serve the probed revision.

    A JSON-RPC error and an HTTP 4xx reply without a JSON-RPC message are such
    evidence. A reply that never arrived and an HTTP 5xx reply are not: they
    propagate.
    """
    if not isinstance(error, TransportError):
        return True
    status = error.data.get("status") if isinstance(error.data, Mapping) else None
    return isinstance(status, int) and 400 <= status < 500


def evidence(error: ClientError) -> str:
    """Describe a refusal for the log without the reply body, which can hold a credential."""
    status = error.data.get("status") if isinstance(error.data, Mapping) else None
    if isinstance(error, TransportError) and status is not None:
        return f"HTTP {status}"
    return f"JSON-RPC error {error.code}"


def first_shared(known: Mapping[str, Adapter], named: Sequence[str] | None) -> str | None:
    """Return the newest revision of `known` that `named` contains."""
    return next((version for version in known if version in (named or ())), None)


async def open_handshake(
    client: BaseClient, handshake: Mapping[str, Adapter], named: Sequence[str] | None
) -> dict[str, Any]:
    """Run the `initialize` handshake on the newest revision that the server names.

    Use the newest handshake revision when the server named none. If the server
    refuses it and names another revision that this client has, try that one.
    """
    version = first_shared(handshake, named) or next(iter(handshake))
    for attempt in range(2):
        client.forget_session()
        client.adapter = handshake[version]
        try:
            return await client.handshake()
        except ClientError as refusal:
            other = first_shared(handshake, supported_versions(refusal, version))
            if other is None or other == version or attempt != 0:
                raise
            version = other
    raise AssertionError("each round of the handshake returns or raises")


async def negotiate(client: BaseClient, adapters: AdapterSet) -> dict[str, Any]:
    """Select the adapter of `client` from what the server answers, and open the connection.

    Probe the newest revision without a handshake first. That probe is the
    first request of such a revision, thus a server that serves it pays no
    added request. Fall back to the `initialize` handshake when the server
    refuses the probe. The handshake uses the newest revision that the server
    named in its refusal and that this client has.

    An error that is not evidence about the revision propagates. The client
    does not fall back after a connection error.
    """
    modern = {adapter.version: adapter for adapter in adapters.modern}
    handshake = {adapter.version: adapter for adapter in adapters.handshake}
    if not modern:
        return await open_handshake(client, handshake, None)

    version = next(iter(modern))
    for attempt in range(2):
        # A session id of a refused request must not go to the next request.
        client.forget_session()
        client.adapter = modern[version]
        try:
            result = await client.handshake()
        except ClientError as refusal:
            if not refuses_modern(refusal):
                raise
            named = supported_versions(refusal, version)
            shared = first_shared(modern, named)
            if refusal.code == UNSUPPORTED_VERSION and shared is not None and attempt == 0:
                version = shared
                continue
            if not handshake or (named is not None and first_shared(handshake, named) is None):
                # The server serves only revisions that this client does not have.
                raise
            log.warning("the server refused %s (%s), using a handshake", version, evidence(refusal))
        else:
            listed = result.get("supportedVersions") if isinstance(result, Mapping) else None
            # A list that is not a list of strings names no revision.
            well_formed = isinstance(listed, list) and all(isinstance(v, str) for v in listed)
            named = list(listed) if well_formed else None
            if named is not None and version in named:
                return result
            # The server answered the probe, but it does not list the probed revision.
            shared = first_shared(modern, named)
            if shared is not None and attempt == 0:
                version = shared
                continue
            if not handshake or (named is not None and first_shared(handshake, named) is None):
                raise ClientError(
                    UNSUPPORTED_VERSION,
                    "the server lists no protocol revision that this client supports",
                    data={"supported": named or [], "requested": version},
                )
            log.warning("the server does not list %s, using a handshake", version)

        try:
            return await open_handshake(client, handshake, named)
        except ClientError as refusal:
            # This code from the handshake shows that the connection already
            # uses a revision without a handshake. Probe that revision one time.
            offered = client.adapter.version
            shared = first_shared(modern, supported_versions(refusal, offered))
            if refusal.code != UNSUPPORTED_VERSION or shared is None or attempt != 0:
                raise
            version = shared
    raise AssertionError("each round of the negotiation returns or raises")
