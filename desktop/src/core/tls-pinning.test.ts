import crypto from "node:crypto";
import { describe, expect, it } from "vitest";
import {
  computeDerSha256Hex,
  normalizeCertFingerprint,
  verifyPinnedOrSystemCert,
} from "./tls-pinning";

describe("tls-pinning", () => {
  const sampleDer = Buffer.from("looper-self-signed-der-certificate-bytes");
  const expectedHex = crypto.createHash("sha256").update(sampleDer).digest("hex");
  const expectedB64Url = crypto.createHash("sha256").update(sampleDer).digest("base64url");

  it("normalizes sha256 hex, colon-hex, and base64url fingerprints", () => {
    expect(normalizeCertFingerprint(`sha256:${expectedHex}`)).toBe(expectedHex);
    expect(normalizeCertFingerprint(expectedHex.toUpperCase())).toBe(expectedHex);
    const colonHex = expectedHex.match(/.{2}/g)!.join(":");
    expect(normalizeCertFingerprint(`sha256:${colonHex}`)).toBe(expectedHex);
    expect(normalizeCertFingerprint(`sha256:${expectedB64Url}`)).toBe(expectedHex);
  });

  it("rejects empty or malformed fingerprints", () => {
    expect(() => normalizeCertFingerprint("")).toThrow();
    expect(() => normalizeCertFingerprint("sha256:not-a-valid-fingerprint")).toThrow();
    expect(() => normalizeCertFingerprint("sha256:abcd")).toThrow();
  });

  it("accepts matching pinned self-signed cert even when Chromium reports untrusted (-202)", () => {
    expect(computeDerSha256Hex(sampleDer)).toBe(expectedHex);
    expect(
      verifyPinnedOrSystemCert({
        pinnedSha256: `sha256:${expectedB64Url}`,
        rawDer: sampleDer,
        chromiumVerificationResult: -202,
      }),
    ).toBe(0);
  });

  it("fails closed (-2) when pinned cert does not match, even if Chromium trusted it", () => {
    const tamperedDer = Buffer.from("attacker-mitm-cert-bytes");
    expect(
      verifyPinnedOrSystemCert({
        pinnedSha256: `sha256:${expectedHex}`,
        rawDer: tamperedDer,
        chromiumVerificationResult: 0,
      }),
    ).toBe(-2);
    expect(
      verifyPinnedOrSystemCert({
        pinnedSha256: "sha256:invalid",
        rawDer: sampleDer,
        chromiumVerificationResult: 0,
      }),
    ).toBe(-2);
  });

  it("delegates to system trust strictly when no pin is configured", () => {
    expect(
      verifyPinnedOrSystemCert({
        pinnedSha256: null,
        rawDer: sampleDer,
        chromiumVerificationResult: 0,
      }),
    ).toBe(0);
    expect(
      verifyPinnedOrSystemCert({
        pinnedSha256: null,
        rawDer: sampleDer,
        chromiumVerificationResult: -202,
      }),
    ).toBe(-2);
  });
});
