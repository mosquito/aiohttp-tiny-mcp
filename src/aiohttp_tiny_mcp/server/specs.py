"""Registration-time schemas, dependency plans, and URI-template matching."""

from __future__ import annotations

import base64
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from types import UnionType
from typing import Any, ClassVar, Literal, Protocol, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter

from aiohttp_tiny_mcp.icons import Icons, expand_icons
from aiohttp_tiny_mcp.protocol.models import (
    BlobResourceContents,
    CallToolResult,
    Hint,
    Icon,
    Model,
    Page,
    PromptArgumentDef,
    PromptDef,
    ResourceDef,
    ResourceTemplateDef,
    TaskHandle,
    TextResourceContents,
    ToolDef,
    cache_ttl_milliseconds,
)
from aiohttp_tiny_mcp.protocol.schema import header_params, json_schema, return_type

from .naming import checked_tool_name, template_variables


class Resolver(Protocol):
    """What `Bound.call` needs from its caller."""

    def scope(self) -> AbstractAsyncContextManager[None]: ...

    async def resolve(self, kind: type) -> Any: ...


def described(given: str | None, fn: Callable[..., Any]) -> str:
    """Extract handler documentation without source indentation."""
    return inspect.cleandoc(given or fn.__doc__ or "").strip()


#: The text that tells a model how to read the two answers of a tool that can return a task.
TASK_CHOICE_HINT = (
    "The answer is the result, or the handle of a task when the work continues after the call. "
    "A handle has a taskId and no result. Call mcp_task_get with that task id to get the result."
)

NO_CHOICE: Any = object()

PAGE_HINT = (
    "Returns one page of items. If nextCursor is a string, pass it as cursor "
    "with the same arguments to get the next page, even if items is empty."
)


def is_handle(kind: Any) -> bool:
    return isinstance(kind, type) and issubclass(kind, TaskHandle)


def is_structured(kind: Any) -> bool:
    return (
        isinstance(kind, type)
        and issubclass(kind, BaseModel)
        and not issubclass(kind, CallToolResult)
    )


def choice_result(returns: Any) -> Any:
    """Give the result type of `Result | TaskHandle[Result]`, or `NO_CHOICE`.

    `TaskMaybe[Result]` has the same members. The type argument of its handle
    is not filled in, thus the result type comes from the other member.
    """
    if get_origin(returns) not in (Union, UnionType):
        return NO_CHOICE
    members = get_args(returns)
    results = [member for member in members if not is_handle(member)]
    if not results or len(members) != len(results) + 1:
        return NO_CHOICE
    return Union[tuple(results)]  # noqa: UP007 -- dynamic members


