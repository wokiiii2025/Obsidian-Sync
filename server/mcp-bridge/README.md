# Zero-Knowledge Local MCP Bridge

Standalone local MCP (Model Context Protocol) server for connecting AI clients (Claude Desktop, Cursor, Hermes, Cherry Studio) to your encrypted Obsidian Sync server **without ever storing your Vault password on the VPS**.

## Security Model

- Runs strictly on your trusted local machine.
- Derives `AuthKey` / `EncKey` locally with Argon2id + HKDF.
- Authenticates via `auth_key` + rotating refresh tokens.
- Default exclusion policy blocks `90-密钥凭证/`, `.obsidian/`, and `.obsidian-conflicts/` from AI reads and writes.
- Every `write_note` / `append_note` pushes encrypted content to `sync-api`, which triggers WebSocket real-time sync on all connected Obsidian clients within <1s.

## Usage

```bash
pip install httpx cryptography argon2-cffi
```

Add to your MCP client config:

```json
{
  "mcpServers": {
    "obsidian-zk-sync": {
      "command": "python3",
      "args": ["/Users/macop/dev/Obsidian-Sync/server/mcp-bridge/obsidian_zk_mcp.py"],
      "env": {
        "OB_SYNC_URL": "https://ob.bestool.cc",
        "OB_SYNC_VAULT_ID": "your-vault-uuid",
        "OB_SYNC_PASSWORD": "your-vault-password"
      }
    }
  }
}
```
