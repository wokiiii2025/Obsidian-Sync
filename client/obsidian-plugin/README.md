# Zero Knowledge Sync Obsidian Plugin (v0.2.0)

Cross-platform (macOS, Windows, Linux, iOS, Android) end-to-end encrypted Obsidian sync client for `../../server`.

## Features (v0.2.0)

### Security & Authentication
- **Zero-knowledge HKDF auth**: Separates `AuthKey` (sent to server) from `EncKey` / `PathKey` (local only). Supports both new v2 vaults (random salt + HMAC-SHA256 path hashes) and seamless v1 upgrade via silent `/api/v1/auth/upgrade-auth`.
- **Automatic Refresh Token rotation**: Short-lived access tokens refresh proactively 10 minutes before expiry (single-flight) and automatically retry on 401; expired tokens without a refresh token surface a clear local banner instead of failing silently.
- **Cross-platform native SecretStorage**: Stores unlock KEK and refresh token in Obsidian's native `app.secretStorage` (Desktop + iOS + Android), falling back to Electron `safeStorage` on older desktop builds.
- **One-time pairing links**: Generate or import 5-minute `ob-zk-sync://pair?...` links for quick device onboarding.
- **Invite-code registration**: Optional invite code field when server public registration is closed.

### Real-Time Sync & Reliability
- **WebSocket real-time sync**: Connects to `/api/v1/sync/ws` using JSON-frame auth, heartbeat ping/pong, and exponential backoff reconnect to pull remote edits within <1s.
- **3-way Markdown automatic merge**: Caches last-synced Markdown baselines (`.obsidian/zero-knowledge-sync-bases.json`) and automatically merges non-overlapping concurrent edits.
- **Interactive Conflict Diff modal**: When overlapping lines conflict, opens a visual local-vs-remote diff modal with one-click **Keep local** or **Use remote** actions.
- **Atomic rename tracking**: Tracks local file renames and submits `operation: "rename"` with `old_path_hash` to preserve version history.
- **Content-hash change detection**: Uses SHA-256 `contentHash` to avoid redundant uploads caused by `mtime` jitter.
- **Log-gap snapshot reconciliation**: Automatically falls back to `/api/v1/sync/snapshot` when the server signals `log_gap`.
- **Multi-server failover**: Supports newline-separated backup server URLs with automatic failover on network/5xx errors.

### Vault Management & UX
- Manual sync from status bar icon, periodic sync, and debounced auto-sync after local changes.
- Markdown notes and binary attachments encrypted locally before upload (AES-256-GCM + AAD).
- Encrypted version history and restore for the active file.
- Device list, stable `clientInstanceId` (cross-platform vault copy protection), and remote device revocation.
- File-type selective sync and `.obsidian` config/plugin sync (while always protecting device-local `data.json`, `zero-knowledge-sync-state.json`, and `zero-knowledge-sync-bases.json`).
- Managed attachment organization with automatic Markdown/wiki link rewriting, custom type folder mappings, orphan attachment scan, and confirmed cleanup to system trash.
- Built-in GitHub updater (`Updates` tab) for one-click plugin updates across desktop and mobile.
- Full English and Chinese UI.

## Basic Usage

1. Copy `main.js`, `manifest.json`, and `styles.css` into `<vault>/.obsidian/plugins/obsidian-zero-knowledge-sync/`.
2. Enable **Zero Knowledge Sync** in Obsidian and open its settings.
3. Configure the **Server URL** (and optional **Backup Server URLs**).
4. **Register** a new vault (provide invite code if required by the server), **Log in** to an existing vault, or **Import a pairing link** from an already logged-in device.
5. Unlock with your vault password (optionally enable **Remember unlock key** to cache KEK in native SecretStorage).
6. Enable **Real-time WebSocket sync** and **Auto-merge Markdown conflicts** (both enabled by default in v0.2.0).

## Development & Testing

```bash
cd client/obsidian-plugin
npm install
npm test
npm run build
```

Production build outputs `main.js` (bundled with esbuild targeting `es2018` for Desktop + Mobile WebView compatibility).

Required files for deployment:
- `manifest.json`
- `main.js`
- `styles.css`

## Attachment Settings

When **Manage attachments** is enabled, non-Markdown files are organized under the configured attachment folder and references (`![[photo.png]]`, `[[document.pdf]]`, `![photo](photo.png)`, `[document](document.pdf)`) are rewritten automatically before sync.

| Setting | Description | Example |
|---|---|---|
| Manage attachments | Automatic attachment moving & link rewriting | On / Off |
| Attachment folder | Base folder for managed attachments | `Attachments` |
| Attachment organization | Grouping strategy | Single folder / By type / By date / By type and date |
| Attachment date format | Date segment for date-based modes | `YYYY-MM-DD` / `YYYY/MM/DD` |
| Attachment type folders | Custom extension-to-folder mapping | `images: png, jpg, webp` |

Built-in type folders: `images`, `documents`, `audio`, `video`, `archives`, `files`.

## Plugin Updates

The **Updates** tab checks `client/obsidian-plugin/manifest.json` on the configured GitHub repository/branch and downloads `main.js`, `manifest.json`, and `styles.css` directly into `.obsidian/plugins/obsidian-zero-knowledge-sync/`. Reload Obsidian after installing an update.

## Hermes & AI Integration

Telegram intake and AI note organization are handled externally by the zero-knowledge Hermes plugin (`server/hermes-plugin/obsidian-sync/`) or local MCP bridge (`server/mcp-bridge/obsidian_zk_mcp.py`). Any encrypted notes pushed by Hermes/MCP appear in Obsidian within <1s via WebSocket real-time sync.
