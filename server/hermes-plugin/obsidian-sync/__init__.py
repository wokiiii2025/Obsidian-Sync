import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from typing import Any

import httpx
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
DEFAULT_EXCLUSIONS = ("90-密钥凭证/", ".obsidian/", ".obsidian-conflicts/")
CACHE_TTL_SECONDS = 20.0


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LENGTH, salt=salt, info=info).derive(ikm)


def _encrypt_bytes(key: bytes, plaintext: bytes, aad: bytes | None = None) -> bytes:
    nonce = os.urandom(NONCE_LENGTH)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _decrypt_bytes(key: bytes, payload: bytes, aad: bytes | None = None) -> bytes:
    return AESGCM(key).decrypt(payload[:NONCE_LENGTH], payload[NONCE_LENGTH:], aad)


def normalize_path(path: str) -> str:
    cleaned = (path or "").replace("\\", "/").strip().lstrip("/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    if not cleaned or cleaned == "." or cleaned.startswith("../") or "/../" in cleaned or cleaned.endswith("/.."):
        raise ValueError(f"Invalid note path: {path!r}")
    return cleaned


def append_under_heading(existing: str, addition: str, heading: str = "Hermes") -> str:
    add_text = addition.strip()
    if not add_text:
        return existing
    base = existing.rstrip()
    heading_title = (heading or "Hermes").strip()
    heading_line = f"## {heading_title}"
    lines = base.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == heading_line:
            insert_at = len(lines)
            for nxt in range(idx + 1, len(lines)):
                if re.match(r"^#{1,2}\s+", lines[nxt]):
                    insert_at = nxt
                    break
            before = "\n".join(lines[:insert_at]).rstrip()
            after = "\n".join(lines[insert_at:]).lstrip("\n")
            merged = f"{before}\n\n{add_text}"
            if after:
                merged = f"{merged}\n\n{after}"
            return merged + "\n"
    if not base:
        return f"{heading_line}\n\n{add_text}\n"
    return f"{base}\n\n{heading_line}\n\n{add_text}\n"


class DecryptedNote:
    __slots__ = ("note_id", "path", "path_hash", "title", "headings", "content", "version_vector", "modified_at")

    def __init__(
        self,
        note_id: str,
        path: str,
        path_hash: str,
        title: str,
        headings: list[str],
        content: str,
        version_vector: dict[str, int],
        modified_at: str,
    ) -> None:
        self.note_id = note_id
        self.path = path
        self.path_hash = path_hash
        self.title = title
        self.headings = headings
        self.content = content
        self.version_vector = version_vector
        self.modified_at = modified_at


class ZeroKnowledgeHermesClient:
    """Client-side E2EE Obsidian Sync client for Hermes Agent (v0.2.0)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._http: httpx.Client | None = None
        self._base_url = ""
        self._token = ""
        self._refresh_token = ""
        self._device_id = ""
        self._crypto_version = 1
        self._enc_key: bytes | None = None
        self._path_key: bytes | None = None
        self._auth_key = ""
        self._notes_cache: list[DecryptedNote] | None = None
        self._notes_cache_at = 0.0

    def _api_url(self) -> str:
        return (
            os.environ.get("OBSIDIAN_SYNC_API_URL")
            or os.environ.get("OB_SYNC_URL")
            or "https://ob.bestool.cc"
        ).strip().rstrip("/")

    def _vault_id(self) -> str:
        return (os.environ.get("OB_SYNC_VAULT_ID") or os.environ.get("HERMES_AGENT_VAULT_ID") or "").strip()

    def _api_key(self) -> str:
        return os.environ.get("HERMES_API_KEY", "").strip()

    def _device_name(self) -> str:
        return os.environ.get("OB_SYNC_DEVICE_NAME", "Hermes Agent").strip() or "Hermes Agent"

    def _client_instance_id(self) -> str:
        return os.environ.get("OB_SYNC_CLIENT_INSTANCE_ID", "hermes-agent-host66").strip() or "hermes-agent-host66"

    def _exclusions(self) -> list[str]:
        raw = os.environ.get("OB_SYNC_EXCLUSIONS", ",".join(DEFAULT_EXCLUSIONS))
        return [item.strip().strip("/") for item in raw.split(",") if item.strip()]

    def _is_excluded(self, path: str) -> bool:
        norm = normalize_path(path)
        return any(norm == prefix or norm.startswith(f"{prefix}/") for prefix in self._exclusions())

    def _client(self) -> httpx.Client:
        url = self._api_url()
        if self._http is None or self._base_url != url:
            if self._http is not None:
                self._http.close()
            self._base_url = url
            self._http = httpx.Client(
                base_url=url,
                timeout=60.0,
                trust_env=False,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "Obsidian-Sync-Hermes/0.2.0",
                },
            )
        return self._http

    def _load_key_material(self, kdf_salt_b64: str, crypto_version: int) -> tuple[str, bytes, bytes | None, int]:
        raw_kek = os.environ.get("OB_SYNC_VAULT_KEK", "").strip()
        if raw_kek:
            if raw_kek.startswith("{"):
                bundle = json.loads(raw_kek)
                enc_key = base64.b64decode(bundle["kek"])
                path_key = base64.b64decode(bundle["pathKey"]) if bundle.get("pathKey") else None
                ver = int(bundle.get("v", 2 if path_key else 1))
                auth_key = bundle.get("authKey") or ""
                if not auth_key:
                    if ver >= 2:
                        raise RuntimeError("v2 OB_SYNC_VAULT_KEK bundle must include authKey")
                    auth_key = base64.b64encode(_hkdf_sha256(enc_key, LEGACY_V1_SALT, INFO_V1_AUTH)).decode("ascii")
                return auth_key, enc_key, path_key, ver
            enc_key = base64.b64decode(raw_kek)
            if len(enc_key) != KEY_LENGTH:
                raise RuntimeError("OB_SYNC_VAULT_KEK must decode to 32 bytes")
            auth_key = base64.b64encode(_hkdf_sha256(enc_key, LEGACY_V1_SALT, INFO_V1_AUTH)).decode("ascii")
            return auth_key, enc_key, None, 1

        password = os.environ.get("OB_SYNC_PASSWORD", "").strip()
        if not password:
            raise RuntimeError("Neither OB_SYNC_VAULT_KEK nor OB_SYNC_PASSWORD is configured")

        from argon2.low_level import Type, hash_secret_raw  # optional fallback only when password is used

        use_v2 = crypto_version >= 2 and bool(kdf_salt_b64)
        salt = base64.b64decode(kdf_salt_b64) if use_v2 else LEGACY_V1_SALT
        master = hash_secret_raw(
            password.encode("utf-8"),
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
            return auth_key, enc_key, path_key, 2
        auth_key = base64.b64encode(_hkdf_sha256(master, LEGACY_V1_SALT, INFO_V1_AUTH)).decode("ascii")
        return auth_key, master, None, 1

    def _ensure_authenticated_locked(self) -> None:
        if self._token and self._enc_key is not None:
            return
        vault_id = self._vault_id()
        if not vault_id:
            raise RuntimeError("OB_SYNC_VAULT_ID is not configured")
        http = self._client()
        params_resp = http.get("/api/v1/auth/params", params={"vault_id": vault_id})
        params_resp.raise_for_status()
        params = params_resp.json()
        crypto_version = int(params.get("crypto_version", 1))
        kdf_salt = params.get("kdf_salt", "")
        auth_key, enc_key, path_key, resolved_ver = self._load_key_material(kdf_salt, crypto_version)

        login_resp = http.post(
            "/api/v1/auth/login",
            json={
                "vault_id": vault_id,
                "auth_key": auth_key,
                "device_name": self._device_name(),
                "platform": "hermes-agent",
                "client_instance_id": self._client_instance_id(),
                "supports_refresh": True,
            },
        )
        login_resp.raise_for_status()
        data = login_resp.json()
        self._token = data["token"]
        self._refresh_token = data.get("refresh_token") or ""
        self._device_id = data["device_id"]
        self._enc_key = enc_key
        self._path_key = path_key
        self._auth_key = auth_key
        self._crypto_version = resolved_ver

    def _refresh_or_relogin_locked(self) -> None:
        http = self._client()
        if self._refresh_token:
            resp = http.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": self._refresh_token, "device_id": self._device_id or None},
            )
            if resp.status_code == 200:
                data = resp.json()
                self._token = data["token"]
                self._refresh_token = data.get("refresh_token") or self._refresh_token
                self._device_id = data.get("device_id") or self._device_id
                return
        self._token = ""
        self._refresh_token = ""
        self._ensure_authenticated_locked()

    def _auth_request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            self._ensure_authenticated_locked()
            http = self._client()
            headers = dict(kwargs.pop("headers", {}) or {})
            headers["Authorization"] = f"Bearer {self._token}"
            resp = http.request(method, path, headers=headers, **kwargs)
            if resp.status_code == 401:
                self._refresh_or_relogin_locked()
                headers["Authorization"] = f"Bearer {self._token}"
                resp = http.request(method, path, headers=headers, **kwargs)
            resp.raise_for_status()
            return resp.json() if resp.content else {}

    def queue_request(self, method: str, path: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
        api_key = self._api_key()
        if not api_key:
            return {"success": False, "error": "HERMES_API_KEY is not configured"}
        try:
            http = self._client()
            resp = http.request(method, path, headers={"X-API-Key": api_key}, json=body)
            if resp.status_code >= 400:
                return {"success": False, "status": resp.status_code, "error": resp.text}
            return {"success": True, "data": resp.json() if resp.content else None}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def _path_hash(self, path: str) -> str:
        if self._crypto_version >= 2 and self._path_key is not None:
            digest = hmac.new(self._path_key, path.encode("utf-8"), hashlib.sha256).digest()
        else:
            digest = hashlib.sha256(path.encode("utf-8")).digest()
        return base64.b64encode(digest).decode("ascii")

    def _encrypt_note(self, path: str, content: str) -> dict[str, str]:
        assert self._enc_key is not None
        dek = os.urandom(KEY_LENGTH)
        ph = self._path_hash(path)
        aad = ph.encode("utf-8")
        return {
            "path_hash": ph,
            "encrypted_path": base64.b64encode(_encrypt_bytes(dek, path.encode("utf-8"), aad)).decode("ascii"),
            "encrypted_content": base64.b64encode(_encrypt_bytes(dek, content.encode("utf-8"), aad)).decode("ascii"),
            "encrypted_dek": base64.b64encode(_encrypt_bytes(self._enc_key, dek)).decode("ascii"),
        }

    def _decrypt_item(self, item: dict[str, Any]) -> DecryptedNote | None:
        assert self._enc_key is not None
        if item.get("mime_type") not in (None, "", "text/markdown"):
            return None
        ph = item.get("path_hash") or ""
        path_enc = item.get("encrypted_path") or item.get("path_encrypted") or ""
        content_enc = item.get("encrypted_content") or item.get("content_encrypted") or ""
        dek_enc = item.get("encrypted_dek") or item.get("dek_encrypted") or ""
        if not (ph and path_enc and content_enc and dek_enc):
            return None
        try:
            dek = _decrypt_bytes(self._enc_key, base64.b64decode(dek_enc))
            aad = ph.encode("utf-8")
            path = normalize_path(_decrypt_bytes(dek, base64.b64decode(path_enc), aad).decode("utf-8"))
            if self._is_excluded(path) or not path.lower().endswith(".md"):
                return None
            content = _decrypt_bytes(dek, base64.b64decode(content_enc), aad).decode("utf-8")
        except Exception:
            return None
        headings = [
            line.lstrip("#").strip()
            for line in content.splitlines()
            if re.match(r"^#{1,3}\s+", line)
        ]
        title = path.rsplit("/", 1)[-1]
        if title.endswith(".md"):
            title = title[:-3]
        return DecryptedNote(
            note_id=str(item.get("note_id") or ""),
            path=path,
            path_hash=ph,
            title=title,
            headings=headings[:12],
            content=content,
            version_vector=dict(item.get("version_vector") or {}),
            modified_at=str(item.get("modified_at") or ""),
        )

    def _load_notes(self, *, force_refresh: bool = False) -> list[DecryptedNote]:
        now = time.monotonic()
        if not force_refresh and self._notes_cache is not None and (now - self._notes_cache_at) < CACHE_TTL_SECONDS:
            return self._notes_cache
        notes: list[DecryptedNote] = []
        offset = 0
        limit = 50
        while True:
            page = self._auth_request("GET", "/api/v1/sync/snapshot", params={"offset": offset, "limit": limit})
            items = page.get("notes") or []
            for raw in items:
                note = self._decrypt_item(raw)
                if note is not None:
                    notes.append(note)
            if not page.get("has_more") or page.get("next_offset") is None:
                break
            offset = int(page["next_offset"])
        notes.sort(key=lambda n: n.path)
        self._notes_cache = notes
        self._notes_cache_at = time.monotonic()
        return notes

    def _invalidate_cache(self) -> None:
        self._notes_cache = None
        self._notes_cache_at = 0.0

    def list_notes(self, prefix: str = "", limit: int = 100) -> dict[str, Any]:
        notes = self._load_notes()
        norm_prefix = prefix.replace("\\", "/").strip().lstrip("/") if prefix else ""
        filtered = [n for n in notes if not norm_prefix or n.path.startswith(norm_prefix)]
        bounded = max(1, min(int(limit or 100), 500))
        return {
            "total": len(filtered),
            "notes": [{"path": n.path, "title": n.title, "modified_at": n.modified_at} for n in filtered[:bounded]],
        }

    def search_notes(self, query: str = "", limit: int = 8) -> dict[str, Any]:
        notes = self._load_notes()
        bounded = max(1, min(int(limit or 8), 30))
        q = (query or "").strip().lower()
        if not q:
            return {
                "notes": [
                    {
                        "path": n.path,
                        "title": n.title,
                        "score": 0,
                        "headings": n.headings,
                        "preview": n.content[:500],
                    }
                    for n in notes[:bounded]
                ]
            }
        tokens = [tok for tok in re.split(r"[\s,/|]+", q) if tok]
        scored: list[tuple[int, DecryptedNote]] = []
        for note in notes:
            path_l = note.path.lower()
            title_l = note.title.lower()
            head_l = " ".join(note.headings).lower()
            body_l = note.content.lower()
            score = 0
            if q in title_l:
                score += 12
            if q in path_l:
                score += 8
            if q in head_l:
                score += 6
            if q in body_l:
                score += 4
            for tok in tokens:
                if tok in title_l:
                    score += 5
                if tok in path_l:
                    score += 3
                if tok in head_l:
                    score += 2
                if tok in body_l:
                    score += 1
            if score > 0:
                scored.append((score, note))
        scored.sort(key=lambda item: (-item[0], item[1].path))
        return {
            "notes": [
                {
                    "path": n.path,
                    "title": n.title,
                    "score": score,
                    "headings": n.headings,
                    "preview": n.content[:500],
                }
                for score, n in scored[:bounded]
            ]
        }

    def read_note(self, path: str) -> dict[str, Any]:
        norm = normalize_path(path)
        if self._is_excluded(norm):
            raise PermissionError(f"Access denied: excluded path {norm}")
        for note in self._load_notes():
            if note.path == norm:
                return {"path": note.path, "content": note.content, "modified_at": note.modified_at}
        raise FileNotFoundError(f"Note not found: {norm}")

    def _push_note(self, path: str, content: str, existing: DecryptedNote | None, operation: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_authenticated_locked()
            device_id = self._device_id
        enc = self._encrypt_note(path, content)
        vector = dict(existing.version_vector) if existing else {}
        vector[device_id] = int(vector.get(device_id, 0)) + 1
        result = self._auth_request(
            "POST",
            "/api/v1/sync/push",
            json={
                "changes": [
                    {
                        "operation": "update" if existing else "create",
                        "path_hash": enc["path_hash"],
                        "encrypted_path": enc["encrypted_path"],
                        "encrypted_content": enc["encrypted_content"],
                        "encrypted_dek": enc["encrypted_dek"],
                        "version_vector": vector,
                        "file_size": len(content.encode("utf-8")),
                        "mime_type": "text/markdown",
                    }
                ]
            },
        )
        self._invalidate_cache()
        if result.get("conflicts"):
            raise RuntimeError(f"Sync conflict on {path}; retry after refreshing note")
        return {"path": path, "operation": operation, "accepted": result.get("accepted", 1)}

    def create_note(self, path: str, content: str) -> dict[str, Any]:
        norm = normalize_path(path)
        if self._is_excluded(norm):
            raise PermissionError(f"Access denied: excluded path {norm}")
        notes = self._load_notes(force_refresh=True)
        if any(n.path == norm for n in notes):
            raise FileExistsError(f"Note already exists: {norm}")
        return self._push_note(norm, content, None, "create")

    def update_note(self, path: str, content: str) -> dict[str, Any]:
        norm = normalize_path(path)
        if self._is_excluded(norm):
            raise PermissionError(f"Access denied: excluded path {norm}")
        notes = self._load_notes(force_refresh=True)
        existing = next((n for n in notes if n.path == norm), None)
        if existing is None:
            raise FileNotFoundError(f"Note not found: {norm}")
        return self._push_note(norm, content, existing, "update")

    def append_note(self, path: str, content: str, heading: str = "Hermes") -> dict[str, Any]:
        norm = normalize_path(path)
        if self._is_excluded(norm):
            raise PermissionError(f"Access denied: excluded path {norm}")
        notes = self._load_notes(force_refresh=True)
        existing = next((n for n in notes if n.path == norm), None)
        if existing is None:
            raise FileNotFoundError(f"Note not found: {norm}")
        merged = append_under_heading(existing.content, content, heading or "Hermes")
        return self._push_note(norm, merged, existing, "append")


_zk_client = ZeroKnowledgeHermesClient()


def _wrap(fn) -> dict[str, Any]:
    try:
        return {"success": True, "data": fn()}
    except httpx.HTTPStatusError as exc:
        return {"success": False, "status": exc.response.status_code, "error": exc.response.text}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def tool_queue_next(_params: dict[str, Any]) -> dict[str, Any]:
    return _zk_client.queue_request("GET", "/api/v1/hermes/tools/queue/next")


def tool_complete_queue(params: dict[str, Any]) -> dict[str, Any]:
    item_id = int(params.get("item_id", params.get("id")))
    return _zk_client.queue_request("POST", f"/api/v1/hermes/tools/queue/{item_id}/complete", body={})


def tool_fail_queue(params: dict[str, Any]) -> dict[str, Any]:
    item_id = int(params.get("item_id", params.get("id")))
    return _zk_client.queue_request(
        "POST",
        f"/api/v1/hermes/tools/queue/{item_id}/fail",
        body={"error": str(params.get("error") or "Failed to process queue item")[:1000]},
    )


def tool_list_notes(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(lambda: _zk_client.list_notes(str(params.get("prefix") or ""), int(params.get("limit") or 100)))


def tool_search_notes(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(lambda: _zk_client.search_notes(str(params.get("query") or ""), int(params.get("limit") or 8)))


def tool_read_note(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(lambda: _zk_client.read_note(str(params["path"])))


def tool_create_note(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(lambda: _zk_client.create_note(str(params["path"]), str(params["content"])))


def tool_update_note(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(lambda: _zk_client.update_note(str(params["path"]), str(params["content"])))


def tool_append_note(params: dict[str, Any]) -> dict[str, Any]:
    return _wrap(
        lambda: _zk_client.append_note(
            str(params["path"]),
            str(params["content"]),
            str(params.get("heading") or "Hermes"),
        )
    )


def register(ctx: Any) -> None:
    register_tool(
        ctx,
        "obsidian_queue_next",
        "Get the next pending Telegram/Hermes queue item.",
        {},
        tool_queue_next,
    )
    register_tool(
        ctx,
        "obsidian_list_notes",
        "List Obsidian markdown note paths in the vault (excluding protected secret folders).",
        {
            "prefix": {"type": "string", "description": "Optional folder prefix filter."},
            "limit": {"type": "integer", "description": "Maximum paths to return.", "default": 100},
        },
        tool_list_notes,
    )
    register_tool(
        ctx,
        "obsidian_search_notes",
        "Search Obsidian notes before deciding where to write new content.",
        {
            "query": {"type": "string", "description": "Search text or topic."},
            "limit": {"type": "integer", "description": "Maximum notes to return.", "default": 8},
        },
        tool_search_notes,
    )
    register_tool(
        ctx,
        "obsidian_read_note",
        "Read one Obsidian note by vault-relative path.",
        {"path": {"type": "string", "description": "Vault-relative note path."}},
        tool_read_note,
        required=["path"],
    )
    register_tool(
        ctx,
        "obsidian_create_note",
        "Create a new encrypted Obsidian markdown note and push real-time sync.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        tool_create_note,
        required=["path", "content"],
    )
    register_tool(
        ctx,
        "obsidian_update_note",
        "Replace an existing encrypted Obsidian markdown note and push real-time sync.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        tool_update_note,
        required=["path", "content"],
    )
    register_tool(
        ctx,
        "obsidian_append_note",
        "Append content to an existing Obsidian markdown note under a heading and push real-time sync.",
        {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "heading": {"type": "string", "default": "Hermes"},
        },
        tool_append_note,
        required=["path", "content"],
    )
    register_tool(
        ctx,
        "obsidian_complete_queue",
        "Mark a Hermes queue item as completed after writing the note.",
        {"item_id": {"type": "integer"}},
        tool_complete_queue,
        required=["item_id"],
    )
    register_tool(
        ctx,
        "obsidian_fail_queue",
        "Mark a Hermes queue item as failed when processing cannot be completed.",
        {"item_id": {"type": "integer"}, "error": {"type": "string"}},
        tool_fail_queue,
        required=["item_id", "error"],
    )


def register_tool(ctx: Any, name: str, description: str, properties: dict[str, Any], handler, required: list[str] | None = None) -> None:
    schema = {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }
    ctx.register_tool(
        name=name,
        toolset="obsidian_sync",
        schema=schema,
        handler=lambda params, **kwargs: json.dumps(handler(params or {}), ensure_ascii=False),
        description=description,
    )
