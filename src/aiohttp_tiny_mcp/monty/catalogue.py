"""Describe the operations available to one program."""

from __future__ import annotations

import keyword
import sys
import typing
from collections.abc import Iterable
from enum import Enum
from functools import cached_property, lru_cache
from inspect import formatannotation
from types import NoneType, SimpleNamespace, UnionType
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel, TypeAdapter
from pydantic.errors import PydanticInvalidForJsonSchema, PydanticSchemaGenerationError

from aiohttp_tiny_mcp.protocol.schema import return_type

from .lib import DESCRIPTIONS
from .runtime import bounded_json
from .stdlib import STANDARD_MODULES

if TYPE_CHECKING:
    from aiohttp_tiny_mcp.server.specs import ToolSpec

    from .bindings import Bindings


def attribute(name: str) -> bool:
    return name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("__")


def literal(values: Iterable[Any]) -> str:
    items = (value.value if isinstance(value, Enum) else value for value in values)
    return f"Literal[{', '.join(map(repr, items))}]"


def argument_type(hint: Any) -> str:
    if hint is NoneType:
        return "None"
    if isinstance(hint, type) and issubclass(hint, Enum):
        return literal(hint)
    origin = get_origin(hint)
    args = get_args(hint)
    if origin in (Union, UnionType):
        return " | ".join(argument_type(arg) for arg in args)
    if origin is Literal:
        return literal(args)
    if origin and args:
        return f"{formatannotation(origin)}[{', '.join(map(argument_type, args))}]"
    if isinstance(hint, type):
        return hint.__name__
    return formatannotation(hint)


@lru_cache
def argument_types(model: type[BaseModel]) -> dict[str, str]:
    # Pydantic has already resolved local names and generic parameters.
    annotations = {name: field.annotation for name, field in model.model_fields.items()}
    hints = get_type_hints(SimpleNamespace(__annotations__=annotations))
    return {name: argument_type(hint) for name, hint in hints.items()}


def arguments(model: type[BaseModel], schema: dict[str, Any] | None = None) -> tuple[str, ...]:
    hints = argument_types(model)
    properties = (schema or {}).get("properties", {})
    result = []
    for name, field in model.model_fields.items():
        key = field.alias or name
        if not attribute(key):
            return ("**kwargs",)
        suffix = "" if field.is_required() else " = ..."
        prop = properties.get(key, {})
        if suffix and "default" in prop:
            suffix = f" = {prop['default']!r}"
        result.append(f"{key}: {hints[name]}{suffix}")
    return tuple(result)


@lru_cache
def result_hint(kind: Any) -> str | None:
    if kind is NoneType:
        return "Literal['null']"
    if kind in (str, int, float, bool, list, dict):
        return kind.__name__
    alias = sys.version_info >= (3, 12) and isinstance(kind, typing.TypeAliasType)
    if alias or get_origin(kind) in (Union, UnionType, list, dict):
        try:
            return return_type(TypeAdapter(kind).json_schema())
        except (PydanticInvalidForJsonSchema, PydanticSchemaGenerationError):
            return None
    return None


def result_types(tool: ToolSpec) -> tuple[str | None, str | None]:
    """Render the immediate and final results once per tool."""
    if tool._code_mode_returns is None:
        schema = tool.output_schema
        immediate = None
        if not tool.task:
            immediate = (
                return_type(schema, paged=tool.paged)
                if schema
                else result_hint(tool.bound.immediate_result)
            )
        final = None
        if tool.task_optional and tool.bound.task_result == tool.bound.immediate_result:
            final = immediate
        elif tool.task or tool.task_optional:
            schema = tool.task_output_schema
            final = return_type(schema) if schema else result_hint(tool.bound.task_result)
        tool._code_mode_returns = immediate, final
    return tool._code_mode_returns


