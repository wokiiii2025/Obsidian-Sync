import { Notice, TFile, Vault } from "obsidian";
import { SyncApi } from "./api";
import { CryptoService } from "./crypto";
import { CONFLICT_DIR } from "./defaults";
import { bytesToText, textToBytes } from "./encoding";
import { isPathExcluded, isPathSyncEnabled, isPluginDirectoryPath } from "./file-policy";
import { t } from "./i18n";
import { merge3Way } from "./merge";
import { loadBaseCache, loadSyncState, saveBaseCache, saveSyncState, setBaseSnapshot } from "./state";
import { isTokenExpired } from "./token-utils";
import type {
  BaseContentCache,
  ConflictChange,
  PluginSettings,
  PushChange,
  RemoteChange,
  SyncState,
  SyncStatus
} from "./types";

const MAX_SYNC_HISTORY = 20;
const REMOTE_CHANGE_PAGE_SIZE = 50;

interface LocalSyncFile {
  path: string;
  extension: string;
  size: number;
  mtime: number;
  file?: TFile;
}

export class SyncEngine {
  private running = false;
  private readonly downloadedPaths = new Set<string>();
  private readonly forcePushPaths = new Set<string>();

  constructor(
    private readonly vault: Vault,
    private readonly settings: PluginSettings,
    private readonly api: SyncApi,
    private readonly crypto: CryptoService,
    private readonly saveSettings: () => Promise<void>,
    private readonly consumePendingRenames?: () => Map<string, string>
  ) {}

  async run(): Promise<void> {
    if (this.running) {
      return;
    }
    this.settings.lastSyncStats.lastStartedAt = new Date().toISOString();
    this.settings.lastSyncStats.lastError = "";

    // Proactively refresh short-lived access tokens before checking expiration
    await this.api.ensureFreshAccessToken(false);
    if (!this.settings.token || isTokenExpired(this.settings.token)) {
      this.settings.lastSyncStatus = "error";
      this.settings.lastSyncStats.lastError = t(this.settings.language, "error.tokenExpired");
      this.settings.lastSyncStats.lastFinishedAt = new Date().toISOString();
      this.recordSyncHistory("error");
      await this.saveSettings();
      new Notice(t(this.settings.language, "notice.tokenExpired"));
      return;
    }

    if (!this.crypto.isUnlocked()) {
      this.settings.lastSyncStatus = "locked";
      this.settings.lastSyncStats.lastFinishedAt = new Date().toISOString();
      this.recordSyncHistory("locked");
      await this.saveSettings();
      new Notice(t(this.settings.language, "notice.unlockFirst"));
      return;
    }

    this.running = true;
    this.downloadedPaths.clear();
    this.forcePushPaths.clear();
    this.settings.lastSyncStatus = "running";
    this.settings.lastSyncStats.downloaded = 0;
    this.settings.lastSyncStats.uploaded = 0;
    this.settings.lastSyncStats.conflicts = 0;
    this.settings.lastSyncStats.merged = 0;
    await this.saveSettings();

    try {
      await this.cleanupLocalDuplicates();
      let recoveredState = false;
      const state = await loadSyncState(this.vault, (info) => {
        recoveredState = true;
        new Notice(t(this.settings.language, "notice.stateRecovered", { path: info.backupPath }));
      });
      const baseCache = await loadBaseCache(this.vault);
      if (recoveredState) {
        this.settings.lastSync = "";
      }
      this.pruneExcludedStateEntries(state, baseCache);
      const checkpoint = await this.applyRemoteChanges(state, baseCache);
      await this.pushLocalChanges(state, baseCache);
      this.settings.lastSync = checkpoint || new Date().toISOString();
      this.settings.lastSyncStatus = "success";
      this.settings.lastSyncStats.pluginFiles = Object.keys(state.notes).filter(isPluginDirectoryPath).length;
      this.settings.lastSyncStats.trackedNotes = Object.keys(state.notes).length - this.settings.lastSyncStats.pluginFiles;
      this.settings.lastSyncStats.lastFinishedAt = this.settings.lastSync;
      this.recordSyncHistory("success");
      await saveSyncState(this.vault, state);
      await saveBaseCache(this.vault, baseCache);
      await this.saveSettings();
      const merged = this.settings.lastSyncStats.merged ?? 0;
      if (merged > 0) {
        new Notice(t(this.settings.language, "notice.autoMerged", { count: merged }));
      }
      new Notice(
        t(this.settings.language, "notice.syncCompleteStats", {
          uploaded: this.settings.lastSyncStats.uploaded,
          downloaded: this.settings.lastSyncStats.downloaded,
          conflicts: this.settings.lastSyncStats.conflicts,
          pluginFiles: this.settings.lastSyncStats.pluginFiles
        })
      );
    } catch (error) {
      const rawMessage = error instanceof Error ? error.message : String(error);
      const isAuthFailure =
        rawMessage.includes("401") ||
        rawMessage.includes("Invalid bearer token") ||
        rawMessage.includes("Missing sync token") ||
        rawMessage.includes("Device is not active");
      const message = isAuthFailure ? t(this.settings.language, "error.tokenExpired") : rawMessage;
      this.settings.lastSyncStatus = "error";
      this.settings.lastSyncStats.lastError = message;
      this.settings.lastSyncStats.lastFinishedAt = new Date().toISOString();
      this.recordSyncHistory("error");
      await this.saveSettings();
      if (isAuthFailure) {
        new Notice(t(this.settings.language, "notice.tokenExpired"));
      }
      throw new Error(message);
    } finally {
      this.running = false;
    }
  }

