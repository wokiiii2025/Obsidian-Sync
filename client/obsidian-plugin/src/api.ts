import { requestUrl, type RequestUrlParam } from "obsidian";
import { shouldRefreshToken } from "./token-utils";
import type {
  AuthParamsResponse,
  AuthSessionResponse,
  ChangesPage,
  DeviceInfo,
  HermesQueueItem,
  NoteVersionInfo,
  NoteVersionPayload,
  PairingClaimResponse,
  PairingCreateResponse,
  PushChange,
  PushResponse,
  RefreshResponse,
  SnapshotPage
} from "./types";

interface ChangePageOptions {
  limit?: number;
  cursor?: number;
  checkpoint?: string;
}

export interface SyncApiOptions {
  getServerUrls: () => string[];
  getToken: () => string;
  getRefreshToken?: () => string;
  getDeviceId?: () => string;
  onTokensRefreshed?: (tokens: { token: string; refreshToken: string; deviceId: string }) => Promise<void>;
}

export class SyncApi {
  private activeServerIndex = 0;
  private refreshPromise: Promise<string | null> | null = null;

  constructor(private readonly options: SyncApiOptions) {}

  activeServerUrl(): string {
    const urls = this.serverUrls();
    if (urls.length === 0) {
      return "";
    }
    const idx = Math.min(this.activeServerIndex, urls.length - 1);
    return urls[idx];
  }

  private serverUrls(): string[] {
    const raw = this.options.getServerUrls();
    const unique: string[] = [];
    for (const item of raw) {
      const cleaned = item.trim().replace(/\/$/, "");
      if (cleaned && !unique.includes(cleaned)) {
        unique.push(cleaned);
      }
    }
    return unique;
  }

  async ensureFreshAccessToken(force = false): Promise<string | null> {
    const currentToken = this.options.getToken();
    const refreshToken = this.options.getRefreshToken?.() ?? "";
    if (!force && currentToken && !shouldRefreshToken(currentToken)) {
      return currentToken;
    }
    if (!refreshToken) {
      return currentToken || null;
    }
    if (this.refreshPromise) {
      return this.refreshPromise;
    }
    this.refreshPromise = this.performTokenRefresh(refreshToken).finally(() => {
      this.refreshPromise = null;
    });
    return this.refreshPromise;
  }

  private async performTokenRefresh(refreshToken: string): Promise<string | null> {
    try {
      const deviceId = this.options.getDeviceId?.() || undefined;
      const refreshed = await this.rawRequest<RefreshResponse>("/api/v1/auth/refresh", {
        method: "POST",
        body: JSON.stringify({ refresh_token: refreshToken, device_id: deviceId }),
        auth: false
      });
      await this.options.onTokensRefreshed?.({
        token: refreshed.token,
        refreshToken: refreshed.refresh_token,
        deviceId: refreshed.device_id
      });
      return refreshed.token;
    } catch {
      return null;
    }
  }

  async authParams(vaultId: string): Promise<AuthParamsResponse> {
    const params = new URLSearchParams({ vault_id: vaultId });
    return this.rawRequest<AuthParamsResponse>(`/api/v1/auth/params?${params.toString()}`, {
      method: "GET",
      auth: false
    });
  }

  async register(
    vaultName: string,
    payload: {
      password?: string;
      authKey?: string;
      kdfSalt?: string;
      cryptoVersion?: number;
      inviteCode?: string;
      deviceName: string;
      platform: string;
      clientInstanceId: string;
    }
  ): Promise<AuthSessionResponse & { vault_id: string }> {
    const headers: Record<string, string> = {};
    if (payload.inviteCode) {
      headers["X-Register-Invite"] = payload.inviteCode;
    }
    return this.rawRequest("/api/v1/auth/register", {
      method: "POST",
      headers,
      body: JSON.stringify({
        vault_name: vaultName,
        password: payload.password,
        auth_key: payload.authKey,
        kdf_salt: payload.kdfSalt,
        crypto_version: payload.cryptoVersion ?? 2,
        device_name: payload.deviceName,
        platform: payload.platform,
        client_instance_id: payload.clientInstanceId,
        supports_refresh: true
      }),
      auth: false
    });
  }

