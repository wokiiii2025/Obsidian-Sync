export interface JwtPayload {
  sub?: string;
  device_id?: string;
  typ?: string;
  exp?: number;
  [key: string]: unknown;
}

export interface TokenExpiryInfo {
  expired: boolean;
  expiresSoon: boolean;
  expiresAt: Date | null;
}

const REFRESH_LEAD_TIME_MS = 10 * 60 * 1000; // Refresh proactively 10 min before expiry

export function parseJwtPayload(token: string): JwtPayload | null {
  if (!token || typeof token !== "string") {
    return null;
  }
  const parts = token.split(".");
  if (parts.length !== 3) {
    return null;
  }
  try {
    let b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4 !== 0) {
      b64 += "=";
    }
    const jsonText =
      typeof Buffer !== "undefined"
        ? Buffer.from(b64, "base64").toString("utf-8")
        : decodeURIComponent(
            Array.prototype.map
              .call(atob(b64), (ch: string) => `%${("00" + ch.charCodeAt(0).toString(16)).slice(-2)}`)
              .join("")
          );
    return JSON.parse(jsonText) as JwtPayload;
  } catch {
    return null;
  }
}

export function inspectTokenExpiry(token: string, nowMs = Date.now()): TokenExpiryInfo {
  const payload = parseJwtPayload(token);
  if (!payload || typeof payload.exp !== "number") {
    return { expired: true, expiresSoon: true, expiresAt: null };
  }
  const expMs = payload.exp * 1000;
  return {
    expired: nowMs >= expMs,
    expiresSoon: nowMs + REFRESH_LEAD_TIME_MS >= expMs,
    expiresAt: new Date(expMs)
  };
}

export function isTokenExpired(token: string, nowMs = Date.now()): boolean {
  return inspectTokenExpiry(token, nowMs).expired;
}

export function shouldRefreshToken(token: string, nowMs = Date.now()): boolean {
  return inspectTokenExpiry(token, nowMs).expiresSoon;
}
