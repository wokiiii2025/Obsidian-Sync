export interface RealtimeClientOptions {
  getServerUrl: () => string;
  getAccessToken: () => Promise<string | null>;
  onSyncAvailable: (cursor: number | null) => void;
  onStatusChange?: (connected: boolean) => void;
}

export class RealtimeSyncClient {
  private ws: WebSocket | null = null;
  private running = false;
  private reconnectTimer: number | null = null;
  private heartbeatTimer: number | null = null;
  private debounceTimer: number | null = null;
  private attempt = 0;
  private connected = false;

  constructor(private readonly options: RealtimeClientOptions) {}

  isConnected(): boolean {
    return this.connected;
  }

  start(): void {
    if (this.running) {
      return;
    }
    this.running = true;
    this.attempt = 0;
    void this.connect();
  }

  stop(): void {
    this.running = false;
    this.clearTimers();
    if (this.ws) {
      try {
        this.ws.close(1000, "Plugin stopped");
      } catch {
        // Ignore close errors
      }
      this.ws = null;
    }
    this.setConnected(false);
  }

  restart(): void {
    this.stop();
    this.start();
  }

  private async connect(): Promise<void> {
    if (!this.running || typeof WebSocket === "undefined") {
      return;
    }
    const baseUrl = this.options.getServerUrl().trim().replace(/\/$/, "");
    if (!baseUrl) {
      return;
    }
    let token: string | null = null;
    try {
      token = await this.options.getAccessToken();
    } catch {
      token = null;
    }
    if (!token || !this.running) {
      this.scheduleReconnect();
      return;
    }

    const wsUrl = baseUrl.replace(/^http:\/\//i, "ws://").replace(/^https:\/\//i, "wss://") + "/api/v1/sync/ws";
    let socket: WebSocket;
    try {
      socket = new WebSocket(wsUrl);
    } catch {
      this.scheduleReconnect();
      return;
    }
    this.ws = socket;

    socket.onopen = () => {
      if (!this.running || this.ws !== socket) {
        socket.close();
        return;
      }
      // Authenticate via JSON frame so token never appears in URL / proxy access logs
      socket.send(JSON.stringify({ type: "auth", token }));
    };

    socket.onmessage = (event) => {
      if (typeof event.data !== "string") {
        return;
      }
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(event.data) as Record<string, unknown>;
      } catch {
        return;
      }
      const msgType = msg.type;
      if (msgType === "authenticated") {
        this.attempt = 0;
        this.setConnected(true);
        this.startHeartbeat();
      } else if (msgType === "ping") {
        if (socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: "pong" }));
        }
      } else if (msgType === "sync_available") {
        const cursor = typeof msg.cursor === "number" ? msg.cursor : null;
        this.triggerDebouncedSync(cursor);
      }
    };

    socket.onclose = () => {
      if (this.ws === socket) {
        this.ws = null;
      }
      this.stopHeartbeat();
      this.setConnected(false);
      if (this.running) {
        this.scheduleReconnect();
      }
    };

    socket.onerror = () => {
      // onclose handles backoff reconnect cleanly
    };
  }

  private triggerDebouncedSync(cursor: number | null): void {
    if (this.debounceTimer !== null) {
      window.clearTimeout(this.debounceTimer);
    }
    this.debounceTimer = window.setTimeout(() => {
      this.debounceTimer = null;
      this.options.onSyncAvailable(cursor);
    }, 250);
  }

  private startHeartbeat(): void {
    this.stopHeartbeat();
    this.heartbeatTimer = window.setInterval(() => {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        try {
          this.ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          // Will trigger close/reconnect
        }
      }
    }, 35_000);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (!this.running || this.reconnectTimer !== null) {
      return;
    }
    const baseDelay = Math.min(60_000, 2_000 * Math.pow(2, Math.min(this.attempt, 5)));
    const jitter = Math.floor(Math.random() * 1000);
    this.attempt += 1;
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      void this.connect();
    }, baseDelay + jitter);
  }

  private clearTimers(): void {
    this.stopHeartbeat();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.debounceTimer !== null) {
      window.clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
  }

  private setConnected(value: boolean): void {
    if (this.connected !== value) {
      this.connected = value;
      this.options.onStatusChange?.(value);
    }
  }
}
