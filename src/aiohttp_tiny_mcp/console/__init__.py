"""Optional HTML console for an MCP endpoint."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from aiohttp import web
from pydantic import BaseModel

from aiohttp_tiny_mcp.protocol.schema import inline_refs

log = logging.getLogger("aiohttp_tiny_mcp")

HERE = Path(__file__).parent

FILES = {
    "": ("index.html", "text/html"),
    "console.js": ("console.js", "application/javascript"),
    "agent-config.js": ("agent-config.js", "application/javascript"),
    "console.css": ("console.css", "text/css"),
    "oauth-callback": ("oauth-callback.html", "text/html"),
}


def check_query_property(property_schema: dict[str, Any], name: str, *, item: bool = False) -> None:
    """Require one scalar type or a list of scalars, with optional nullability."""
    branches = property_schema.get("anyOf", property_schema.get("oneOf"))
    if branches is not None:
        candidates = [branch for branch in branches if branch.get("type") != "null"]
        if len(candidates) != 1:
            raise ValueError(f"Query parameter {name!r} must have one non-null type.")
        check_query_property(candidates[0], name, item=item)
        return
    kind = property_schema.get("type")
    if isinstance(kind, list):
        kinds = set(kind) - {"null"}
        if len(kinds) > 1:
            raise ValueError(f"Query parameter {name!r} must have one non-null type.")
        kind = next(iter(kinds), "null")
    if kind == "array" and not item:
        items = property_schema.get("items", {})
        check_query_property(items, name, item=True)
        return
    if kind not in {"string", "integer", "number", "boolean", "null"}:
        raise ValueError(f"Query parameter {name!r} must be a scalar or a list of scalars.")


#: The query options that select the resource interface of the endpoint.
RESOURCE_OPTIONS: dict[str, Any] = {
    "resources": {
        "title": "Resources",
        "type": "string",
        "enum": ["native", "tool"],
        "description": "How the client gets resources. With no selection, the interface is native.",
    },
    "prompts": {
        "title": "Prompts",
        "type": "string",
        "enum": ["native", "resource", "tool"],
        "description": (
            "How the client gets prompts. resource puts them in the resource catalogue, "
            "tool gives the prompt tools. With no selection, the interface is native."
        ),
    },
}

#: The query option that selects the form of the extensions.
EXTENSION_OPTIONS: dict[str, Any] = {
    "extensions": {
        "title": "Extensions",
        "type": "string",
        "enum": ["native", "core"],
        "description": (
            "The form of the extensions on 2026-07-28. core gives them as resources and "
            "tools only. native gives no extension tools."
        ),
    },
}


def built_in_options(*, resource_tools: bool, code_mode: bool = False) -> dict[str, Any]:
    """Give the schema properties of the query options that each endpoint reads."""
    options = {**RESOURCE_OPTIONS, **EXTENSION_OPTIONS} if resource_tools else EXTENSION_OPTIONS
    options = deepcopy(options)
    if code_mode:
        options["tools"] = {
            "title": "Tools",
            "type": "string",
            "enum": ["native", "code"],
            "description": "Select native tools or Code Mode. Leave empty for both.",
        }
        if resource_tools:
            for name in RESOURCE_OPTIONS:
                options[name]["enum"].append("code")
                options[name]["description"] += " Select code for access only in Code Mode."
    return options


@dataclass(frozen=True)
class ConsoleEndpoint:
    """Describe an existing MCP route and its query fields for the console."""

    path: str
    description: str
    query: type[BaseModel] | None = None
    auth: Sequence[Literal["none", "basic", "bearer", "query", "custom", "oauth"]] | None = None
    server_name: str | None = None

    def definition(self, *, resource_tools: bool = True, code_mode: bool = False) -> dict[str, Any]:
        """Return validated, JSON-compatible endpoint metadata.

        The query fields of the application come first. The options that the
        endpoint always reads come after them. A field of the application
        replaces an option with the same name.
        """
        if (
            not isinstance(self.path, str)
            or not self.path.startswith("/")
            or self.path.startswith("//")
            or "\\" in self.path
            or "#" in self.path
            or any(ord(character) < 32 or ord(character) == 127 for character in self.path)
        ):
            raise ValueError("A console endpoint needs a root-relative path without a fragment.")
        address = urlsplit(self.path)
        if address.scheme or address.netloc:
            raise ValueError("A console endpoint must be on the same origin.")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("A console endpoint needs a nonempty description.")
        if self.server_name is not None and (
            not isinstance(self.server_name, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.server_name) is None
        ):
            raise ValueError(
                "A console endpoint server_name needs 1–64 letters, numbers, "
                "underscores, or hyphens."
            )
        auth = list(self.auth) if self.auth is not None else None
        if auth is not None:
            supported = {"none", "basic", "bearer", "query", "custom", "oauth"}
            if not auth or any(
                not isinstance(method, str) or method not in supported for method in auth
            ):
                raise ValueError(
                    "Console endpoint auth must contain supported authentication types."
                )
            if len(auth) != len(set(auth)):
                raise ValueError("Console endpoint authentication types must be unique.")
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        if self.query is not None:
            if not isinstance(self.query, type) or not issubclass(self.query, BaseModel):
                raise ValueError("A console endpoint query must be a Pydantic model class.")
            try:
                schema = inline_refs(self.query.model_json_schema())
            except RecursionError as error:
                raise ValueError("Recursive console query models are not supported.") from error
            if schema.get("type") != "object" or "properties" not in schema:
                raise ValueError("A console endpoint query must describe named fields.")
            for name, property_schema in schema["properties"].items():
                check_query_property(property_schema, name)
        declared = schema["properties"]
        options = built_in_options(resource_tools=resource_tools, code_mode=code_mode)
        schema = {
            **schema,
            "properties": {
                **declared,
                **{name: option for name, option in options.items() if name not in declared},
            },
        }
        return {
            "path": self.path,
            "description": self.description,
            "query": schema,
            "auth": auth,
            "server_name": self.server_name,
        }


class Console:
    """Serve the console."""

    def __init__(
        self,
        endpoint_path: str = "/mcp",
        *,
        title: str = "MCP console",
        description: str = "",
        template: str | Path | None = None,
        variables: Mapping[str, str] | None = None,
        oauth_client_id: str | None = None,
        endpoints: Sequence[ConsoleEndpoint] | None = None,
        resource_tools: bool = True,
        code_mode: bool = False,
    ) -> None:
        self.endpoints = tuple(endpoints or ())
        self.endpoint_definitions = [
            endpoint.definition(resource_tools=resource_tools, code_mode=code_mode)
            for endpoint in self.endpoints
        ]
        paths = [endpoint.path for endpoint in self.endpoints]
        if len(paths) != len(set(paths)):
            raise ValueError("Console endpoint paths must be unique.")
        if not oauth_client_id and any(
            "oauth" in (definition["auth"] or []) for definition in self.endpoint_definitions
        ):
            raise ValueError("Declared OAuth authentication requires oauth_client_id.")
        self.endpoint_path = paths[0] if paths else endpoint_path
        self.title = title
        self.description = description
        self.template = Path(template) if template else HERE / "index.html"
        self.variables = dict(variables or {})
        self.oauth_client_id = oauth_client_id
        self.resource_tools = resource_tools
        self.code_mode = code_mode

    def substitutions(self, base: str) -> dict[str, str]:
        return {
            "ENDPOINT": self.endpoint_path,
            "ENDPOINTS": json.dumps(self.endpoint_definitions),
            "ENDPOINT_OPTIONS": json.dumps(
                {
                    "type": "object",
                    "properties": built_in_options(
                        resource_tools=self.resource_tools, code_mode=self.code_mode
                    ),
                }
            ),
            "BASE": base,
            "TITLE": self.title,
            "DESCRIPTION": self.description,
            "OAUTH_CLIENT_ID": self.oauth_client_id or "",
            "RESOURCE_TOOLS": json.dumps(self.resource_tools),
            **self.variables,
        }

    def render(self, name: str, base: str = "/console") -> str:
        source = self.template if name == "index.html" else HERE / name
        text = source.read_text(encoding="utf-8")
        for key, value in self.substitutions(base).items():
            text = text.replace("{{" + key + "}}", escape(str(value), quote=True))
        return text

    def reached(self, request: web.Request, wanted: str) -> str:
        """The prefix the browser used, taken from this request.

        The page prints absolute addresses, and only the request knows them. A
        subapplication adds its prefix to the request path and not to the route,
        so a stored prefix would be wrong there.
        """
        path = request.path
        if wanted:
            path = path[: -(len(wanted) + 1)]
        return path.rstrip("/")

    async def handle(self, request: web.Request) -> web.StreamResponse:
        wanted = request.match_info.get("file", "")
        found = FILES.get(wanted)
        if found is None:
            raise web.HTTPNotFound
        name, content_type = found
        return web.Response(
            text=self.render(name, self.reached(request, wanted)),
            content_type=content_type,
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    def routes(self, path: str = "/console") -> list[web.RouteDef]:
        """The page, its assets, and the OAuth callback page."""
        base = path.rstrip("/")
        log.debug("console at %s, for the endpoint at %s", base, self.endpoint_path)
        return [
            web.get(base, self.handle),
            web.get(f"{base}/", self.handle),
            web.get(f"{base}/{{file}}", self.handle),
        ]

    @staticmethod
    def is_public(request: web.Request) -> bool:
        """Identify a mounted console asset for application authentication middleware.

        Check the resolved handler, method, and file allowlist. No path prefix
        is trusted, and an unmounted console grants no exemptions.
        """
        handler = request.match_info.handler
        console = getattr(handler, "__self__", None)
        return (
            request.method in {"GET", "HEAD"}
            and isinstance(console, Console)
            and handler == console.handle
            and request.match_info.get("file", "") in FILES
        )

    def setup(self, app: web.Application, path: str = "/console") -> web.Application:
        log.debug("adding the console routes to %r", app)
        app.add_routes(self.routes(path))
        return app


__all__ = ["Console", "ConsoleEndpoint"]
