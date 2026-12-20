"""Optional binary storage for Code Mode."""

from __future__ import annotations

from typing import Any, NamedTuple, Protocol, runtime_checkable


class Snapshot(NamedTuple):
    engine: str
    engine_version: str
    encoding: str
    metadata: dict[str, Any]
    snapshot: bytes


@runtime_checkable
class SnapshotStore(Protocol):
    async def create_snapshot(self, key: str, record: Snapshot, ttl: int) -> bool: ...

    async def get_snapshot(self, key: str) -> Snapshot | None: ...

    async def delete_snapshot(self, key: str) -> None: ...
