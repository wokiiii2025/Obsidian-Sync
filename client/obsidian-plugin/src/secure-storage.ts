import type { App } from "obsidian";

type SafeStorage = {
  isEncryptionAvailable(): boolean;
  encryptString(value: string): Uint8Array;
  decryptString(value: Uint8Array): string;
};

type ElectronModule = {
  safeStorage?: SafeStorage;
  remote?: {
    safeStorage?: SafeStorage;
  };
};

type ObsidianSecretStorage = {
  getSecret(id: string): string | null;
  setSecret(id: string, value: string): void;
  deleteSecret?(id: string): void;
};

type AppWithSecretStorage = App & {
  secretStorage?: ObsidianSecretStorage;
};

type ModuleLoader = (id: string) => unknown;

type WindowWithRequire = Window & {
  require?: ModuleLoader;
};

let boundApp: AppWithSecretStorage | null = null;

export function bindSecureStorageApp(app: App | null): void {
  boundApp = app as AppWithSecretStorage | null;
}

function obsidianSecretStorage(): ObsidianSecretStorage | null {
  const store = boundApp?.secretStorage;
  if (store && typeof store.getSecret === "function" && typeof store.setSecret === "function") {
    return store;
  }
  return null;
}

function moduleLoaders(): ModuleLoader[] {
  const loaders: ModuleLoader[] = [];
  if (typeof require === "function") {
    loaders.push(require);
  }
  const windowRequire = typeof window !== "undefined" ? (window as WindowWithRequire).require : undefined;
  if (typeof windowRequire === "function" && windowRequire !== require) {
    loaders.push(windowRequire);
  }
  return loaders;
}

function usableSafeStorage(storage: SafeStorage | undefined): SafeStorage | null {
  return storage?.isEncryptionAvailable() ? storage : null;
}

function safeStorageFromElectron(electron: ElectronModule): SafeStorage | null {
  return usableSafeStorage(electron.safeStorage) ?? usableSafeStorage(electron.remote?.safeStorage);
}

function safeStorage(): SafeStorage | null {
  for (const load of moduleLoaders()) {
    for (const moduleName of ["electron", "@electron/remote"]) {
      try {
        const storage = safeStorageFromElectron(load(moduleName) as ElectronModule);
        if (storage) {
          return storage;
        }
      } catch {
        // Try the next loader/module shape; Obsidian differs across desktop builds.
      }
    }
  }
  try {
    const electron = (globalThis as { electron?: ElectronModule }).electron;
    return electron ? safeStorageFromElectron(electron) : null;
  } catch {
    return null;
  }
}

export function canUseSecureStorage(): boolean {
  return obsidianSecretStorage() !== null || safeStorage() !== null;
}

export function protectText(value: string): string | null {
  const storage = safeStorage();
  if (!storage) {
    return null;
  }
  return Buffer.from(storage.encryptString(value)).toString("base64");
}

export function unprotectText(value: string): string | null {
  const storage = safeStorage();
  if (!storage) {
    return null;
  }
  try {
    return storage.decryptString(Buffer.from(value, "base64"));
  } catch {
    return null;
  }
}

/**
 * Cross-platform named secret helpers:
 * - Primary: Obsidian native SecretStorage (works on Desktop + iOS + Android)
 * - Fallback: Electron safeStorage encrypted string stored in plugin settings
 */
export function storeNamedSecret(secretId: string, value: string): { storedInNative: boolean; protectedFallback: string } {
  const native = obsidianSecretStorage();
  if (native) {
    try {
      native.setSecret(secretId, value);
      return { storedInNative: true, protectedFallback: "" };
    } catch {
      // Fall through to Electron safeStorage
    }
  }
  const encrypted = protectText(value);
  return { storedInNative: false, protectedFallback: encrypted ?? "" };
}

export function loadNamedSecret(secretId: string, protectedFallback?: string): string | null {
  const native = obsidianSecretStorage();
  if (native) {
    try {
      const value = native.getSecret(secretId);
      if (value) {
        return value;
      }
    } catch {
      // Fall through to Electron safeStorage fallback
    }
  }
  if (protectedFallback) {
    return unprotectText(protectedFallback);
  }
  return null;
}

export function clearNamedSecret(secretId: string): void {
  const native = obsidianSecretStorage();
  if (native) {
    try {
      if (typeof native.deleteSecret === "function") {
        native.deleteSecret(secretId);
      } else {
        native.setSecret(secretId, "");
      }
    } catch {
      // Ignore clear errors
    }
  }
}
