"""The cursor that a paged tool returns. The generated tools module imports it."""


class Cursor:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments
        self.next_cursor = arguments.get("cursor")
        self.done = False
        # Keep unread items in reverse order so each item costs one pop.
        self.rest = []

    def keep(self, page):
        items, token = page
        self.next_cursor = token
        self.done = token is None
        self.arguments["cursor"] = token
        return items

    def items(self):
        return CursorItems(self)

    def remainder(self):
        items = self.rest
        self.rest = []
        items.reverse()
        return items

    async def next(self):
        if self.rest:
            return self.remainder()
        if self.done:
            return None
        import _tools  # ty: ignore[import-not-found]

        return self.keep(await _tools.call(self.name, **self.arguments))

    def __iter__(self):
        return self

    def __next__(self):
        """Give the next page to a for loop. The host reads the page before the loop continues."""
        if self.rest:
            return self.remainder()
        if self.done:
            raise StopIteration
        import _pages  # ty: ignore[import-not-found]

        return self.keep(_pages.read(self.name, **self.arguments))

    async def take(self, n):
        """Return at most n items. Keep the other items of the last page for this program."""
        if type(n) is not int or n < 0:
            raise ValueError("Use cursor.take(n) with an integer n of 0 or more.")
        if n == 0:
            return []
        items = []
        while len(items) < n and (page := await self.next()) is not None:
            items.extend(page)
        self.rest = items[n:]
        self.rest.reverse()
        return items[:n]

    async def fetch_all(self):
        items = []
        while (page := await self.next()) is not None:
            items.extend(page)
        return items

    def __repr__(self):
        arguments = dict(self.arguments)
        arguments.pop("cursor", None)
        text = (
            f"Cursor(tool={self.name!r}, arguments={arguments!r}, "
            f"cursor={self.next_cursor!r}, done={self.done!r}"
        )
        return text + (f", rest={len(self.rest)})" if self.rest else ")")


class CursorItems:
    def __init__(self, cursor):
        self.cursor = cursor

    def __iter__(self):
        return self

    def __next__(self):
        while not self.cursor.rest:
            self.cursor.rest = next(self.cursor)
            self.cursor.rest.reverse()
        return self.cursor.rest.pop()
