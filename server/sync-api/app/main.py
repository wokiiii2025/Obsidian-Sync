import asyncio
import hmac
import logging
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Select, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import router as admin_router, run_backup_loop
from app.blob_store import BlobStore
from app.config import Settings, get_settings
from app.database import Base, SessionLocal, engine, get_session
from app.hermes_agent import run_hermes_agent_loop
from app.hermes_tools import router as hermes_tools_router
from app.maintenance import run_maintenance_loop
from app.models import Device, HermesQueue, Note, NoteVersion, PairingToken, SyncLog, Vault
from app.ratelimit import client_ip_from_request, rate_limiter
from app.realtime import realtime_hub
from app.schemas import (
    AcceptedChange,
    AuthParamsResponse,
    ChangesResponse,
    ConflictChange,
    DeviceInfo,
    DevicesResponse,
    HealthResponse,
    HermesMergeRequest,
    HermesMergeResponse,
    HermesQueueCompleteResponse,
    HermesQueueItem,
    HermesQueueResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    NoteVersionInfo,
    NoteVersionPayload,
    NoteVersionsResponse,
    PairingClaimRequest,
    PairingClaimResponse,
    PairingCreateResponse,
    PushRequest,
    PushResponse,
    RefreshRequest,
    RefreshResponse,
    RegisterRequest,
    RegisterResponse,
    RemoteChange,
    ResolveRequest,
    ResolveResponse,
    RestoreVersionResponse,
    RevokeDeviceResponse,
    SnapshotNoteItem,
    SnapshotResponse,
    UpgradeAuthRequest,
    UpgradeAuthResponse,
)
from app.security import (
    authenticate_bearer_token,
    create_token_with_expiry,
    current_auth,
    deterministic_fake_salt,
    generate_kdf_salt,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    issue_refresh_token,
    verify_and_rotate_refresh_token,
    verify_hermes_key,
    verify_password,
)
from app.sync import VectorOrder, compare_vectors

UNUSABLE_PASSWORD_HASH = "!hkdf-only!"
LEGACY_V1_SALT_B64 = "b2JzaWRpYW4temVyby1rbm93bGVkZ2Utc3luYy12MQ=="

app = FastAPI(title="Obsidian Sync API", version="0.2.0")
hermes_agent_task: asyncio.Task | None = None
backup_task: asyncio.Task | None = None
maintenance_task: asyncio.Task | None = None
logger = logging.getLogger("obsidian-sync-api")

_initial_settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_initial_settings.cors_origins_list(),
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Token", "X-API-Key", "X-Register-Invite"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


app.include_router(admin_router)
app.include_router(hermes_tools_router)


def _blob_store(settings: Settings | None = None) -> BlobStore:
    active = settings or get_settings()
    return BlobStore(active.blob_storage_dir, active.blob_inline_threshold_bytes)


