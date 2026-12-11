from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import WebSocket

logger = logging.getLogger("obsidian-sync-api")


@dataclass(frozen=True)
class ConnectedClient:
    device_id: uuid.UUID
    websocket: WebSocket


class VaultRealtimeHub:
    """In-memory WebSocket hub for sub-second sync wakeup notifications per vault."""

    def __init__(self) -> None:
        self._vaults: dict[uuid.UUID, set[ConnectedClient]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def register(self, vault_id: uuid.UUID, device_id: uuid.UUID, websocket: WebSocket) -> ConnectedClient:
        client = ConnectedClient(device_id=device_id, websocket=websocket)
        async with self._lock:
            self._vaults[vault_id].add(client)
        return client

    async def unregister(self, vault_id: uuid.UUID, client: ConnectedClient) -> None:
        async with self._lock:
            clients = self._vaults.get(vault_id)
            if clients is not None:
                clients.discard(client)
                if not clients:
                    self._vaults.pop(vault_id, None)

    async def broadcast_sync_available(
        self,
        vault_id: uuid.UUID,
        *,
        exclude_device_id: uuid.UUID | None = None,
        latest_cursor: int | None = None,
        changed_count: int = 1,
    ) -> int:
        async with self._lock:
            targets = list(self._vaults.get(vault_id, ()))
        if not targets:
            return 0
        payload = {
            "type": "sync_available",
            "vault_id": str(vault_id),
            "cursor": latest_cursor,
            "changed_count": changed_count,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        sent = 0
        stale: list[ConnectedClient] = []
        for client in targets:
            if exclude_device_id is not None and client.device_id == exclude_device_id:
                continue
            try:
                await asyncio.wait_for(client.websocket.send_json(payload), timeout=5.0)
                sent += 1
            except Exception:
                stale.append(client)
        if stale:
            async with self._lock:
                clients = self._vaults.get(vault_id)
                if clients is not None:
                    for dead in stale:
                        clients.discard(dead)
                    if not clients:
                        self._vaults.pop(vault_id, None)
        return sent

    async def connection_counts(self) -> dict[str, int]:
        async with self._lock:
            total = sum(len(clients) for clients in self._vaults.values())
            vaults = len(self._vaults)
        return {"active_connections": total, "connected_vaults": vaults}


realtime_hub = VaultRealtimeHub()
