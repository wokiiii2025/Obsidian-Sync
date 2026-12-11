from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class BlobStore:
    """Content-addressed encrypted blob storage with atomic writes and deduplication.

    Only ciphertext blobs are ever written here; plaintext never reaches the server.
    """

    def __init__(self, base_dir: str | Path, inline_threshold_bytes: int = 65536) -> None:
        self.base_dir = Path(base_dir)
        self.inline_threshold_bytes = max(0, int(inline_threshold_bytes))

    def blob_path(self, sha256_hex: str) -> Path:
        if not SHA256_HEX_RE.match(sha256_hex):
            raise ValueError("Invalid blob sha256 digest")
        return self.base_dir / sha256_hex[:2] / sha256_hex[2:4] / f"{sha256_hex}.enc"

    def should_offload(self, ciphertext: bytes) -> bool:
        return self.inline_threshold_bytes > 0 and len(ciphertext) > self.inline_threshold_bytes

    def put(self, ciphertext: bytes) -> str:
        digest = hashlib.sha256(ciphertext).hexdigest()
        target = self.blob_path(digest)
        if target.exists() and target.stat().st_size == len(ciphertext):
            return digest
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(ciphertext)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return digest

    def get(self, sha256_hex: str) -> bytes:
        target = self.blob_path(sha256_hex)
        data = target.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256_hex:
            raise IOError(f"Blob integrity check failed for {sha256_hex}")
        return data

    def exists(self, sha256_hex: str) -> bool:
        try:
            return self.blob_path(sha256_hex).exists()
        except ValueError:
            return False

    def store_or_inline(self, ciphertext: bytes | None) -> tuple[bytes, str | None]:
        """Return (inline_bytes, blob_sha256).

        When offloaded, inline_bytes is b"" (preserving NOT NULL schema compatibility).
        """
        if not ciphertext:
            return b"", None
        if self.should_offload(ciphertext):
            return b"", self.put(ciphertext)
        return ciphertext, None

    def resolve_content(self, inline_bytes: bytes | None, blob_sha256: str | None) -> bytes | None:
        if blob_sha256:
            return self.get(blob_sha256)
        return inline_bytes

    def stats(self) -> dict[str, int | str]:
        count = 0
        total_bytes = 0
        if self.base_dir.exists():
            for file in self.base_dir.rglob("*.enc"):
                if file.is_file():
                    count += 1
                    try:
                        total_bytes += file.stat().st_size
                    except OSError:
                        pass
        return {
            "directory": str(self.base_dir),
            "inline_threshold_bytes": self.inline_threshold_bytes,
            "blob_count": count,
            "total_bytes": total_bytes,
        }

    def iter_blob_files(self) -> list[tuple[str, Path]]:
        if not self.base_dir.exists():
            return []
        items: list[tuple[str, Path]] = []
        for file in sorted(self.base_dir.rglob("*.enc")):
            if file.is_file():
                rel = file.relative_to(self.base_dir).as_posix()
                items.append((rel, file))
        return items