  private async applyRemoteChanges(state: SyncState, baseCache: BaseContentCache): Promise<string> {
    let cursor: number | undefined;
    let checkpoint = "";
    let downloaded = 0;
    let gapHandled = false;

    for (;;) {
      const page = await this.api.changes(this.settings.lastSync, {
        limit: REMOTE_CHANGE_PAGE_SIZE,
        cursor,
        checkpoint: checkpoint || undefined
      });
      checkpoint = checkpoint || page.checkpoint;

      if (page.log_gap && !gapHandled) {
        gapHandled = true;
        new Notice(t(this.settings.language, "notice.logGapReconciling"));
        const snapCheckpoint = await this.reconcileWithSnapshot(state, baseCache);
        return snapCheckpoint || checkpoint;
      }

      downloaded += page.changes.length;
      this.settings.lastSyncStats.downloaded = downloaded;
      for (const change of page.changes) {
        if (!change.path_hash) {
          continue;
        }
        if (change.operation === "delete") {
          await this.applyRemoteDelete(change, state, baseCache);
        } else {
          await this.applyRemoteUpsert(change, state, baseCache);
        }
      }
      if (!page.has_more || page.next_cursor === null) {
        return checkpoint;
      }
      cursor = page.next_cursor;
    }
  }

  /**
   * Safe full reconciliation when sync_log was pruned while this device was offline.
   * Never blindly clobbers locally modified files: compares contentHash and attempts 3-way merge.
   */
  private async reconcileWithSnapshot(state: SyncState, baseCache: BaseContentCache): Promise<string> {
    let offset = 0;
    let checkpoint = "";
    const remotePathSet = new Set<string>();
    let downloaded = 0;

    for (;;) {
      const page = await this.api.snapshot(offset, REMOTE_CHANGE_PAGE_SIZE);
      checkpoint = checkpoint || page.checkpoint;
      for (const item of page.notes) {
        const decrypted = await this.crypto.decryptRemoteFile(
          item.path_hash,
          item.encrypted_path,
          item.encrypted_content,
          item.encrypted_dek
        );
        if (this.isExcluded(decrypted.path) || !isPathSyncEnabled(decrypted.path, extensionForPath(decrypted.path), this.settings)) {
          continue;
        }
        remotePathSet.add(decrypted.path);
        const remoteHash = CryptoService.contentHashHex(decrypted.content);
        const localBytes = await this.readLocalBinaryIfExists(decrypted.path);
        if (!localBytes) {
          const mtime = await this.writeRemoteFile(decrypted.path, decrypted.content);
          state.notes[decrypted.path] = {
            pathHash: item.path_hash,
            versionVector: item.version_vector,
            modifiedTime: mtime,
            size: decrypted.content.byteLength,
            contentHash: remoteHash
          };
          if (isMarkdownPath(decrypted.path)) {
            setBaseSnapshot(baseCache, decrypted.path, bytesToText(decrypted.content));
          }
          this.downloadedPaths.add(decrypted.path);
          downloaded += 1;
          continue;
        }

        const localHash = CryptoService.contentHashHex(localBytes);
        if (localHash === remoteHash) {
          const stat = await this.vault.adapter.stat(decrypted.path);
          state.notes[decrypted.path] = {
            pathHash: item.path_hash,
            versionVector: item.version_vector,
            modifiedTime: stat?.mtime ?? Date.now(),
            size: localBytes.byteLength,
            contentHash: localHash
          };
          if (isMarkdownPath(decrypted.path)) {
            setBaseSnapshot(baseCache, decrypted.path, bytesToText(localBytes));
          }
          this.downloadedPaths.add(decrypted.path);
          continue;
        }

        // Different local vs remote content during gap reconciliation -> safe merge or conflict copy
        await this.resolvePullDivergence(decrypted.path, item.path_hash, item.version_vector, localBytes, decrypted.content, state, baseCache);
        downloaded += 1;
      }

      if (!page.has_more || page.next_offset === null) {
        break;
      }
      offset = page.next_offset;
    }

    // Any previously tracked file that is no longer present on server was deleted remotely
    for (const trackedPath of Object.keys(state.notes)) {
      if (remotePathSet.has(trackedPath) || this.isExcluded(trackedPath)) {
        continue;
      }
      const localBytes = await this.readLocalBinaryIfExists(trackedPath);
      if (localBytes) {
        const localHash = CryptoService.contentHashHex(localBytes);
        const trackedHash = state.notes[trackedPath]?.contentHash;
        if (trackedHash && localHash !== trackedHash) {
          // Local file was edited while deleted remotely: preserve local file and let push re-upload it
          delete state.notes[trackedPath];
          continue;
        }
        await this.deleteLocalFile(trackedPath);
      }
      delete state.notes[trackedPath];
      delete baseCache.notes[trackedPath];
    }

    this.settings.lastSyncStats.downloaded = downloaded;
    return checkpoint;
  }

