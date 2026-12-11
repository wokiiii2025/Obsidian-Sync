# Obsidian Sync (v0.2.0)

Self-hosted, end-to-end encrypted Obsidian sync with a FastAPI/PostgreSQL server, cross-platform Obsidian plugin (Desktop + iOS + Android), real-time WebSocket wakeup, zero-knowledge Hermes integration, and standalone local MCP bridge.

## Repository Layout

- `server/sync-api/` — FastAPI + PostgreSQL zero-knowledge sync server (`v0.2.0`)
- `server/telegram-bot/` — Telegram intake service that queues channel/group items into `hermes_queue`
- `server/hermes-plugin/obsidian-sync/` — Zero-knowledge Hermes Agent native plugin (9 tools, client-side E2EE)
- `server/mcp-bridge/` — Standalone local MCP server (`obsidian_zk_mcp.py`) for connecting AI clients without exposing vault passwords to the VPS
- `client/obsidian-plugin/` — Cross-platform Obsidian plugin (`v0.2.0`)
- `Docs/obsidian-sync-design.md` — Product & architecture design (with v0.2.0 evolution summary)
- `Docs/plugin-usage.zh.md` — 中文插件使用说明

## Key Capabilities (v0.2.0)

### Zero-Knowledge Security & Authentication
- **HKDF key separation**: Clients derive `AuthKey` (sent to server) and `EncKey` / `PathKey` (never leave the device) from Argon2id + HKDF. New vaults (`crypto_version=2`) use random 32-byte per-vault salts and HMAC-SHA256 path hashes; existing v1 vaults upgrade smoothly via `/api/v1/auth/upgrade-auth`.
- **Short-lived Access Token + Rotating Refresh Token**: 24-hour JWT access tokens paired with 365-day opaque rotating refresh tokens (30-second retry grace window + replay detection + `/api/v1/auth/logout`). Clients proactively refresh 10 minutes before expiry.
- **Hardened server perimeter**: Public registration disabled by default (`ALLOW_REGISTER=false`, optional invite code header), sliding-window IP rate limiting + exponential auth failure lockout, constant-time token comparison, anti-enumeration deterministic fake salts on `/auth/params`, strict CORS allowlist, and security response headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`).
- **One-time device pairing links**: 5-minute single-use pairing codes (`ob-zk-sync://pair?...`) for fast multi-device onboarding.
- **Cross-platform secret storage**: Uses Obsidian native `app.secretStorage` (Desktop + iOS + Android) with Electron `safeStorage` fallback.

### Real-Time Sync, Storage & Conflict Resolution
- **Sub-second WebSocket wakeup**: `/api/v1/sync/ws` authenticates via the first JSON frame (tokens never appear in query strings/access logs) and notifies connected devices immediately after pushes.
- **Content-addressed SHA-256 Blob storage**: Encrypted payloads >64KB are transparently offloaded to deduplicated disk blobs (`/app/blobs`), dramatically shrinking PostgreSQL size and included automatically in backups.
- **3-way Markdown auto-merge + visual Diff modal**: Local base snapshots (`.obsidian/zero-knowledge-sync-bases.json`) enable automatic line-level 3-way merge for non-overlapping Markdown edits, falling back to tracked conflict copies with an interactive side-by-side Diff modal.
- **Atomic rename & contentHash deduplication**: Local renames preserve note history instead of splitting into delete+create; SHA-256 content hashes avoid redundant uploads on `mtime` jitter.
- **Log-gap protection & snapshot reconciliation**: Detects sync-log truncation (`log_gap`) and reconciles cleanly via `/api/v1/sync/snapshot`.
- **Multi-server failover**: Clients support backup server URLs with automatic retry/failover on network or 5xx errors.

### Vault Management, Backups & AI Integrations
- **Full file & attachment support**: Markdown notes, binary attachments, selective sync by type, managed attachment organization with automatic link rewriting, orphan attachment scanning, and confirmed cleanup to system trash.
- **Encrypted version history & device management**: Active-file version listing/restore, stable client instance IDs, and device revocation.
- **Admin panel & automated backups**: Token-protected `/admin` UI showing DB/blob/WebSocket/security metrics, blob migration trigger, scheduled `pg_dump` + `blobs/` ZIP backups, and direct Google Drive OAuth (or rclone) upload.
- **Zero-knowledge AI access**:
  - **Hermes Plugin** (`server/hermes-plugin/obsidian-sync/`): Native Hermes toolset performing client-side E2EE with `OB_SYNC_VAULT_KEK`, blocking protected folders (`90-密钥凭证/`, `.obsidian/`, `.obsidian-conflicts/`), and pushing updates via `/api/v1/sync/push` for <1s sync to all devices.
  - **Local MCP Bridge** (`server/mcp-bridge/obsidian_zk_mcp.py`): Stdio JSON-RPC 2.0 MCP server for Claude Desktop, Cursor, Cherry Studio, or Hermes without placing vault passwords on the server.

## Attachment Management

The plugin can move images, PDFs, audio, video, archives, and other attachments into a managed attachment folder and rewrite Markdown/wiki links (`![[photo.png]]`, `![photo](photo.png)`).

| Setting | Description | Example |
|---|---|---|
| Attachment folder | Base folder for managed attachments | `Attachments` |
| Attachment organization | Grouping rule under base folder | Single folder / By type / By date / By type and date |
| Attachment date format | Date segment format | `YYYY-MM-DD` or `YYYY/MM/DD` |
| Attachment type folders | Extension-to-folder mapping | `images: png, jpg, webp` |

Built-in type folders: `images`, `documents`, `audio`, `video`, `archives`, and `files`.

## Quick Links

- Server deployment & API docs: `server/README.md`
- Client plugin docs: `client/obsidian-plugin/README.md`
- 中文插件使用说明: `Docs/plugin-usage.zh.md`
- Zero-knowledge Hermes plugin docs: `server/hermes-plugin/obsidian-sync/README.md`
- Standalone local MCP bridge docs: `server/mcp-bridge/README.md`
- Architecture design & v0.2.0 evolution: `Docs/obsidian-sync-design.md`
