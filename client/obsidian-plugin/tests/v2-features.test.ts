import assert from "node:assert/strict";
import { CryptoService } from "../src/crypto";
import { computeLineDiff, merge3Way } from "../src/merge";
import { inspectTokenExpiry, isTokenExpired, shouldRefreshToken } from "../src/token-utils";

// 1. 3-way Markdown merge: non-overlapping edits auto-merge cleanly
{
  const base = "# Title\n\nParagraph 1\n\nParagraph 2\n\nFooter";
  const local = "# Title Updated\n\nParagraph 1\n\nParagraph 2\n\nFooter";
  const remote = "# Title\n\nParagraph 1\n\nParagraph 2\n\nFooter Updated";
  const res = merge3Way(base, local, remote);
  assert.equal(res.ok, true);
  assert.equal(res.conflictCount, 0);
  assert.equal(res.merged, "# Title Updated\n\nParagraph 1\n\nParagraph 2\n\nFooter Updated");
}

// 2. 3-way Markdown merge: overlapping conflicting edits detected cleanly
{
  const base = "line 1\nline 2\nline 3";
  const local = "line 1\nlocal edit\nline 3";
  const remote = "line 1\nremote edit\nline 3";
  const res = merge3Way(base, local, remote);
  assert.equal(res.ok, false);
  assert.equal(res.conflictCount, 1);
  assert.ok(res.merged.includes("<<<<<<< LOCAL"));
  assert.ok(res.merged.includes("remote edit"));
}

// 3. 3-way merge: identical concurrent edits converge without conflict
{
  const base = "a\nb\nc";
  const same = "a\nsame\nc";
  const res = merge3Way(base, same, same);
  assert.equal(res.ok, true);
  assert.equal(res.merged, same);
}

// 4. Line diff basics
{
  const diff = computeLineDiff("a\nb\nc", "a\nx\nc");
  assert.deepEqual(
    diff.map((d) => `${d.type}:${d.text}`),
    ["equal:a", "del:b", "add:x", "equal:c"]
  );
}

// 5. Crypto v1 backwards compatibility & v2 HKDF separation + HMAC pathHash
{
  const c1 = new CryptoService();
  const b1 = await c1.unlock("super-secret-password", undefined, 1);
  assert.equal(b1.cryptoVersion, 1);
  const v1PathHash = c1.pathHash("90-密钥凭证/secret.md");
  const enc1 = await c1.encryptNote("Notes/hello.md", "hello v1");
  const dec1 = await c1.decryptRemote(enc1.pathHash, enc1.encryptedPath, enc1.encryptedContent, enc1.encryptedDek);
  assert.equal(dec1.path, "Notes/hello.md");
  assert.equal(dec1.content, "hello v1");

  const salt = CryptoService.generateRandomSalt();
  const c2 = new CryptoService();
  const b2 = await c2.unlock("super-secret-password", salt, 2);
  assert.equal(b2.cryptoVersion, 2);
  assert.notEqual(b2.authKey, b1.authKey);
  // v2 HMAC pathHash differs from unsalted v1 SHA256 pathHash (resists path dictionary attacks)
  const v2PathHash = c2.pathHash("90-密钥凭证/secret.md");
  assert.notEqual(v2PathHash, v1PathHash);

  // Round-trip v2 export/import unlock key bundle
  const exported = c2.exportKek();
  const c2Restored = new CryptoService();
  c2Restored.unlockWithKek(exported);
  assert.equal(c2Restored.getCryptoVersion(), 2);
  assert.equal(c2Restored.pathHash("90-密钥凭证/secret.md"), v2PathHash);

  const enc2 = await c2.encryptNote("Notes/v2.md", "hello v2");
  const dec2 = await c2Restored.decryptRemote(enc2.pathHash, enc2.encryptedPath, enc2.encryptedContent, enc2.encryptedDek);
  assert.equal(dec2.path, "Notes/v2.md");
  assert.equal(dec2.content, "hello v2");
}

// 6. Token expiry & proactive refresh window
{
  const makeJwt = (expSec: number) => {
    const h = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
    const p = Buffer.from(JSON.stringify({ sub: "v", device_id: "d", exp: expSec })).toString("base64url");
    return `${h}.${p}.sig`;
  };
  const nowMs = 1_800_000_000_000;
  const nowSec = Math.floor(nowMs / 1000);

  const fresh = makeJwt(nowSec + 3600);
  assert.equal(isTokenExpired(fresh, nowMs), false);
  assert.equal(shouldRefreshToken(fresh, nowMs), false);

  const soon = makeJwt(nowSec + 120); // 2 min left -> within 10 min proactive refresh window
  assert.equal(isTokenExpired(soon, nowMs), false);
  assert.equal(shouldRefreshToken(soon, nowMs), true);

  const expired = makeJwt(nowSec - 10);
  assert.equal(inspectTokenExpiry(expired, nowMs).expired, true);
  assert.equal(shouldRefreshToken(expired, nowMs), true);
}

console.log("v2 feature tests passed");
