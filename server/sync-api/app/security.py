import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import get_session
from app.models import Device

password_context = CryptContext(schemes=["argon2"], deprecated="auto")
bearer = HTTPBearer(auto_error=False)
REFRESH_REUSE_GRACE_SECONDS = 30


def hash_password(password: str) -> str:
    return password_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return password_context.verify(password, password_hash)
    except Exception:
        return False


def hash_opaque_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_opaque_token(num_bytes: int = 48) -> str:
    return secrets.token_urlsafe(num_bytes)


def generate_kdf_salt() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def deterministic_fake_salt(vault_id: uuid.UUID, settings: Settings) -> str:
    digest = hmac.new(
        settings.jwt_secret.encode("utf-8"),
        f"fake-kdf-salt:{vault_id}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def create_token(
    vault_id: uuid.UUID,
    device_id: uuid.UUID,
    settings: Settings | None = None,
    *,
    expire_minutes: int | None = None,
) -> str:
    token, _ = create_token_with_expiry(vault_id, device_id, settings, expire_minutes=expire_minutes)
    return token


def create_token_with_expiry(
    vault_id: uuid.UUID,
    device_id: uuid.UUID,
    settings: Settings | None = None,
    *,
    expire_minutes: int | None = None,
) -> tuple[str, datetime]:
    active_settings = settings or get_settings()
    ttl = expire_minutes if expire_minutes is not None else active_settings.jwt_expire_minutes
    expires_at = datetime.now(UTC) + timedelta(minutes=max(1, ttl))
    payload = {
        "sub": str(vault_id),
        "device_id": str(device_id),
        "typ": "access",
        "exp": expires_at,
    }
    encoded = jwt.encode(payload, active_settings.jwt_secret, algorithm=active_settings.jwt_algorithm)
    return encoded, expires_at


def issue_refresh_token(device: Device, settings: Settings | None = None) -> str:
    active_settings = settings or get_settings()
    raw = generate_opaque_token(48)
    now = datetime.now(UTC)
    device.previous_refresh_token_hash = device.refresh_token_hash
    device.previous_refresh_grace_until = now + timedelta(seconds=REFRESH_REUSE_GRACE_SECONDS)
    device.refresh_token_hash = hash_opaque_token(raw)
    device.refresh_token_expires_at = now + timedelta(days=max(1, active_settings.refresh_token_expire_days))
    return raw


def verify_and_rotate_refresh_token(
    device: Device,
    presented_token: str,
    settings: Settings | None = None,
) -> tuple[str, str]:
    """Validate presented refresh token and rotate it.

    Returns ("ok", new_refresh_token) on success.
    Returns ("replay", "") if an expired previous token was replayed (caller should clear refresh token).
    Returns ("invalid", "") otherwise.
    """
    now = datetime.now(UTC)
    if device.revoked_at is not None:
        return "invalid", ""
    if not device.refresh_token_hash or not device.refresh_token_expires_at:
        return "invalid", ""
    if device.refresh_token_expires_at <= now:
        return "invalid", ""

    presented_hash = hash_opaque_token(presented_token)
    if hmac.compare_digest(presented_hash, device.refresh_token_hash):
        return "ok", issue_refresh_token(device, settings)

    if device.previous_refresh_token_hash and hmac.compare_digest(presented_hash, device.previous_refresh_token_hash):
        if device.previous_refresh_grace_until and device.previous_refresh_grace_until >= now:
            # Within transient retry grace window: issue a fresh rotation cleanly.
            return "ok", issue_refresh_token(device, settings)
        # Reused an old rotated token outside grace window -> potential token theft!
        device.refresh_token_hash = None
        device.refresh_token_expires_at = None
        device.previous_refresh_token_hash = None
        device.previous_refresh_grace_until = None
        return "replay", ""

    return "invalid", ""


async def authenticate_bearer_token(
    raw_token: str,
    settings: Settings,
    session: AsyncSession,
) -> tuple[uuid.UUID, uuid.UUID]:
    try:
        payload = jwt.decode(raw_token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        token_type = payload.get("typ")
        if token_type is not None and token_type != "access":
            raise ValueError("Invalid token type")
        vault_id = uuid.UUID(payload["sub"])
        device_id = uuid.UUID(payload["device_id"])
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bearer token") from exc
    device = await session.get(Device, device_id)
    if device is None or device.vault_id != vault_id or device.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device is not active")
    device.last_seen = datetime.now(UTC)
    return vault_id, device_id


async def current_auth(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> tuple[uuid.UUID, uuid.UUID, AsyncSession]:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    vault_id, device_id = await authenticate_bearer_token(credentials.credentials, settings, session)
    return vault_id, device_id, session


async def verify_hermes_key(
    x_api_key: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not x_api_key or not settings.hermes_api_key or not hmac.compare_digest(x_api_key, settings.hermes_api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Hermes API key")
