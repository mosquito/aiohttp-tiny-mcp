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
    return {"_tools": {"call": call}, "_pages": {"read": call}}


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


@pytest.mark.parametrize(
    ("n", "items", "pages"),
    [(0, [], 0), (1, [1], 1), (2, [1, 2], 1), (3, [1, 2, 3], 2), (10, [1, 2, 3], 3)],
)
async def test_take(monty, calls, n, items, pages):
    program = f"import _cursor\nawait _cursor.Cursor('pages', {{}}).take({n})"
    assert await monty(program) == items
    assert len(calls) == pages


async def test_take_keeps_the_rest_of_a_page(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {})
        first = await cursor.take(1)
        text = repr(cursor)
        second = await cursor.take(1)
        return [first, text, second, await cursor.next(), await cursor.next()]

    assert await monty(program) == [
        [1],
        "Cursor(tool='pages', arguments={}, cursor='a', done=False, rest=1)",
        [2],
        [3],
        [],
    ]
    assert len(calls) == 3


async def test_rest_before_next_and_fetch_all(monty):
    async def program():
        import _cursor

        first = _cursor.Cursor("pages", {})
        await first.take(1)
        second = _cursor.Cursor("pages", {})
        await second.take(1)
        return [await first.next(), await second.fetch_all()]

    assert await monty(program) == [[2], [2, 3]]


async def test_cursor_with_rest_in_output(monty):
    program = "import _cursor\ncursor = _cursor.Cursor('pages', {})\nawait cursor.take(1)\ncursor"
    assert (
        await monty(program) == "Cursor(tool='pages', arguments={}, cursor='a', done=False, rest=1)"
    )


@pytest.mark.parametrize("n", ["-1", "1.5", "'2'", "None", "True"])
async def test_take_invalid(monty, calls, n):
    with pytest.raises(AssertionError, match=r"^ValueError: Use cursor.take\(n\)"):
        await monty(f"import _cursor\nawait _cursor.Cursor('pages', {{}}).take({n})")
    assert calls == []


async def test_for(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {"q": 1})
        pages = [page for page in cursor]
        return [pages, cursor.done, cursor.next_cursor, [page for page in cursor]]

    assert await monty(program) == [[[1, 2], [3], []], True, None, []]
    assert len(calls) == 3


async def test_for_after_take_and_break(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {})
        first = await cursor.take(1)
        pages = []
        for page in cursor:
            pages.append(page)
            break
        return [first, pages, await cursor.next(), await cursor.next()]

    assert await monty(program) == [[1], [[2]], [3], []]
    assert len(calls) == 3


async def test_for_error(monty, calls):
    async def program():
        import _cursor

        try:
            for _page in _cursor.Cursor("broken", {}):
                pass
        except RuntimeError as exc:
            return str(exc)

    assert await monty(program) == "The tool failed."


async def test_item_break_is_lazy(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {})
        seen = []
        for item in cursor.items():
            seen.append(item)
            break
        return [seen, cursor.next_cursor, await cursor.take(0), await cursor.next()]

    assert await monty(program) == [[1], "a", [], [2]]
    assert calls == [["pages", {}]]


async def test_item_and_page_loops_share_progress(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("pages", {})
        iterator = cursor.items()
        first = await cursor.take(1)
        seen = []
        for item in iterator:
            seen.append(item)
            break
        pages = [page for page in cursor]
        return [first, seen, pages, [value for value in iterator]]

    assert await monty(program) == [[1], [2], [[3], []], []]
    assert len(calls) == 3


async def test_item_loop_error(monty, calls):
    async def program():
        import _cursor

        cursor = _cursor.Cursor("broken", {})
        try:
            return [value for value in cursor.items()]
        except RuntimeError as exc:
            return [str(exc), cursor.done, cursor.next_cursor]

    assert await monty(program) == ["The tool failed.", False, None]
    assert len(calls) == 1