  private async applyRemoteUpsert(change: RemoteChange, state: SyncState, baseCache: BaseContentCache): Promise<void> {
    if (!change.path_hash || !change.encrypted_path || !change.encrypted_content || !change.encrypted_dek || !change.version_vector) {
      return;
    }
    const decrypted = await this.crypto.decryptRemoteFile(
      change.path_hash,
      change.encrypted_path,
      change.encrypted_content,
      change.encrypted_dek
    );
    if (this.isExcluded(decrypted.path) || !isPathSyncEnabled(decrypted.path, extensionForPath(decrypted.path), this.settings)) {
      return;
    }

    const remoteHash = CryptoService.contentHashHex(decrypted.content);
    const tracked = state.notes[decrypted.path];
    const localBytes = await this.readLocalBinaryIfExists(decrypted.path);

    // Check if local file has unsynced edits compared to last synced contentHash
    if (localBytes) {
      const localHash = CryptoService.contentHashHex(localBytes);
      if (localHash === remoteHash) {
        const stat = await this.vault.adapter.stat(decrypted.path);
        state.notes[decrypted.path] = {
          pathHash: change.path_hash,
          versionVector: change.version_vector,
          modifiedTime: stat?.mtime ?? Date.now(),
          size: localBytes.byteLength,
          contentHash: remoteHash
        };
        if (isMarkdownPath(decrypted.path)) {
          setBaseSnapshot(baseCache, decrypted.path, bytesToText(decrypted.content));
        }
        this.downloadedPaths.add(decrypted.path);
        return;
      }
      const hasUnsyncedLocalEdit = Boolean(tracked?.contentHash && tracked.contentHash !== localHash);
      if (hasUnsyncedLocalEdit) {
        await this.resolvePullDivergence(
          decrypted.path,
          change.path_hash,
          change.version_vector,
          localBytes,
          decrypted.content,
          state,
          baseCache
        );
        return;
      }
    }

    const modifiedTime = await this.writeRemoteFile(decrypted.path, decrypted.content);
    state.notes[decrypted.path] = {
      pathHash: change.path_hash,
      versionVector: change.version_vector,
      modifiedTime,
      size: decrypted.content.byteLength,
      contentHash: remoteHash
    };
    if (isMarkdownPath(decrypted.path)) {
      setBaseSnapshot(baseCache, decrypted.path, bytesToText(decrypted.content));
    }
    this.downloadedPaths.add(decrypted.path);
  }

