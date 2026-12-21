# Sandbox library

The Python files in this directory run inside the Code Mode sandbox. The host
does not run them, with one exception: it imports `uri` to write a `URL` that
a program returns.

| File | Use in a program | Calls the host |
| --- | --- | --- |
| `uri.py` | `from uri import URL` | no |
| `tasks.py` | `from tasks import Job`, if a tool can return a task | yes, `_jobs` |
| `_cursor.py` | none; the generated `tools` module imports it | yes, `_tools` |

## Rules

- A program imports a module by its file name.
- A file name that starts with an underscore is internal. The catalogue does
  not list it.
- The module docstring is the description that `sandbox.describe(name)` and
  `code-mode://modules` show. Write it for the model that reads it.
- Each public name is reserved. An application module cannot use it.
- Use only syntax that the sandbox supports. It has no `@classmethod`,
  `@staticmethod` or `@property`, and no generators.
- A module that imports a host module such as `_tools` or `_jobs` cannot be
  imported on the host.

## Tests

Put the tests for `name.py` in `tests/monty/lib/test_name.py`. Write plain
functions with `assert`, with no pytest and no decorators. Pytest collects
each function as one test and runs it in the sandbox, not on the host. The
hook is in `tests/monty/lib/conftest.py`.

A module that calls the host has no file there. Add it to `HOST_BOUND` in
`tests/monty/test_lib.py` and cover it with Code Mode tests.
