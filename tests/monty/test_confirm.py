import json

import pytest

from aiohttp_tiny_mcp import (
    MemorySessionStore,
    Registry,
    elicit_accept,
    elicit_cancel,
    elicit_decline,
)
from aiohttp_tiny_mcp.testing import connect, over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402

PROGRAM = {
    "code": """
import sandbox
items = [1, 2, 3]
answer = await sandbox.confirm(f"Delete {len(items)} items?")
[answer, sum(items) if answer else 0]
"""
}


def server(store=None, **settings):
    return Registry("test", "1", extensions=[CodeMode(**settings)], session_store=store)


@pytest.fixture
def call():
    """Call code_mode on a new server each time. The servers share one session store."""
    store = MemorySessionStore()

    async def run(arguments=PROGRAM, **kwargs):
        async with over_http(server(store)) as client:
            return await client.call_tool("code_mode", arguments, **kwargs)

    return run


def reply(asked, result):
    (key,) = asked["inputRequests"]
    return {"request_state": asked["requestState"], "input_responses": {key: result}}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [(elicit_accept({}), [True, 6]), (elicit_decline(), [False, 0]), (elicit_cancel(), [False, 0])],
)
async def test_answer_resumes_the_program(call, answer, expected):
    asked = await call()
    (request,) = asked["inputRequests"].values()
    assert request["method"] == "elicitation/create"
    assert request["params"]["message"] == "Delete 3 items?"
    assert request["params"]["requestedSchema"] == {"type": "object", "properties": {}}
    result = await call(**reply(asked, answer))
    assert result.structured_content == expected


@pytest.mark.parametrize(("answer", "expected"), [({}, [True, 6]), (None, [False, 0])])
async def test_pushed_question(answer, expected):
    async with connect(server(), adapter="2025-11-25", answers={"Delete": answer}) as client:
        result = await client.call_tool("code_mode", PROGRAM)
    assert json.loads(result.content[0].text) == expected


async def test_two_questions(call):
    program = {
        "code": """
import asyncio
import sandbox
first = await sandbox.confirm("First?")
second, third = await asyncio.gather(sandbox.confirm("Second?"), sandbox.confirm("Third?"))
[first, second, third]
"""
    }
    asked = await call(program)
    asked = await call(program, **reply(asked, elicit_accept({})))
    requests = asked["inputRequests"]
    assert sorted(item["params"]["message"] for item in requests.values()) == ["Second?", "Third?"]
    answers = {
        key: elicit_accept({}) if item["params"]["message"] == "Third?" else elicit_decline()
        for key, item in requests.items()
    }
    result = await call(program, request_state=asked["requestState"], input_responses=answers)
    assert result.structured_content == [True, False, True]


async def test_client_without_elicitation():
    async with connect(server(), adapter="2025-11-25") as client:
        result = await client.call_tool("code_mode", PROGRAM)
    assert result.is_error
    assert result.content[0].text == "RuntimeError: This connection cannot ask the user."


@pytest.mark.parametrize("argument", ["''", "1", "None", ""])
async def test_invalid_message(argument):
    code = f"import sandbox\nawait sandbox.confirm({argument})"
    async with connect(server()) as client:
        result = await client.call_tool("code_mode", {"code": code})
    assert result.is_error
    assert "sandbox.confirm(message)" in result.content[0].text


async def test_question_counts_as_a_call():
    async with over_http(server(max_calls=1)) as client:
        code = "import sandbox\nawait sandbox.confirm('One?')\nawait sandbox.confirm('Two?')"
        asked = await client.call_tool("code_mode", {"code": code})
        result = await client.call_tool(
            "code_mode", {"code": code}, **reply(asked, elicit_accept({}))
        )
    assert result.is_error
    assert result.content[0].text == "RuntimeError: The program reached its call limit."


async def test_catalogue():
    code = "import sandbox\nsandbox.describe('sandbox')"
    async with connect(server()) as client:
        result = await client.call_tool("code_mode", {"code": code})
    assert "await confirm(message)" in result.structured_content["description"]
