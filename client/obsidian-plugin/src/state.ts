import type { Vault } from "obsidian";
import { BASE_CACHE_FILE, DEFAULT_STATE, STATE_FILE } from "./defaults";
import type { BaseContentCache, SyncState } from "./types";

const MAX_BASE_ENTRY_CHARS = 262_144; // 256 KB per Markdown note base snapshot
const MAX_BASE_ENTRIES = 1000;

export interface SyncStateRecoveryInfo {
  reason: "empty" | "parse-error";
  backupPath: string;
}

type SyncStateRecoveryHandler = (info: SyncStateRecoveryInfo) => void;

export async function loadSyncState(vault: Vault, onRecover?: SyncStateRecoveryHandler): Promise<SyncState> {
  if (!(await vault.adapter.exists(STATE_FILE))) {
    return structuredClone(DEFAULT_STATE);
  }
  const raw = await vault.adapter.read(STATE_FILE);
  if (!raw.trim()) {
    return recoverSyncState(vault, raw, "empty", onRecover);
  }
  try {
    return JSON.parse(raw) as SyncState;
  } catch {
    return recoverSyncState(vault, raw, "parse-error", onRecover);
  }
}

export async function saveSyncState(vault: Vault, state: SyncState): Promise<void> {
  const content = JSON.stringify(state, null, 2);
  if (!(await vault.adapter.exists(".obsidian"))) {
    await vault.adapter.mkdir(".obsidian");
  }
  await vault.adapter.write(STATE_FILE, content);
}

export async function loadBaseCache(vault: Vault): Promise<BaseContentCache> {
  if (!(await vault.adapter.exists(BASE_CACHE_FILE))) {
    return { notes: {} };
  }
  try {
    const raw = await vault.adapter.read(BASE_CACHE_FILE);
    const parsed = JSON.parse(raw) as Partial<BaseContentCache>;
    if (parsed && parsed.notes && typeof parsed.notes === "object") {
      return { notes: parsed.notes };
    }
  } catch {
    // Non-critical cache; rebuild lazily on subsequent syncs
  }
  return { notes: {} };
}

export async function saveBaseCache(vault: Vault, cache: BaseContentCache): Promise<void> {
  const keys = Object.keys(cache.notes);
  if (keys.length > MAX_BASE_ENTRIES) {
    for (const key of keys.slice(0, keys.length - MAX_BASE_ENTRIES)) {
      delete cache.notes[key];
    }
  }
  if (!(await vault.adapter.exists(".obsidian"))) {
    await vault.adapter.mkdir(".obsidian");
  }
  await vault.adapter.write(BASE_CACHE_FILE, JSON.stringify(cache));
}

export function setBaseSnapshot(cache: BaseContentCache, path: string, markdownText: string): void {
  if (!path.toLowerCase().endsWith(".md") || markdownText.length > MAX_BASE_ENTRY_CHARS) {
    delete cache.notes[path];
    return;
  }
  cache.notes[path] = markdownText;
}

async function recoverSyncState(
  vault: Vault,
  raw: string,
  reason: SyncStateRecoveryInfo["reason"],
  onRecover?: SyncStateRecoveryHandler
): Promise<SyncState> {
  const state = structuredClone(DEFAULT_STATE);
  const backupPath = `${STATE_FILE}.corrupt-${Date.now()}.bak`;
  await vault.adapter.write(backupPath, raw);
  await saveSyncState(vault, state);
  onRecover?.({ reason, backupPath });
  return state;
}