  private async resolvePullDivergence(
    path: string,
    pathHash: string,
    remoteVector: Record<string, number>,
    localBytes: Uint8Array,
    remoteBytes: Uint8Array,
    state: SyncState,
    baseCache: BaseContentCache
  ): Promise<void> {
    const tracked = state.notes[path];
    const mergedVector = mergeVersionVectors(tracked?.versionVector ?? {}, remoteVector);

    if (isMarkdownPath(path) && this.settings.autoMergeMarkdownConflicts) {
      const baseText = baseCache.notes[path];
      if (typeof baseText === "string") {
        const localText = bytesToText(localBytes);
        const remoteText = bytesToText(remoteBytes);
        const merged = merge3Way(baseText, localText, remoteText);
        if (merged.ok) {
          const mergedBytes = textToBytes(merged.merged);
          const mtime = await this.writeRemoteFile(path, mergedBytes);
          state.notes[path] = {
            pathHash,
            versionVector: mergedVector,
            modifiedTime: mtime - 1, // ensure pushLocalChanges uploads merged version
            size: mergedBytes.byteLength,
            contentHash: CryptoService.contentHashHex(remoteBytes) // force upload of merged result
          };
          setBaseSnapshot(baseCache, path, merged.merged);
          this.forcePushPaths.add(path);
          this.settings.lastSyncStats.merged = (this.settings.lastSyncStats.merged ?? 0) + 1;
          return;
        }
      }
    }

    // Overlapping conflict or binary file: keep local file intact and save remote as conflict copy
    await this.createConflictCopy(path, remoteBytes);
    state.notes[path] = {
      pathHash,
      versionVector: mergedVector,
      modifiedTime: tracked?.modifiedTime ?? 0,
      size: localBytes.byteLength,
      contentHash: CryptoService.contentHashHex(remoteBytes)
    };
    this.forcePushPaths.add(path);
    this.settings.lastSyncStats.conflicts += 1;
  }

  private async applyRemoteDelete(change: RemoteChange, state: SyncState, baseCache: BaseContentCache): Promise<void> {
    const path = Object.keys(state.notes).find((candidate) => state.notes[candidate].pathHash === change.path_hash);
    if (!path) {
      return;
    }
    if (this.isExcluded(path)) {
      delete state.notes[path];
      delete baseCache.notes[path];
      return;
    }
    if (!isPathSyncEnabled(path, extensionForPath(path), this.settings)) {
      return;
    }
    await this.deleteLocalFile(path);
    delete state.notes[path];
    delete baseCache.notes[path];
  }

