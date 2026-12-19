"""Describe the operations available to one program."""

from __future__ import annotations

import keyword
from functools import cached_property
from inspect import formatannotation
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from .runtime import bounded_json
from .stdlib import STANDARD_MODULES

if TYPE_CHECKING:
    from .bindings import Bindings


def attribute(name: str) -> bool:
    return name.isidentifier() and not keyword.iskeyword(name) and not name.startswith("__")


def arguments(model: type[BaseModel]) -> list[str]:
    result = []
    for name, field in model.model_fields.items():
        key = field.alias or name
        if not attribute(key):
            return ["**kwargs"]
        suffix = "" if field.is_required() else " = ..."
        result.append(f"{key}: {formatannotation(field.annotation)}{suffix}")
    return result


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
                "description": (description or "")[:512],
            }

        modules = {
            **STANDARD_MODULES,
            "tools": "Call tools by name. Use await tools.call(name, **kwargs) for exact names.",
            "resources": "Read data with await resources.read(uri).",
            "prompts": "Get messages with await prompts.get(name, **kwargs).",
            "sandbox": (
                "guide(), modules(), tools(), resources(), prompts(), "
                "describe(name), search(query), budget(), await log(level, data), "
                "await progress(progress, total=None, message=None)"
            ),
        }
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
                args.insert(0, repr(name))
            add("tools", name, f"await {call}({', '.join(args)})", tool.description)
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
            "budget": self.bindings.mode.limits.budget,
            "guide": lambda: self.bindings.mode.GUIDE,
            "modules": lambda: self.names("modules"),
            "tools": lambda: self.names("tools"),
            "resources": lambda: self.names("resources"),
            "prompts": lambda: self.names("prompts"),
            "describe": self.describe,
            "search": self.search,
        }
        return {key: checked(fn) for key, fn in functions.items()}
