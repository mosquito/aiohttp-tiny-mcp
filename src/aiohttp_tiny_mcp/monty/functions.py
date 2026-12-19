"""Explicit application functions run on the host, outside the interpreter memory limit."""

from __future__ import annotations

import asyncio
import inspect
import keyword
from collections.abc import Callable, Mapping
from typing import Any

from pydantic import ConfigDict, ValidationError, validate_call

from .stdlib import STANDARD_MODULES

Modules = Mapping[str, Mapping[str, Callable[..., Any]]]
RESERVED = frozenset({"sandbox", "tools", "resources", "prompts", *STANDARD_MODULES})


def check_name(name: str) -> None:
    if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("_"):
        raise ValueError(f"Invalid sandbox name: {name!r}")


class Function:
    def __init__(self, fn: Callable[..., Any]) -> None:
        if (
            not inspect.isfunction(fn)
            or inspect.isgeneratorfunction(fn)
            or inspect.isasyncgenfunction(fn)
        ):
            raise TypeError("Register a Python function that returns a value.")
        signature = inspect.signature(fn)
        # A default value can contain application data.
        self.signature = str(
            signature.replace(
                parameters=[
                    arg if arg.default is inspect.Parameter.empty else arg.replace(default=...)
                    for arg in signature.parameters.values()
                ]
            )
        )
        self.description = inspect.getdoc(fn) or ""
        self.checked = validate_call(config=ConfigDict(strict=True), validate_return=True)(fn)
        self.is_async = inspect.iscoroutinefunction(fn)

    async def invoke(self, *args: Any, **kwargs: Any) -> Any:
        try:
            if self.is_async:
                return await self.checked(*args, **kwargs)
            return await asyncio.to_thread(self.checked, *args, **kwargs)
        except ValidationError:
            raise RuntimeError("Invalid function arguments or return value.") from None
        except Exception:
            raise RuntimeError("The application function failed.") from None
