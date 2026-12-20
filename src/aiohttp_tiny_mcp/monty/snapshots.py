"""Store the snapshot and its metadata under one request ID."""

from __future__ import annotations

import base64
import gzip
import io
from typing import Any

from aiohttp_tiny_mcp.protocol.core import Call
from aiohttp_tiny_mcp.server.request_state import RequestStates, binding_of
from aiohttp_tiny_mcp.storage.snapshots import Snapshot, SnapshotStore


class SnapshotStates(RequestStates):
    async def put(self, key: str, binding: str, payload: Any) -> bool:
        if not isinstance(self.store, SnapshotStore):
            encoded = base64.b64encode(payload["snapshot"]).decode("ascii")
            return await super().put(key, binding, {**payload, "snapshot": encoded})
        data = dict(payload)
        record = Snapshot(
            engine=data.pop("engine"),
            engine_version=data.pop("engine_version"),
            encoding=data.pop("encoding"),
            snapshot=data.pop("snapshot"),
            metadata={**data, "binding": binding},
        )
        return await self.store.create_snapshot(key, record, self.ttl_seconds)

    async def read(self, call: Call, state_id: str) -> Any:
        if not isinstance(self.store, SnapshotStore):
            return await super().read(call, state_id)
        row = await self.store.get_snapshot(self.key(state_id))
        if row is None or row.metadata.get("binding") != binding_of(call):
            raise KeyError(state_id)
        return {
            **row.metadata,
            "engine": row.engine,
            "engine_version": row.engine_version,
            "encoding": row.encoding,
            "snapshot": row.snapshot,
        }

    async def drop(self, state_id: str) -> None:
        if isinstance(self.store, SnapshotStore):
            await self.store.delete_snapshot(self.key(state_id))
        else:
            await super().drop(state_id)


def unpack(snapshot: bytes | str, limit: int) -> bytes:
    if isinstance(snapshot, str):
        snapshot = base64.b64decode(snapshot, validate=True)
    with gzip.GzipFile(fileobj=io.BytesIO(snapshot), mode="rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Snapshot exceeds the program limit.")
    return raw
