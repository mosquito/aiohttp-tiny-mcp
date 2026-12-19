"""Read the sandbox guide and the same catalogue that a program sees."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Icons

from .bindings import Bindings
from .catalogue import Catalogue
from .guide import GUIDE

if TYPE_CHECKING:
    from . import CodeMode


class Empty(BaseModel):
    pass


def publish(mode: CodeMode) -> None:
    @mode.resource(
        "code-mode://guide", name="Code Mode guide", mime_type="text/markdown", icons=[Icons.CODE]
    )
    async def guide(args: Empty) -> str:
        """Learn how to run Python and combine permitted operations."""
        return GUIDE

    def reader(group: str):
        async def read(args: Empty, ex: Exchange):
            catalogue = Catalogue(Bindings(mode, ex))
            entries = catalogue.entries[group]
            if group == "modules":
                entries = entries | catalogue.entries["functions"]
            return [entries[key] for key in sorted(entries)]

        return read

    for group in ("modules", "tools", "resources", "prompts"):
        mode.resource(
            f"code-mode://{group}",
            reader(group),
            name=f"Code Mode {group}",
            description=f"Inspect the {group} available to this Python program.",
            mime_type="application/json",
            icons=[Icons.FILE_LINES],
            cache_scope="private",
            cache_ttl=0,
        )
