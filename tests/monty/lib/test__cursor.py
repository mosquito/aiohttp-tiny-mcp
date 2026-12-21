"""Tests of _cursor.py. A fake `_tools` module gives the pages."""

import pytest

pytestmark = pytest.mark.asyncio(loop_scope="module")

CALLS = []
# Each cursor token gives the items of a page and the next token.
PAGES = {None: ([1, 2], "a"), "a": ([3], "b"), "b": ([], None)}


async def call(name, **arguments):
    CALLS.append([name, arguments])
    if name == "broken":
        raise RuntimeError("The tool failed.")
    return PAGES[arguments.get("cursor")]


@pytest.fixture(scope="module")
def host_modules():
    return {"_tools": {"call": call}}


@pytest.fixture(autouse=True)
def calls():
    CALLS.clear()
    return CALLS


async def test_fetch_all(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {"q": 1})
        return [await cursor.fetch_all(), cursor.done, cursor.next_cursor]

    assert await monty(program) == [[1, 2, 3], True, None]
    assert calls == [
        ["pages", {"q": 1}],
        ["pages", {"q": 1, "cursor": "a"}],
        ["pages", {"q": 1, "cursor": "b"}],
    ]


async def test_next(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {})
        return [await cursor.next(), await cursor.next(), await cursor.next(), await cursor.next()]

    assert await monty(program) == [[1, 2], [3], [], None]
    assert len(calls) == 3


async def test_start_at_a_cursor(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {"cursor": "a"})
        return [cursor.next_cursor, await cursor.fetch_all()]

    assert await monty(program) == ["a", [3]]
    assert calls == [["pages", {"cursor": "a"}], ["pages", {"cursor": "b"}]]


async def test_two_cursors(monty, calls):
    async def program():
        import asyncio

        import _cursor

        first = _cursor.Cursor("pages", {"n": 1})
        second = _cursor.Cursor("pages", {"n": 2})
        return list(await asyncio.gather(first.fetch_all(), second.fetch_all()))

    assert await monty(program) == [[1, 2, 3], [1, 2, 3]]
    assert sorted(arguments["n"] for _, arguments in calls) == [1, 1, 1, 2, 2, 2]


async def test_repr(monty):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {"q": 1})
        texts = [repr(cursor)]
        await cursor.next()
        texts.append(repr(cursor))
        await cursor.fetch_all()
        texts.append(repr(cursor))
        return texts

    assert await monty(program) == [
        "Cursor(tool='pages', arguments={'q': 1}, cursor=None, done=False)",
        "Cursor(tool='pages', arguments={'q': 1}, cursor='a', done=False)",
        "Cursor(tool='pages', arguments={'q': 1}, cursor=None, done=True)",
    ]


async def test_cursor_in_output(monty):
    program = "import _cursor\n_cursor.Cursor('pages', {'q': 1})"
    assert (
        await monty(program) == "Cursor(tool='pages', arguments={'q': 1}, cursor=None, done=False)"
    )


async def test_tool_error(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("broken", {})
        try:
            await cursor.next()
        except RuntimeError as exc:
            return [str(exc), cursor.done, cursor.next_cursor]
        return "No error."

    assert await monty(program) == ["The tool failed.", False, None]
    assert len(calls) == 1
