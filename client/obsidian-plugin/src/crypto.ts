import { gcm } from "@noble/ciphers/aes";
import { randomBytes } from "@noble/ciphers/webcrypto";
import { argon2id } from "@noble/hashes/argon2";
import { hkdf } from "@noble/hashes/hkdf";
import { hmac } from "@noble/hashes/hmac";
import { sha256 } from "@noble/hashes/sha256";
import { base64ToBytes, bytesToBase64, bytesToText, concatBytes, textToBytes } from "./encoding";

const NONCE_LENGTH = 12;
const KEY_LENGTH = 32;
const LEGACY_KDF_SALT = textToBytes("obsidian-zero-knowledge-sync-v1");
const INFO_V1_AUTH = textToBytes("obsidian-zk-sync-v1:auth");
const INFO_V2_AUTH = textToBytes("obsidian-zk-sync-v2:auth");
const INFO_V2_ENC = textToBytes("obsidian-zk-sync-v2:enc");
const INFO_V2_PATH = textToBytes("obsidian-zk-sync-v2:path");

export interface EncryptedNote {
  pathHash: string;
  encryptedPath: string;
  encryptedContent: string;
  encryptedDek: string;
}

export interface DerivedAuthBundle {
  authKey: string;
  kdfSalt: string;
  cryptoVersion: number;
  encKey: Uint8Array;
  pathKey: Uint8Array | null;
}

export class CryptoService {
  private kek: Uint8Array | null = null;
  private pathKey: Uint8Array | null = null;
  private cryptoVersion = 1;

  static generateRandomSalt(): string {
    return bytesToBase64(randomBytes(KEY_LENGTH));
  }

  static contentHashHex(content: Uint8Array): string {
    const digest = sha256(content);
    let out = "";
    for (const byte of digest) {
      out += byte.toString(16).padStart(2, "0");
    }
    return out;
  }

  /**
   * Derive separated AuthKey (sent to server) and Encryption/Path keys (never leave device).
   * - v1: preserves existing KEK = Argon2id(password, LEGACY_KDF_SALT), derives authKey via HKDF(KEK)
   * - v2: per-vault random salt + HKDF split into AuthKey, EncKey, PathKey (HMAC-SHA256 path hashes)
   */
  deriveKeyMaterial(password: string, kdfSaltB64?: string, cryptoVersion = 1): DerivedAuthBundle {
    const useV2 = cryptoVersion >= 2 && Boolean(kdfSaltB64);
    const saltBytes = useV2 ? base64ToBytes(kdfSaltB64!) : LEGACY_KDF_SALT;
    const masterKey = argon2id(password, saltBytes, {
      t: 3,
      m: 65536,
      p: 4,
      dkLen: KEY_LENGTH
    });

    if (useV2) {
      const authKeyBytes = hkdf(sha256, masterKey, saltBytes, INFO_V2_AUTH, KEY_LENGTH);
      const encKey = hkdf(sha256, masterKey, saltBytes, INFO_V2_ENC, KEY_LENGTH);
      const pathKey = hkdf(sha256, masterKey, saltBytes, INFO_V2_PATH, KEY_LENGTH);
      return {
        authKey: bytesToBase64(authKeyBytes),
        kdfSalt: kdfSaltB64!,
        cryptoVersion: 2,
        encKey,
        pathKey
      };
    }

    const authKeyBytes = hkdf(sha256, masterKey, LEGACY_KDF_SALT, INFO_V1_AUTH, KEY_LENGTH);
    return {
      authKey: bytesToBase64(authKeyBytes),
      kdfSalt: bytesToBase64(LEGACY_KDF_SALT),
      cryptoVersion: 1,
      encKey: masterKey,
      pathKey: null
    };
  }

  async unlock(password: string, kdfSaltB64?: string, cryptoVersion = 1): Promise<DerivedAuthBundle> {
    const bundle = this.deriveKeyMaterial(password, kdfSaltB64, cryptoVersion);
    this.kek = bundle.encKey;
    this.pathKey = bundle.pathKey;
    this.cryptoVersion = bundle.cryptoVersion;
    return bundle;
  }

  applyDerivedBundle(bundle: DerivedAuthBundle): void {
    this.kek = bundle.encKey;
    this.pathKey = bundle.pathKey;
    this.cryptoVersion = bundle.cryptoVersion;
  }

  deriveCurrentAuthKeyForV1(): string {
    const kek = this.requireKek();
    return bytesToBase64(hkdf(sha256, kek, LEGACY_KDF_SALT, INFO_V1_AUTH, KEY_LENGTH));
  }

