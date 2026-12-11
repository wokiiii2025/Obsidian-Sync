# Obsidian Sync Hermes Plugin (Zero-Knowledge v0.2.0)

This Hermes plugin connects Hermes Agent to Obsidian Sync using **client-side end-to-end encryption (zero-knowledge)** so `sync-api` never needs your Vault master password.

## Environment (`/root/.hermes/.env`)

```bash
OBSIDIAN_SYNC_API_URL=http://172.18.20.90:8000
OB_SYNC_VAULT_ID=<vault-uuid>
OB_SYNC_VAULT_KEK=<32-byte-base64-kek>
OB_SYNC_EXCLUSIONS=90-密钥凭证/,.obsidian/,.obsidian-conflicts/
HERMES_API_KEY=<same value used by sync-api for queue endpoints>
```

## Tools (`toolset: obsidian_sync`)

- `obsidian_list_notes`
- `obsidian_search_notes`
- `obsidian_read_note`
- `obsidian_create_note`
- `obsidian_update_note`
- `obsidian_append_note`
- `obsidian_queue_next`
- `obsidian_complete_queue`
- `obsidian_fail_queue`

## Security & Real-Time Sync

- All note reads/searches/writes decrypt and encrypt locally inside Hermes using `OB_SYNC_VAULT_KEK` (AuthKey via HKDF, Refresh Token rotation, AES-256-GCM + AAD).
- Protected paths (`90-密钥凭证/`, `.obsidian/`, `.obsidian-conflicts/`) are blocked from AI reads and writes.
- Every note write pushes through `/api/v1/sync/push`, triggering automatic Blob offloading (>64KB), version history, and <1s WebSocket sync to all connected Obsidian devices.
- `bin/process-queue.sh` pre-checks `queue-next` before invoking the LLM so empty queues consume zero tokens.
