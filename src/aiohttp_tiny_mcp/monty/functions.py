"""Explicit application functions run on the host, outside the interpreter memory limit."""

from __future__ import annotations

import asyncio
import inspect
import keyword
from collections.abc import Callable, Mapping
from typing import Any, get_type_hints

from pydantic import ConfigDict, ValidationError, validate_call

from .catalogue import argument_type
from .lib import DESCRIPTIONS
from .stdlib import STANDARD_MODULES

Modules = Mapping[str, Mapping[str, Callable[..., Any]]]
RESERVED = frozenset({"sandbox", "tools", "resources", "prompts", *DESCRIPTIONS, *STANDARD_MODULES})


def check_name(name: str) -> None:
    if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("_"):
        raise ValueError(f"Invalid sandbox name: {name!r}")


class SignatureText(str):
    """Let inspect show formatted types and defaults without quotes."""

    __repr__ = str.__str__


class Function:
    def __init__(self, fn: Callable[..., Any]) -> None:
        if (
            not inspect.isfunction(fn)
            or inspect.isgeneratorfunction(fn)
            or inspect.isasyncgenfunction(fn)
        ):
            raise TypeError("Register a Python function that returns a value.")
        signature = inspect.signature(fn)
        hints = {key: SignatureText(argument_type(t)) for key, t in get_type_hints(fn).items()}
        # A default value can contain application data.
        self.signature = str(
            signature.replace(
                parameters=[
                    arg.replace(
                        annotation=hints.get(arg.name, arg.empty),
                        default=arg.empty if arg.default is arg.empty else SignatureText("..."),
                    )
                    for arg in signature.parameters.values()
                ],
                return_annotation=hints.get("return", signature.empty),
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