class Bound(Model):
    """A user function, its argument model and its dependency plan."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    fn: Callable[..., Awaitable[Any]]
    args_model: type[BaseModel]
    plan: tuple[tuple[str, type], ...]
    returns: Any = None

    @classmethod
    def of(cls, fn: Callable[..., Awaitable[Any]]) -> Bound:
        label = getattr(fn, "__name__", repr(fn))
        hints = get_type_hints(fn)
        returns = hints.pop("return", None)
        params = list(inspect.signature(fn).parameters.values())
        args_model = hints.get(params[0].name) if params else None
        if not (isinstance(args_model, type) and issubclass(args_model, BaseModel)):
            raise TypeError(f"{label}: first argument must be annotated with a BaseModel")
        plan = []
        for p in params[1:]:
            kind = hints.get(p.name)
            if kind is None:
                raise TypeError(
                    f"{label}: parameter {p.name!r} has no annotation, nothing to inject"
                )
            plan.append((p.name, kind))
        return cls(fn=fn, args_model=args_model, plan=tuple(plan), returns=returns)

    @property
    def structured(self) -> bool:
        return is_structured(self.immediate_result)

    @property
    def immediate_result(self) -> Any:
        choice = choice_result(self.returns)
        return self.returns if choice is NO_CHOICE else choice

    @property
    def returns_task(self) -> bool:
        """Tell if the handler declares a task as its return value."""
        return is_handle(self.returns)

    @property
    def can_return_task(self) -> bool:
        """Tell if the handler declares its result or a task as its return value."""
        return choice_result(self.returns) is not NO_CHOICE

    @property
    def task_result(self) -> Any:
        """The declared result of the task, or None where the annotation has none."""
        if self.can_return_task:
            handle = next(member for member in get_args(self.returns) if is_handle(member))
            args = handle.__pydantic_generic_metadata__["args"]
            return args[0] if args else self.immediate_result
        if not self.returns_task:
            return None
        args = self.returns.__pydantic_generic_metadata__["args"]
        return args[0] if args else None

    async def call(self, arguments: dict[str, Any], ex: Resolver) -> Any:
        args = self.args_model.model_validate(arguments)
        async with ex.scope():
            deps = {name: await ex.resolve(kind) for name, kind in self.plan}
            return await self.fn(args, **deps)


class ToolSpec(Model):
    """Full tool definition, simplified by adapters for older revisions."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    title: str | None = None
    description: str
    icons: Sequence[Icon] | None = None
    bound: Bound
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    paged: bool = False
    #: True for a tool that returns a task. `output_schema` is then the schema
    #: of the handle, and `task_output_schema` is the schema of the final result.
    task: bool = False
    #: True for a tool that returns its result or a task. `output_schema` is
    #: then the schema of the result.
    task_optional: bool = False
    job_when: str | None = None
    job_meta: str | None = None
    task_output_schema: dict[str, Any] | None = None
    header_params: tuple[tuple[tuple[str, ...], str], ...] = ()
    annotations: Mapping[str, Any] = Field(default_factory=dict)
    scopes: frozenset[str] = Field(default_factory=frozenset)
    min_revision: str | None = None
    streaming: bool = False

    #: One projection of this tool per revision, keyed by adapter version.
    #: A spec never changes after registration, so each revision simplifies
    #: the schema once instead of once per request. `None` means the revision
    #: hides the tool. `Adapter.describe_tool` owns this cache.
    _described: dict[str, ToolDef | None] = PrivateAttr(default_factory=dict)
    _code_mode_returns: str | None = PrivateAttr(default=None)
    _with_task_tools: ToolSpec | None = PrivateAttr(default=None)

    @property
    def described(self) -> dict[str, ToolDef | None]:
        return self._described

    @classmethod
    def build(
        cls,
        fn: Callable[..., Awaitable[Any]],
        *,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        icons: Sequence[Icon | Icons] | None = None,
        annotations: Mapping[str, Any] | Hint | None = None,
        scopes: Iterable[str] | None = None,
        min_revision: str | None = None,
        streaming: bool = False,
        job_when: str | None = None,
        job_meta: type[BaseModel] | None = None,
    ) -> ToolSpec:
        bound = Bound.of(fn)
        name = checked_tool_name(name or getattr(fn, "__name__", repr(fn)))
        if (job_when or job_meta) and not (bound.returns_task or bound.can_return_task):
            raise TypeError(f"{name}: job_when and job_meta require a task return annotation")
        schema = json_schema(bound.args_model)
        paged = isinstance(bound.returns, type) and issubclass(bound.returns, Page)
        if paged:
            cursor = bound.args_model.model_fields.get("cursor")
            if (
                cursor is None
                or cursor.annotation != (str | None)
                or cursor.default is not None
                or "cursor" not in schema["properties"]
            ):
                raise TypeError(f"{name}: a paged tool requires cursor: str | None = None")
        return cls(
            name=name,
            title=title,
            description=described(description, fn),
            icons=expand_icons(icons),
            bound=bound,
            input_schema=schema,
            output_schema=cls.declared_output(bound),
            paged=paged,
            task=bound.returns_task,
            task_optional=bound.can_return_task,
            job_when=job_when,
            job_meta=return_type(json_schema(job_meta)) if job_meta else None,
            task_output_schema=cls.declared_task_output(bound),
            header_params=header_params(schema),
            annotations=dict(annotations or {}),
            scopes=frozenset(scopes or ()),
            min_revision=min_revision,
            streaming=streaming,
        )

    @staticmethod
    def declared_output(bound: Bound) -> dict[str, Any] | None:
        if bound.returns_task:
            return json_schema(TaskHandle)
        if not bound.structured:
            return None
        return json_schema(bound.immediate_result)

    @staticmethod
    def declared_task_output(bound: Bound) -> dict[str, Any] | None:
        result = bound.task_result
        if (
            isinstance(result, type)
            and issubclass(result, BaseModel)
            and not issubclass(result, CallToolResult)
        ):
            return json_schema(result)
        return None

    @property
    def with_task_tools(self) -> ToolSpec:
        """Give this tool for a client that reads a task with the tool `mcp_task_get`.

        The handle is then an ordinary tool result. Thus the output schema
        accepts the result and the handle, and the description tells the model
        how to read a handle.
        """
        if self._with_task_tools is None:
            schema = None
            if self.output_schema is not None:
                either = Union[self.bound.immediate_result, TaskHandle]  # noqa: UP007 -- a runtime type
                schema = {"type": "object", **TypeAdapter(either).json_schema()}
            spec = self.model_copy(
                update={
                    "description": f"{self.description}\n\n{TASK_CHOICE_HINT}".strip(),
                    "output_schema": schema,
                }
            )
            spec._described = {}
            spec._code_mode_returns = None
            self._with_task_tools = spec
        return self._with_task_tools

    def definition(self, schema: dict[str, Any], output_schema: dict[str, Any] | None) -> ToolDef:
        description = self.description
        if self.paged:
            description = f"{description}\n\n{PAGE_HINT}".strip()
        return ToolDef(
            name=self.name,
            title=self.title,
            description=description,
            input_schema=schema,
            output_schema=output_schema,
            annotations=dict(self.annotations) or None,
            icons=self.icons,
        )


