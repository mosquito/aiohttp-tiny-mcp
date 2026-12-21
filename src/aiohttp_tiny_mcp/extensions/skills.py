"""Publish a snapshot of local Agent Skills through the MCP Skills extension."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel

from aiohttp_tiny_mcp.extensions import Extension
from aiohttp_tiny_mcp.icons import Icons
from aiohttp_tiny_mcp.protocol.core import Failure, FailureKind, Rejected
from aiohttp_tiny_mcp.protocol.models import (
    BlobResourceContents,
    CacheableResult,
    ListParams,
    ListResourcesResult,
    Model,
    ReadResourceParams,
    ResourceDef,
    TextResourceContents,
)

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
#: The address of the resource that lists all skills of the server.
SKILLS_LIST = "skills://list"
#: The MIME type of the root of a skill.
DIRECTORY = "inode/directory"
MAX_RESOURCES = 512
MAX_BYTES = 16 * 1024 * 1024


class SkillResource(Model):
    uri: str
    digest: str
    size: int


class Skill(Model):
    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResource]


class ListSkillsResult(CacheableResult):
    skills: list[Skill]
    next_cursor: str | None = None


class GetSkillResult(CacheableResult):
    skill: Skill


class DirectoryParams(ListParams):
    uri: str


class Nothing(BaseModel):
    pass


class FilePath(BaseModel):
    path: str


def file_type(path: str) -> str:
    """Give the MIME type of a skill file from its name."""
    if path.lower().endswith(".md"):
        # Not each Python release has this type in its table.
        return "text/markdown"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def file_contents(
    uri: str, content: bytes, mime_type: str
) -> TextResourceContents | BlobResourceContents:
    """Give one file as text, or as a blob when it is not UTF-8."""
    try:
        return TextResourceContents(uri=uri, text=content.decode("utf-8"), mime_type=mime_type)
    except UnicodeDecodeError:
        return BlobResourceContents(
            uri=uri, blob=base64.b64encode(content).decode(), mime_type=mime_type
        )


def json_handler(uri: str, value: Any) -> Callable[..., Awaitable[TextResourceContents]]:
    text = json.dumps(value, ensure_ascii=False)

    async def read(args: Nothing) -> TextResourceContents:
        return TextResourceContents(uri=uri, text=text, mime_type="application/json")

    return read


def files_handler(
    root: str, files: dict[str, bytes]
) -> Callable[..., Awaitable[TextResourceContents | BlobResourceContents]]:
    async def read(args: FilePath) -> TextResourceContents | BlobResourceContents:
        content = files.get(args.path)
        uri = f"{root}/{quote(args.path, safe='/')}"
        if content is None:
            raise Rejected(Failure(FailureKind.RESOURCE_NOT_FOUND, f"resource not found: {uri}"))
        return file_contents(uri, content, file_type(args.path))

    return read


def frontmatter(content: bytes, directory_name: str) -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        raise ImportError("install aiohttp-tiny-mcp[skills] to load skill directories") from None

    # The frontmatter is the first document of a YAML stream. The loader stops
    # at the second `---`, thus it does not read the Markdown text.
    loader = yaml.SafeLoader(content.decode("utf-8"))
    try:
        loader.get_event()
        opening = loader.peek_event()
        if not (isinstance(opening, yaml.DocumentStartEvent) and opening.explicit):
            raise ValueError("SKILL.md must start with YAML frontmatter")
        value = loader.get_data()
        closing = loader.peek_event()
        if not (isinstance(closing, yaml.DocumentStartEvent) and closing.explicit):
            raise ValueError("SKILL.md frontmatter has no closing delimiter")
    except yaml.YAMLError as error:
        raise ValueError(f"invalid SKILL.md frontmatter: {error}") from error
    finally:
        loader.dispose()
    if not isinstance(value, dict):
        raise ValueError("SKILL.md frontmatter must be an object")
    # JSON round-tripping rejects YAML-only values and cyclic aliases. Comparing
    # the result also rejects non-string mapping keys instead of changing them.
    try:
        serialized = json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("SKILL.md frontmatter must contain JSON-compatible values") from None
    if serialized != value:
        raise ValueError("SKILL.md frontmatter must use string mapping keys")
    name = value.get("name")
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or name != directory_name
        or name.startswith("-")
        or name.endswith("-")
        or "--" in name
        or any(not (char == "-" or char.isdigit() or char.islower()) for char in name)
    ):
        raise ValueError(
            "skill name must match its directory and use lowercase letters/digits/hyphens"
        )
    description = value.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("skill description must contain 1 to 1024 characters")
    for field in ("license", "compatibility", "allowed-tools"):
        if field in value and not isinstance(value[field], str):
            raise ValueError(f"skill {field} must be a string")
    if "compatibility" in value and not 1 <= len(value["compatibility"]) <= 500:
        raise ValueError("skill compatibility must contain 1 to 500 characters")
    if "metadata" in value and (
        not isinstance(value["metadata"], dict)
        or any(not isinstance(item, str) for item in value["metadata"].values())
    ):
        raise ValueError("skill metadata must map strings to strings")
    return value


class Skills(Extension):
    """Serve immutable skill files and manifests without executing scripts.

    Load files before starting the server. Recreate the extension and registry
    to publish changed files, so manifests and resource bytes remain consistent.
    """

    @classmethod
    def from_directory(cls, directory: str | Path, *, page_size: int = 100) -> Skills:
        """Load one skill directory or a tree containing skill directories.

        Requires the ``skills`` extra. Symlinks and special files are rejected.
        Each skill is limited to 512 files and 16 MiB, including nested skills.
        """
        if page_size < 1:
            raise ValueError("page_size must be positive")
        root = Path(directory).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"not a skill directory: {root}")
        files: list[Path] = []

        def walk_error(error: OSError) -> None:
            raise error

        for parent, dirs, names in os.walk(root, onerror=walk_error):
            for name in dirs + names:
                path = Path(parent) / name
                if path.is_symlink():
                    raise ValueError(f"skill directories must not contain symlinks: {path}")
            for name in names:
                path = Path(parent) / name
                if not path.is_file():
                    raise ValueError(f"skill directories must contain regular files: {path}")
                files.append(path)
        definitions = sorted(path for path in files if path.name == "SKILL.md")
        if not definitions:
            raise ValueError(f"no SKILL.md files found in {root}")
        base = root.parent if root / "SKILL.md" in definitions else root
        extension = cls(SKILLS_EXTENSION, capabilities={"directoryRead": True})
        contents: dict[Path, bytes] = {}
        entries: dict[str, Skill] = {}
        directories: dict[str, dict[str, ResourceDef]] = {}

        def uri(path: Path) -> str:
            return "skill://" + quote(path.relative_to(base).as_posix(), safe="/")

        for definition in definitions:
            members = sorted(path for path in files if definition.parent in path.parents)
            if len(members) > MAX_RESOURCES:
                raise ValueError(f"skill exceeds {MAX_RESOURCES} files: {definition.parent}")
            size = 0
            manifest = []
            for path in members:
                if path not in contents:
                    with path.open("rb") as stream:
                        contents[path] = stream.read(MAX_BYTES + 1)
                content = contents[path]
                size += len(content)
                if size > MAX_BYTES:
                    raise ValueError(f"skill exceeds {MAX_BYTES} bytes: {definition.parent}")
                child = path
                while child != definition.parent:
                    children = directories.setdefault(uri(child.parent), {})
                    address = uri(child)
                    if address in children:
                        break
                    children[address] = ResourceDef(
                        uri=address,
                        name=child.name,
                        mime_type=file_type(child.name) if child == path else DIRECTORY,
                    )
                    child = child.parent
                manifest.append(
                    SkillResource(
                        uri=uri(path),
                        digest="sha256:" + hashlib.sha256(content).hexdigest(),
                        size=len(content),
                    )
                )
            entries[uri(definition)] = Skill(
                uri=uri(definition),
                frontmatter=frontmatter(contents[definition], definition.parent.name),
                resources=manifest,
            )

        def page(ordered: list[str], cursor: str | None) -> tuple[list[str], str | None]:
            start = 0
            if cursor is not None:
                try:
                    start = ordered.index(cursor) + 1
                except ValueError:
                    raise Rejected(
                        Failure(FailureKind.INVALID_PARAMS, "invalid skill cursor")
                    ) from None
            selected = ordered[start : start + page_size]
            more = start + len(selected) < len(ordered)
            return selected, selected[-1] if more else None

        ordered = sorted(entries)

        @extension.method("skills/list")
        async def list_skills(args: ListParams) -> ListSkillsResult:
            selected, cursor = page(ordered, args.cursor)
            return ListSkillsResult(
                skills=[entries[key] for key in selected],
                next_cursor=cursor,
            )

        @extension.method("resources/directory/read")
        async def read_directory(args: DirectoryParams) -> ListResourcesResult:
            children = directories.get(args.uri)
            if children is None:
                raise Rejected(
                    Failure(FailureKind.RESOURCE_NOT_FOUND, f"unknown directory: {args.uri}")
                )
            selected, cursor = page(sorted(children), args.cursor)
            return ListResourcesResult(
                resources=[children[key] for key in selected], next_cursor=cursor
            )

        @extension.method("skills/get")
        async def get_skill(args: ReadResourceParams) -> GetSkillResult:
            entry = entries.get(args.uri)
            if entry is None:
                raise Rejected(Failure(FailureKind.INVALID_PARAMS, f"unknown skill: {args.uri}"))
            return GetSkillResult(skill=entry)

        catalogue = []
        for definition in definitions:
            directory = definition.parent
            root_uri = uri(directory)
            entry = entries[uri(definition)]
            members = {
                path.relative_to(directory).as_posix(): content
                for path, content in contents.items()
                if directory in path.parents
            }
            extension.resource(
                root_uri,
                json_handler(root_uri, entry.wire()),
                name=str(entry.frontmatter["name"]),
                description=str(entry.frontmatter["description"]),
                mime_type=DIRECTORY,
                icons=[Icons.FOLDER],
            )
            extension.resource(
                root_uri + "/{+path}",
                files_handler(root_uri, members),
                name=f"{entry.frontmatter['name']} files",
                description=f"One file of the skill {entry.frontmatter['name']}.",
                icons=[Icons.FILE_LINES],
            )
            catalogue.append({"uri": entry.uri, "root": root_uri, "frontmatter": entry.frontmatter})
        extension.resource(
            SKILLS_LIST,
            json_handler(SKILLS_LIST, {"skills": catalogue}),
            name="skills",
            description=(
                "The skills of this server: the name, the description and the addresses "
                "of each skill. Read the address in `root` for the files of a skill."
            ),
            mime_type="application/json",
            icons=[Icons.LAYER_GROUP],
        )
        return extension