  getCryptoVersion(): number {
    return this.cryptoVersion;
  }

  isUnlocked(): boolean {
    return this.kek !== null;
  }

  unlockWithKek(encoded: string): void {
    // Support both legacy raw 32-byte base64 KEK and v2 JSON bundle {v, kek, pathKey}
    if (encoded.startsWith("{")) {
      const parsed = JSON.parse(encoded) as { v?: number; kek?: string; pathKey?: string | null };
      if (!parsed.kek) {
        throw new Error("Saved unlock key bundle is invalid");
      }
      const kek = base64ToBytes(parsed.kek);
      if (kek.length !== KEY_LENGTH) {
        throw new Error("Saved unlock key is invalid");
      }
      this.kek = kek;
      this.cryptoVersion = parsed.v === 2 ? 2 : 1;
      this.pathKey = parsed.pathKey ? base64ToBytes(parsed.pathKey) : null;
      return;
    }
    const kek = base64ToBytes(encoded);
    if (kek.length !== KEY_LENGTH) {
      throw new Error("Saved unlock key is invalid");
    }
    this.kek = kek;
    this.cryptoVersion = 1;
    this.pathKey = null;
  }

  exportKek(): string {
    const kek = this.requireKek();
    if (this.cryptoVersion >= 2 && this.pathKey) {
      return JSON.stringify({
        v: 2,
        kek: bytesToBase64(kek),
        pathKey: bytesToBase64(this.pathKey)
      });
    }
    return bytesToBase64(kek);
  }

  lock(): void {
    this.kek = null;
    this.pathKey = null;
  }

  pathHash(path: string): string {
    if (this.cryptoVersion >= 2 && this.pathKey) {
      return bytesToBase64(hmac(sha256, this.pathKey, textToBytes(path)));
    }
    return bytesToBase64(sha256(textToBytes(path)));
  }

  async encryptNote(path: string, content: string): Promise<EncryptedNote> {
    return this.encryptFile(path, textToBytes(content));
  }

  async encryptFile(path: string, content: Uint8Array): Promise<EncryptedNote> {
    const kek = this.requireKek();
    const dek = randomBytes(KEY_LENGTH);
    const pathHash = this.pathHash(path);
    const aad = textToBytes(pathHash);

    return {
      pathHash,
      encryptedPath: bytesToBase64(encryptBytes(dek, textToBytes(path), aad)),
      encryptedContent: bytesToBase64(encryptBytes(dek, content, aad)),
      encryptedDek: bytesToBase64(encryptBytes(kek, dek))
    };
  }

  async decryptRemote(pathHash: string, encryptedPath: string, encryptedContent: string, encryptedDek: string): Promise<{ path: string; content: string }> {
    const kek = this.requireKek();
    const dek = decryptBytes(kek, base64ToBytes(encryptedDek));
    const aad = textToBytes(pathHash);
    return {
      path: bytesToText(decryptBytes(dek, base64ToBytes(encryptedPath), aad)),
      content: bytesToText(decryptBytes(dek, base64ToBytes(encryptedContent), aad))
    };
  }

  async decryptRemoteFile(pathHash: string, encryptedPath: string, encryptedContent: string, encryptedDek: string): Promise<{ path: string; content: Uint8Array }> {
    const kek = this.requireKek();
    const dek = decryptBytes(kek, base64ToBytes(encryptedDek));
    const aad = textToBytes(pathHash);
    return {
      path: bytesToText(decryptBytes(dek, base64ToBytes(encryptedPath), aad)),
      content: decryptBytes(dek, base64ToBytes(encryptedContent), aad)
    };
  }

  private requireKek(): Uint8Array {
    if (!this.kek) {
      throw new Error("Vault password is not unlocked");
    }
    return this.kek;
  }
}

function encryptBytes(key: Uint8Array, plaintext: Uint8Array, aad?: Uint8Array): Uint8Array {
  const nonce = randomBytes(NONCE_LENGTH);
  const cipher = gcm(key, nonce, aad);
  return concatBytes(nonce, cipher.encrypt(plaintext));
}

function decryptBytes(key: Uint8Array, payload: Uint8Array, aad?: Uint8Array): Uint8Array {
  const nonce = payload.slice(0, NONCE_LENGTH);
  const ciphertext = payload.slice(NONCE_LENGTH);
  const cipher = gcm(key, nonce, aad);
  return cipher.decrypt(ciphertext);
}
