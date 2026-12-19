"""Read the sandbox guide and the same catalogue that a program sees."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel

from aiohttp_tiny_mcp import Exchange, Icons

from .bindings import Bindings
from .catalogue import Catalogue

if TYPE_CHECKING:
    from . import CodeMode

GUIDE = """# Code Mode

Pass Python source in the code argument of code_mode. Use the last expression
for the JSON result. Each call starts a new session. Print output is discarded.

```python
import sandbox
[sandbox.modules(), sandbox.tools(), sandbox.budget()]
```

This is a subset of Python. Use import sandbox and sandbox.describe("statistics")
to check a module. Use sandbox.search("topic") to find a call. Import tools,
resources or prompts before use. Call await tools.example(key=value) or
await tools.call("exact-name", key=value). Use await resources.read(uri) and
await prompts.get(name, key=value). Import application modules and await their
functions. Use await asyncio.gather(...) for independent calls after import asyncio.

Catch ToolError for a failed operation. This name is an alias for RuntimeError.
If a call needs input, call it directly outside the program. A timeout does
not undo writes. Check the result before you retry.

The interpreter has no direct host file, environment, process or network access.
Host functions and tools can change data. Use sandbox.budget() to check limits.
Use await sandbox.progress(1, 2) or await sandbox.log("info", "ready") for updates.
"""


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
