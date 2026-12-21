from __future__ import annotations

import base64
import hashlib
import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Extension, Registry
from aiohttp_tiny_mcp.extensions.skills import SKILLS_EXTENSION, SKILLS_LIST, Skills
from aiohttp_tiny_mcp.protocol.models import ListParams
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.testing import connect, over_http, pick, serving


class EmptySkillArguments(BaseModel):
    pass


class SkillName(BaseModel):
    name: str


def write_skill(root, name="deploy", *, extra="", newline="\n"):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    content = (
        (
            f"---\nname: {directory.name}\ndescription: Deploy the application.\n"
            f"{extra}---\nFollow references/deployment.md.\n"
        )
        .replace("\n", newline)
        .encode()
    )
    (directory / "SKILL.md").write_bytes(content)
    return directory


@pytest.mark.parametrize("transport", [connect, over_http])
async def test_skill_manifest_matches_every_resource_and_snapshot(tmp_path, transport):
    directory = write_skill(
        tmp_path, extra="metadata:\n  owner: release-team\ncustom: [1, true]\n", newline="\r\n"
    )
    (directory / "references").mkdir()
    (directory / "references/deployment.md").write_text("Проверить сервис.\n")
    (directory / "image.bin").write_bytes(b"\x00\xff\x80")
    (directory / "scripts").mkdir()
    (directory / "scripts/deploy.py").write_text("raise RuntimeError('never execute')\n")
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path))
    # Reads must use the same snapshot as the digests even if disk contents change.
    original = (directory / "SKILL.md").read_bytes()
    (directory / "SKILL.md").write_text("changed after loading")
    async with transport(registry, adapter="2026-07-28") as client:
        caps = (await client.initialize())["capabilities"]
        assert caps["extensions"] == {SKILLS_EXTENSION: {"directoryRead": True}}
        assert "resources" in caps
        listed = await client.request_method("skills/list")
        assert listed["ttlMs"] == 0
        assert listed["cacheScope"] == "private"
        (entry,) = listed["skills"]
        assert entry["frontmatter"]["custom"] == [1, True]
        assert entry["frontmatter"]["metadata"] == {"owner": "release-team"}
        assert entry["uri"] == "skill://deploy/SKILL.md"
        assert len(entry["resources"]) == 4
        found = await client.request_method("skills/get", {"uri": entry["uri"]})
        assert found["skill"] == entry
        assert {item.uri for item in await client.list_resources()} == {
            "skills://list",
            "skill://deploy",
        }
        templates = [item.uri_template for item in await client.list_resource_templates()]
        assert templates == ["skill://deploy/{+path}"]
        for resource in entry["resources"]:
            contents = (await client.read_resource(resource["uri"])).contents[0]
            data = (
                contents.text.encode()
                if hasattr(contents, "text")
                else base64.b64decode(contents.blob)
            )
            assert len(data) == resource["size"]
            assert "sha256:" + hashlib.sha256(data).hexdigest() == resource["digest"]
            if resource["uri"] == entry["uri"]:
                assert data == original
        for method, params in [
            ("skills/get", {}),
            ("skills/get", {"uri": "skill://deploy/scripts/deploy.py"}),
            ("skills/get", {"uri": "skill://unknown/SKILL.md"}),
            ("skills/list", {"cursor": "unknown"}),
        ]:
            with pytest.raises(ClientError) as error:
                await client.request_method(method, params)
            assert error.value.code == -32602
        for missing in ("skill://deploy/../secret", "skill://deploy/missing.md", "skill://deploy/"):
            with pytest.raises(ClientError, match="resource not found"):
                await client.read_resource(missing)


