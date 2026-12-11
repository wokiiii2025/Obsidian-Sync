import base64
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer


def decode_base64(value: str | bytes) -> bytes:
    if isinstance(value, bytes):
        return value
    return base64.b64decode(value)


def encode_base64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


Base64Bytes = Annotated[
    bytes,
    BeforeValidator(decode_base64),
    PlainSerializer(encode_base64, return_type=str),
]


class AuthParamsResponse(BaseModel):
    crypto_version: int = 1
    kdf_salt: str
    has_auth_key: bool = False


class RegisterRequest(BaseModel):
    vault_name: str = Field(min_length=1, max_length=200)
    password: str | None = Field(default=None, min_length=8, max_length=512)
    auth_key: str | None = Field(default=None, min_length=16, max_length=512)
    kdf_salt: str | None = Field(default=None, max_length=128)
    crypto_version: int = Field(default=1, ge=1, le=2)
    device_name: str | None = None
    platform: str | None = None
    client_instance_id: str | None = Field(default=None, max_length=200)
    supports_refresh: bool = False


class RegisterResponse(BaseModel):
    vault_id: uuid.UUID
    device_id: uuid.UUID
    token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    crypto_version: int = 1
    kdf_salt: str | None = None


class LoginRequest(BaseModel):
    vault_id: uuid.UUID
    password: str | None = Field(default=None, max_length=512)
    auth_key: str | None = Field(default=None, min_length=16, max_length=512)
    device_name: str | None = None
    platform: str | None = None
    client_instance_id: str | None = Field(default=None, max_length=200)
    supports_refresh: bool = False


class LoginResponse(BaseModel):
    token: str
    device_id: uuid.UUID
    refresh_token: str | None = None
    expires_at: datetime | None = None
    crypto_version: int = 1
    kdf_salt: str | None = None
    has_auth_key: bool = False


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=512)
    device_id: uuid.UUID | None = None


class RefreshResponse(BaseModel):
    token: str
    refresh_token: str
    device_id: uuid.UUID
    expires_at: datetime


class LogoutResponse(BaseModel):
    status: str


class UpgradeAuthRequest(BaseModel):
    auth_key: str = Field(min_length=16, max_length=512)


class UpgradeAuthResponse(BaseModel):
    status: str
    has_auth_key: bool = True


class PairingCreateResponse(BaseModel):
    code: str
    vault_id: uuid.UUID
    expires_at: datetime
    crypto_version: int = 1
    kdf_salt: str | None = None


class PairingClaimRequest(BaseModel):
    code: str = Field(min_length=8, max_length=256)
    device_name: str | None = None
    platform: str | None = None
    client_instance_id: str | None = Field(default=None, max_length=200)
    supports_refresh: bool = True


class PairingClaimResponse(BaseModel):
    vault_id: uuid.UUID
    device_id: uuid.UUID
    token: str
    refresh_token: str
    expires_at: datetime
    crypto_version: int = 1
    kdf_salt: str | None = None


class PushChange(BaseModel):
    path_hash: str = Field(min_length=1, max_length=256)
    old_path_hash: str | None = Field(default=None, max_length=256)
    encrypted_path: Base64Bytes
    encrypted_content: Base64Bytes | None = None
    encrypted_dek: Base64Bytes | None = None
    version_vector: dict[str, int] = Field(default_factory=dict)
    operation: Literal["create", "update", "delete", "rename"]
    file_size: int | None = None
    mime_type: str = "text/markdown"


class AcceptedChange(BaseModel):
    note_id: uuid.UUID
    path_hash: str
    operation: str
    version_vector: dict[str, int]


class ConflictChange(BaseModel):
    note_id: uuid.UUID
    path_hash: str
    server_version_vector: dict[str, int]
    client_version_vector: dict[str, int]
    encrypted_path: Base64Bytes
    encrypted_content: Base64Bytes | None
    encrypted_dek: Base64Bytes | None


class PushRequest(BaseModel):
    changes: list[PushChange]


class PushResponse(BaseModel):
    accepted: list[AcceptedChange]
    conflicts: list[ConflictChange]


class RemoteChange(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    note_id: uuid.UUID | None
    path_hash: str | None
    encrypted_path: Base64Bytes | None
    encrypted_content: Base64Bytes | None
    encrypted_dek: Base64Bytes | None
    version_vector: dict[str, int] | None
    operation: str
    modified_at: datetime


class ChangesResponse(BaseModel):
    changes: list[RemoteChange]
    next_cursor: int | None = None
    has_more: bool = False
    checkpoint: datetime
    log_gap: bool = False
    min_available_synced_at: datetime | None = None


class SnapshotNoteItem(BaseModel):
    note_id: uuid.UUID
    path_hash: str
    encrypted_path: Base64Bytes
    encrypted_content: Base64Bytes
    encrypted_dek: Base64Bytes
    version_vector: dict[str, int]
    file_size: int | None = None
    mime_type: str = "text/markdown"
    modified_at: datetime


class SnapshotResponse(BaseModel):
    notes: list[SnapshotNoteItem]
    next_offset: int | None = None
    has_more: bool = False
    checkpoint: datetime


class ResolveRequest(BaseModel):
    note_id: uuid.UUID
    accepted_version_vector: dict[str, int]


class ResolveResponse(BaseModel):
    status: str


class HermesMergeRequest(BaseModel):
    vault_id: uuid.UUID
    note_path: str
    merge_content: str
    source_url: str | None = None
    source_type: str | None = None


class HermesMergeResponse(BaseModel):
    status: str
    queue_id: int


class HermesQueueItem(BaseModel):
    id: int
    target_note_path: str | None
    merge_content: str | None
    source_url: str | None
    source_type: str | None
    status: str
    created_at: datetime


class HermesQueueResponse(BaseModel):
    items: list[HermesQueueItem]


class HermesQueueCompleteResponse(BaseModel):
    status: str


class HealthResponse(BaseModel):
    status: str
    version: str = "0.2.0"


class NoteVersionInfo(BaseModel):
    id: int
    note_id: uuid.UUID
    operation: str
    version_vector: dict[str, int]
    file_size: int | None
    mime_type: str
    created_at: datetime


class NoteVersionsResponse(BaseModel):
    versions: list[NoteVersionInfo]


class NoteVersionPayload(BaseModel):
    id: int
    note_id: uuid.UUID
    operation: str
    path_hash: str
    encrypted_path: Base64Bytes
    encrypted_content: Base64Bytes | None
    encrypted_dek: Base64Bytes | None
    version_vector: dict[str, int]
    file_size: int | None
    mime_type: str
    created_at: datetime


class RestoreVersionResponse(BaseModel):
    status: str
    note_id: uuid.UUID
    version_vector: dict[str, int]


class DeviceInfo(BaseModel):
    id: uuid.UUID
    device_name: str | None
    platform: str | None
    last_seen: datetime | None
    created_at: datetime
    revoked_at: datetime | None
    current: bool = False


class DevicesResponse(BaseModel):
    devices: list[DeviceInfo]


class RevokeDeviceResponse(BaseModel):
    status: str
