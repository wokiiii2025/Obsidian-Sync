#!/usr/bin/env python3
"""Zero-Knowledge Local MCP Bridge for Obsidian Sync Server (v0.2.0).

Runs on your trusted local machine (never stores your Vault password on the VPS).
Connects to your self-hosted sync-api as a regular authenticated device, decrypts
notes locally in memory, and exposes standard MCP tools over stdio JSON-RPC 2.0:
  - list_notes
  - search_notes
  - read_note
  - write_note
  - append_note

Environment variables:
  OB_SYNC_URL           Base URL, e.g. https://ob.bestool.cc
  OB_SYNC_VAULT_ID      Vault UUID
  OB_SYNC_PASSWORD      Vault password (stays strictly on this local machine)
  OB_SYNC_EXCLUSIONS    Comma-separated prefix exclusions (default: 90-密钥凭证/,.obsidian/,.obsidian-conflicts/)
  OB_SYNC_DEVICE_NAME   Optional device name (default: Local MCP Bridge)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from argon2.low_level import Type, hash_secret_raw
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

NONCE_LENGTH = 12
KEY_LENGTH = 32
LEGACY_V1_SALT = b"obsidian-zero-knowledge-sync-v1"
INFO_V1_AUTH = b"obsidian-zk-sync-v1:auth"
INFO_V2_AUTH = b"obsidian-zk-sync-v2:auth"
INFO_V2_ENC = b"obsidian-zk-sync-v2:enc"
INFO_V2_PATH = b"obsidian-zk-sync-v2:path"


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LENGTH, salt=salt, info=info).derive(ikm)


def _encrypt_bytes(key: bytes, plaintext: bytes, aad: bytes | None = None) -> bytes:
    nonce = os.urandom(NONCE_LENGTH)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _decrypt_bytes(key: bytes, payload: bytes, aad: bytes | None = None) -> bytes:
    return AESGCM(key).decrypt(payload[:NONCE_LENGTH], payload[NONCE_LENGTH:], aad)


@dataclass
class LocalNote:
    note_id: str
    path: str
    path_hash: str
    content: str
    version_vector: dict[str, int]
    modified_at: str


class ZeroKnowledgeSyncClient:
    def __init__(self, server_url: str, vault_id: str, password: str, exclusions: list[str], device_name: str) -> None:
        self.server_url = server_url.rstrip("/")
        self.vault_id = vault_id
        self.password = password
        self.exclusions = [p.strip().rstrip("/") for p in exclusions if p.strip()]
        self.device_name = device_name
        self.client_instance_id = f"mcp-bridge-{uuid.uuid5(uuid.NAMESPACE_DNS, f'{vault_id}:{device_name}')}"
        self.http = httpx.Client(base_url=self.server_url, timeout=45.0)
        self.token = ""
        self.refresh_token = ""
        self.device_id = ""
        self.crypto_version = 1
        self.enc_key: bytes | None = None
        self.path_key: bytes | None = None

    def _is_excluded(self, path: str) -> bool:
        norm = path.lstrip("/")
        return any(norm == prefix or norm.startswith(f"{prefix}/") for prefix in self.exclusions)

    def _derive_keys(self, kdf_salt_b64: str, crypto_version: int) -> tuple[str, bytes, bytes | None]:
        use_v2 = crypto_version >= 2 and bool(kdf_salt_b64)
        salt = base64.b64decode(kdf_salt_b64) if use_v2 else LEGACY_V1_SALT
        master = hash_secret_raw(
            self.password.encode("utf-8"),
            salt,
            time_cost=3,
            memory_cost=65536,
            parallelism=4,
            hash_len=KEY_LENGTH,
            type=Type.ID,
        )
        if use_v2:
            auth_key = base64.b64encode(_hkdf_sha256(master, salt, INFO_V2_AUTH)).decode("ascii")
            enc_key = _hkdf_sha256(master, salt, INFO_V2_ENC)
            path_key = _hkdf_sha256(master, salt, INFO_V2_PATH)
            return auth_key, enc_key, path_key
        auth_key = base64.b64encode(_hkdf_sha256(master, LEGACY_V1_SALT, INFO_V1_AUTH)).decode("ascii")
        return auth_key, master, None

    def ensure_authenticated(self) -> None:
        if self.token and self.enc_key:
            return
        params_resp = self.http.get("/api/v1/auth/params", params={"vault_id": self.vault_id})
        params_resp.raise_for_status()
        params = params_resp.json()
        self.crypto_version = int(params.get("crypto_version", 1))
        kdf_salt = params.get("kdf_salt", "")
        has_auth_key = bool(params.get("has_auth_key", False))
        auth_key, enc_key, path_key = self._derive_keys(kdf_salt, self.crypto_version)

        body: dict[str, Any] = {
            "vault_id": self.vault_id,
            "auth_key": auth_key,
            "device_name": self.device_name,
            "platform": "mcp-bridge",
            "client_instance_id": self.client_instance_id,
            "supports_refresh": True,
        }
        if not has_auth_key:
            body["password"] = self.password

        login_resp = self.http.post("/api/v1/auth/login", json=body)
        login_resp.raise_for_status()
        data = login_resp.json()
        self.token = data["token"]
        self.refresh_token = data.get("refresh_token") or ""
        self.device_id = data["device_id"]
        self.enc_key = enc_key
        self.path_key = path_key

    def _auth_request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        self.ensure_authenticated()
        headers = dict(kwargs.pop("headers", {}))
        headers["Authorization"] = f"Bearer {self.token}"
        resp = self.http.request(method, path, headers=headers, **kwargs)
        if resp.status_code == 401 and self.refresh_token:
            ref = self.http.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": self.refresh_token, "device_id": self.device_id},
            )
            if ref.status_code == 200:
                ref_data = ref.json()
                self.token = ref_data["token"]
                self.refresh_token = ref_data["refresh_token"]
                headers["Authorization"] = f"Bearer {self.token}"
                resp = self.http.request(method, path, headers=headers, **kwargs)
        resp.raise_for_status()
        return resp

    def _path_hash(self, path: str) -> str:
        if self.crypto_version >= 2 and self.path_key is not None:
            digest = hmac.new(self.path_key, path.encode("utf-8"), hashlib.sha256).digest()
            return base64.b64encode(digest).decode("ascii")
        return base64.b64encode(hashlib.sha256(path.encode("utf-8")).digest()).decode("ascii")

    def fetch_all_markdown_notes(self) -> list[LocalNote]:
        self.ensure_authenticated()
        assert self.enc_key is not None
        notes: list[LocalNote] = []
        offset = 0
        while True:
            resp = self._auth_request("GET", "/api/v1/sync/snapshot", params={"offset": offset, "limit": 50})
            page = resp.json()
            for item in page.get("notes", []):
                try:
                    dek = _decrypt_bytes(self.enc_key, base64.b64decode(item["encrypted_dek"]))
                    aad = item["path_hash"].encode("utf-8")
                    path = _decrypt_bytes(dek, base64.b64decode(item["encrypted_path"]), aad).decode("utf-8")
                    if self._is_excluded(path) or not path.lower().endswith(".md"):
                        continue
                    content = _decrypt_bytes(dek, base64.b64decode(item["encrypted_content"]), aad).decode("utf-8")
                    notes.append(
                        LocalNote(
                            note_id=item["note_id"],
                            path=path,
                            path_hash=item["path_hash"],
                            content=content,
                            version_vector=item.get("version_vector") or {},
                            modified_at=item.get("modified_at") or "",
                        )
                    )
                except Exception:
                    continue
            if not page.get("has_more") or page.get("next_offset") is None:
                break
            offset = page["next_offset"]
        return notes

    def write_markdown_note(self, path: str, content: str) -> dict[str, Any]:
        norm_path = path.strip().lstrip("/")
        if not norm_path.lower().endswith(".md"):
            raise ValueError("Only Markdown (.md) notes can be written via MCP bridge")
        if self._is_excluded(norm_path):
            raise ValueError(f"Path is protected by exclusion policy: {norm_path}")

        self.ensure_authenticated()
        assert self.enc_key is not None
        existing = next((n for n in self.fetch_all_markdown_notes() if n.path == norm_path), None)
        vector = dict(existing.version_vector) if existing else {}
        vector[self.device_id] = int(vector.get(self.device_id, 0)) + 1

        p_hash = self._path_hash(norm_path)
        aad = p_hash.encode("utf-8")
        dek = os.urandom(KEY_LENGTH)
        raw_bytes = content.encode("utf-8")
        change = {
            "path_hash": p_hash,
            "encrypted_path": base64.b64encode(_encrypt_bytes(dek, norm_path.encode("utf-8"), aad)).decode("ascii"),
            "encrypted_content": base64.b64encode(_encrypt_bytes(dek, raw_bytes, aad)).decode("ascii"),
            "encrypted_dek": base64.b64encode(_encrypt_bytes(self.enc_key, dek)).decode("ascii"),
            "version_vector": vector,
            "operation": "update" if existing else "create",
            "file_size": len(raw_bytes),
            "mime_type": "text/markdown",
        }
        resp = self._auth_request("POST", "/api/v1/sync/push", json={"changes": [change]})
        return resp.json()


TOOLS = [
    {
        "name": "list_notes",
        "description": "List Markdown note paths in the zero-knowledge Obsidian vault (excluding protected folders).",
        "inputSchema": {
            "type": "object",
            "properties": {"prefix": {"type": "string", "description": "Optional folder prefix filter"}},
        },
    },
    {
        "name": "search_notes",
        "description": "Search decrypted Obsidian Markdown notes locally by keyword.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_note",
        "description": "Read full Markdown content of a specific note path.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_note",
        "description": "Create or overwrite a Markdown note, encrypted locally and synced in real time.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "append_note",
        "description": "Append Markdown text to an existing (or new) note and sync immediately.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
]


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    server_url = os.environ.get("OB_SYNC_URL", "").strip()
    vault_id = os.environ.get("OB_SYNC_VAULT_ID", "").strip()
    password = os.environ.get("OB_SYNC_PASSWORD", "")
    exclusions = os.environ.get("OB_SYNC_EXCLUSIONS", "90-密钥凭证/,.obsidian/,.obsidian-conflicts/").split(",")
    device_name = os.environ.get("OB_SYNC_DEVICE_NAME", "Local MCP Bridge")

    if not server_url or not vault_id or not password:
        sys.stderr.write("Missing OB_SYNC_URL, OB_SYNC_VAULT_ID, or OB_SYNC_PASSWORD\n")
        sys.exit(2)

    client = ZeroKnowledgeSyncClient(server_url, vault_id, password, exclusions, device_name)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "obsidian-zero-knowledge-mcp", "version": "0.2.0"},
                        },
                    }
                )
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                if name == "list_notes":
                    prefix = (args.get("prefix") or "").strip().lstrip("/")
                    paths = sorted(n.path for n in client.fetch_all_markdown_notes() if not prefix or n.path.startswith(prefix))
                    text_out = "\n".join(paths) if paths else "(no notes)"
                elif name == "search_notes":
                    q = str(args["query"]).lower()
                    limit = max(1, min(int(args.get("limit", 10)), 30))
                    matches = []
                    for n in client.fetch_all_markdown_notes():
                        if q in n.path.lower() or q in n.content.lower():
                            idx = n.content.lower().find(q)
                            snippet = n.content[max(0, idx - 60) : idx + 180].replace("\n", " ") if idx >= 0 else n.content[:180]
                            matches.append(f"- {n.path}: {snippet}")
                            if len(matches) >= limit:
                                break
                    text_out = "\n".join(matches) if matches else "(no matches)"
                elif name == "read_note":
                    target = str(args["path"]).strip().lstrip("/")
                    note = next((n for n in client.fetch_all_markdown_notes() if n.path == target), None)
                    text_out = note.content if note else f"Note not found: {target}"
                elif name == "write_note":
                    res = client.write_markdown_note(str(args["path"]), str(args["content"]))
                    text_out = json.dumps(res, ensure_ascii=False)
                elif name == "append_note":
                    target = str(args["path"]).strip().lstrip("/")
                    existing = next((n for n in client.fetch_all_markdown_notes() if n.path == target), None)
                    combined = f"{existing.content.rstrip()}\n\n{args['content']}" if existing else str(args["content"])
                    res = client.write_markdown_note(target, combined)
                    text_out = json.dumps(res, ensure_ascii=False)
                else:
                    raise ValueError(f"Unknown tool: {name}")
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text_out}]}})
            else:
                if req_id is not None:
                    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        except Exception as exc:
            if req_id is not None:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}})


if __name__ == "__main__":
    main()
