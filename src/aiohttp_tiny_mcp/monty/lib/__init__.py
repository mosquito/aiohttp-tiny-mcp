"""Python source that runs inside the sandbox. See README.md in this directory."""

import ast
from pathlib import Path

SOURCES = {
    path.stem: path.read_text(encoding="utf-8")
    for path in sorted(Path(__file__).parent.glob("*.py"))
    if path.stem != "__init__"
}
# The catalogue shows the docstring of each public module as its description.
DESCRIPTIONS = {
    name: ast.get_docstring(ast.parse(source)) or ""
    for name, source in SOURCES.items()
    if not name.startswith("_")
}