  async login(
    vaultId: string,
    payload: {
      password?: string;
      authKey?: string;
      deviceName: string;
      platform: string;
      clientInstanceId: string;
    }
  ): Promise<AuthSessionResponse> {
    return this.rawRequest("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({
        vault_id: vaultId,
        password: payload.password,
        auth_key: payload.authKey,
        device_name: payload.deviceName,
        platform: payload.platform,
        client_instance_id: payload.clientInstanceId,
        supports_refresh: true
      }),
      auth: false
    });
  }

  async upgradeAuthVerifier(authKey: string): Promise<void> {
    await this.request("/api/v1/auth/upgrade-auth", {
      method: "POST",
      body: JSON.stringify({ auth_key: authKey })
    });
  }

  async logout(): Promise<void> {
    await this.request("/api/v1/auth/logout", { method: "POST" });
  }

  async createPairing(): Promise<PairingCreateResponse> {
    return this.request<PairingCreateResponse>("/api/v1/auth/pairing", { method: "POST" });
  }

  async claimPairing(
    code: string,
    deviceName: string,
    platform: string,
    clientInstanceId: string
  ): Promise<PairingClaimResponse> {
    return this.rawRequest<PairingClaimResponse>("/api/v1/auth/pairing/claim", {
      method: "POST",
      body: JSON.stringify({
        code,
        device_name: deviceName,
        platform,
        client_instance_id: clientInstanceId,
        supports_refresh: true
      }),
      auth: false
    });
  }

  async changes(since: string, options: ChangePageOptions = {}): Promise<ChangesPage> {
    const params = new URLSearchParams({ limit: String(options.limit ?? 100) });
    if (since) {
      params.set("since", since);
    }
    if (typeof options.cursor === "number") {
      params.set("cursor", String(options.cursor));
    }
    if (options.checkpoint) {
      params.set("until", options.checkpoint);
    }
    return this.request<ChangesPage>(`/api/v1/sync/changes?${params.toString()}`, { method: "GET" });
  }

  async snapshot(offset = 0, limit = 50): Promise<SnapshotPage> {
    const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
    return this.request<SnapshotPage>(`/api/v1/sync/snapshot?${params.toString()}`, { method: "GET" });
  }

  async push(changes: PushChange[]): Promise<PushResponse> {
    return this.request("/api/v1/sync/push", {
      method: "POST",
      body: JSON.stringify({ changes })
    });
  }

  async history(pathHash: string): Promise<NoteVersionInfo[]> {
    const params = new URLSearchParams({ path_hash: pathHash });
    const response = await this.request<{ versions: NoteVersionInfo[] }>(`/api/v1/sync/history?${params.toString()}`);
    return response.versions;
  }

  async historyPayload(versionId: number): Promise<NoteVersionPayload> {
    return this.request(`/api/v1/sync/history/${versionId}`);
  }

  async restoreVersion(versionId: number): Promise<void> {
    await this.request(`/api/v1/sync/history/${versionId}/restore`, { method: "POST" });
  }

  async devices(): Promise<DeviceInfo[]> {
    const response = await this.request<{ devices: DeviceInfo[] }>("/api/v1/devices");
    return response.devices;
  }

  async revokeDevice(deviceId: string): Promise<void> {
    await this.request(`/api/v1/devices/${deviceId}`, { method: "DELETE" });
  }

  async hermesQueue(): Promise<HermesQueueItem[]> {
    const params = new URLSearchParams({ status: "pending", limit: "20" });
    const response = await this.request<{ items: HermesQueueItem[] }>(`/api/v1/hermes/queue?${params.toString()}`);
    return response.items;
  }

  async completeHermesQueueItem(itemId: number): Promise<void> {
    await this.request(`/api/v1/hermes/queue/${itemId}/complete`, { method: "POST" });
  }

  async request<T>(path: string, init: RequestInit & { auth?: boolean } = {}): Promise<T> {
    if (init.auth !== false) {
      await this.ensureFreshAccessToken(false);
    }
    try {
      return await this.rawRequest<T>(path, init);
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      if (init.auth !== false && msg.startsWith("Sync API 401:") && (this.options.getRefreshToken?.() ?? "")) {
        const refreshed = await this.ensureFreshAccessToken(true);
        if (refreshed) {
          return this.rawRequest<T>(path, init);
        }
      }
      throw error;
    }
  }

  private async rawRequest<T>(path: string, init: RequestInit & { auth?: boolean } = {}): Promise<T> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    new Headers(init.headers).forEach((value, key) => {
      headers[key] = value;
    });
    if (init.auth !== false) {
      const token = this.options.getToken();
      if (!token) {
        throw new Error("Missing sync token");
      }
      headers.Authorization = `Bearer ${token}`;
    }

    const urls = this.serverUrls();
    if (urls.length === 0) {
      throw new Error("Missing server URL");
    }

    let lastError: unknown = null;
    // Try active server first, then fail over to any configured backup server URLs on network/5xx errors
    for (let serverOffset = 0; serverOffset < urls.length; serverOffset += 1) {
      const serverIdx = (this.activeServerIndex + serverOffset) % urls.length;
      const baseUrl = urls[serverIdx];
      const maxAttempts = serverOffset === 0 ? 3 : 2;
      for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
        try {
          const response = await requestUrl({
            url: `${baseUrl}${path}`,
            method: init.method ?? "GET",
            body: typeof init.body === "string" ? init.body : undefined,
            headers,
            timeout: 90000,
            throw: false
          } as RequestUrlParam & { timeout: number });
          if (response.status >= 500 && response.status < 600) {
            throw new Error(`Sync Server ${response.status}: ${response.text.slice(0, 200)}`);
          }
          if (response.status < 200 || response.status >= 300) {
            throw new Error(`Sync API ${response.status}: ${response.text}`);
          }
          this.activeServerIndex = serverIdx;
          return response.json as T;
        } catch (error) {
          lastError = error;
          const message = error instanceof Error ? error.message : String(error);
          // 4xx client errors should not retry or failover
          if (message.startsWith("Sync API ")) {
            throw error;
          }
          if (attempt < maxAttempts - 1) {
            await new Promise((resolve) => setTimeout(resolve, 1200 * Math.pow(2, attempt)));
            continue;
          }
        }
      }
    }
    throw lastError;
  }
}
