"""The cursor that a paged tool returns. The generated tools module imports it."""


class Cursor:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments
        self.next_cursor = arguments.get("cursor")
        self.done = False

    async def next(self):
        if self.done:
            return None
        import _tools  # ty: ignore[import-not-found]

        items, token = await _tools.call(self.name, **self.arguments)
        self.next_cursor = token
        self.done = token is None
        self.arguments["cursor"] = token
        return items

    async def fetch_all(self):
        items = []
        while (page := await self.next()) is not None:
            items.extend(page)
        return items

    def __repr__(self):
        arguments = dict(self.arguments)
        arguments.pop("cursor", None)
        return (
            f"Cursor(tool={self.name!r}, arguments={arguments!r}, "
            f"cursor={self.next_cursor!r}, done={self.done!r})"
        )
