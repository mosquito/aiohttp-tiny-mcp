from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest

from aiohttp_tiny_mcp.storage.postgres import PostgresHub, PostgresSessionStore, PostgresStorage


@pytest.fixture
def mine() -> str:
    """A name only this test uses, because the tables are shared."""
    return f"t{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def storage(postgres_url) -> AsyncIterator[PostgresStorage]:
    held = PostgresStorage.from_url(postgres_url)
    try:
        yield held
    finally:
        await held.close()


@pytest.fixture
async def elsewhere(postgres_url) -> AsyncIterator[PostgresStorage]:
    """A second pool on the same server, standing in for another worker."""
    held = PostgresStorage.from_url(postgres_url)
    try:
        yield held
    finally:
        await held.close()


@pytest.fixture
def store(storage) -> PostgresSessionStore:
    return PostgresSessionStore(storage)


@pytest.fixture
def hub(storage) -> PostgresHub:
    return PostgresHub(storage)
