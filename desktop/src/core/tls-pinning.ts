import crypto from "node:crypto";

const HEX64_RE = /^[0-9a-f]{64}$/;

/**
 * Normalize a certificate SHA-256 fingerprint string into lowercase 64-char hex.
 * Accepts:
 * - "sha256:<64 hex chars>" (with optional colons/spaces)
 * - "sha256:<base64 or base64url encoding of 32 bytes>"
 * - raw 64-char hex string
 */
export function normalizeCertFingerprint(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) {
    throw new Error("Certificate fingerprint must not be empty");
  }
  const withoutPrefix = trimmed.toLowerCase().startsWith("sha256:")
    ? trimmed.slice(7).trim()
    : trimmed;

  const compactHex = withoutPrefix.replace(/[:\s-]/g, "").toLowerCase();
  if (HEX64_RE.test(compactHex)) {
    return compactHex;
  }

  // Try base64url / base64 decoding (32 bytes = SHA-256 digest length).
  const b64 = withoutPrefix.replace(/-/g, "+").replace(/_/g, "/");
  const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
  if (/^[A-Za-z0-9+/]+=*$/.test(padded)) {
    const buf = Buffer.from(padded, "base64");
    if (buf.length === 32) {
      return buf.toString("hex");
    }
  }

  throw new Error(`Invalid SHA-256 certificate fingerprint: ${raw}`);
}

/**
 * Compute lowercase hex SHA-256 digest of raw DER-encoded leaf certificate bytes.
 */
export function computeDerSha256Hex(rawDer: Buffer | Uint8Array): string {
  return crypto.createHash("sha256").update(rawDer).digest("hex");
}

/**
 * Electron `session.setCertificateVerifyProc` decision helper.
 *
 * Returns Electron verification codes:
 * - `0`  => accept certificate
 * - `-2` => reject certificate (fail-closed)
 *
 * When `pinnedSha256` is configured, ONLY a leaf certificate whose raw DER SHA-256
 * matches in constant time is accepted; all other certificates (even system-trusted
 * or mismatched self-signed) are rejected.
 * When `pinnedSha256` is not configured, falls back strictly to Chromium's system
 * verification result (`chromiumVerificationResult === 0`).
 */
export function verifyPinnedOrSystemCert(params: {
  pinnedSha256?: string | null;
  rawDer: Buffer | Uint8Array;
  chromiumVerificationResult: number;
}): number {
  const { pinnedSha256, rawDer, chromiumVerificationResult } = params;
  if (pinnedSha256 && pinnedSha256.trim()) {
    let expectedHex: string;
    try {
      expectedHex = normalizeCertFingerprint(pinnedSha256);
    } catch {
      return -2;
    }
    if (!rawDer || rawDer.byteLength === 0) {
      return -2;
    }
    const actualHex = computeDerSha256Hex(rawDer);
    const expectedBuf = Buffer.from(expectedHex, "hex");
    const actualBuf = Buffer.from(actualHex, "hex");
    if (expectedBuf.length !== actualBuf.length) {
      return -2;
    }
    return crypto.timingSafeEqual(expectedBuf, actualBuf) ? 0 : -2;
  }

  return chromiumVerificationResult === 0 ? 0 : -2;
}
