import pytest

from aiohttp_tiny_mcp.testing import connect


@pytest.fixture
def run_code():
    async def run(registry, code, *, error=False):
        async with connect(registry) as client:
            response = await client.call_tool("code_mode", {"code": code})
            assert response.is_error == error, response
            return response.content[0].text if error else response.structured_content

    return run