@app.on_event("startup")
async def migrate_schema() -> None:
    global hermes_agent_task, backup_task, maintenance_task
    settings = get_settings()
    Path(settings.blob_storage_dir).mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Vault crypto v2 & HKDF auth verifier columns
        await conn.execute(text("ALTER TABLE vaults ADD COLUMN IF NOT EXISTS kdf_salt TEXT"))
        await conn.execute(text("ALTER TABLE vaults ADD COLUMN IF NOT EXISTS crypto_version INT NOT NULL DEFAULT 1"))
        await conn.execute(text("ALTER TABLE vaults ADD COLUMN IF NOT EXISTS auth_verifier_hash TEXT"))
        # Device revocation, instance identity, and rotating refresh token columns
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS client_instance_id TEXT"))
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS refresh_token_hash TEXT"))
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS refresh_token_expires_at TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS previous_refresh_token_hash TEXT"))
        await conn.execute(text("ALTER TABLE devices ADD COLUMN IF NOT EXISTS previous_refresh_grace_until TIMESTAMPTZ"))
        await conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_devices_vault_client_instance
                ON devices(vault_id, client_instance_id)
                WHERE client_instance_id IS NOT NULL AND revoked_at IS NULL
                """
            )
        )
        await conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_devices_refresh_hash
                ON devices(refresh_token_hash)
                WHERE refresh_token_hash IS NOT NULL
                """
            )
        )
        # External content-addressed blob pointer columns
        await conn.execute(text("ALTER TABLE notes ADD COLUMN IF NOT EXISTS content_blob_sha256 TEXT"))
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS note_versions (
                    id BIGSERIAL PRIMARY KEY,
                    vault_id UUID NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
                    note_id UUID NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    device_id UUID,
                    operation TEXT NOT NULL,
                    path_hash TEXT NOT NULL,
                    path_encrypted BYTEA NOT NULL,
                    content_encrypted BYTEA,
                    content_blob_sha256 TEXT,
                    dek_encrypted BYTEA,
                    version_vector JSONB NOT NULL DEFAULT '{}',
                    file_size INT,
                    mime_type TEXT DEFAULT 'text/markdown',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )
        await conn.execute(text("ALTER TABLE note_versions ADD COLUMN IF NOT EXISTS content_blob_sha256 TEXT"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_note_versions_note_time ON note_versions(note_id, created_at DESC)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_note_versions_vault_time ON note_versions(vault_id, created_at DESC)"))
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS pairing_tokens (
                    id BIGSERIAL PRIMARY KEY,
                    vault_id UUID NOT NULL REFERENCES vaults(id) ON DELETE CASCADE,
                    created_by_device_id UUID,
                    code_hash TEXT NOT NULL UNIQUE,
                    expires_at TIMESTAMPTZ NOT NULL,
                    used_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )

    if settings.hermes_agent_enabled and settings.hermes_agent_vault_id and settings.hermes_agent_vault_password:
        hermes_agent_task = asyncio.create_task(run_hermes_agent_loop(settings, SessionLocal))
    elif settings.hermes_agent_enabled:
        logger.warning("Hermes Agent enabled but HERMES_AGENT_VAULT_ID or HERMES_AGENT_VAULT_PASSWORD is missing.")
    if settings.admin_backup_enabled:
        backup_task = asyncio.create_task(run_backup_loop(settings))
    if settings.maintenance_enabled:
        maintenance_task = asyncio.create_task(run_maintenance_loop(settings, SessionLocal))


@app.on_event("shutdown")
async def stop_background_tasks() -> None:
    for task in (hermes_agent_task, backup_task, maintenance_task):
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version="0.2.0")


def _normalize_client_instance_id(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _device_identity_key(device: Device) -> str:
    if device.client_instance_id:
        return f"client:{device.client_instance_id}"
    if device.device_name or device.platform:
        return f"legacy:{device.platform or ''}:{device.device_name or ''}"
    return f"id:{device.id}"


def _deduplicate_active_devices(devices: list[Device], current_device_id: uuid.UUID | None = None) -> list[Device]:
    seen: set[str] = set()
    selected: dict[str, Device] = {}
    visible: list[Device] = []
    for device in devices:
        if device.revoked_at is not None:
            continue
        key = _device_identity_key(device)
        if key in seen:
            if current_device_id is not None and device.id == current_device_id:
                selected[key] = device
            continue
        seen.add(key)
        selected[key] = device
        visible.append(device)
    return [selected[_device_identity_key(device)] for device in visible]


async def _get_or_create_device(
    session: AsyncSession,
    vault_id: uuid.UUID,
    device_name: str | None,
    platform: str | None,
    client_instance_id: str | None,
) -> Device:
    now = datetime.now(UTC)
    normalized_client_id = _normalize_client_instance_id(client_instance_id)
    device: Device | None = None
    if normalized_client_id:
        device = (
            await session.execute(
                select(Device)
                .where(Device.vault_id == vault_id)
                .where(Device.client_instance_id == normalized_client_id)
                .where(Device.revoked_at.is_(None))
                .order_by(Device.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    if device is None:
        device = Device(
            vault_id=vault_id,
            device_name=device_name,
            platform=platform,
            client_instance_id=normalized_client_id,
            last_seen=now,
        )
        session.add(device)
        await session.flush()
    else:
        device.device_name = device_name
        device.platform = platform
        device.last_seen = now

    await _revoke_duplicate_devices(session, device, now)
    return device


async def _revoke_duplicate_devices(session: AsyncSession, active_device: Device, revoked_at: datetime) -> None:
    query = (
        select(Device)
        .where(Device.vault_id == active_device.vault_id)
        .where(Device.id != active_device.id)
        .where(Device.revoked_at.is_(None))
    )
    if active_device.client_instance_id:
        query = query.where(
            (Device.client_instance_id == active_device.client_instance_id)
            | (
                (Device.client_instance_id.is_(None))
                & (Device.device_name == active_device.device_name)
                & (Device.platform == active_device.platform)
            )
        )
    elif active_device.device_name or active_device.platform:
        query = query.where(Device.device_name == active_device.device_name).where(Device.platform == active_device.platform)
    else:
        return
    duplicates = (await session.execute(query)).scalars().all()
    for duplicate in duplicates:
        duplicate.revoked_at = revoked_at
        duplicate.refresh_token_hash = None
        duplicate.refresh_token_expires_at = None


@app.get("/api/v1/auth/params", response_model=AuthParamsResponse)
async def auth_params(
    request: Request,
    vault_id: uuid.UUID = Query(...),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> AuthParamsResponse:
    if settings.rate_limit_enabled:
        rate_limiter.check_rate(f"auth-params:{client_ip_from_request(request)}", max_requests=30, window_seconds=60)
    vault = await session.get(Vault, vault_id)
    if vault is None:
        # Return deterministic fake salt to prevent vault ID enumeration
        return AuthParamsResponse(
            crypto_version=2,
            kdf_salt=deterministic_fake_salt(vault_id, settings),
            has_auth_key=True,
        )
    return AuthParamsResponse(
        crypto_version=vault.crypto_version or 1,
        kdf_salt=vault.kdf_salt or LEGACY_V1_SALT_B64,
        has_auth_key=bool(vault.auth_verifier_hash),
    )


@app.post("/api/v1/auth/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    payload: RegisterRequest,
    x_register_invite: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> RegisterResponse:
    ip = client_ip_from_request(request)
    if settings.rate_limit_enabled:
        rate_limiter.check_rate(f"register:{ip}", max_requests=5, window_seconds=300)

    if not settings.allow_register:
        invite_ok = bool(
            settings.register_invite_code
            and x_register_invite
            and hmac.compare_digest(x_register_invite, settings.register_invite_code)
        )
        if not invite_ok:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Registration is disabled")

    if not payload.auth_key and not payload.password:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Either auth_key or password is required")

    crypto_version = 2 if payload.auth_key and payload.crypto_version >= 2 else 1
    kdf_salt = payload.kdf_salt or (generate_kdf_salt() if crypto_version >= 2 else LEGACY_V1_SALT_B64)
    password_hash = hash_password(payload.password) if payload.password else UNUSABLE_PASSWORD_HASH
    auth_verifier_hash = hash_password(payload.auth_key) if payload.auth_key else None

    vault = Vault(
        name=payload.vault_name,
        password_hash=password_hash,
        kdf_salt=kdf_salt,
        crypto_version=crypto_version,
        auth_verifier_hash=auth_verifier_hash,
    )
    session.add(vault)
    await session.flush()

    device = await _get_or_create_device(session, vault.id, payload.device_name, payload.platform, payload.client_instance_id)
    refresh_token = issue_refresh_token(device, settings)
    expire_minutes = settings.jwt_expire_minutes if payload.supports_refresh else settings.legacy_jwt_expire_minutes
    access_token, expires_at = create_token_with_expiry(vault.id, device.id, settings, expire_minutes=expire_minutes)
    await session.commit()

    return RegisterResponse(
        vault_id=vault.id,
        device_id=device.id,
        token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        crypto_version=vault.crypto_version,
        kdf_salt=vault.kdf_salt,
    )


@app.post("/api/v1/auth/login", response_model=LoginResponse)
async def login(
    request: Request,
    payload: LoginRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> LoginResponse:
    ip = client_ip_from_request(request)
    lock_key = f"login:{ip}:{payload.vault_id}"
    if settings.rate_limit_enabled:
        rate_limiter.check_lockout(lock_key)
        rate_limiter.check_rate(f"login-ip:{ip}", max_requests=10, window_seconds=60)

    vault = await session.get(Vault, payload.vault_id)
    authenticated = False
    if vault is not None:
        if payload.auth_key and vault.auth_verifier_hash:
            authenticated = verify_password(payload.auth_key, vault.auth_verifier_hash)
        elif (
            payload.password
            and settings.allow_legacy_password_login
            and vault.password_hash != UNUSABLE_PASSWORD_HASH
        ):
            authenticated = verify_password(payload.password, vault.password_hash)
            # Seamless zero-knowledge upgrade: enroll HKDF auth_verifier_hash on first v0.2.0 login
            if authenticated and payload.auth_key and not vault.auth_verifier_hash:
                vault.auth_verifier_hash = hash_password(payload.auth_key)

    if not authenticated or vault is None:
        if settings.rate_limit_enabled:
            rate_limiter.record_failure(lock_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid vault credentials")

    if settings.rate_limit_enabled:
        rate_limiter.record_success(lock_key)

    device = await _get_or_create_device(session, vault.id, payload.device_name, payload.platform, payload.client_instance_id)
    refresh_token = issue_refresh_token(device, settings)
    expire_minutes = settings.jwt_expire_minutes if payload.supports_refresh else settings.legacy_jwt_expire_minutes
    access_token, expires_at = create_token_with_expiry(vault.id, device.id, settings, expire_minutes=expire_minutes)
    await session.commit()

    return LoginResponse(
        token=access_token,
        device_id=device.id,
        refresh_token=refresh_token,
        expires_at=expires_at,
        crypto_version=vault.crypto_version or 1,
        kdf_salt=vault.kdf_salt or LEGACY_V1_SALT_B64,
        has_auth_key=bool(vault.auth_verifier_hash),
    )


@app.post("/api/v1/auth/refresh", response_model=RefreshResponse)
async def refresh_session(
    request: Request,
    payload: RefreshRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> RefreshResponse:
    ip = client_ip_from_request(request)
    if settings.rate_limit_enabled:
        rate_limiter.check_rate(f"refresh:{ip}", max_requests=30, window_seconds=60)

    device: Device | None = None
    if payload.device_id is not None:
        device = await session.get(Device, payload.device_id)
    else:
        token_hash = hash_opaque_token(payload.refresh_token)
        device = (
            await session.execute(
                select(Device).where(
                    (Device.refresh_token_hash == token_hash) | (Device.previous_refresh_token_hash == token_hash)
                ).limit(1)
            )
        ).scalar_one_or_none()

    if device is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    outcome, next_refresh = verify_and_rotate_refresh_token(device, payload.refresh_token, settings)
    if outcome == "replay":
        await session.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token reuse detected; please login again")
    if outcome != "ok":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired refresh token")

    device.last_seen = datetime.now(UTC)
    access_token, expires_at = create_token_with_expiry(device.vault_id, device.id, settings)
    await session.commit()
    return RefreshResponse(
        token=access_token,
        refresh_token=next_refresh,
        device_id=device.id,
        expires_at=expires_at,
    )


@app.post("/api/v1/auth/logout", response_model=LogoutResponse)
async def logout(auth: Annotated[tuple, Depends(current_auth)]) -> LogoutResponse:
    _vault_id, device_id, session = auth
    device = await session.get(Device, device_id)
    if device is not None:
        device.refresh_token_hash = None
        device.refresh_token_expires_at = None
        device.previous_refresh_token_hash = None
        device.previous_refresh_grace_until = None
        await session.commit()
    return LogoutResponse(status="logged_out")


@app.post("/api/v1/auth/upgrade-auth", response_model=UpgradeAuthResponse)
async def upgrade_auth_verifier(
    payload: UpgradeAuthRequest,
    auth: Annotated[tuple, Depends(current_auth)],
) -> UpgradeAuthResponse:
    vault_id, _device_id, session = auth
    vault = await session.get(Vault, vault_id)
    if vault is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vault not found")
    vault.auth_verifier_hash = hash_password(payload.auth_key)
    await session.commit()
    return UpgradeAuthResponse(status="upgraded", has_auth_key=True)


@app.post("/api/v1/auth/pairing", response_model=PairingCreateResponse)
async def create_pairing_code(
    auth: Annotated[tuple, Depends(current_auth)],
    settings: Settings = Depends(get_settings),
) -> PairingCreateResponse:
    vault_id, device_id, session = auth
    vault = await session.get(Vault, vault_id)
    if vault is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vault not found")
    code = generate_opaque_token(24)
    expires_at = datetime.now(UTC) + timedelta(seconds=max(30, settings.pairing_code_expire_seconds))
    session.add(
        PairingToken(
            vault_id=vault_id,
            created_by_device_id=device_id,
            code_hash=hash_opaque_token(code),
            expires_at=expires_at,
        )
    )
    await session.commit()
    return PairingCreateResponse(
        code=code,
        vault_id=vault_id,
        expires_at=expires_at,
        crypto_version=vault.crypto_version or 1,
        kdf_salt=vault.kdf_salt or LEGACY_V1_SALT_B64,
    )


@app.post("/api/v1/auth/pairing/claim", response_model=PairingClaimResponse)
async def claim_pairing_code(
    request: Request,
    payload: PairingClaimRequest,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> PairingClaimResponse:
    ip = client_ip_from_request(request)
    if settings.rate_limit_enabled:
        rate_limiter.check_rate(f"pair-claim:{ip}", max_requests=10, window_seconds=300)

    now = datetime.now(UTC)
    code_hash = hash_opaque_token(payload.code.strip())
    record = (
        await session.execute(select(PairingToken).where(PairingToken.code_hash == code_hash).limit(1))
    ).scalar_one_or_none()
    if record is None or record.used_at is not None or record.expires_at <= now:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired pairing code")

    vault = await session.get(Vault, record.vault_id)
    if vault is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vault not found")

    record.used_at = now
    device = await _get_or_create_device(
        session,
        vault.id,
        payload.device_name,
        payload.platform,
        payload.client_instance_id,
    )
    refresh_token = issue_refresh_token(device, settings)
    expire_minutes = settings.jwt_expire_minutes if payload.supports_refresh else settings.legacy_jwt_expire_minutes
    access_token, expires_at = create_token_with_expiry(vault.id, device.id, settings, expire_minutes=expire_minutes)
    await session.commit()

    return PairingClaimResponse(
        vault_id=vault.id,
        device_id=device.id,
        token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        crypto_version=vault.crypto_version or 1,
        kdf_salt=vault.kdf_salt or LEGACY_V1_SALT_B64,
    )


@app.websocket("/api/v1/sync/ws")
async def sync_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    settings = get_settings()
    vault_id: uuid.UUID | None = None
    client = None
    try:
        # Authenticate via first JSON frame so tokens never leak into access-log URLs
        auth_frame = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
        if not isinstance(auth_frame, dict) or auth_frame.get("type") != "auth" or not isinstance(auth_frame.get("token"), str):
            await websocket.close(code=4001, reason="Auth frame required")
            return
        async with SessionLocal() as session:
            vault_id, device_id = await authenticate_bearer_token(auth_frame["token"], settings, session)
            await session.commit()
        client = await realtime_hub.register(vault_id, device_id, websocket)
        await websocket.send_json(
            {
                "type": "authenticated",
                "vault_id": str(vault_id),
                "device_id": str(device_id),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        while True:
            try:
                msg = await asyncio.wait_for(websocket.receive_json(), timeout=60.0)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping", "timestamp": datetime.now(UTC).isoformat()})
                continue
            if isinstance(msg, dict) and msg.get("type") == "ping":
                await websocket.send_json({"type": "pong", "timestamp": datetime.now(UTC).isoformat()})
    except HTTPException:
        with suppress(Exception):
            await websocket.close(code=4003, reason="Unauthorized")
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        logger.debug("WebSocket session closed with error", exc_info=True)
    finally:
        if vault_id is not None and client is not None:
            await realtime_hub.unregister(vault_id, client)


@app.get("/api/v1/sync/changes", response_model=ChangesResponse)
async def changes(
    auth: Annotated[tuple, Depends(current_auth)],
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    cursor: int | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    settings: Settings = Depends(get_settings),
) -> ChangesResponse:
    vault_id, device_id, session = auth
    checkpoint = until or datetime.now(UTC)
    blob_store = _blob_store(settings)

    min_available = await session.scalar(select(func.min(SyncLog.synced_at)).where(SyncLog.vault_id == vault_id))
    log_gap = bool(since is not None and min_available is not None and since < min_available)

    query = (
        select(SyncLog, Note)
        .join(Note, SyncLog.note_id == Note.id, isouter=True)
        .where(SyncLog.vault_id == vault_id)
        .where((SyncLog.device_id.is_(None)) | (SyncLog.device_id != device_id))
        .where(SyncLog.synced_at <= checkpoint)
        .order_by(SyncLog.id.asc())
        .limit(limit + 1)
    )
    if since is not None:
        query = query.where(SyncLog.synced_at > since)
    if cursor is not None:
        query = query.where(SyncLog.id > cursor)

    rows = (await session.execute(query)).all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    remote_changes = []
    for log, note in page_rows:
        encrypted_content = None
        if note and log.operation != "delete":
            encrypted_content = blob_store.resolve_content(note.content_encrypted, note.content_blob_sha256)
        remote_changes.append(
            RemoteChange(
                note_id=log.note_id,
                path_hash=log.path_hash,
                encrypted_path=note.path_encrypted if note else None,
                encrypted_content=encrypted_content,
                encrypted_dek=note.dek_encrypted if note and log.operation != "delete" else None,
                version_vector=log.version_vector,
                operation=log.operation,
                modified_at=log.synced_at,
            )
        )
    return ChangesResponse(
        changes=remote_changes,
        next_cursor=page_rows[-1][0].id if has_more and page_rows else None,
        has_more=has_more,
        checkpoint=checkpoint,
        log_gap=log_gap,
        min_available_synced_at=min_available,
    )


@app.get("/api/v1/sync/snapshot", response_model=SnapshotResponse)
async def snapshot(
    auth: Annotated[tuple, Depends(current_auth)],
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    settings: Settings = Depends(get_settings),
) -> SnapshotResponse:
    """Paginated snapshot of all active notes for safe reconciliation on log-gap or fresh setup."""
    vault_id, _device_id, session = auth
    blob_store = _blob_store(settings)
    checkpoint = datetime.now(UTC)
    query = (
        select(Note)
        .where(Note.vault_id == vault_id, Note.deleted_at.is_(None))
        .order_by(Note.id.asc())
        .offset(offset)
        .limit(limit + 1)
    )
    rows = (await session.execute(query)).scalars().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[SnapshotNoteItem] = []
    for note in page:
        content = blob_store.resolve_content(note.content_encrypted, note.content_blob_sha256) or b""
        items.append(
            SnapshotNoteItem(
                note_id=note.id,
                path_hash=note.path_hash,
                encrypted_path=note.path_encrypted,
                encrypted_content=content,
                encrypted_dek=note.dek_encrypted,
                version_vector=note.version_vector,
                file_size=note.file_size,
                mime_type=note.mime_type,
                modified_at=note.modified_at,
            )
        )
    return SnapshotResponse(
        notes=items,
        next_offset=(offset + len(page)) if has_more else None,
        has_more=has_more,
        checkpoint=checkpoint,
    )


@app.post("/api/v1/sync/push", response_model=PushResponse)
async def push(
    payload: PushRequest,
    auth: Annotated[tuple, Depends(current_auth)],
    settings: Settings = Depends(get_settings),
) -> PushResponse:
    vault_id, device_id, session = auth
    if len(payload.changes) > 200:
        raise HTTPException(
            status_code=422,
            detail=f"Too many changes in one push: {len(payload.changes)}. Split into batches of at most 200.",
        )
    blob_store = _blob_store(settings)
    accepted: list[AcceptedChange] = []
    conflicts: list[ConflictChange] = []
    latest_log: SyncLog | None = None

    for change in payload.changes:
        old_path_hash = change.old_path_hash if change.operation == "rename" else None
        note: Note | None = None
        if old_path_hash:
            note = await _get_note_by_path_hash(session, vault_id, old_path_hash)
            # If destination already exists as a separate record, clean up destination conflict cleanly
            existing_dest = await _get_note_by_path_hash(session, vault_id, change.path_hash)
            if existing_dest is not None and (note is None or existing_dest.id != note.id):
                note = existing_dest
        if note is None:
            note = await _get_note_by_path_hash(session, vault_id, change.path_hash)

        if note is not None and compare_vectors(change.version_vector, note.version_vector) is VectorOrder.CONCURRENT:
            resolved_content = blob_store.resolve_content(note.content_encrypted, note.content_blob_sha256)
            conflicts.append(
                ConflictChange(
                    note_id=note.id,
                    path_hash=note.path_hash,
                    server_version_vector=note.version_vector,
                    client_version_vector=change.version_vector,
                    encrypted_path=note.path_encrypted,
                    encrypted_content=resolved_content,
                    encrypted_dek=note.dek_encrypted,
                )
            )

        if change.operation == "delete":
            if note is None:
                continue
            note.deleted_at = datetime.now(UTC)
            note.version_vector = change.version_vector
            operation = "delete"
        else:
            if change.encrypted_content is None or change.encrypted_dek is None:
                raise HTTPException(status_code=422, detail="encrypted_content and encrypted_dek are required")
            inline_bytes, blob_sha = blob_store.store_or_inline(change.encrypted_content)
            if note is None:
                note = Note(
                    vault_id=vault_id,
                    path_hash=change.path_hash,
                    path_encrypted=change.encrypted_path,
                    content_encrypted=inline_bytes,
                    content_blob_sha256=blob_sha,
                    dek_encrypted=change.encrypted_dek,
                    version_vector=change.version_vector,
                    file_size=change.file_size,
                    mime_type=change.mime_type,
                )
                session.add(note)
                operation = "create"
            else:
                note.path_hash = change.path_hash
                note.path_encrypted = change.encrypted_path
                note.content_encrypted = inline_bytes
                note.content_blob_sha256 = blob_sha
                note.dek_encrypted = change.encrypted_dek
                note.version_vector = change.version_vector
                note.file_size = change.file_size
                note.mime_type = change.mime_type
                note.deleted_at = None
                operation = "rename" if change.operation == "rename" else "update"

        await session.flush()
        session.add(
            NoteVersion(
                vault_id=vault_id,
                note_id=note.id,
                device_id=device_id,
                operation=operation,
                path_hash=note.path_hash,
                path_encrypted=note.path_encrypted,
                content_encrypted=None if operation == "delete" else note.content_encrypted,
                content_blob_sha256=None if operation == "delete" else note.content_blob_sha256,
                dek_encrypted=None if operation == "delete" else note.dek_encrypted,
                version_vector=note.version_vector,
                file_size=note.file_size,
                mime_type=note.mime_type,
            )
        )
        # On atomic rename, emit backwards-compatible delete(old) + update(new) SyncLog entries
        # so both v0.2.0 and legacy v0.1.x clients stay perfectly in sync while preserving Note.id history!
        if operation == "rename" and old_path_hash and old_path_hash != change.path_hash:
            session.add(
                SyncLog(
                    vault_id=vault_id,
                    note_id=None,
                    device_id=device_id,
                    operation="delete",
                    path_hash=old_path_hash,
                    version_vector=change.version_vector,
                )
            )
        log_entry = SyncLog(
            vault_id=vault_id,
            note_id=note.id,
            device_id=device_id,
            operation="update" if operation == "rename" else operation,
            path_hash=change.path_hash,
            version_vector=change.version_vector,
        )
        session.add(log_entry)
        latest_log = log_entry
        accepted.append(
            AcceptedChange(
                note_id=note.id,
                path_hash=change.path_hash,
                operation=operation,
                version_vector=change.version_vector,
            )
        )

    await session.commit()
    if accepted:
        await realtime_hub.broadcast_sync_available(
            vault_id,
            exclude_device_id=device_id,
            latest_cursor=latest_log.id if latest_log else None,
            changed_count=len(accepted),
        )
    return PushResponse(accepted=accepted, conflicts=conflicts)


@app.get("/api/v1/sync/history", response_model=NoteVersionsResponse)
async def history(
    auth: Annotated[tuple, Depends(current_auth)],
    path_hash: str = Query(min_length=1),
    limit: int = Query(default=30, ge=1, le=100),
) -> NoteVersionsResponse:
    vault_id, _device_id, session = auth
    note = await _get_note_by_path_hash(session, vault_id, path_hash)
    if note is None:
        return NoteVersionsResponse(versions=[])
    query = (
        select(NoteVersion)
        .where(NoteVersion.vault_id == vault_id, NoteVersion.note_id == note.id)
        .order_by(NoteVersion.created_at.desc(), NoteVersion.id.desc())
        .limit(limit)
    )
    versions = (await session.execute(query)).scalars().all()
    return NoteVersionsResponse(
        versions=[
            NoteVersionInfo(
                id=version.id,
                note_id=version.note_id,
                operation=version.operation,
                version_vector=version.version_vector,
                file_size=version.file_size,
                mime_type=version.mime_type,
                created_at=version.created_at,
            )
            for version in versions
        ]
    )


@app.get("/api/v1/sync/history/{version_id}", response_model=NoteVersionPayload)
async def history_payload(
    version_id: int,
    auth: Annotated[tuple, Depends(current_auth)],
    settings: Settings = Depends(get_settings),
) -> NoteVersionPayload:
    vault_id, _device_id, session = auth
    version = await session.get(NoteVersion, version_id)
    if version is None or version.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Version not found")
    blob_store = _blob_store(settings)
    content = blob_store.resolve_content(version.content_encrypted, version.content_blob_sha256)
    return NoteVersionPayload(
        id=version.id,
        note_id=version.note_id,
        operation=version.operation,
        path_hash=version.path_hash,
        encrypted_path=version.path_encrypted,
        encrypted_content=content,
        encrypted_dek=version.dek_encrypted,
        version_vector=version.version_vector,
        file_size=version.file_size,
        mime_type=version.mime_type,
        created_at=version.created_at,
    )


@app.post("/api/v1/sync/history/{version_id}/restore", response_model=RestoreVersionResponse)
async def restore_version(version_id: int, auth: Annotated[tuple, Depends(current_auth)]) -> RestoreVersionResponse:
    vault_id, device_id, session = auth
    version = await session.get(NoteVersion, version_id)
    if version is None or version.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Version not found")
    has_content = version.content_blob_sha256 is not None or (version.content_encrypted is not None and len(version.content_encrypted) > 0)
    if version.operation == "delete" or not has_content or version.dek_encrypted is None:
        raise HTTPException(status_code=422, detail="Deleted versions cannot be restored directly")
    note = await session.get(Note, version.note_id)
    if note is None or note.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Note not found")
    vector = dict(version.version_vector)
    vector[str(device_id)] = int(vector.get(str(device_id), 0)) + 1
    note.path_hash = version.path_hash
    note.path_encrypted = version.path_encrypted
    note.content_encrypted = version.content_encrypted if version.content_encrypted is not None else b""
    note.content_blob_sha256 = version.content_blob_sha256
    note.dek_encrypted = version.dek_encrypted
    note.version_vector = vector
    note.file_size = version.file_size
    note.mime_type = version.mime_type
    note.deleted_at = None
    await session.flush()
    session.add(
        NoteVersion(
            vault_id=vault_id,
            note_id=note.id,
            device_id=device_id,
            operation="restore",
            path_hash=note.path_hash,
            path_encrypted=note.path_encrypted,
            content_encrypted=note.content_encrypted,
            content_blob_sha256=note.content_blob_sha256,
            dek_encrypted=note.dek_encrypted,
            version_vector=note.version_vector,
            file_size=note.file_size,
            mime_type=note.mime_type,
        )
    )
    log_entry = SyncLog(
        vault_id=vault_id,
        note_id=note.id,
        device_id=device_id,
        operation="update",
        path_hash=note.path_hash,
        version_vector=note.version_vector,
    )
    session.add(log_entry)
    await session.commit()
    await realtime_hub.broadcast_sync_available(
        vault_id,
        exclude_device_id=device_id,
        latest_cursor=log_entry.id,
        changed_count=1,
    )
    return RestoreVersionResponse(status="restored", note_id=note.id, version_vector=note.version_vector)


@app.get("/api/v1/devices", response_model=DevicesResponse)
async def list_devices(auth: Annotated[tuple, Depends(current_auth)], include_revoked: bool = Query(default=False)) -> DevicesResponse:
    vault_id, device_id, session = auth
    query = select(Device).where(Device.vault_id == vault_id).order_by(Device.created_at.desc())
    devices = (await session.execute(query)).scalars().all()
    visible_devices = devices if include_revoked else _deduplicate_active_devices(devices, device_id)
    return DevicesResponse(
        devices=[
            DeviceInfo(
                id=device.id,
                device_name=device.device_name,
                platform=device.platform,
                last_seen=device.last_seen,
                created_at=device.created_at,
                revoked_at=device.revoked_at,
                current=device.id == device_id,
            )
            for device in visible_devices
        ]
    )


@app.delete("/api/v1/devices/{target_device_id}", response_model=RevokeDeviceResponse)
async def revoke_device(target_device_id: str, auth: Annotated[tuple, Depends(current_auth)]) -> RevokeDeviceResponse:
    vault_id, device_id, session = auth
    try:
        target_uuid = uuid.UUID(target_device_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid device id") from exc
    if target_uuid == device_id:
        raise HTTPException(status_code=422, detail="Cannot revoke the current device")
    device = await session.get(Device, target_uuid)
    if device is None or device.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Device not found")
    device.revoked_at = datetime.now(UTC)
    device.refresh_token_hash = None
    device.refresh_token_expires_at = None
    await session.commit()
    return RevokeDeviceResponse(status="revoked")


@app.post("/api/v1/sync/resolve", response_model=ResolveResponse)
async def resolve(payload: ResolveRequest, auth: Annotated[tuple, Depends(current_auth)]) -> ResolveResponse:
    vault_id, device_id, session = auth
    note = await session.get(Note, payload.note_id)
    if note is None or note.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Note not found")
    note.version_vector = payload.accepted_version_vector
    session.add(
        SyncLog(
            vault_id=vault_id,
            note_id=note.id,
            device_id=device_id,
            operation="update",
            path_hash=note.path_hash,
            version_vector=note.version_vector,
        )
    )
    await session.commit()
    return ResolveResponse(status="resolved")


@app.post("/api/v1/hermes/merge", response_model=HermesMergeResponse, dependencies=[Depends(verify_hermes_key)])
async def hermes_merge(payload: HermesMergeRequest, session: AsyncSession = Depends(get_session)) -> HermesMergeResponse:
    vault = await session.get(Vault, payload.vault_id)
    if vault is None:
        raise HTTPException(status_code=404, detail="Vault not found")
    item = HermesQueue(
        vault_id=payload.vault_id,
        target_note_path=payload.note_path,
        merge_content=payload.merge_content,
        source_url=payload.source_url,
        source_type=payload.source_type,
        status="pending",
    )
    session.add(item)
    await session.commit()
    return HermesMergeResponse(status=item.status, queue_id=item.id)


@app.get("/api/v1/hermes/queue", response_model=HermesQueueResponse)
async def hermes_queue(
    auth: Annotated[tuple, Depends(current_auth)],
    status_filter: str = Query(default="pending", alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
) -> HermesQueueResponse:
    vault_id, _device_id, session = auth
    query = (
        select(HermesQueue)
        .where(HermesQueue.vault_id == vault_id, HermesQueue.status == status_filter)
        .order_by(HermesQueue.created_at.asc(), HermesQueue.id.asc())
        .limit(limit)
    )
    items = (await session.execute(query)).scalars().all()
    return HermesQueueResponse(
        items=[
            HermesQueueItem(
                id=item.id,
                target_note_path=item.target_note_path,
                merge_content=item.merge_content,
                source_url=item.source_url,
                source_type=item.source_type,
                status=item.status,
                created_at=item.created_at,
            )
            for item in items
        ]
    )


@app.post("/api/v1/hermes/queue/{item_id}/complete", response_model=HermesQueueCompleteResponse)
async def hermes_queue_complete(item_id: int, auth: Annotated[tuple, Depends(current_auth)]) -> HermesQueueCompleteResponse:
    vault_id, _device_id, session = auth
    item = await session.get(HermesQueue, item_id)
    if item is None or item.vault_id != vault_id:
        raise HTTPException(status_code=404, detail="Queue item not found")
    item.status = "merged"
    item.merged_at = datetime.now(UTC)
    await session.commit()
    return HermesQueueCompleteResponse(status=item.status)


async def _get_note_by_path_hash(session: AsyncSession, vault_id, path_hash: str) -> Note | None:
    query: Select = select(Note).where(Note.vault_id == vault_id, Note.path_hash == path_hash)
    return (await session.execute(query)).scalar_one_or_none()
