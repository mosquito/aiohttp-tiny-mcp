"""Maps Operation to registry lookups and produces an Outcome. Knows nothing
about HTTP, headers or protocol versions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from aiohttp_tiny_mcp.auth import Principal
from aiohttp_tiny_mcp.extensions import ExtensionResult
from aiohttp_tiny_mcp.protocol.core import (
    LOG_LEVELS,
    QUESTIONS,
    Failure,
    FailureKind,
    NeedInput,
    NeedsInput,
    Operation,
    Outcome,
    Rejected,
    Value,
    failure_text,
)
from aiohttp_tiny_mcp.protocol.models import (
    CallToolResult,
    CompleteParams,
    CompleteResult,
    Completion,
    EmptyResult,
    GetPromptResult,
    ListParams,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    PromptDef,
    PromptMessage,
    ReadResourceResult,
    ResourceDef,
    ResourceTemplateDef,
    ResultModel,
    SetLevelParams,
    SubscribeParams,
    TaskHandle,
    TextContent,
    TextResourceContents,
    ToolDef,
    cache_ttl_milliseconds,
)

from .caching import Cache
from .exchange import Exchange, waiting_for
from .extension_tools import extension_tools, native_extensions, tools_depend_on_the_client
from .middleware import chain
from .registry import Registry
from .request_state import RequestStates, protect_request_state, restore_request_state
from .resource_auth import resource_refusal, visible_resource
from .resource_tools import (
    PROMPT_SCHEME,
    hidden_resources,
    prompt_address,
    prompt_addresses,
    prompt_modes,
    prompt_resources,
    prompts_as_resources,
    request_capabilities,
    resource_modes,
    tool_modes,
)
from .specs import ToolSpec
from .subscriptions import listen, subscribe, unsubscribe
from .task_tools import handle_result, task_forms


def prompt_result(value: Any) -> GetPromptResult:
    if isinstance(value, GetPromptResult):
        return value
    if isinstance(value, str):
        return GetPromptResult(
            messages=[PromptMessage(role="user", content=TextContent(text=value))]
        )
    return GetPromptResult(messages=list(value))


def refusal(spec: ToolSpec, principal: Principal | None) -> str | None:
    """Why this caller may not call this tool, or `None` where it may.

    A tool that names scopes is unreachable without a verified caller, on any
    transport. Over stdio there is no token to carry one, and silently
    allowing the call there would make the scope a comment.
    """
    if not spec.scopes:
        return None
    if principal is None:
        return (
            f"{spec.name} requires the scopes {', '.join(sorted(spec.scopes))}, and this "
            f"request carried no verified caller"
        )
    missing = principal.holds(spec.scopes)
    if missing:
        return f"{spec.name} requires the scope {', '.join(sorted(missing))}"
    return None


PUSH_ASK_ROUNDS = 8

Entry = TypeVar("Entry")


class Dispatcher:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry
        self.handler = chain(registry.middlewares, self.serve)

    @property
    def request_state(self) -> RequestStates:
        return self.registry.request_state

    async def run(self, ex: Exchange) -> Outcome:
        return await self.handler(ex)

    async def serve(self, ex: Exchange) -> Outcome:
        states = self.request_state
        if (
            self.registry.code_mode is not None
            and ex.call.operation is Operation.CALL_TOOL
            and ex.call.target == "code_mode"
        ):
            states = self.registry.code_mode.states
        resumed: str | None = None
        if ex.adapter.carries_state:
            resumed = ex.call.state if isinstance(ex.call.state, str) else None
            failure = await restore_request_state(ex.call, states)
            if failure is not None:
                return failure
        operation = ex.call.operation
        try:
            try:
                outcome = await self.dispatch(operation, ex)
            except NeedInput as e:
                outcome = await self.resolve_need_input(ex, e)
        except Rejected as e:
            outcome = e.failure
        except Exception as e:  # noqa: BLE001 -- last resort, see the per-operation handlers
            outcome = Failure(FailureKind.INTERNAL, failure_text(e))

        if isinstance(outcome, NeedsInput):
            outcome = await protect_request_state(ex.call, outcome, states)
        if resumed is not None:
            await states.drop(resumed)
        return outcome

    def pushable(self, ex: Exchange, e: NeedInput) -> bool:
        """Return whether this revision can push every requested input."""
        for request in e.requests.values():
            question = str(request.get("method")) in QUESTIONS
            if not (ex.adapter.can_push_ask if question else ex.adapter.can_push_request):
                return False
        return bool(e.requests)

    async def resolve_need_input(self, ex: Exchange, e: NeedInput) -> Outcome:
        # The fault is the client's, and the reply names what to declare. A revision
        # with no channel at all reports that the request cannot be put instead.
        missing = ex.missing_capabilities(e.requests.values())
        if missing:
            if not ex.asks_somehow:
                return Failure(
                    FailureKind.INPUT_UNSUPPORTED, f"{ex.adapter.version} cannot ask the user"
                )
            names = sorted(f"{key}.tools" if value else key for key, value in missing.items())
            return Failure(
                FailureKind.MISSING_REQUIRED_CAPABILITY,
                f"client did not declare the {' and '.join(names)} capability",
                data={"requiredCapabilities": missing},
            )
        if self.pushable(ex, e) and not ex.adapter.can_ask:
            return await self.ask_on_the_stream(ex, e)
        if ex.adapter.can_ask or ex.adapter.asks_in_arguments:
            return NeedsInput(requests=e.requests, state=e.state)
        return Failure(FailureKind.INPUT_UNSUPPORTED, f"{ex.adapter.version} cannot ask the user")

    async def ask_on_the_stream(self, ex: Exchange, first: NeedInput) -> Outcome:
        """Put each question to the client, then run the handler again.

        The answers are written where the handler reads them, so one handler
        serves both mechanics: a revision that carries questions in its result
        restarts the call, and this one restarts the handler in place.
        """
        asked = first
        for _ in range(PUSH_ASK_ROUNDS):
            if ex.missing_capabilities(asked.requests.values()) or not self.pushable(ex, asked):
                return await self.resolve_need_input(ex, asked)
            answers = dict(ex.call.answers)
            actions = dict(ex.call.actions)
            for key, request in asked.requests.items():
                if str(request.get("method")) in QUESTIONS:
                    answer = await ex.push_ask(key, request)
                    answers[key] = dict(answer.content)
                    actions[key] = answer.action
                    continue
                # Keep the completion in its original shape.
                answers[key] = dict(
                    await ex.push(key, request, timeout=waiting_for(request, self.registry))
                )
            ex.call.answers = answers
            ex.call.actions = actions
            ex.call.state = asked.state
            try:
                return await self.dispatch(ex.call.operation, ex)
            except NeedInput as again:
                asked = again
        return Failure(
            FailureKind.INTERNAL,
            f"{ex.call.target} still asking after {PUSH_ASK_ROUNDS} rounds",
        )

    async def dispatch(self, operation: Operation, ex: Exchange) -> Outcome:
        """Dispatch explicitly so type checking catches missing or renamed handlers."""
        if "native" not in resource_modes(self.registry, ex.request) and (
            operation
            in {
                Operation.LIST_RESOURCES,
                Operation.LIST_RESOURCE_TEMPLATES,
                Operation.READ_RESOURCE,
                Operation.SUBSCRIBE,
                Operation.UNSUBSCRIBE,
            }
            or (
                operation is Operation.COMPLETE
                and isinstance(ex.call.params, CompleteParams)
                and ex.call.params.ref.type == "ref/resource"
            )
        ):
            return Failure(FailureKind.UNKNOWN_METHOD, "native resources are disabled for this URL")
        prompt_completion = (
            operation is Operation.COMPLETE
            and isinstance(ex.call.params, CompleteParams)
            and ex.call.params.ref.type == "ref/prompt"
        )
        if operation in {Operation.LIST_PROMPTS, Operation.GET_PROMPT} or prompt_completion:
            forms = prompt_modes(self.registry, ex.request)
            if "native" not in forms and (not prompt_completion or "code" in forms):
                return Failure(
                    FailureKind.UNKNOWN_METHOD, "native prompts are disabled for this URL"
                )
        match operation:
            case Operation.DESCRIBE:
                return await self.describe(ex)
            case Operation.HANDSHAKE_COMPLETE:
                return await self.handshake_complete(ex)
            case Operation.PING:
                return await self.ping(ex)
            case Operation.LIST_TOOLS:
                return await self.list_tools(ex)
            case Operation.CALL_TOOL:
                mode = "code" if ex.call.target == "code_mode" else "native"
                if mode not in tool_modes(self.registry, ex.request):
                    return Failure(FailureKind.UNKNOWN_TARGET, f"unknown tool: {ex.call.target}")
                return await self.call_tool(ex)
            case Operation.LIST_RESOURCES:
                return await self.list_resources(ex)
            case Operation.LIST_RESOURCE_TEMPLATES:
                return await self.list_resource_templates(ex)
            case Operation.READ_RESOURCE:
                return await self.read_resource(ex)
            case Operation.LIST_PROMPTS:
                return await self.list_prompts(ex)
            case Operation.GET_PROMPT:
                return await self.get_prompt(ex)
            case Operation.COMPLETE:
                return await self.complete(ex)
            case Operation.LISTEN:
                return Value(result=await listen(ex))
            case Operation.SET_LOG_LEVEL:
                return await self.set_log_level(ex)
            case Operation.SUBSCRIBE:
                return await self.subscribe(ex, wanted=True)
            case Operation.UNSUBSCRIBE:
                return await self.subscribe(ex, wanted=False)
            case Operation.EXTENSION:
                return await self.call_extension(ex)

    async def call_extension(self, ex: Exchange) -> Outcome:
        method = ex.call.target or ""
        for extension in self.registry.extensions.values():
            handlers = extension.inbound if ex.call.is_notification else extension.methods
            bound = handlers.get(method)
            if bound is None or not extension.serves(ex.adapter.version):
                continue
            try:
                value = await bound.call(dict(ex.call.arguments), ex)
            except ValidationError as e:
                return Failure(FailureKind.INVALID_PARAMS, str(e))
            if ex.call.is_notification:
                return Value(result=EmptyResult())
            if isinstance(value, ResultModel):
                return Value(result=value)
            if isinstance(value, BaseModel):
                value = value.model_dump(mode="json", by_alias=True)
            if not isinstance(value, Mapping):
                raise TypeError(f"{method}: extension handler must return a result object")
            return Value(result=ExtensionResult.model_validate(dict(value)))
        return Failure(FailureKind.UNKNOWN_METHOD, f"unknown method: {method}")

    async def set_log_level(self, ex: Exchange) -> Outcome:
        """Persist the log level in the session for subsequent requests on any node."""
        assert isinstance(ex.call.params, SetLevelParams)
        level = ex.call.params.level
        if level not in LOG_LEVELS:
            return Failure(FailureKind.INVALID_PARAMS, f"unknown severity {level!r}")
        if ex.session is not None:
            await ex.session.set_log_level(level)
        elif ex.keep_log_level is not None:
            ex.keep_log_level(level)
        else:
            return Failure(
                FailureKind.INVALID_PARAMS,
                "logging/setLevel needs the session the handshake issued",
            )
        return Value(result=EmptyResult())

    async def subscribe(self, ex: Exchange, *, wanted: bool) -> Outcome:
        """Persist resource subscriptions for the node serving the notification stream."""
        assert isinstance(ex.call.params, SubscribeParams)
        uri = ex.call.params.uri
        if ex.session is None:
            return Failure(
                FailureKind.INVALID_PARAMS,
                "resources/subscribe needs the session the handshake issued",
            )
        if wanted:
            spec = visible_resource(self.registry, ex.adapter, uri)
            if spec is None:
                return Failure(FailureKind.RESOURCE_NOT_FOUND, f"no resource matches {uri}")
            if (refused := resource_refusal(spec, ex.principal)) is not None:
                return Failure(FailureKind.ACCESS_DENIED, refused)
        await (subscribe if wanted else unsubscribe)(ex.session, uri)
        return Value(result=EmptyResult())

    async def describe(self, ex: Exchange) -> Outcome:
        result = ex.adapter.describe_server(self.registry, ex.call)
        caps = request_capabilities(self.registry, ex.adapter, ex.request)
        if not native_extensions(ex):
            # This request gets the extensions in the form of core features only.
            caps.pop("extensions", None)
        if extension_tools(self.registry, ex):
            caps.setdefault("tools", {"listChanged": True})
        return Value(result=result.model_copy(update={"capabilities": caps}))

    async def handshake_complete(self, ex: Exchange) -> Outcome:
        return Value(result=EmptyResult())

    async def ping(self, ex: Exchange) -> Outcome:
        return Value(result=EmptyResult())

    def paged(
        self,
        ex: Exchange,
        entries: list[Entry],
        key: Callable[[Entry], str],
        params: ListParams | None = None,
    ) -> tuple[list[Entry], str | None] | Failure:
        """One page of `entries`, sorted by `key`, and the cursor for the next.

        The cursor is the key of the last entry shown. One that names no entry is
        -32602: a silent first page would send a paging client round in a circle.
        """
        listing = params if params is not None else ex.call.params
        cursor = listing.cursor if isinstance(listing, ListParams) else None
        if cursor is not None:
            if all(key(entry) != cursor for entry in entries):
                return Failure(FailureKind.INVALID_PARAMS, f"unknown cursor: {cursor}")
            entries = [entry for entry in entries if key(entry) > cursor]
        size = self.registry.page_size
        if size is None or len(entries) <= size:
            return entries, None
        shown = entries[:size]
        return shown, key(shown[-1])

    async def list_tools(self, ex: Exchange) -> Outcome:
        specs = dict(self.registry.tools)
        if "tool" in resource_modes(self.registry, ex.request):
            specs.update(self.registry.resource_tool_specs)
        if "tool" in prompt_modes(self.registry, ex.request):
            specs.update(self.registry.prompt_tool_specs)
        specs.update(extension_tools(self.registry, ex))
        modes = tool_modes(self.registry, ex.request)
        if "native" not in modes:
            specs = {"code_mode": specs["code_mode"]}
        elif "code" not in modes:
            specs.pop("code_mode", None)
        forms = task_forms(self.registry, ex)
        tools: list[ToolDef] = []
        for spec in specs.values():
            if spec.task_optional and forms.tools and not forms.native:
                spec = spec.with_task_tools
            definition = ex.adapter.describe_tool(spec)
            if definition is None or (spec.task and not forms.available):
                continue
            if spec.task and forms.native:
                # This client gets the final result through the task, not the handle.
                definition = definition.model_copy(
                    update={"output_schema": spec.task_output_schema}
                )
            if forms.available and (spec.job_when or spec.job_meta):
                parts = [definition.description or ""]
                if spec.job_when:
                    parts.append(f"Can return a task when {spec.job_when}.")
                if spec.job_meta:
                    parts.append(f"Task handle _meta: {spec.job_meta}")
                definition = definition.model_copy(update={"description": "\n".join(parts).strip()})
            tools.append(definition)
        tools.sort(key=lambda item: item.name)
        found = self.paged(ex, tools, lambda item: item.name)
        if isinstance(found, Failure):
            return found
        shown, next_cursor = found
        result = ListToolsResult(tools=shown, next_cursor=next_cursor)
        if tools_depend_on_the_client(self.registry, ex) or (
            self.registry.task_records is not None and ex.adapter.supports_extensions
        ):
            # A shared cache must not give this list to a client with other declarations.
            result = result.model_copy(update={"ttl_ms": 0, "cache_scope": "private"})
        return Value(result=result)

    async def call_tool(self, ex: Exchange) -> Outcome:
        spec = self.registry.tools.get(ex.call.target or "")
        if spec is None and "tool" in resource_modes(self.registry, ex.request):
            spec = self.registry.resource_tool_specs.get(ex.call.target or "")
        if spec is None and "tool" in prompt_modes(self.registry, ex.request):
            spec = self.registry.prompt_tool_specs.get(ex.call.target or "")
        if spec is None:
            spec = extension_tools(self.registry, ex).get(ex.call.target or "")
        forms = task_forms(self.registry, ex)
        if (
            spec is None
            or ex.adapter.describe_tool(spec) is None
            or (spec.task and not forms.available)
        ):
            return Failure(FailureKind.UNKNOWN_TARGET, f"unknown tool: {ex.call.target}")
        outcome = await self.run_tool(ex, spec, task_readable=forms.available)
        if not isinstance(outcome.result, TaskHandle):
            return outcome
        if forms.native:
            created = ExtensionResult.model_validate(
                {**outcome.result.wire(), "resultType": "task"}
            )
            return Value(result=created)
        return Value(result=handle_result(outcome.result, ex))

    async def run_tool(self, ex: Exchange, spec: ToolSpec, *, task_readable: bool) -> Value:
        """Run the handler and check its result before the transport converts it."""
        if (refused := refusal(spec, ex.principal)) is not None:
            return Value(result=CallToolResult.failure(refused))
        ex.task_call = spec.task or spec.task_optional
        ex.task_readable = task_readable
        try:
            try:
                value = await spec.bound.call(dict(ex.call.arguments), ex)
            except BaseException:
                # The call does not return a handle, thus no client can read these tasks.
                await ex.drop_tasks()
                raise
        except ValidationError as e:
            return Value(result=CallToolResult.failure(f"invalid arguments:\n{e}"))
        except NeedInput:
            raise
        except Rejected:
            # A protocol failure, not a tool fault: the client broke the exchange, so
            # the reply is a JSON-RPC error rather than a result the model reads.
            raise
        except Exception as e:  # noqa: BLE001 -- tool faults are results, not RPC errors
            return Value(result=CallToolResult.failure(failure_text(e)))
        if not spec.task and not (spec.task_optional and isinstance(value, TaskHandle)):
            # A tool that gave its result at once leaves no task behind.
            await ex.drop_tasks()
            return Value(result=CallToolResult.of(value))
        if not isinstance(value, TaskHandle) or value.task_id not in ex.run_tasks:
            await ex.drop_tasks()
            return Value(
                result=CallToolResult.failure(
                    f"{spec.name} must return the handle of a task that this call created"
                )
            )
        await ex.drop_tasks(keep=value.task_id)
        return Value(result=value)

    async def list_resources(self, ex: Exchange, *, params: ListParams | None = None) -> Outcome:
        hidden = hidden_resources(ex)
        defs: list[ResourceDef] = [
            d
            for spec in self.registry.resources_fixed.values()
            if isinstance(d := ex.adapter.describe_resource(spec), ResourceDef)
            and d.uri not in hidden
        ]
        if prompts_as_resources(self.registry, ex.request):
            defs.extend(prompt_resources(self.registry, ex.adapter))
        defs.sort(key=lambda item: item.uri)
        found = self.paged(ex, defs, lambda item: item.uri, params)
        if isinstance(found, Failure):
            return found
        shown, next_cursor = found
        return Value(result=ListResourcesResult(resources=shown, next_cursor=next_cursor))

    async def list_resource_templates(
        self, ex: Exchange, *, params: ListParams | None = None
    ) -> Outcome:
        defs: list[ResourceTemplateDef] = [
            d
            for spec in self.registry.resources_templated
            if isinstance(d := ex.adapter.describe_resource(spec), ResourceTemplateDef)
        ]
        if prompts_as_resources(self.registry, ex.request):
            defs.extend(prompt_addresses(self.registry, ex.adapter))
        defs.sort(key=lambda item: item.uri_template)
        found = self.paged(ex, defs, lambda item: item.uri_template, params)
        if isinstance(found, Failure):
            return found
        shown, next_cursor = found
        return Value(
            result=ListResourceTemplatesResult(resource_templates=shown, next_cursor=next_cursor)
        )

    async def read_resource(self, ex: Exchange, *, uri: str | None = None) -> Outcome:
        uri = uri if uri is not None else ex.call.target or ""
        if uri in hidden_resources(ex):
            return Failure(FailureKind.RESOURCE_NOT_FOUND, f"resource not found: {uri}")
        if uri.casefold().startswith(PROMPT_SCHEME) and prompts_as_resources(
            self.registry, ex.request
        ):
            prompt = await self.read_prompt_address(ex, uri)
            if not isinstance(prompt, Value):
                return prompt
            return Value(
                result=ReadResourceResult(
                    contents=[
                        TextResourceContents(
                            uri=uri,
                            mime_type="application/json",
                            text=prompt.result.model_dump_json(by_alias=True, exclude_none=True),
                        )
                    ]
                )
            )
        found = self.registry.match_resource(uri)
        if found is None:
            return Failure(FailureKind.RESOURCE_NOT_FOUND, f"resource not found: {uri}")
        spec, variables = found
        if visible_resource(self.registry, ex.adapter, uri) is None:
            return Failure(FailureKind.RESOURCE_NOT_FOUND, f"resource not found: {uri}")
        if (refused := resource_refusal(spec, ex.principal)) is not None:
            return Failure(FailureKind.ACCESS_DENIED, refused)
        ttl = spec.cache_ttl
        if ttl is None and (hint := self.registry.cache_hints.get("resources/read")) is not None:
            ttl = hint.cache_ttl
        cache = Cache(0 if ttl is None else ttl)
        ex.resolved[Cache] = cache
        try:
            value = await spec.bound.call(variables, ex)
        except ValidationError as e:
            return Failure(FailureKind.INVALID_PARAMS, str(e))
        finally:
            ex.resolved.pop(Cache, None)
        return Value(
            result=ReadResourceResult(
                contents=spec.contents(uri, value), ttl_ms=cache_ttl_milliseconds(cache.ttl)
            )
        )

    async def list_prompts(self, ex: Exchange) -> Outcome:
        prompts: list[PromptDef] = [
            d
            for spec in self.registry.prompts.values()
            if (d := ex.adapter.describe_prompt(spec)) is not None
        ]
        prompts.sort(key=lambda item: item.name)
        found = self.paged(ex, prompts, lambda item: item.name)
        if isinstance(found, Failure):
            return found
        shown, next_cursor = found
        return Value(result=ListPromptsResult(prompts=shown, next_cursor=next_cursor))

    async def get_prompt(
        self, ex: Exchange, *, name: str | None = None, arguments: Mapping[str, Any] | None = None
    ) -> Outcome:
        name = name if name is not None else ex.call.target
        spec = self.registry.prompts.get(name or "")
        if spec is None or ex.adapter.describe_prompt(spec) is None:
            return Failure(FailureKind.UNKNOWN_TARGET, f"unknown prompt: {name}")
        try:
            value = await spec.bound.call(
                dict(ex.call.arguments if arguments is None else arguments), ex
            )
        except ValidationError as e:
            return Failure(FailureKind.INVALID_PARAMS, str(e))
        return Value(result=prompt_result(value))

    async def read_prompt_address(self, ex: Exchange, uri: str) -> Outcome:
        try:
            name, arguments = prompt_address(uri)
        except ValueError:
            return Failure(FailureKind.INVALID_PARAMS, "Invalid prompt address or arguments")
        try:
            return await self.get_prompt(ex, name=name, arguments=arguments)
        except NeedInput:
            if ex.call.operation is Operation.READ_RESOURCE and ex.adapter.asks_in_arguments:
                return Failure(
                    FailureKind.INPUT_UNSUPPORTED, "Use the resource tool to answer this prompt"
                )
            raise

    async def complete(self, ex: Exchange) -> Outcome:
        if isinstance(ex.call.params, CompleteParams) and ex.call.params.ref.type == "ref/resource":
            uri = ex.call.params.ref.uri or ""
            spec = visible_resource(self.registry, ex.adapter, uri, template=True)
            if spec is not None:
                if (refused := resource_refusal(spec, ex.principal)) is not None:
                    return Failure(FailureKind.ACCESS_DENIED, refused)
            elif self.registry.match_resource(uri) is not None or any(
                candidate.template is not None and uri == candidate.template.uri_template
                for candidate in self.registry.resources_templated
            ):
                return Failure(FailureKind.RESOURCE_NOT_FOUND, f"resource not found: {uri}")
        completer = self.registry.completer
        if completer is None:
            return Value(result=CompleteResult(completion=Completion(values=[])))
        value = await completer.call(dict(ex.call.arguments), ex)
        if isinstance(value, Completion):
            return Value(result=CompleteResult(completion=value))
        values = list(value)
        total = len(values)
        completion = Completion(values=values[:100], total=total, has_more=total > 100)
        return Value(result=CompleteResult(completion=completion))
