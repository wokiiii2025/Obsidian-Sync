# Obsidian Sync Server (v0.2.0)

Self-hosted, zero-knowledge sync server built with FastAPI, SQLAlchemy (async), and PostgreSQL, with content-addressed encrypted blob storage, WebSocket real-time push notifications, and hardened authentication.

## What is included

- `sync-api/` — FastAPI zero-knowledge sync API (`v0.2.0`) with automatic idempotent startup DDL migrations
- `init.sql` — Base PostgreSQL schema
- `docker-compose.yml` & `docker-compose.prod.yml` — Containerized deployment (mounting `./blobs:/app/blobs` and `./backups:/app/backups`)
- `nginx.conf` — Reverse proxy template including dedicated WebSocket upgrade block for `/api/v1/sync/ws`
- `telegram-bot/` — Optional Telegram Bot intake service queuing items into `hermes_queue`
- `hermes-plugin/obsidian-sync/` — Zero-knowledge Hermes Agent plugin (`toolset: obsidian_sync`, client-side E2EE)
- `mcp-bridge/` — Standalone local zero-knowledge MCP server (`obsidian_zk_mcp.py`)

The server stores encrypted paths, encrypted content, and encrypted DEKs only. With `ALLOW_LEGACY_PASSWORD_LOGIN=false` and zero-knowledge Hermes/MCP clients, the server never receives or stores the user's vault master password.

## Quick Start

1. Copy `.env.example` to `.env` and set strong random secrets (`DB_PASSWORD`, `JWT_SECRET`, `HERMES_API_KEY`, `ADMIN_TOKEN`).
2. Start the stack:

```bash
docker compose -f docker-compose.prod.yml up --build -d
```

3. Verify health:

```bash
curl http://127.0.0.1:8080/health
# {"status":"ok","version":"0.2.0"}
```

## Security & Hardening Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `ALLOW_REGISTER` | `false` | Disables public vault registration unless explicitly enabled or an invite code matches |
| `REGISTER_INVITE_CODE` | `""` | Optional invite token sent via `X-Register-Invite` header when `ALLOW_REGISTER=false` |
| `ALLOW_LEGACY_PASSWORD_LOGIN` | `true` | Set to `false` once all devices are upgraded to `v0.2.0` (`auth_key` login only) |
| `RATE_LIMIT_ENABLED` | `true` | Enables sliding-window IP rate limits and exponential lockout on repeated auth/admin failures |
| `CORS_ALLOW_ORIGINS` | `app://obsidian.md,capacitor://localhost,https://localhost,http://localhost,https://ob.bestool.cc` | Explicit CORS origin allowlist (covers Desktop Electron, iOS Capacitor, Android Capacitor) |
| `JWT_EXPIRE_MINUTES` | `1440` | Access token lifetime for refresh-capable `v0.2.0` clients (24h) |
| `LEGACY_JWT_EXPIRE_MINUTES` | `259200` | Fallback access token TTL for legacy `v0.1.x` clients (180d) |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `365` | Rotating refresh token lifetime (30s grace window + replay revocation) |
| `PAIRING_CODE_EXPIRE_SECONDS` | `300` | Single-use device pairing code TTL (5 min) |
| `BLOB_STORAGE_DIR` | `/app/blobs` | Content-addressed SHA-256 encrypted blob directory |
| `BLOB_INLINE_THRESHOLD_BYTES` | `65536` | Encrypted payloads larger than this threshold are offloaded from PostgreSQL to disk blobs |

## API Endpoints

Base path: `/api/v1`

### Authentication & Devices
- `GET /auth/params?vault_id=<uuid>` — Fetch vault `crypto_version`, `kdf_salt`, and `has_auth_key` (returns deterministic fake salt for unknown IDs to prevent enumeration)
- `POST /auth/register` — Register a new vault (`crypto_version=2`, HKDF `auth_key`, random salt; gated by `ALLOW_REGISTER` / `X-Register-Invite`)
- `POST /auth/login` — Authenticate with HKDF `auth_key` (or legacy password only when `ALLOW_LEGACY_PASSWORD_LOGIN=true`), returning short-lived access token + rotating refresh token
- `POST /auth/refresh` — Rotate refresh token and issue a fresh access token
- `POST /auth/logout` — Revoke refresh token for current device
- `POST /auth/upgrade-auth` — Enroll `auth_verifier_hash` for an existing authenticated v1 vault
- `POST /auth/pairing` — Create a 5-minute single-use pairing code
- `POST /auth/pairing/claim` — Claim a pairing code from a new device
- `GET /devices` & `DELETE /devices/{device_id}` — List and revoke devices