  private async pushLocalChanges(state: SyncState, baseCache: BaseContentCache): Promise<void> {
    const changes: PushChange[] = [];
    const localSnapshotByHash = new Map<string, { path: string; bytes: Uint8Array; vector: Record<string, number> }>();
    const files = await this.listLocalSyncFiles();
    const pendingRenames = this.consumePendingRenames?.() ?? new Map<string, string>();
    const consumedOldPaths = new Set<string>();

    for (const file of files) {
      const renamedFrom = pendingRenames.get(file.path);
      const isRename = Boolean(renamedFrom && state.notes[renamedFrom] && !state.notes[file.path]);
      const tracked = isRename && renamedFrom ? state.notes[renamedFrom] : state.notes[file.path];
      const forced = this.forcePushPaths.has(file.path);

      if (!isRename && !forced) {
        if (this.downloadedPaths.has(file.path)) {
          continue;
        }
        if (tracked && tracked.modifiedTime >= file.mtime && (tracked.size === undefined || tracked.size === file.size)) {
          continue;
        }
      }

      const content = new Uint8Array(
        file.file ? await this.vault.readBinary(file.file) : await this.vault.adapter.readBinary(file.path)
      );
      const contentHash = CryptoService.contentHashHex(content);

      // Content-hash deduplication: avoid redundant uploads when mtime changed without actual content change
      if (!isRename && !forced && tracked?.contentHash && tracked.contentHash === contentHash) {
        tracked.modifiedTime = file.mtime;
        tracked.size = file.size;
        continue;
      }

      const encrypted = await this.crypto.encryptFile(file.path, content);
      const versionVector = { ...(tracked?.versionVector ?? {}) };
      versionVector[this.settings.deviceId] = (versionVector[this.settings.deviceId] ?? 0) + 1;

      const pushItem: PushChange = {
        path_hash: encrypted.pathHash,
        old_path_hash: isRename && tracked ? tracked.pathHash : undefined,
        encrypted_path: encrypted.encryptedPath,
        encrypted_content: encrypted.encryptedContent,
        encrypted_dek: encrypted.encryptedDek,
        version_vector: versionVector,
        operation: isRename ? "rename" : tracked ? "update" : "create",
        file_size: file.size,
        mime_type: mimeTypeForPath(file.path)
      };
      changes.push(pushItem);
      localSnapshotByHash.set(encrypted.pathHash, { path: file.path, bytes: content, vector: versionVector });

      if (isRename && renamedFrom) {
        consumedOldPaths.add(renamedFrom);
        delete state.notes[renamedFrom];
        if (baseCache.notes[renamedFrom]) {
          baseCache.notes[file.path] = baseCache.notes[renamedFrom];
          delete baseCache.notes[renamedFrom];
        }
      }

      state.notes[file.path] = {
        pathHash: encrypted.pathHash,
        versionVector,
        modifiedTime: file.mtime,
        size: file.size,
        contentHash
      };
      if (isMarkdownPath(file.path)) {
        setBaseSnapshot(baseCache, file.path, bytesToText(content));
      }
    }

    for (const path of Object.keys(state.notes)) {
      if (consumedOldPaths.has(path) || this.isExcluded(path)) {
        continue;
      }
      if (!isPathSyncEnabled(path, extensionForPath(path), this.settings)) {
        continue;
      }
      if (this.vault.getAbstractFileByPath(path) || (await this.vault.adapter.exists(path))) {
        continue;
      }
      const tracked = state.notes[path];
      const versionVector = { ...tracked.versionVector };
      versionVector[this.settings.deviceId] = (versionVector[this.settings.deviceId] ?? 0) + 1;
      changes.push({
        path_hash: tracked.pathHash,
        encrypted_path: "",
        version_vector: versionVector,
        operation: "delete"
      });
      delete state.notes[path];
      delete baseCache.notes[path];
    }

    if (changes.length === 0) {
      return;
    }

    const allConflicts: ConflictChange[] = [];
    let uploaded = 0;
    for (let i = 0; i < changes.length; i += 10) {
      const chunk = changes.slice(i, i + 10);
      const response = await this.api.push(chunk);
      uploaded += response.accepted.length;
      allConflicts.push(...response.conflicts);
    }

    let createdConflictCopies = 0;
    const followUpMergedPushes: PushChange[] = [];

    for (const conflict of allConflicts) {
      if (!conflict.encrypted_content || !conflict.encrypted_dek) {
        continue;
      }
      const remote = await this.crypto.decryptRemoteFile(
        conflict.path_hash,
        conflict.encrypted_path,
        conflict.encrypted_content,
        conflict.encrypted_dek
      );
      const localEntry = localSnapshotByHash.get(conflict.path_hash);
      const mergedVector = mergeVersionVectors(conflict.client_version_vector, conflict.server_version_vector);

      if (localEntry && isMarkdownPath(remote.path) && this.settings.autoMergeMarkdownConflicts) {
        const localText = bytesToText(localEntry.bytes);
        const remoteText = bytesToText(remote.content);
        if (localText === remoteText) {
          // Identical content on both devices -> resolve silently with converged version vector
          const tracked = state.notes[remote.path];
          if (tracked) {
            tracked.versionVector = mergedVector;
          }
          continue;
        }
        const baseText = baseCache.notes[remote.path];
        if (typeof baseText === "string") {
          const merged = merge3Way(baseText, localText, remoteText);
          if (merged.ok) {
            const mergedBytes = textToBytes(merged.merged);
            const mtime = await this.writeRemoteFile(remote.path, mergedBytes);
            const nextVector = { ...mergedVector };
            nextVector[this.settings.deviceId] = (nextVector[this.settings.deviceId] ?? 0) + 1;
            const encryptedMerged = await this.crypto.encryptFile(remote.path, mergedBytes);
            followUpMergedPushes.push({
              path_hash: encryptedMerged.pathHash,
              encrypted_path: encryptedMerged.encryptedPath,
              encrypted_content: encryptedMerged.encryptedContent,
              encrypted_dek: encryptedMerged.encryptedDek,
              version_vector: nextVector,
              operation: "update",
              file_size: mergedBytes.byteLength,
              mime_type: mimeTypeForPath(remote.path)
            });
            state.notes[remote.path] = {
              pathHash: encryptedMerged.pathHash,
              versionVector: nextVector,
              modifiedTime: mtime,
              size: mergedBytes.byteLength,
              contentHash: CryptoService.contentHashHex(mergedBytes)
            };
            setBaseSnapshot(baseCache, remote.path, merged.merged);
            this.settings.lastSyncStats.merged = (this.settings.lastSyncStats.merged ?? 0) + 1;
            continue;
          }
        }
      }

      await this.createConflictCopy(remote.path, remote.content);
      createdConflictCopies += 1;
    }

    if (followUpMergedPushes.length > 0) {
      const mergedResp = await this.api.push(followUpMergedPushes);
      uploaded += mergedResp.accepted.length;
    }

    this.settings.lastSyncStats.uploaded = uploaded;
    this.settings.lastSyncStats.conflicts += createdConflictCopies;
    if (createdConflictCopies > 0) {
      new Notice(t(this.settings.language, "notice.conflicts", { count: createdConflictCopies }));
    }
  }

