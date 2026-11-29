"""Select the form of the extensions that one request gets.

An extension gives tools to a client that cannot call its methods. A revision
without native extensions always gets them. A revision with native extensions
gets the tools of an extension when the client did not declare that extension.

The `extensions` option of the connection replaces that rule. With `native`,
the request gets no extension tools. With `core`, the server treats the
client as a client without extensions: no declaration, no native results,
and the tools of each extension.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .exchange import Exchange
from .resource_tools import extensions_option
from .specs import ToolSpec

if TYPE_CHECKING:
    from .registry import Registry


def native_extensions(ex: Exchange) -> bool:
    """Tell if this request uses the native form of the extensions."""
    return ex.adapter.supports_extensions and extensions_option(ex.request) != "core"


def declares(ex: Exchange, extension: str) -> bool:
    """Tell if the client declares this extension and the request uses the native form."""
    if not native_extensions(ex):
        return False
    declared = ex.call.client.capabilities.get("extensions")
    return isinstance(declared, dict) and extension in declared


def shows_tools(ex: Exchange, extension: str) -> bool:
    """Tell if this request gets the tools of the extension."""
    if not native_extensions(ex):
        return True
    if extensions_option(ex.request) == "native":
        return False
    return not declares(ex, extension)


def extension_tools(registry: Registry, ex: Exchange) -> dict[str, ToolSpec]:
    """Give the extension tools that this request can list and call."""
    return {
        name: tool
        for extension, spec in registry.extensions.items()
        if spec.tools and spec.serves(ex.adapter.version) and shows_tools(ex, extension)
        for name, tool in spec.tools.items()
    }


def tools_depend_on_the_client(registry: Registry, ex: Exchange) -> bool:
    """Tell if the tool list of this revision changes with the declarations of the client."""
    return ex.adapter.supports_extensions and any(
        spec.tools and spec.serves(ex.adapter.version) for spec in registry.extensions.values()
    )
