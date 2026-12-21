"""Describe the operations available to one program."""

from __future__ import annotations

import keyword
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from enum import Enum
from functools import cached_property, lru_cache
from inspect import formatannotation
from types import MappingProxyType, NoneType, SimpleNamespace, UnionType
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel

from .lib import DESCRIPTIONS
from .runtime import bounded_json
from .stdlib import STANDARD_MODULES

if TYPE_CHECKING:
    from .bindings import Bindings


JSON_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "string": "str",
        "integer": "int",
        "number": "float",
        "boolean": "bool",
        "null": "None",
        "array": "list",
        "object": "dict",
    }
)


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
    return formatannotation(hint)


@lru_cache
def arguments(model: type[BaseModel]) -> tuple[str, ...]:
    # Pydantic has already resolved local names and generic parameters.
    annotations = {name: field.annotation for name, field in model.model_fields.items()}
    hints = get_type_hints(SimpleNamespace(__annotations__=annotations))
    result = []
    for name, field in model.model_fields.items():
        key = field.alias or name
        if not attribute(key):
            return ("**kwargs",)
        suffix = "" if field.is_required() else " = ..."
        result.append(f"{key}: {argument_type(hints[name])}{suffix}")
    return tuple(result)


def references(node: Any) -> Iterator[str]:
    """Find references in the schema without following them."""
    if isinstance(node, dict):
        if isinstance(ref := node.get("$ref"), str):
            yield ref
        for value in node.values():
            yield from references(value)
    elif isinstance(node, list):
        for item in node:
            yield from references(item)


def return_type(schema: dict[str, Any], *, paged: bool = False) -> str:
    """Expand single references and name shared or recursive types."""
    definitions = schema.get("$defs", {})
    counts = Counter(references(schema)) if definitions else {}
    shared = {key: value for key, value in definitions.items() if counts[f"#/$defs/{key}"] > 1}

    def render(node: dict[str, Any] | bool) -> str:
        if isinstance(node, bool):
            return "Any" if node else "Never"
        if ref := node.get("$ref"):
            if not ref.startswith("#/$defs/"):
                return "Any"
            name = ref.removeprefix("#/$defs/")
            return name if name in shared else render(definitions.get(name, {}))
        if "const" in node:
            return f"Literal[{node['const']!r}]"
        if "enum" in node:
            return literal(node["enum"])
        choices = node.get("anyOf") or node.get("oneOf")
        if choices:
            return " | ".join(map(render, choices))
        if parts := node.get("allOf"):
            return " & ".join(map(render, parts))
        kind = node.get("type")
        if isinstance(kind, list):
            return " | ".join(JSON_TYPES.get(item, "Any") for item in kind)
        if kind == "array":
            if items := node.get("prefixItems"):
                return "[" + ", ".join(map(render, items)) + "]"
            return f"list[{render(node.get('items', {}))}]"
        if kind == "object":
            if properties := node.get("properties"):
                fields = (f"{key}: {render(value)}" for key, value in properties.items())
                return "{" + ", ".join(fields) + "}"
            values = list(node.get("patternProperties", {}).values())
            if isinstance(extra := node.get("additionalProperties"), dict):
                values.append(extra)
            if values:
                return f"dict[str, {' | '.join(map(render, values))}]"
        return JSON_TYPES.get(kind, "Any")

    if paged:
        item = schema.get("properties", {}).get("items", {}).get("items", {})
        lines = [f"Cursor[{render(item)}]"]
    else:
        lines = [render(schema)]
    lines.extend(f"type {name} = {render(node)}" for name, node in shared.items())
    return "\n".join(lines)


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
            args = arguments(tool.bound.args_model)
            if attribute(name) and name != "call":
                call = f"tools.{name}"
            else:
                call = "tools.call"
                args = (repr(name), *args)
            add("tools", name, f"await {call}({', '.join(args)})", tool.description)
            entry = groups["tools"][name]
            schema = tool.task_output_schema if tool.task else tool.output_schema
            result = None
            if schema is not None:
                if tool._code_mode_returns is None:
                    tool._code_mode_returns = return_type(schema, paged=tool.paged)
                result = tool._code_mode_returns
            elif tool.task or tool.task_optional:
                kind = tool.bound.task_result
                if kind in (str, int, float, bool, list, dict):
                    result = kind.__name__
            if tool.paged:
                entry["returns"] = result or "Cursor[Any]"
                entry["cursor"] = (
                    "await cursor.next() -> list[T] | None, for page in cursor, "
                    "await cursor.take(n) -> list[T], "
                    "await cursor.fetch_all() -> list[T], cursor.next_cursor"
                )
            elif tool.task:
                entry["returns"] = "Job"
                if result:
                    entry["job_result"] = result
            elif name in bindings.ops.job_tools:
                first, newline, definitions = (result or "Any").partition("\n")
                entry["returns"] = f"{first} | Job{newline}{definitions}"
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