@pytest.mark.parametrize("transport", [connect, over_http])
async def test_skill_directory_lists_direct_children_from_the_snapshot(tmp_path, transport):
    directory = write_skill(tmp_path)
    (directory / "docs").mkdir()
    (directory / "docs/a b.md").write_text("first")
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path, page_size=1))
    (directory / "docs/later.md").write_text("second")
    async with transport(registry, adapter="2026-07-28") as client:
        method = "resources/directory/read"
        root = "skill://deploy"
        first = await client.request_method(method, {"uri": root})
        assert [item["name"] for item in first["resources"]] == ["SKILL.md"]
        second = await client.request_method(method, {"uri": root, "cursor": first["nextCursor"]})
        assert "nextCursor" not in second
        assert second["resources"] == [
            {"uri": root + "/docs", "name": "docs", "mimeType": "inode/directory"}
        ]
        files = await client.request_method(method, {"uri": root + "/docs"})
        assert "nextCursor" not in files
        assert files["resources"] == [
            {"uri": root + "/docs/a%20b.md", "name": "a b.md", "mimeType": "text/markdown"}
        ]
        with pytest.raises(ClientError, match="invalid skill cursor"):
            await client.request_method(
                method, {"uri": root + "/docs", "cursor": first["nextCursor"]}
            )
        with pytest.raises(ClientError, match="unknown directory"):
            await client.request_method(method, {"uri": root + "/SKILL.md"})


async def test_nested_skills_are_flat_and_paginated_with_complete_manifests(tmp_path):
    write_skill(tmp_path, "deploy")
    write_skill(tmp_path, "deploy/nested")
    write_skill(tmp_path, "team/deploy")
    registry = Registry("nested", "1")
    registry.extension(Skills.from_directory(tmp_path, page_size=1))
    async with connect(registry, adapter="2026-07-28") as client:
        entries = []
        params = {}
        while True:
            page = await client.request_method("skills/list", params)
            entries.extend(page["skills"])
            if "nextCursor" not in page:
                break
            params = {"cursor": page["nextCursor"]}
        assert [item["uri"] for item in entries] == [
            "skill://deploy/SKILL.md",
            "skill://deploy/nested/SKILL.md",
            "skill://team/deploy/SKILL.md",
        ]
        assert len(entries[0]["resources"]) == 2
        assert entries[0]["resources"][1] == entries[1]["resources"][0]


@pytest.mark.parametrize("version", tuple(AdapterSet.default().by_version))
async def test_each_revision_lists_the_skills_and_reads_their_files(tmp_path, version):
    directory = write_skill(tmp_path)
    (directory / "references").mkdir()
    (directory / "references/deployment.md").write_text("Check the service.\n")
    (directory / "image.bin").write_bytes(b"\x00\xff\x80")
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path))
    async with connect(registry, adapter=version) as client:
        resources = {item.uri: item for item in await client.list_resources()}
        assert set(resources) == {SKILLS_LIST, "skill://deploy"}
        assert resources["skill://deploy"].name == "deploy"
        assert resources["skill://deploy"].description == "Deploy the application."
        assert resources["skill://deploy"].mime_type == "inode/directory"
        assert resources[SKILLS_LIST].mime_type == "application/json"
        (template,) = await client.list_resource_templates()
        if version in ("2026-07-28", "2025-11-25"):
            # These revisions carry icons.
            assert resources[SKILLS_LIST].icons
            assert resources["skill://deploy"].icons
            assert template.icons

        listing = (await client.read_resource(SKILLS_LIST)).contents[0]
        assert listing.mime_type == "application/json"
        assert json.loads(listing.text) == {
            "skills": [
                {
                    "uri": "skill://deploy/SKILL.md",
                    "root": "skill://deploy",
                    "frontmatter": {"name": "deploy", "description": "Deploy the application."},
                }
            ]
        }

        root = (await client.read_resource("skill://deploy")).contents[0]
        assert root.mime_type == "application/json"
        skill = json.loads(root.text)
        assert skill == (await client.request_method("skills/get", {"uri": skill["uri"]}))["skill"]
        assert [item["uri"] for item in skill["resources"]] == [
            "skill://deploy/SKILL.md",
            "skill://deploy/image.bin",
            "skill://deploy/references/deployment.md",
        ]

        document = (await client.read_resource("skill://deploy/SKILL.md")).contents[0]
        assert document.uri == "skill://deploy/SKILL.md"
        assert document.mime_type == "text/markdown"
        assert document.text == (directory / "SKILL.md").read_text()
        nested = (await client.read_resource("skill://deploy/references/deployment.md")).contents[0]
        assert nested.text == "Check the service.\n"
        image = (await client.read_resource("skill://deploy/image.bin")).contents[0]
        assert base64.b64decode(image.blob) == b"\x00\xff\x80"


