export type SyncMode = "manual" | "periodic";
export type Language = "en" | "zh";
export type SyncStatus = "idle" | "running" | "success" | "error" | "locked";
export type AttachmentOrganizationMode = "flat" | "type" | "date" | "type-date";

export interface SyncStats {
  trackedNotes: number;
  downloaded: number;
  uploaded: number;
  conflicts: number;
  merged?: number;
  pluginFiles: number;
  lastStartedAt: string;
  lastFinishedAt: string;
  lastError: string;
}

export interface SyncHistoryEntry extends SyncStats {
  status: SyncStatus;
}

export interface ConflictRecord {
  originalPath: string;
  conflictPath: string;
  createdAt: string;
}

export interface PluginSettings {
  language: Language;
  serverUrl: string;
  backupServerUrls: string;
  vaultId: string;
  deviceId: string;
  clientInstanceId: string;
  clientInstancePlatform: string;
  token: string;
  refreshToken: string;
  protectedRefreshToken: string;
  cryptoVersion: number;
  kdfSalt: string;
  hasAuthKey: boolean;
  realtimeSyncEnabled: boolean;
  autoMergeMarkdownConflicts: boolean;
  rememberUnlockKey: boolean;
  savedUnlockKey: string;
  syncMode: SyncMode;
  syncIntervalSeconds: number;
  autoSyncOnChange: boolean;
  autoSyncDebounceSeconds: number;
  hermesAgentEnabled: boolean;
  hermesAgentIntervalSeconds: number;
  hermesAgentInboxPath: string;
  hermesAgentCreateFolder: string;
  hermesAgentRoutingRules: string;
  hermesAgentAppendScoreThreshold: number;
  updateCheckEnabled: boolean;
  updateRepository: string;
  updateBranch: string;
  lastUpdateCheckAt: string;
  availableVersion: string;
  syncMarkdown: boolean;
  syncJson: boolean;
  syncImages: boolean;
  syncDocuments: boolean;
  syncAudio: boolean;
  syncVideo: boolean;
  syncArchives: boolean;
  syncOtherFiles: boolean;
  syncObsidianConfig: boolean;
  syncPluginDirectories: boolean;
  excludedPluginDirectories: string;
  manageAttachments: boolean;
  attachmentFolder: string;
  attachmentOrganizationMode: AttachmentOrganizationMode;
  attachmentDateFormat: string;
  attachmentTypeMappings: string;
  attachmentMigrationPrompted: boolean;
  lastAttachmentMigrationAt: string;
  lastOrphanScanAt: string;
  lastAttachmentCleanupAt: string;
  orphanAttachments: string[];
  conflictMode: "auto" | "manual";
  exclusions: string;
  lastSync: string;
  lastSyncStatus: SyncStatus;
  lastSyncStats: SyncStats;
  syncHistory: SyncHistoryEntry[];
  conflictRecords: ConflictRecord[];
}

export interface SyncStateEntry {
  pathHash: string;
  versionVector: Record<string, number>;
  modifiedTime: number;
  size?: number;
  contentHash?: string;
  deleted?: boolean;
}

export interface SyncState {
  notes: Record<string, SyncStateEntry>;
}

export interface BaseContentCache {
  notes: Record<string, string>;
}

export interface AuthParamsResponse {
  crypto_version: number;
  kdf_salt: string;
  has_auth_key: boolean;
}

export interface AuthSessionResponse {
  vault_id?: string;
  device_id: string;
  token: string;
  refresh_token?: string | null;
  expires_at?: string | null;
  crypto_version?: number;
  kdf_salt?: string | null;
  has_auth_key?: boolean;
}

export interface RefreshResponse {
  token: string;
  refresh_token: string;
  device_id: string;
  expires_at: string;
}

export interface PairingCreateResponse {
  code: string;
  vault_id: string;
  expires_at: string;
  crypto_version: number;
  kdf_salt: string | null;
}

export interface PairingClaimResponse {
  vault_id: string;
  device_id: string;
  token: string;
  refresh_token: string;
  expires_at: string;
  crypto_version: number;
  kdf_salt: string | null;
}

export interface PushChange {
  path_hash: string;
  old_path_hash?: string;
  encrypted_path: string;
  encrypted_content?: string;
  encrypted_dek?: string;
  version_vector: Record<string, number>;
  operation: "create" | "update" | "delete" | "rename";
  file_size?: number;
  mime_type?: string;
}

export interface RemoteChange {
  note_id: string | null;
  path_hash: string | null;
  encrypted_path: string | null;
  encrypted_content: string | null;
  encrypted_dek: string | null;
  version_vector: Record<string, number> | null;
  operation: "create" | "update" | "delete" | "rename";
  modified_at: string;
}

export interface ChangesPage {
  changes: RemoteChange[];
  next_cursor: number | null;
  has_more: boolean;
  checkpoint: string;
  log_gap?: boolean;
  min_available_synced_at?: string | null;
}

export interface SnapshotNoteItem {
  note_id: string;
  path_hash: string;
  encrypted_path: string;
  encrypted_content: string;
  encrypted_dek: string;
  version_vector: Record<string, number>;
  file_size: number | null;
  mime_type: string;
  modified_at: string;
}

export interface SnapshotPage {
  notes: SnapshotNoteItem[];
  next_offset: number | null;
  has_more: boolean;
  checkpoint: string;
}

export interface ConflictChange {
  note_id: string;
  path_hash: string;
  server_version_vector: Record<string, number>;
  client_version_vector: Record<string, number>;
  encrypted_path: string;
  encrypted_content: string | null;
  encrypted_dek: string | null;
}

export interface PushResponse {
  accepted: Array<{
    note_id: string;
    path_hash: string;
    operation: string;
    version_vector: Record<string, number>;
  }>;
  conflicts: ConflictChange[];
}

export interface NoteVersionInfo {
  id: number;
  note_id: string;
  operation: string;
  version_vector: Record<string, number>;
  file_size: number | null;
  mime_type: string;
  created_at: string;
}

export interface NoteVersionPayload extends NoteVersionInfo {
  path_hash: string;
  encrypted_path: string;
  encrypted_content: string | null;
  encrypted_dek: string | null;
}

export interface DeviceInfo {
  id: string;
  device_name: string | null;
  platform: string | null;
  last_seen: string | null;
  created_at: string;
  revoked_at: string | null;
  current: boolean;
}

export interface HermesQueueItem {
  id: number;
  target_note_path: string | null;
  merge_content: string | null;
  source_url: string | null;
  source_type: string | null;
  status: string;
  created_at: string;
}