class ResourceSpec(Model):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    bound: Bound
    scopes: frozenset[str] = Field(default_factory=frozenset)
    definition: ResourceDef | None = None  # fixed URI
    template: ResourceTemplateDef | None = None  # URI template
    pattern: Any = None  # compiled matcher for the template
    mime_type: str | None = None
    cache_ttl: int | float | None = None
    cache_scope: Literal["public", "private"] | None = None
    reserved_variable: str | None = None

    VAR: ClassVar[re.Pattern] = re.compile(r"\{(\+?)([A-Za-z_][A-Za-z0-9_]*)\}")

    @classmethod
    def build(
        cls,
        uri: str,
        fn: Callable[..., Awaitable[Any]],
        *,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        mime_type: str | None = None,
        icons: Sequence[Icon | Icons] | None = None,
        cache_ttl: int | float | None = None,
        cache_scope: Literal["public", "private"] | None = None,
        scopes: Iterable[str] | None = None,
    ) -> ResourceSpec:
        if cache_ttl is not None:
            cache_ttl_milliseconds(cache_ttl)
        required = frozenset(scopes or ())
        if required and cache_scope == "public":
            raise ValueError("Resources with scopes cannot use public caching.")
        bound = Bound.of(fn)
        name = name or getattr(fn, "__name__", repr(fn))
        description = described(description, fn) or None
        resolved_icons = expand_icons(icons)
        if not template_variables(uri):
            return cls(
                bound=bound,
                scopes=required,
                mime_type=mime_type,
                cache_ttl=cache_ttl,
                cache_scope=cache_scope,
                definition=ResourceDef(
                    uri=uri,
                    name=name,
                    title=title,
                    description=description,
                    mime_type=mime_type,
                    icons=resolved_icons,
                ),
            )
        parts, last = [], 0
        reserved_variable = None
        for m in cls.VAR.finditer(uri):
            parts.append(re.escape(uri[last : m.start()]))
            operator, variable = m.groups()
            if operator:
                reserved_variable = variable
            pattern = ".*" if operator else "[^/]+"
            parts.append(f"(?P<{variable}>{pattern})")
            last = m.end()
        parts.append(re.escape(uri[last:]))
        return cls(
            bound=bound,
            scopes=required,
            mime_type=mime_type,
            cache_ttl=cache_ttl,
            cache_scope=cache_scope,
            pattern=re.compile("^" + "".join(parts) + "$"),
            reserved_variable=reserved_variable,
            template=ResourceTemplateDef(
                uri_template=uri,
                name=name,
                title=title,
                description=description,
                mime_type=mime_type,
                icons=resolved_icons,
            ),
        )

    def contents(self, uri: str, value: Any) -> list[Any]:
        match value:
            case TextResourceContents() | BlobResourceContents():
                return [value]
            case bytes():
                return [
                    BlobResourceContents(
                        uri=uri,
                        blob=base64.b64encode(value).decode(),
                        mime_type=self.mime_type or "application/octet-stream",
                    )
                ]
            case str():
                return [
                    TextResourceContents(
                        uri=uri, text=value, mime_type=self.mime_type or "text/plain"
                    )
                ]
            case BaseModel():
                value = value.model_dump(mode="json", by_alias=True)
        return [
            TextResourceContents(
                uri=uri,
                mime_type=self.mime_type or "application/json",
                text=json.dumps(value, ensure_ascii=False, default=str),
            )
        ]


class PromptSpec(Model):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    bound: Bound
    definition: PromptDef

    @classmethod
    def build(
        cls,
        fn: Callable[..., Awaitable[Any]],
        *,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        icons: Sequence[Icon | Icons] | None = None,
    ) -> PromptSpec:
        bound = Bound.of(fn)
        name = name or getattr(fn, "__name__", repr(fn))
        schema = json_schema(bound.args_model)
        required = set(schema.get("required", []))
        return cls(
            name=name,
            bound=bound,
            definition=PromptDef(
                name=name,
                title=title,
                description=described(description, fn) or None,
                icons=expand_icons(icons),
                arguments=[
                    PromptArgumentDef(
                        name=k, description=v.get("description"), required=k in required
                    )
                    for k, v in schema.get("properties", {}).items()
                ],
            ),
        )
