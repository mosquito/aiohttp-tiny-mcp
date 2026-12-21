# Sandbox library

The Python files in this directory run inside the Code Mode sandbox. The host
does not run them, with one exception: it imports `uri` to write a `URL` that
a program returns.

| File | Use in a program | Calls the host |
| --- | --- | --- |
| `uri.py` | `from uri import URL`, to read and build the addresses of resources | no |
| `tasks.py` | `from tasks import Job`, if a tool can return a task | yes, `_jobs` |
| `_cursor.py` | none; the generated `tools` module imports it | yes, `_tools` and `_pages` |

## Rules

- A program imports a module by its file name.
- A file name that starts with an underscore is internal. The catalogue does
  not list it.
- The module docstring is the description that `sandbox.describe(name)` and
  `code-mode://modules` show. Write it for the model that reads it.
- Each public name is reserved. An application module cannot use it.
- Use only syntax that the sandbox supports. It has no `@classmethod`,
  `@staticmethod` or `@property`, no `__getattr__` and `__len__`, and no
  generators.
- A module that imports a host module such as `_tools` or `_jobs` cannot be
  imported on the host.
- A call to a host module is a coroutine, so only an `async def` can await it.
  A synchronous method, such as `Cursor.__next__`, can use only a function that
  `BLOCKING` in `execution.py` names, such as `_pages.read`. The program waits
  for its result.

## Tests

Put the tests for `name.py` in `tests/monty/lib/test_name.py`. They are
ordinary pytest tests. The `monty` fixture of `tests/monty/lib/conftest.py`
runs a program in the sandbox and returns its result as a JSON value:

```python
pytestmark = pytest.mark.asyncio(loop_scope="module")


async def test_join(monty):
    assert (
        await monty("from uri import URL\nstr(URL.parse('http://host') / 'a')") == "http://host/a"
    )
```

The program is source text, or a function whose body is the program. Build
the text with an f-string to put the values of a case in it. A program that
fails raises `AssertionError` with the error text. All tests of a module
share one Code Mode server, which the `monty_env` fixture starts.

A module that calls the host, such as `_tools` or `_jobs`, gets fake host
functions. Override the `host_modules` fixture in the test module. It maps
each host module name to a mapping of function names and async functions.
The sandbox code runs as usual and calls the fakes. See `test__cursor.py`
and `test_tasks.py`.