### Sync, Snapshots, History & Real-Time
- `WS /sync/ws` — Real-time sync wakeup channel; authenticates via first JSON frame `{"type":"auth","token":"..."}` (never in URL query string) and broadcasts `{"type":"sync_available"}` after pushes
- `GET /sync/changes?since=<ISO>&until=<checkpoint>&cursor=<id>&limit=100` — Incremental change feed with `log_gap` and `min_available_synced_at` detection
- `GET /sync/snapshot?offset=0&limit=50` — Paginated full encrypted snapshot for initial sync or log-gap recovery (transparently resolves offloaded blobs)
- `POST /sync/push` — Push encrypted `create` / `update` / `delete` / `rename` (`old_path_hash`) changes with version-vector conflict detection, blob offloading, and WebSocket broadcast
- `POST /sync/resolve` — Resolve a version-vector conflict
- `GET /sync/history?path_hash=<hash>`, `GET /sync/history/{version_id}`, `POST /sync/history/{version_id}/restore` — Encrypted version history and restore

### Hermes Queue & Tools (`X-API-Key: $HERMES_API_KEY`)
- `POST /hermes/merge` — Enqueue an external/Telegram message into `hermes_queue`
- `GET /hermes/tools/queue/next` — Fetch next pending queue item (does **not** require `HERMES_AGENT_VAULT_PASSWORD`)
- `POST /hermes/tools/queue/{item_id}/complete` & `POST /hermes/tools/queue/{item_id}/fail` — Mark queue items complete or failed (does **not** require vault password)

## Content-Addressed Blob Storage

Payloads exceeding `BLOB_INLINE_THRESHOLD_BYTES` (default 64KB) are stored encrypted on disk at `BLOB_STORAGE_DIR/<sha256[:2]>/<sha256>.blob` with atomic writes and SHA-256 deduplication across notes and `note_versions`.

To migrate historical inline payloads out of PostgreSQL into blobs:

```bash
curl -X POST -H "X-Admin-Token: $ADMIN_TOKEN" http://127.0.0.1:8080/admin/api/blobs/migrate
```

Follow up with `VACUUM FULL notes;` and `VACUUM FULL note_versions;` in PostgreSQL to reclaim disk space.

## Reverse Proxy / WebSocket Setup

Ensure your reverse proxy (Nginx / OpenResty) forwards WebSocket upgrades for `/api/v1/sync/ws` with a long read timeout (see `server/nginx.conf`):

```nginx
location = /api/v1/sync/ws {
    proxy_pass http://sync-api:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
    proxy_buffering off;
}
```

## Web Admin Panel & Backups

The token-protected admin panel is served at `GET /admin` (API header `X-Admin-Token`, rate-limited and constant-time verified). It displays:

- Vault, device, active/deleted note, version, and sync-log counts
- Blob storage statistics (`blob_count`, `total_bytes`) and migration endpoint
- Live WebSocket connection metrics (`active_connections`, `connected_vaults`)
- Active security flags (`allow_register`, `allow_legacy_password_login`, `rate_limit_enabled`)
- Hermes queue status, manual backup trigger, and Google Drive OAuth status

Each backup archive (`obsidian-sync-YYYYMMDD-HHMMSS.zip`) bundles both the PostgreSQL custom dump (`*.dump`) and the `blobs/` directory, and optionally uploads to Google Drive via OAuth (`ADMIN_GOOGLE_*`) or `rclone` fallback.

## Zero-Knowledge Hermes & AI Integration

Recommended mode keeps `HERMES_AGENT_ENABLED=false` and `HERMES_AGENT_VAULT_PASSWORD=` empty on `sync-api`:

- **Hermes Agent on VPS/local**: Install `server/hermes-plugin/obsidian-sync/` (`hermes plugins enable obsidian-sync`). It performs client-side E2EE using `OB_SYNC_VAULT_KEK`, authenticates via HKDF `auth_key` + Refresh Token, blocks protected folders (`90-密钥凭证/`, `.obsidian/`, `.obsidian-conflicts/`), and pushes writes through `/api/v1/sync/push` so all Obsidian devices receive updates in <1s. See `server/hermes-plugin/obsidian-sync/README.md`.
- **Standalone local MCP bridge**: Run `server/mcp-bridge/obsidian_zk_mcp.py` on your trusted workstation for Claude Desktop, Cursor, or Cherry Studio. See `server/mcp-bridge/README.md`.

## Testing

```bash
cd server/sync-api
PYTHONPATH=. pytest -v tests/
```
