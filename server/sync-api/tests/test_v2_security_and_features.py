import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.admin import create_backup_archive
from app.blob_store import BlobStore
from app.config import Settings
from app.models import Device
from app.ratelimit import SlidingWindowRateLimiter
from app.realtime import VaultRealtimeHub
from app.schemas import ChangesResponse, PushChange
from app.security import (
    create_token_with_expiry,
    deterministic_fake_salt,
    hash_opaque_token,
    issue_refresh_token,
    verify_and_rotate_refresh_token,
)


def test_blob_store_inline_vs_offload_and_dedup(tmp_path: Path) -> None:
    store = BlobStore(tmp_path / "blobs", inline_threshold_bytes=100)

    small = b"a" * 50
    inline, sha = store.store_or_inline(small)
    assert inline == small
    assert sha is None
    assert store.resolve_content(inline, sha) == small

    large = b"x" * 250
    inline2, sha2 = store.store_or_inline(large)
    assert inline2 == b""
    assert sha2 is not None
    assert store.resolve_content(inline2, sha2) == large

    # Writing identical ciphertext deduplicates cleanly
    _, sha3 = store.store_or_inline(large)
    assert sha3 == sha2
    stats = store.stats()
    assert stats["blob_count"] == 1
    assert stats["total_bytes"] == 250


def test_blob_store_detects_tampering(tmp_path: Path) -> None:
    store = BlobStore(tmp_path / "blobs", inline_threshold_bytes=10)
    _, sha = store.store_or_inline(b"encrypted-payload-bytes")
    assert sha is not None
    store.blob_path(sha).write_bytes(b"corrupted-payload-bytes")
    with pytest.raises(IOError, match="integrity"):
        store.get(sha)


def test_backup_archive_includes_blobs_when_present(tmp_path: Path) -> None:
    store = BlobStore(tmp_path / "blobs", inline_threshold_bytes=10)
    _, sha = store.store_or_inline(b"0123456789abcdef-large")
    assert sha is not None

    dump_path = tmp_path / "database.dump"
    dump_path.write_bytes(b"pg-dump-content")
    archive_path = tmp_path / "backup.zip"
    create_backup_archive(dump_path, archive_path, datetime(2026, 12, 11, tzinfo=UTC), blob_store=store)

    with zipfile.ZipFile(archive_path) as zf:
        names = zf.namelist()
        assert "database.dump" in names
        assert f"blobs/{sha[:2]}/{sha[2:4]}/{sha}.enc" in names


def test_rate_limiter_enforces_window_and_failure_lockout() -> None:
    rl = SlidingWindowRateLimiter()
    for i in range(3):
        rl.check_rate("login:1.2.3.4", max_requests=3, window_seconds=60, now=100.0 + i)
    with pytest.raises(HTTPException) as exc:
        rl.check_rate("login:1.2.3.4", max_requests=3, window_seconds=60, now=105.0)
    assert exc.value.status_code == 429

    # Window expires cleanly
    rl.check_rate("login:1.2.3.4", max_requests=3, window_seconds=60, now=165.0)

    # Failure lockout after 5 failures
    for i in range(5):
        rl.record_failure("login:1.2.3.4:vault1", now=200.0 + i)
    with pytest.raises(HTTPException) as exc2:
        rl.check_lockout("login:1.2.3.4:vault1", now=210.0)
    assert exc2.value.status_code == 429

    rl.record_success("login:1.2.3.4:vault1")
    rl.check_lockout("login:1.2.3.4:vault1", now=211.0)


def test_refresh_token_rotation_grace_and_replay_detection() -> None:
    settings = Settings(jwt_secret="unit-test-secret", refresh_token_expire_days=30)
    device = Device(id=uuid.uuid4(), vault_id=uuid.uuid4())

    t1 = issue_refresh_token(device, settings)
    assert device.refresh_token_hash == hash_opaque_token(t1)

    # Normal rotation produces t2 and stores t1 as previous with grace window
    outcome, t2 = verify_and_rotate_refresh_token(device, t1, settings)
    assert outcome == "ok"
    assert t2 != t1

    # Reusing t1 within grace window succeeds (handles transient client retries)
    outcome_grace, t3 = verify_and_rotate_refresh_token(device, t1, settings)
    assert outcome_grace == "ok"
    assert t3 != t2

    # Simulate grace window expiry and replay of previous token (t2)
    device.previous_refresh_grace_until = datetime.now(UTC) - timedelta(seconds=5)
    outcome_replay, _ = verify_and_rotate_refresh_token(device, t2, settings)
    assert outcome_replay == "replay"
    assert device.refresh_token_hash is None


def test_deterministic_fake_salt_is_stable_per_vault() -> None:
    settings = Settings(jwt_secret="secret-a")
    vid = uuid.uuid4()
    s1 = deterministic_fake_salt(vid, settings)
    s2 = deterministic_fake_salt(vid, settings)
    s3 = deterministic_fake_salt(uuid.uuid4(), settings)
    assert s1 == s2
    assert s1 != s3


def test_access_token_and_schemas_v2() -> None:
    settings = Settings(jwt_secret="secret-b", jwt_expire_minutes=60)
    vid, did = uuid.uuid4(), uuid.uuid4()
    tok, exp = create_token_with_expiry(vid, did, settings)
    assert len(tok.split(".")) == 3
    assert exp > datetime.now(UTC)

    change = PushChange(
        path_hash="new-hash",
        old_path_hash="old-hash",
        encrypted_path=b"abc",
        encrypted_content=b"def",
        encrypted_dek=b"ghi",
        version_vector={str(did): 2},
        operation="rename",
    )
    assert change.operation == "rename"
    assert change.old_path_hash == "old-hash"

    resp = ChangesResponse(
        changes=[],
        checkpoint=datetime.now(UTC),
        log_gap=True,
        min_available_synced_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert resp.log_gap is True


@pytest.mark.anyio
async def test_realtime_hub_broadcasts_excluding_sender() -> None:
    hub = VaultRealtimeHub()
    vid = uuid.uuid4()
    d1, d2 = uuid.uuid4(), uuid.uuid4()
    received_1: list[dict] = []
    received_2: list[dict] = []

    class FakeWS:
        def __init__(self, sink: list[dict]) -> None:
            self.sink = sink

        async def send_json(self, data: dict) -> None:
            self.sink.append(data)

    c1 = await hub.register(vid, d1, FakeWS(received_1))  # type: ignore[arg-type]
    c2 = await hub.register(vid, d2, FakeWS(received_2))  # type: ignore[arg-type]
    sent = await hub.broadcast_sync_available(vid, exclude_device_id=d1, latest_cursor=42, changed_count=2)
    assert sent == 1
    assert received_1 == []
    assert len(received_2) == 1
    assert received_2[0]["type"] == "sync_available"
    assert received_2[0]["cursor"] == 42

    await hub.unregister(vid, c1)
    await hub.unregister(vid, c2)
    assert (await hub.connection_counts())["active_connections"] == 0


def test_hermes_protected_paths_blocked() -> None:
    from app.hermes_tools import _is_protected_path

    assert _is_protected_path("90-密钥凭证/passwords.md") is True
    assert _is_protected_path("/90-密钥凭证/sub/key.md") is True
    assert _is_protected_path(".obsidian/plugins/foo/data.json") is True
    assert _is_protected_path(".obsidian-conflicts/note.md") is True
    assert _is_protected_path("Inbox/Telegram.md") is False
    assert _is_protected_path("30-开发项目/Obsidian.md") is False