  private async createConflictCopy(originalPath: string, remoteBytes: Uint8Array): Promise<void> {
    const conflictPath = `${CONFLICT_DIR}/${originalPath.replace(/[\\/]/g, "-")}-${Date.now()}`;
    await this.ensureParentFolder(conflictPath);
    await this.vault.createBinary(conflictPath, toExactArrayBuffer(remoteBytes));
    this.settings.conflictRecords = [
      {
        originalPath,
        conflictPath,
        createdAt: new Date().toISOString()
      },
      ...(this.settings.conflictRecords ?? [])
    ].slice(0, 50);
  }

  private async readLocalBinaryIfExists(path: string): Promise<Uint8Array | null> {
    const existing = this.vault.getAbstractFileByPath(path);
    if (existing && "extension" in existing) {
      return new Uint8Array(await this.vault.readBinary(existing as TFile));
    }
    if (await this.vault.adapter.exists(path)) {
      return new Uint8Array(await this.vault.adapter.readBinary(path));
    }
    return null;
  }

  private async deleteLocalFile(path: string): Promise<void> {
    const existing = this.vault.getAbstractFileByPath(path);
    if (existing && "extension" in existing) {
      await this.vault.delete(existing);
    } else if (await this.vault.adapter.exists(path)) {
      await this.vault.adapter.remove(path);
    }
  }

  private async cleanupLocalDuplicates(): Promise<void> {
    try {
      const files = await this.listLocalSyncFiles();
      const bySize = new Map<number, LocalSyncFile[]>();
      for (const file of files) {
        if (file.extension.toLowerCase() === "md" || this.isExcluded(file.path)) {
          continue;
        }
        if (!bySize.has(file.size)) {
          bySize.set(file.size, []);
        }
        bySize.get(file.size)!.push(file);
      }
      let removed = 0;
      for (const sizeFiles of bySize.values()) {
        if (sizeFiles.length < 2) {
          continue;
        }
        sizeFiles.sort((a, b) => a.path.length - b.path.length);
        const seen = new Set<string>();
        for (const file of sizeFiles) {
          const content = new Uint8Array(
            file.file ? await this.vault.readBinary(file.file) : await this.vault.adapter.readBinary(file.path)
          );
          const hash = CryptoService.contentHashHex(content);
          if (seen.has(hash)) {
            removed++;
            try {
              if (file.file) {
                await this.vault.trash(file.file, true);
              } else {
                await this.vault.adapter.remove(file.path);
              }
            } catch {
              // Ignore single-file delete error
            }
          } else {
            seen.add(hash);
          }
        }
      }
      if (removed > 0) {
        new Notice(`已自动清理 ${removed} 个重复附件`);
      }
    } catch {
      // Never block sync on duplicate cleanup
    }
  }

  private isExcluded(path: string): boolean {
    return isPathExcluded(path, this.settings.exclusions);
  }

  private pruneExcludedStateEntries(state: SyncState, baseCache: BaseContentCache): void {
    for (const path of Object.keys(state.notes)) {
      if (this.isExcluded(path)) {
        delete state.notes[path];
        delete baseCache.notes[path];
      }
    }
  }

