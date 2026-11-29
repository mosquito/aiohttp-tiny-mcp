"""Reusable extension declarations: methods, resources and tools."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from aiohttp_tiny_mcp.protocol.models import ResultModel
from aiohttp_tiny_mcp.server.specs import Bound, ResourceSpec, ToolSpec

RESERVED_NOTIFICATIONS = frozenset(
    {
        "notifications/cancelled",
        "notifications/initialized",
        "notifications/message",
        "notifications/progress",
        "notifications/prompts/list_changed",
        "notifications/resources/list_changed",
        "notifications/resources/updated",
        "notifications/roots/list_changed",
        "notifications/subscriptions/acknowledged",
        "notifications/tools/list_changed",
    }
)


def check_notification(name: str, field: str | None) -> None:
    """Refuse a broadcast name the protocol owns or a client could not route, and a topic
    field a listener could not match on.
    """
    if (
        not name.startswith("notifications/")
        or len(name) <= len("notifications/")
        or any(char.isspace() for char in name)
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ValueError(f"invalid broadcast notification: {name!r}")
    if name in RESERVED_NOTIFICATIONS:
        raise ValueError(f"extension cannot broadcast a protocol notification: {name}")
    if field is not None and (not isinstance(field, str) or not field or field == "_meta"):
        raise ValueError(f"invalid topic field for {name}: {field!r}")


@dataclass(frozen=True)
class ExtensionSpec:
    capabilities: Mapping[str, Any]
    #: The first revision that gets the extension, or None for each revision.
    min_revision: str | None
    methods: Mapping[str, Bound]
    #: Broadcast method to the params field that carries its topic, or None for one
    #: every listener of the method gets.
    notifications: Mapping[str, str | None] = dataclasses.field(default_factory=dict)
    #: The tools for a client that cannot use the methods, by tool name.
    tools: Mapping[str, ToolSpec] = dataclasses.field(default_factory=dict)

    def serves(self, version: str) -> bool:
        """Tell if a client of this revision gets the extension."""
        return self.min_revision is None or self.min_revision <= version


class ExtensionResult(ResultModel):
    """Preserve result discriminators defined by an extension."""

    result_type: str | None = None  # ty: ignore[incompatible-attribute-override]


class Extension:
    """Bundle methods, capability settings, resources, and tools for registration.

    Configure the extension before passing it to ``registry.extension()``.
    Each registry takes a snapshot of the declarations.

    A method is callable by its name on each revision. A resource is an
    ordinary resource for each client. A tool is for a client that cannot call
    the methods: a revision without native extensions always shows it, and a
    revision with native extensions shows it when the client did not declare
    the extension.
    """

    def __init__(
        self,
        name: str,
        *,
        capabilities: Mapping[str, Any] | None = None,
        min_revision: str | None = None,
        notifications: Iterable[str] | Mapping[str, str | None] = (),
    ) -> None:
        if (
            not name
            or "/" not in name
            or any(part in ("", ".", "..") for part in name.split("/"))
            or any(char.isspace() or char in "?#%:\\" for char in name)
        ):
            raise ValueError("extension name must be a namespaced identifier")
        self.name = name
        self.capabilities = deepcopy(dict(capabilities or {}))
        self.min_revision = min_revision
        self.methods: dict[str, Bound] = {}
        self.resources: dict[str, ResourceSpec] = {}
        self.tools: dict[str, ToolSpec] = {}
        #: Methods `Registry.broadcast` may send, each with the params field that
        #: carries its topic. None makes it a broadcast every listener of the method
        #: gets; a field makes it a multicast a listener filters by topic.
        self.notifications: dict[str, str | None] = {}
        declared = (
            notifications.items()
            if isinstance(notifications, Mapping)
            else ((method, None) for method in notifications)
        )
        for method, field in declared:
            check_notification(method, field)
            self.notifications[method] = field

    def method(self, name: str, fn: Callable[..., Awaitable[Any]] | None = None):
        """Register an async handler whose first argument is a Pydantic model.

        Return a result mapping or a ``ResultModel`` subclass. Additional
        parameters use the registry's dependency providers, including Exchange.
        A client of each revision can call the method by its name.
        """
        if (
            not name
            or name.startswith("rpc.")
            or any(char.isspace() for char in name)
            or any(part in ("", ".", "..") for part in name.split("/"))
        ):
            raise ValueError(f"invalid extension method: {name!r}")

        def register(fn: Callable[..., Awaitable[Any]]):
            if name in self.methods:
                raise ValueError(f"duplicate extension method: {name}")
            self.methods[name] = Bound.of(fn)
            return fn

        return register(fn) if fn is not None else register

    def resource(self, uri: str, fn: Callable[..., Awaitable[Any]] | None = None, **kw: Any):
        """Bundle a resource. It takes the arguments of ``registry.resource``.

        Each client gets the resource with this address.
        """

        def register(fn: Callable[..., Awaitable[Any]]):
            if uri in self.resources:
                raise ValueError(f"duplicate extension resource: {uri}")
            self.resources[uri] = ResourceSpec.build(uri, fn, **kw)
            return fn

        return register(fn) if fn is not None else register

    def tool(self, fn: Callable[..., Awaitable[Any]] | None = None, **kw: Any):
        """Bundle a tool for a client that cannot call the methods.

        It takes the arguments of ``registry.tool``. The registry reserves the
        name of the tool when it installs the extension.
        """

        def register(fn: Callable[..., Awaitable[Any]]):
            spec = ToolSpec.build(fn, **kw)
            if spec.name in self.tools:
                raise ValueError(f"duplicate extension tool: {spec.name}")
            self.tools[spec.name] = spec
            return fn

        return register(fn) if fn is not None else register

    def attach(self, registry: Any) -> None:
        """Connect the state of the extension to the registry that installs it.

        The registry calls this after its checks and before it stores the
        extension. The base extension has no state.
        """

    def snapshot(self) -> ExtensionSpec:
        return ExtensionSpec(
            capabilities=MappingProxyType(deepcopy(self.capabilities)),
            min_revision=self.min_revision,
            methods=MappingProxyType(
                {name: bound.model_copy(deep=True) for name, bound in self.methods.items()}
            ),
            notifications=MappingProxyType(dict(self.notifications)),
            tools=MappingProxyType(
                {name: spec.model_copy(deep=True) for name, spec in self.tools.items()}
            ),
        )
