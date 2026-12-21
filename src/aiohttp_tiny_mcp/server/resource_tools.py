"""Optional tool access to resources and per-request interface selection."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field

from aiohttp_tiny_mcp.icons import Icons, expand_icons
from aiohttp_tiny_mcp.protocol.adapter import Adapter, RequestLike
from aiohttp_tiny_mcp.protocol.core import Failure, Outcome, Value
from aiohttp_tiny_mcp.protocol.models import (
    CallToolResult,
    Hint,
    ListParams,
    PromptArgumentDef,
    ResourceDef,
    ResourceTemplateDef,
)

from .exchange import Exchange
from .specs import ToolSpec

if TYPE_CHECKING:
    from .registry import Registry

RESOURCE_TOOL_NAMES = frozenset({"mcp_resources_list", "mcp_resources_read"})
PROMPT_TOOL_NAMES = frozenset({"mcp_prompts_list", "mcp_prompts_get"})
#: The scheme of a prompt that a client reads as a resource.
PROMPT_SCHEME = "prompt:"
NATIVE = frozenset({"native"})
TOOL_MODES = frozenset({"native", "code"})


def mode_set(values: Collection[str] | None) -> frozenset[str]:
    if values is None:
        return frozenset()
    return frozenset({values}) if isinstance(values, str) else frozenset(values)


def tool_modes(registry: Registry, request: RequestLike) -> frozenset[str]:
    """Select the outer tool interface. The inner catalogue uses separate filters."""
    if registry.code_mode is None:
        return TOOL_MODES
    if not isinstance(request, web.Request):
        from .stdio import StdioRequest

        return request.tool_modes if isinstance(request, StdioRequest) else TOOL_MODES
    return select_tools(request.query.getall("tools", []))


def select_tools(values: Collection[str] | None) -> frozenset[str]:
    modes = mode_set(values)
    if not modes <= TOOL_MODES:
        raise ValueError("tools must be native or code")
    return modes or TOOL_MODES


def hidden_resources(ex: Exchange) -> frozenset[str]:
    runtime = ex.registry.code_mode
    if runtime is not None and "code" not in tool_modes(ex.registry, ex.request):
        return runtime.addresses
    return frozenset()


def resource_modes(registry: Registry, request: RequestLike) -> frozenset[str]:
    """Read interface modes without assigning state to a shared registry."""
    if not registry.resource_tools:
        return NATIVE
    if not isinstance(request, web.Request):
        from .stdio import StdioRequest

        return request.resource_modes if isinstance(request, StdioRequest) else NATIVE
    return select_resources(request.query.getall("resources", []))


def select_resources(values: Collection[str] | None) -> frozenset[str]:
    modes = mode_set(values)
    if not modes <= {"native", "tool", "code"}:
        raise ValueError("resources must be native, tool or code")
    return modes or NATIVE


def extensions_option(request: RequestLike) -> str | None:
    """Give the `extensions` option of the connection, or None where it has none.

    On revisions with native extensions, `native` hides extension tools.
    With `core`, the server hides extension declarations and shows the tools.
    """
    if not isinstance(request, web.Request):
        from .stdio import StdioRequest

        return request.extensions if isinstance(request, StdioRequest) else None
    return select_extensions(request.query.getall("extensions", []))


def select_extensions(values: Collection[str] | None) -> str | None:
    modes = mode_set(values)
    if not modes <= {"native", "core"}:
        raise ValueError("extensions must be native or core")
    if "core" in modes:
        return "core"
    return "native" if modes else None


def prompt_modes(registry: Registry, request: RequestLike) -> frozenset[str]:
    """Read the forms of the prompts that the connection selects.

    `native` gives the prompt methods, `resource` gives prompt addresses in the
    resource catalogue, and `tool` gives the prompt tools. Without a value, the
    form is native. The code form keeps prompts inside Code Mode.
    """
    if not registry.resource_tools:
        return NATIVE
    if not isinstance(request, web.Request):
        from .stdio import StdioRequest

        return request.prompt_modes if isinstance(request, StdioRequest) else NATIVE
    return select_prompts(request.query.getall("prompts", []))


def select_prompts(values: Collection[str] | None) -> frozenset[str]:
    modes = mode_set(values)
    if not modes <= {"native", "resource", "tool", "code"}:
        raise ValueError("prompts must be native, resource, tool or code")
    return modes or NATIVE


def check_options(registry: Registry, request: RequestLike) -> None:
    """Refuse a connection whose form options have an unknown value."""
    try:
        tools = tool_modes(registry, request)
        resources = resource_modes(registry, request)
        prompts = prompt_modes(registry, request)
        extensions_option(request)
        if ("code" in resources or "code" in prompts) and (
            registry.code_mode is None or "code" not in tools
        ):
            raise ValueError("The code interface requires CodeMode")
    except ValueError as exc:
        if isinstance(request, web.Request):
            raise web.HTTPBadRequest(text=str(exc)) from exc
        raise


def request_capabilities(
    registry: Registry, adapter: Adapter, request: RequestLike
) -> dict[str, Any]:
    """Give the capabilities of the server for the forms that the connection selects."""
    resources = resource_modes(registry, request)
    prompts = prompt_modes(registry, request)
    caps = dict(adapter.capabilities(registry))
    if "native" not in resources:
        caps.pop("resources", None)
    if "native" not in prompts:
        caps.pop("prompts", None)
    if "native" not in resources and "native" not in prompts and "code" in prompts:
        caps.pop("completions", None)
    if "resource" in prompts and registry.prompts and "native" in resources:
        caps.setdefault("resources", {})
    if ("tool" in resources and registry.resource_tool_specs) or (
        "tool" in prompts and registry.prompt_tool_specs
    ):
        caps["tools"] = {"listChanged": True}
    return caps


class ResourceListArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    templates: bool | None = Field(
        default=None,
        description=(
            "Omit or use null for all entries; true lists address templates, "
            "false lists ready-to-use addresses."
        ),
    )
    query: str | None = Field(
        default=None,
        description=(
            "Text to find in an address, ignoring case. "
            "Omit, use null or an empty string to list all entries."
        ),
    )
    cursor: str | None = Field(
        default=None,
        description="Pass nextCursor to get the next page; keep templates and query unchanged.",
    )


class ResourceReadArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str = Field(
        description=(
            "An address from mcp_resources_list. "
            "Replace any {placeholders} with concrete values first."
        )
    )


class PromptAddress(ResourceTemplateDef):
    arguments: list[PromptArgumentDef]


class PromptListArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(
        default=None,
        description="Keep only the prompts whose name has this text. Omit it to get each prompt.",
    )
    cursor: str | None = Field(
        default=None,
        description="Pass nextCursor to get the next page; keep query unchanged.",
    )


class PromptGetArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="A name from mcp_prompts_list.")
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="The arguments of the prompt, as mcp_prompts_list describes them.",
    )


def prompts_as_resources(registry: Registry, request: RequestLike) -> bool:
    return "resource" in prompt_modes(registry, request)


#: The icons of a prompt address whose prompt declares none.
PROMPT_ICONS = expand_icons([Icons.COMMENTS])


def prompt_uri(name: str) -> str:
    return f"{PROMPT_SCHEME}//{quote(name, safe='')}"


def prompt_resources(registry: Registry, adapter: Adapter) -> list[ResourceDef]:
    """Give a fixed address for each prompt that takes no argument."""
    found = []
    for spec in registry.prompts.values():
        prompt = adapter.describe_prompt(spec)
        if prompt is None or prompt.arguments:
            continue
        found.append(
            ResourceDef(
                uri=prompt_uri(prompt.name),
                name=prompt.name,
                description=prompt.description or f"Render the {prompt.name} prompt.",
                mime_type="application/json",
                icons=prompt.icons or PROMPT_ICONS,
            )
        )
    return found


def prompt_addresses(registry: Registry, adapter: Adapter) -> list[PromptAddress]:
    """Give an address template for each prompt that takes arguments.

    Each argument is one pair of the query. A client leaves an optional
    argument out of the address.
    """
    addresses = []
    for spec in registry.prompts.values():
        prompt = adapter.describe_prompt(spec)
        if prompt is None or not prompt.arguments:
            continue
        pairs = "&".join(f"{quote(arg.name, safe='')}={{{arg.name}}}" for arg in prompt.arguments)
        description = prompt.description or f"Render the {prompt.name} prompt."
        optional = [arg.name for arg in prompt.arguments if not arg.required]
        if optional:
            description += f" Optional: {', '.join(optional)}; leave an optional pair out."
        addresses.append(
            PromptAddress(
                uri_template=f"{prompt_uri(prompt.name)}?{pairs}",
                name=prompt.name,
                description=description,
                mime_type="application/json",
                icons=prompt.icons or PROMPT_ICONS,
                arguments=prompt.arguments,
            )
        )
    return addresses


def prompt_address(uri: str) -> tuple[str, dict[str, Any]]:
    """Divide a prompt address into the name of the prompt and its arguments."""
    address = urlsplit(uri)
    # Python 3.10 rejects an empty query in strict mode.
    params = (
        parse_qs(address.query, keep_blank_values=True, strict_parsing=True, errors="strict")
        if address.query
        else {}
    )
    if (
        not address.netloc
        or address.path
        or address.fragment
        or any(len(values) != 1 for values in params.values())
    ):
        raise ValueError("invalid prompt address")
    return unquote(address.netloc, errors="strict"), {
        name: values[0] for name, values in params.items()
    }


def resource_result(outcome: Outcome) -> CallToolResult:
    if isinstance(outcome, Failure):
        return CallToolResult.failure(outcome.message)
    assert isinstance(outcome, Value)
    return CallToolResult.of(
        outcome.result.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


async def mcp_resources_list(args: ResourceListArguments, ex: Exchange) -> CallToolResult:
    """Call this tool to inspect available URL-addressed data and find addresses to read."""
    from .dispatcher import Dispatcher

    entries: list[tuple[str, ResourceDef | ResourceTemplateDef]] = []
    query = (args.query or "").casefold()
    with_prompts = prompts_as_resources(ex.registry, ex.request)
    if args.templates is not True:
        hidden = hidden_resources(ex)
        entries.extend(
            (f"resource:{definition.uri}", definition)
            for spec in ex.registry.resources_fixed.values()
            if isinstance(definition := ex.adapter.describe_resource(spec), ResourceDef)
            and definition.uri not in hidden
            and query in definition.uri.casefold()
        )
        if with_prompts:
            entries.extend(
                (f"resource:{definition.uri}", definition)
                for definition in prompt_resources(ex.registry, ex.adapter)
                if query in definition.uri.casefold()
            )
    if args.templates is not False:
        entries.extend(
            (f"template:{definition.uri_template}", definition)
            for spec in ex.registry.resources_templated
            if isinstance(definition := ex.adapter.describe_resource(spec), ResourceTemplateDef)
            and query in definition.uri_template.casefold()
        )
        if with_prompts:
            entries.extend(
                (f"template:{address.uri_template}", address)
                for address in prompt_addresses(ex.registry, ex.adapter)
                if query in address.uri_template.casefold()
            )
    entries.sort(key=lambda entry: entry[0])
    page = Dispatcher(ex.registry).paged(
        ex, entries, lambda entry: entry[0], ListParams(cursor=args.cursor)
    )
    if isinstance(page, Failure):
        return CallToolResult.failure(page.message)
    shown, next_cursor = page
    # A name and a title are for a person to read, and an icon is bytes or a URL for
    # one to look at. None of the three helps the model that reads this catalogue.
    result: dict[str, Any] = {
        "items": [
            definition.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
                exclude={"name", "title", "icons"},
            )
            for key, definition in shown
        ]
    }
    if next_cursor is not None:
        result["nextCursor"] = next_cursor
    return CallToolResult.of(result)


async def mcp_resources_read(args: ResourceReadArguments, ex: Exchange) -> CallToolResult:
    """Read URL-addressed data as text or base64-encoded binary content."""
    from .dispatcher import Dispatcher

    dispatcher = Dispatcher(ex.registry)
    if args.uri.casefold().startswith(PROMPT_SCHEME) and prompts_as_resources(
        ex.registry, ex.request
    ):
        return resource_result(await dispatcher.read_prompt_address(ex, args.uri))
    return resource_result(await dispatcher.read_resource(ex, uri=args.uri))


def resource_tool_specs() -> dict[str, ToolSpec]:
    return {
        "mcp_resources_list": ToolSpec.build(
            mcp_resources_list, annotations=Hint.READ_ONLY, icons=[Icons.FOLDER]
        ),
        "mcp_resources_read": ToolSpec.build(mcp_resources_read, icons=[Icons.FILE_LINES]),
    }


async def mcp_prompts_list(args: PromptListArguments, ex: Exchange) -> CallToolResult:
    """Call this tool to see the prompt templates of the server and their arguments."""
    from .dispatcher import Dispatcher

    query = (args.query or "").casefold()
    prompts = [
        prompt
        for spec in ex.registry.prompts.values()
        if (prompt := ex.adapter.describe_prompt(spec)) is not None
        and query in prompt.name.casefold()
    ]
    prompts.sort(key=lambda item: item.name)
    page = Dispatcher(ex.registry).paged(
        ex, prompts, lambda item: item.name, ListParams(cursor=args.cursor)
    )
    if isinstance(page, Failure):
        return CallToolResult.failure(page.message)
    shown, next_cursor = page
    result: dict[str, Any] = {
        "items": [
            prompt.model_dump(
                mode="json", by_alias=True, exclude_none=True, exclude={"title", "icons"}
            )
            for prompt in shown
        ]
    }
    if next_cursor is not None:
        result["nextCursor"] = next_cursor
    return CallToolResult.of(result)


async def mcp_prompts_get(args: PromptGetArguments, ex: Exchange) -> CallToolResult:
    """Render one prompt template with its arguments and return its messages."""
    from .dispatcher import Dispatcher

    outcome = await Dispatcher(ex.registry).get_prompt(ex, name=args.name, arguments=args.arguments)
    return resource_result(outcome)


def prompt_tool_specs() -> dict[str, ToolSpec]:
    return {
        "mcp_prompts_list": ToolSpec.build(
            mcp_prompts_list, annotations=Hint.READ_ONLY, icons=[Icons.COMMENTS]
        ),
        "mcp_prompts_get": ToolSpec.build(mcp_prompts_get, icons=[Icons.CODE]),
    }