  private async ensureParentFolder(path: string): Promise<void> {
    const parts = path.split("/");
    parts.pop();
    let current = "";
    for (const part of parts) {
      current = current ? `${current}/${part}` : part;
      if (this.isDotObsidianPath(current) || current === ".obsidian") {
        if (!(await this.vault.adapter.exists(current))) {
          await this.vault.adapter.mkdir(current);
        }
      } else if (!this.vault.getAbstractFileByPath(current) && !(await this.vault.adapter.exists(current))) {
        await this.vault.createFolder(current);
      }
    }
  }

  private async writeRemoteFile(path: string, content: Uint8Array): Promise<number> {
    await this.ensureParentFolder(path);
    const buffer = toExactArrayBuffer(content);
    const existing = this.vault.getAbstractFileByPath(path);
    if (existing && "extension" in existing) {
      await this.vault.modifyBinary(existing as TFile, buffer);
      const stat = await this.vault.adapter.stat(path);
      return stat?.mtime ?? (existing as TFile).stat.mtime;
    }
    if (this.isDotObsidianPath(path) || (await this.vault.adapter.exists(path))) {
      await this.vault.adapter.writeBinary(path, buffer);
      const stat = await this.vault.adapter.stat(path);
      return stat?.mtime ?? Date.now();
    }
    const created = await this.vault.createBinary(path, buffer);
    return created.stat.mtime;
  }

  private async listLocalSyncFiles(): Promise<LocalSyncFile[]> {
    const files = new Map<string, LocalSyncFile>();
    for (const file of this.vault.getFiles()) {
      if (!this.isExcluded(file.path) && isPathSyncEnabled(file.path, file.extension, this.settings)) {
        files.set(file.path, {
          path: file.path,
          extension: file.extension,
          size: file.stat.size,
          mtime: file.stat.mtime,
          file
        });
      }
    }
    for (const path of await this.listAdapterFiles(".obsidian")) {
      if (files.has(path) || this.isExcluded(path) || !isPathSyncEnabled(path, extensionForPath(path), this.settings)) {
        continue;
      }
      const stat = await this.vault.adapter.stat(path);
      files.set(path, {
        path,
        extension: extensionForPath(path),
        size: stat?.size ?? 0,
        mtime: stat?.mtime ?? 0
      });
    }
    return [...files.values()];
  }

  private async listAdapterFiles(folder: string): Promise<string[]> {
    if (!(await this.vault.adapter.exists(folder))) {
      return [];
    }
    const listed = await this.vault.adapter.list(folder);
    const nested = await Promise.all(listed.folders.map((child) => this.listAdapterFiles(child)));
    return [...listed.files, ...nested.flat()];
  }

  private isDotObsidianPath(path: string): boolean {
    return path === ".obsidian" || path.startsWith(".obsidian/");
  }

  private recordSyncHistory(status: SyncStatus): void {
    const entry = {
      ...this.settings.lastSyncStats,
      status
    };
    this.settings.syncHistory = [entry, ...(this.settings.syncHistory ?? [])].slice(0, MAX_SYNC_HISTORY);
  }
}

function isMarkdownPath(path: string): boolean {
  return path.toLowerCase().endsWith(".md");
}

function mergeVersionVectors(a: Record<string, number>, b: Record<string, number>): Record<string, number> {
  const merged: Record<string, number> = { ...a };
  for (const [k, v] of Object.entries(b)) {
    merged[k] = Math.max(merged[k] ?? 0, v);
  }
  return merged;
}

function extensionForPath(path: string): string {
  const filename = path.split("/").pop() ?? path;
  const dot = filename.lastIndexOf(".");
  return dot >= 0 ? filename.slice(dot + 1) : "";
}

function mimeTypeForPath(path: string): string {
  const extension = path.split(".").pop()?.toLowerCase() ?? "";
  const types: Record<string, string> = {
    md: "text/markdown",
    txt: "text/plain",
    json: "application/json",
    pdf: "application/pdf",
    png: "image/png",
    jpg: "image/jpeg",
    jpeg: "image/jpeg",
    gif: "image/gif",
    webp: "image/webp",
    svg: "image/svg+xml",
    mp3: "audio/mpeg",
    wav: "audio/wav",
    mp4: "video/mp4",
    mov: "video/quicktime"
  };
  return types[extension] ?? "application/octet-stream";
}

function toExactArrayBuffer(bytes: Uint8Array): ArrayBuffer {
  if (bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength) {
    return bytes.buffer as ArrayBuffer;
  }
  return bytes.slice().buffer as ArrayBuffer;
}