async def test_a_nested_skill_has_its_own_root_and_its_own_files(tmp_path):
    outer = write_skill(tmp_path, "outer")
    inner = write_skill(outer, "inner")
    (inner / "notes.md").write_text("inner notes\n")
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path))
    async with connect(registry, adapter="2025-11-25") as client:
        assert {item.uri for item in await client.list_resources()} == {
            SKILLS_LIST,
            "skill://outer",
            "skill://outer/inner",
        }
        assert {item.uri_template for item in await client.list_resource_templates()} == {
            "skill://outer/{+path}",
            "skill://outer/inner/{+path}",
        }
        listing = json.loads((await client.read_resource(SKILLS_LIST)).contents[0].text)
        assert [item["root"] for item in listing["skills"]] == [
            "skill://outer",
            "skill://outer/inner",
        ]
        inner_root = json.loads(
            (await client.read_resource("skill://outer/inner")).contents[0].text
        )
        assert inner_root["uri"] == "skill://outer/inner/SKILL.md"
        notes = (await client.read_resource("skill://outer/inner/notes.md")).contents[0]
        assert notes.text == "inner notes\n"
        assert notes.uri == "skill://outer/inner/notes.md"


@pytest.mark.parametrize("version", tuple(AdapterSet.default().by_version))
async def test_the_resource_tools_find_the_skills_and_read_their_files(tmp_path, version):
    directory = write_skill(tmp_path)
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(directory))
    adapter = pick(version)
    async with serving(registry) as url, Client(url + "?resources=tool", adapter) as client:
        await client.initialize()
        listed = await client.call_tool("mcp_resources_list", {"query": "skill"})
        items = json.loads(listed.content[0].text)["items"]
        assert [item.get("uri") or item.get("uriTemplate") for item in items] == [
            "skill://deploy",
            SKILLS_LIST,
            "skill://deploy/{+path}",
        ]
        catalogue = await client.call_tool("mcp_resources_read", {"uri": SKILLS_LIST})
        text = json.loads(catalogue.content[0].text)["contents"][0]["text"]
        (skill,) = json.loads(text)["skills"]
        result = await client.call_tool("mcp_resources_read", {"uri": skill["uri"]})
        body = (directory / "SKILL.md").read_text()
        assert json.loads(result.content[0].text)["contents"][0]["text"] == body


@pytest.mark.parametrize("version", tuple(AdapterSet.default().by_version))
async def test_resource_tools_list_and_read_a_live_skill_file(version):
    registry = Registry("skills", "1")
    uri = "skill://deploy/SKILL.md"
    body = "---\nname: deploy\ndescription: Deploy the application.\n---\nDeploy the blue release."
    extension = Extension(SKILLS_EXTENSION)

    @extension.resource(uri, mime_type="text/markdown")
    async def read_skill(args: EmptySkillArguments) -> str:
        return body

    registry.extension(extension)
    adapter = pick(version)
    async with serving(registry) as url, Client(url + "?resources=tool", adapter) as client:
        await client.initialize()
        listed = await client.call_tool("mcp_resources_list", {"query": "SKILL.md"})
        (entry,) = json.loads(listed.content[0].text)["items"]
        assert entry["uri"] == uri

        result = await client.call_tool("mcp_resources_read", {"uri": entry["uri"]})
        assert json.loads(result.content[0].text)["contents"][0]["text"] == body
        body = body.replace("blue", "green")
        result = await client.call_tool("mcp_resources_read", {"uri": entry["uri"]})
        assert "green release" in json.loads(result.content[0].text)["contents"][0]["text"]