class Catalogue:
    def __init__(self, bindings: Bindings) -> None:
        self.bindings = bindings

    @cached_property
    def entries(self) -> dict[str, dict[str, dict[str, str]]]:
        bindings = self.bindings
        registry = bindings.ops.registry
        groups: dict[str, dict[str, dict[str, str]]] = {
            "modules": {},
            "tools": {},
            "resources": {},
            "prompts": {},
            "functions": {},
        }

        def add(group: str, name: str, signature: str, description: str | None) -> None:
            groups[group][name] = {
                "name": name,
                "signature": signature,
                "description": description or "",
            }

        modules = {
            **STANDARD_MODULES,
            "tools": "Call tools by name. Use await tools.call(name, **kwargs) for exact names.",
            "resources": "Read data with await resources.read(uri).",
            "prompts": "Get messages with await prompts.get(name, **kwargs).",
            "sandbox": (
                "guide(), modules(), tools(), resources(), prompts(), "
                "describe(name), search(query), budget(), await log(level, data), "
                "await progress(progress, total=None, message=None), "
                "await confirm(message)"
            ),
        }
        for name, description in DESCRIPTIONS.items():
            if name != "tasks" or bindings.has_jobs:
                modules[name] = description
        for module, functions in bindings.mode.functions.items():
            modules[module] = ", ".join(sorted(functions))
            for name, fn in functions.items():
                key = f"{module}.{name}"
                add("functions", key, f"await {key}{fn.signature}", fn.description)
        for name, description in modules.items():
            add("modules", name, f"import {name}", description)
        for name, tool in bindings.tools.items():
            definition = bindings.ops.parent.adapter.describe_tool(tool)
            assert definition is not None
            args = arguments(tool.bound.args_model, definition.input_schema)
            if attribute(name) and name != "call":
                call = f"tools.{name}"
            else:
                call = "tools.call"
                args = (repr(name), *args)
            add("tools", name, f"await {call}({', '.join(args)})", tool.description)
            entry = groups["tools"][name]
            result, final = result_types(tool)
            if tool.paged:
                entry["returns"] = result or "Cursor[Any]"
                entry["cursor"] = (
                    "await cursor.next() -> list[T] | None, for page in cursor, "
                    "for item in cursor.items(), "
                    "await cursor.take(n) -> list[T], "
                    "await cursor.fetch_all() -> list[T], cursor.next_cursor"
                )
            elif name in bindings.ops.job_tools:
                entry["returns"] = "Job"
                if tool.task_optional:
                    entry["immediate_result"] = result or "Any"
                    first, newline, definitions = entry["immediate_result"].partition("\n")
                    entry["returns"] = f"{first} | Job{newline}{definitions}"
                entry["job_result"] = final or "Any"
                if tool.job_meta:
                    entry["job_meta"] = tool.job_meta
            elif result:
                entry["returns"] = result
        for spec in (*registry.resources_fixed.values(), *registry.resources_templated):
            address = bindings.resource_address(spec)
            if address is not None:
                definition = spec.definition or spec.template
                assert definition is not None
                add(
                    "resources",
                    address,
                    f"await resources.read({address!r})",
                    definition.description,
                )
        for name, prompt in registry.prompts.items():
            if bindings.has_prompt(name):
                params = [repr(name), *arguments(prompt.bound.args_model)]
                add(
                    "prompts",
                    name,
                    f"await prompts.get({', '.join(params)})",
                    prompt.definition.description,
                )
        return groups

    def names(self, group: str) -> list[str]:
        return sorted(self.entries[group])

    def describe(self, name: str) -> dict[str, str] | None:
        group, _, key = name.partition(".")
        if group in ("tools", "prompts") and key:
            return self.entries[group].get(key)
        for entries in self.entries.values():
            if name in entries:
                return entries[name]
        return None

    def search(self, query: str) -> list[dict[str, str]]:
        query = query.casefold()
        return [
            entry
            for entries in self.entries.values()
            for entry in entries.values()
            if query in " ".join(entry.values()).casefold()
        ]

    def api(self) -> dict[str, Any]:
        def checked(fn):
            def call(*args, **kwargs):
                self.bindings.count_call()
                limits = self.bindings.mode.limits
                bounded_json([args, kwargs], limits.max_argument_bytes, "Arguments")
                try:
                    value = fn(*args, **kwargs)
                except (TypeError, AttributeError):
                    raise ValueError("Invalid catalogue arguments.") from None
                bounded_json(value, limits.max_result_bytes, "Result")
                return value

            return call

        functions = {
            "budget": self.bindings.budget,
            "guide": lambda: self.bindings.mode.GUIDE,
            "modules": lambda: self.names("modules"),
            "tools": lambda: self.names("tools"),
            "resources": lambda: self.names("resources"),
            "prompts": lambda: self.names("prompts"),
            "describe": self.describe,
            "search": self.search,
        }
        return {key: checked(fn) for key, fn in functions.items()}
