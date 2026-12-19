import os
import subprocess
import sys


def test_import_error_names_the_missing_dependency(tmp_path):
    module = tmp_path / "pydantic_monty.py"
    for missing in ("pydantic_monty", "pydantic_monty_client"):
        module.write_text(f"raise ModuleNotFoundError('missing {missing}', name={missing!r})")
        result = subprocess.run(
            [sys.executable, "-c", "from aiohttp_tiny_mcp.monty import CodeMode"],
            cwd=tmp_path,
            env={**os.environ, "NO_COLOR": "1"},
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        message = result.stderr.splitlines()[-1]
        if missing == "pydantic_monty" and sys.version_info < (3, 11):
            assert message == "ImportError: aiohttp-tiny-mcp[monty] requires Python 3.11 or later."
        elif missing == "pydantic_monty":
            assert "aiohttp-tiny-mcp[monty]" in message
        else:
            assert message == "ModuleNotFoundError: missing pydantic_monty_client"