async def test_resource_tools_do_not_enumerate_live_skill_template_instances():
    extension = Extension(SKILLS_EXTENSION)

    @extension.method("skills/list")
    async def list_skills(args: ListParams) -> dict:
        return {"skills": [{"uri": "skill://deploy/SKILL.md", "resources": "dynamic"}]}

    @extension.resource("skill://{name}/SKILL.md")
    async def read_skill(args: SkillName) -> str:
        return f"Instructions for {args.name}"

    registry = Registry("skills", "1")
    registry.extension(extension)
    async with (
        serving(registry) as url,
        Client(url + "?resources=tool", pick("2026-07-28")) as client,
    ):
        await client.initialize()
        listed = await client.call_tool("mcp_resources_list", {})
        assert json.loads(listed.content[0].text)["items"] == [
            {"uriTemplate": "skill://{name}/SKILL.md"}
        ]
        result = await client.call_tool("mcp_resources_read", {"uri": "skill://deploy/SKILL.md"})
        assert (
            json.loads(result.content[0].text)["contents"][0]["text"] == "Instructions for deploy"
        )


@pytest.mark.parametrize(
    "body",
    [
        "no frontmatter",
        "---\nname: deploy\n",
        "---\n[]\n---\n",
        "---\nname: other\ndescription: Valid\n---\n",
        "---\nname: deploy\ndescription: ''\n---\n",
        "---\nname: deploy\ndescription: Valid\ncustom: 2026-01-01\n---\n",
        "---\nname: deploy\ndescription: Valid\ncustom: {1: value}\n---\n",
        "---\nname: deploy\ndescription: Valid\nmetadata: {version: 1}\n---\n",
        "---\nname: deploy\ndescription: [invalid yaml\n---\n",
    ],
)
def test_invalid_frontmatter_is_rejected(tmp_path, body):
    directory = write_skill(tmp_path)
    (directory / "SKILL.md").write_text(body)
    with pytest.raises(ValueError):
        Skills.from_directory(tmp_path)


@pytest.mark.parametrize("directory_link", [False, True])
def test_symlinks_are_rejected(tmp_path, directory_link):
    directory = write_skill(tmp_path)
    target = tmp_path / "outside"
    if directory_link:
        target.mkdir()
    else:
        target.write_text("private")
    (directory / "link").symlink_to(target, target_is_directory=directory_link)
    with pytest.raises(ValueError, match="symlinks"):
        Skills.from_directory(directory)


def test_skill_limits_and_empty_directories(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="no SKILL.md"):
        Skills.from_directory(tmp_path)
    directory = write_skill(tmp_path)
    (directory / "extra").write_bytes(b"abc")
    monkeypatch.setattr("aiohttp_tiny_mcp.extensions.skills.MAX_RESOURCES", 1)
    with pytest.raises(ValueError, match="files"):
        Skills.from_directory(tmp_path)
    monkeypatch.setattr("aiohttp_tiny_mcp.extensions.skills.MAX_RESOURCES", 512)
    monkeypatch.setattr("aiohttp_tiny_mcp.extensions.skills.MAX_BYTES", 10)
    with pytest.raises(ValueError, match="bytes"):
        Skills.from_directory(tmp_path)


@pytest.mark.parametrize(
    ("text", "description"),
    [
        (
            "---\nname: deploy\ndescription: >\n  Deploy the app\n  and check it.\n---\nBody\n",
            "Deploy the app and check it.\n",
        ),
        (
            "---\nname: deploy\ndescription: |\n  first\n  ---\n  last\n---\nBody\n",
            "first\n---\nlast\n",
        ),
        (
            '---\nname: deploy\ndescription: "Deploy: the app"\n---\n- [ not YAML\n\tkey: : {\n',
            "Deploy: the app",
        ),
        ("﻿---\nname: deploy\ndescription: With a mark\n---\nBody\n", "With a mark"),
        ("---\nname: deploy\ndescription: No body\n---", "No body"),
    ],
    ids=["folded", "dashes in a value", "text that is not YAML", "byte order mark", "no text"],
)
async def test_the_loader_reads_only_the_frontmatter_of_a_skill(tmp_path, text, description):
    directory = tmp_path / "deploy"
    directory.mkdir()
    (directory / "SKILL.md").write_text(text, encoding="utf-8")
    registry = Registry("skills", "1")
    registry.extension(Skills.from_directory(tmp_path))
    async with connect(registry, adapter="2026-07-28") as client:
        (entry,) = (await client.request_method("skills/list"))["skills"]
        assert entry["frontmatter"] == {"name": "deploy", "description": description}
        document = await client.read_resource(entry["uri"])
        assert document.contents[0].text == text
