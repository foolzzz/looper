import { describe, expect, it, vi } from "vitest";
import {
  type ContextSnapPayload,
  MAX_CLIPBOARD_TEXT_CHARS,
  TRUNCATION_INDICATOR,
  captureContextSnap,
  formatContextSnapBlock,
  isSelfAppName,
  readMacFrontmostApp,
  redactSensitiveText,
  truncateClipboardText,
} from "./context-snap";

describe("context-snap", () => {
  describe("redactSensitiveText", () => {
    it("redacts Bearer, sk-, ghp_, xoxb-, looper_dev_, JWT, AWS, and PEM secrets", () => {
      const jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV";
      const input = [
        "Authorization: Bearer abc123def456ghi789",
        `X-Alt: bearer ${jwt}`,
        `JWT=${jwt}`,
        "OPENAI_KEY=sk-proj-1234567890abcdef1234",
        "ANTHROPIC_KEY=sk-ant-api03-abcdef1234567890",
        "LEGACY_KEY=sk-1234567890abcdef",
        "GH_TOKEN=ghp_1234567890abcdef1234567890",
        "GH_PAT=github_pat_11ABCDEF0123456789_abcdef",
        "SLACK=xoxb-123456789012-abcdef123456",
        "LOOPER=looper_dev_abcdef0123456789",
        "AWS=AKIAIOSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA12345\n-----END RSA PRIVATE KEY-----",
      ].join("\n");

      const redacted = redactSensitiveText(input);

      expect(redacted).toContain("Authorization: Bearer [REDACTED]");
      expect(redacted).toContain("X-Alt: bearer [REDACTED]");
      expect(redacted).toContain("JWT=[REDACTED]");
      expect(redacted).toContain("OPENAI_KEY=[REDACTED]");
      expect(redacted).toContain("ANTHROPIC_KEY=[REDACTED]");
      expect(redacted).toContain("LEGACY_KEY=[REDACTED]");
      expect(redacted).toContain("GH_TOKEN=[REDACTED]");
      expect(redacted).toContain("GH_PAT=[REDACTED]");
      expect(redacted).toContain("SLACK=[REDACTED]");
      expect(redacted).toContain("LOOPER=[REDACTED]");
      expect(redacted).toContain("AWS=[REDACTED]");
      expect(redacted).toContain("[REDACTED PRIVATE KEY]");

      // Verify none of the raw secrets survive
      expect(redacted).not.toContain("abc123def456ghi789");
      expect(redacted).not.toContain("sk-proj-");
      expect(redacted).not.toContain("ghp_");
      expect(redacted).not.toContain("xoxb-");
      expect(redacted).not.toContain("looper_dev_");
      expect(redacted).not.toContain("AKIAIOSFODNN7EXAMPLE");
      expect(redacted).not.toContain("MIIEpAIBAAKCAQEA12345");

      // Idempotent when applied twice
      expect(redactSensitiveText(redacted)).toBe(redacted);
    });

    it("preserves stack traces, code snippets, and normal prose without mangling", () => {
      const codeAndTrace = [
        "TypeError: Cannot read properties of undefined (reading 'status')",
        "    at QuickAskController.send (/workspace/app/src/main.ts:142:18)",
        "    at async handleRequest (/workspace/app/src/router.ts:88:5)",
        "const cls = 'sk-button sk-container';",
        "// Uses Bearer authentication header in HTTP clients",
      ].join("\n");

      expect(redactSensitiveText(codeAndTrace)).toBe(codeAndTrace);
    });

    it("redacts Stripe sk_live_/sk_test_ keys and does not cross newlines after Bearer", () => {
      const livePrefix = ["sk", "live"].join("_");
      const testPrefix = ["sk", "test"].join("_");
      const fakeLive = `${livePrefix}_${"51AbCdEfGhIjKlMnOpQrStUv"}`;
      const fakeTest = `${testPrefix}_${"51ZyXwVuTsRqPoNmLkJiHgFe"}`;
      const input = [
        `STRIPE_LIVE=${fakeLive}`,
        `STRIPE_TEST=${fakeTest}`,
        "Auth scheme: Bearer",
        "nextLineIdentifier123 should remain intact",
      ].join("\n");

      const redacted = redactSensitiveText(input);

      expect(redacted).toContain("STRIPE_LIVE=[REDACTED]");
      expect(redacted).toContain("STRIPE_TEST=[REDACTED]");
      expect(redacted).not.toContain(livePrefix);
      expect(redacted).not.toContain(testPrefix);
      expect(redacted).toContain("Auth scheme: Bearer\nnextLineIdentifier123 should remain intact");
    });
  });

  describe("truncateClipboardText", () => {
    it("does not truncate text at or below 4000 chars", () => {
      const exact = "a".repeat(MAX_CLIPBOARD_TEXT_CHARS);
      const result = truncateClipboardText(exact);
      expect(result.truncated).toBe(false);
      expect(result.originalChars).toBe(MAX_CLIPBOARD_TEXT_CHARS);
      expect(result.text).toBe(exact);
    });

    it("truncates text above 4000 chars cleanly with indicator and stays <= 4000 chars", () => {
      const over = "x".repeat(5200);
      const result = truncateClipboardText(over);
      expect(result.truncated).toBe(true);
      expect(result.originalChars).toBe(5200);
      expect(result.text.length).toBeLessThanOrEqual(MAX_CLIPBOARD_TEXT_CHARS);
      expect(result.text.endsWith(TRUNCATION_INDICATOR)).toBe(true);
    });

    it("does not split a UTF-16 surrogate pair at the truncation boundary", () => {
      const emoji = "🚀"; // 2 UTF-16 code units
      const budget = MAX_CLIPBOARD_TEXT_CHARS - TRUNCATION_INDICATOR.length;
      // Place emoji so its high surrogate lands exactly on index `budget - 1`
      const text = "a".repeat(budget - 1) + emoji + "b".repeat(50);
      const result = truncateClipboardText(text);
      expect(result.truncated).toBe(true);
      expect(result.text.length).toBeLessThanOrEqual(MAX_CLIPBOARD_TEXT_CHARS);
      // Verify no lone high surrogate before the indicator
      const prefix = result.text.slice(0, result.text.length - TRUNCATION_INDICATOR.length);
      const lastCode = prefix.charCodeAt(prefix.length - 1);
      expect(lastCode < 0xd800 || lastCode > 0xdbff).toBe(true);
    });
  });

  describe("readMacFrontmostApp", () => {
    it("parses frontmost app name and window title on macOS", async () => {
      const execFileFn = vi.fn((_file, _args, _opts, cb) => {
        cb(null, "Visual Studio Code\nmain.ts — looper\n", "");
      });

      const res = await readMacFrontmostApp({
        platform: "darwin",
        timeoutMs: 800,
        execFileFn,
      });

      expect(execFileFn).toHaveBeenCalledTimes(1);
      expect(execFileFn.mock.calls[0][0]).toBe("osascript");
      expect(execFileFn.mock.calls[0][1][0]).toBe("-e");
      expect(execFileFn.mock.calls[0][2].timeout).toBe(800);
      expect(res).toEqual({
        appName: "Visual Studio Code",
        windowTitle: "main.ts — looper",
      });
    });

    it("returns app name with null windowTitle when Accessibility title is empty", async () => {
      const execFileFn = vi.fn((_file, _args, _opts, cb) => {
        cb(null, "Safari\n", "");
      });

      const res = await readMacFrontmostApp({ platform: "darwin", execFileFn });
      expect(res).toEqual({ appName: "Safari", windowTitle: null });
    });

    it("filters out Looper and Electron self app names", async () => {
      expect(isSelfAppName("Looper")).toBe(true);
      expect(isSelfAppName("looper desktop")).toBe(true);
      expect(isSelfAppName("Electron")).toBe(true);
      expect(isSelfAppName("Cursor")).toBe(false);

      const execFileFn = vi.fn((_file, _args, _opts, cb) => {
        cb(null, "Looper\nQuick Ask Looper\n", "");
      });
      const res = await readMacFrontmostApp({ platform: "darwin", execFileFn });
      expect(res).toEqual({ appName: null, windowTitle: null });
    });

    it("redacts secrets in macOS window titles", async () => {
      const execFileFn = vi.fn((_file, _args, _opts, cb) => {
        cb(null, "Google Chrome\nSettings — token=ghp_1234567890abcdef123456\n", "");
      });
      const res = await readMacFrontmostApp({ platform: "darwin", execFileFn });
      expect(res.appName).toBe("Google Chrome");
      expect(res.windowTitle).toBe("Settings — token=[REDACTED]");
    });

    it("gracefully returns null when Automation permission is denied", async () => {
      const execFileFn = vi.fn((_file, _args, _opts, cb) => {
        cb(new Error("execution error: Not authorized to send Apple events to System Events. (-1743)"), "", "");
      });

      const res = await readMacFrontmostApp({ platform: "darwin", execFileFn });
      expect(res).toEqual({ appName: null, windowTitle: null });
    });

    it("enforces strict timeout and kills hanging osascript without throwing", async () => {
      const kill = vi.fn();
      const execFileFn = vi.fn((_file, _args, _opts, _cb) => {
        // Simulate hung child process that never invokes callback
        return { kill };
      });

      const start = Date.now();
      const res = await readMacFrontmostApp({
        platform: "darwin",
        timeoutMs: 40,
        execFileFn,
      });
      const elapsed = Date.now() - start;

      expect(res).toEqual({ appName: null, windowTitle: null });
      expect(kill).toHaveBeenCalledWith("SIGKILL");
      expect(elapsed).toBeLessThan(500);
    });

    it("skips osascript on non-macOS platforms", async () => {
      const execFileFn = vi.fn();
      const res = await readMacFrontmostApp({ platform: "linux", execFileFn });
      expect(execFileFn).not.toHaveBeenCalled();
      expect(res).toEqual({ appName: null, windowTitle: null });
    });
  });

  describe("captureContextSnap", () => {
    it("captures app, redacted bounded clipboard text, and clipboard image summary", async () => {
      const fixedDate = new Date("2026-12-16T10:30:00.000Z");
      const snap = await captureContextSnap({
        now: () => fixedDate,
        readFrontmostApp: async () => ({
          appName: "Ghostty",
          windowTitle: "zsh — repo",
        }),
        readClipboardText: () => "   Error with Bearer secret-token-987654   ",
        readClipboardImage: () => ({ width: 1440, height: 900, format: "png" }),
      });

      expect(snap).toEqual({
        capturedAt: "2026-12-16T10:30:00.000Z",
        frontmostApp: "Ghostty",
        windowTitle: "zsh — repo",
        clipboardText: "Error with Bearer [REDACTED]",
        clipboardTruncated: false,
        clipboardChars: "Error with Bearer [REDACTED]".length,
        hasClipboardImage: true,
        clipboardImageSummary: "1440×900 PNG",
      });
    });

    it("redacts secrets before truncating at 4000 chars so boundary secrets never leak", async () => {
      const prefix = "A".repeat(3980);
      const secret = "looper_dev_supersecret1234567890";
      const snap = await captureContextSnap({
        readFrontmostApp: () => null,
        readClipboardText: () => `${prefix} ${secret} ${"B".repeat(120)}`,
        readClipboardImage: () => null,
      });

      expect(snap.clipboardTruncated).toBe(true);
      expect(snap.clipboardText).not.toBeNull();
      expect(snap.clipboardText!.length).toBeLessThanOrEqual(MAX_CLIPBOARD_TEXT_CHARS);
      expect(snap.clipboardText).not.toContain("looper_dev_");
      expect(snap.clipboardText).not.toContain("supersecret");
      expect(snap.clipboardText!.endsWith(TRUNCATION_INDICATOR)).toBe(true);
    });

    it("handles empty clipboard, invalid image dimensions, self app, and reader errors gracefully", async () => {
      const snap = await captureContextSnap({
        readFrontmostApp: async () => {
          throw new Error("permission denied");
        },
        readClipboardText: () => "   \n\t  ",
        readClipboardImage: () => ({ width: 0, height: 0 }),
      });

      expect(snap.frontmostApp).toBeNull();
      expect(snap.windowTitle).toBeNull();
      expect(snap.clipboardText).toBeNull();
      expect(snap.clipboardTruncated).toBe(false);
      expect(snap.clipboardChars).toBe(0);
      expect(snap.hasClipboardImage).toBe(false);
      expect(snap.clipboardImageSummary).toBeNull();
    });
  });

  describe("formatContextSnapBlock", () => {
    const sampleSnap: ContextSnapPayload = {
      capturedAt: "2026-12-16T10:30:00.000Z",
      frontmostApp: "Cursor",
      windowTitle: "context-snap.ts",
      clipboardText: "ReferenceError: foo is not defined",
      clipboardTruncated: false,
      clipboardChars: 34,
      hasClipboardImage: true,
      clipboardImageSummary: "1440×900 PNG",
    };

    it("returns empty string when nothing is selected", () => {
      const out = formatContextSnapBlock(
        sampleSnap,
        {
          includeApp: false,
          includeClipboardText: false,
          includeClipboardImage: false,
        },
        "en",
      );
      expect(out).toBe("");
    });

    it("returns empty string when selected sources are absent in the snapshot", () => {
      const emptySnap: ContextSnapPayload = {
        capturedAt: "2026-12-16T10:30:00.000Z",
        frontmostApp: null,
        windowTitle: null,
        clipboardText: null,
        clipboardTruncated: false,
        clipboardChars: 0,
        hasClipboardImage: false,
        clipboardImageSummary: null,
      };
      expect(
        formatContextSnapBlock(
          emptySnap,
          { includeApp: true, includeClipboardText: true, includeClipboardImage: true },
          "zh",
        ),
      ).toBe("");
    });

    it("formats all checked chips cleanly in English", () => {
      const out = formatContextSnapBlock(
        sampleSnap,
        {
          includeApp: true,
          includeClipboardText: true,
          includeClipboardImage: true,
        },
        "en",
      );

      expect(out).toContain("[Context Snapshot]");
      expect(out).toContain("- Frontmost App: Cursor — context-snap.ts");
      expect(out).toContain("- Clipboard Image: 1440×900 PNG");
      expect(out).toContain("- Clipboard Text (34 chars):");
      expect(out).toContain("```text\nReferenceError: foo is not defined\n```");
      expect(out).toContain("[/Context Snapshot]");
    });

    it("formats selected chips cleanly in Chinese including truncation note", () => {
      const truncatedSnap: ContextSnapPayload = {
        ...sampleSnap,
        clipboardTruncated: true,
        clipboardChars: 5120,
      };
      const out = formatContextSnapBlock(
        truncatedSnap,
        {
          includeApp: true,
          includeClipboardText: true,
          includeClipboardImage: false,
        },
        "zh",
      );

      expect(out).toContain("[Context Snapshot]");
      expect(out).toContain("- 前台应用：Cursor — context-snap.ts");
      expect(out).toContain("- 剪贴板文本（5120 字，已截断）：");
      expect(out).not.toContain("剪贴板图片");
      expect(out).toContain("[/Context Snapshot]");
    });

    it("uses a longer markdown code fence when clipboard text contains triple backticks", () => {
      const fencedSnap: ContextSnapPayload = {
        ...sampleSnap,
        clipboardText: "```ts\nconst x = 1;\n```",
        clipboardChars: 24,
      };
      const out = formatContextSnapBlock(
        fencedSnap,
        {
          includeApp: false,
          includeClipboardText: true,
          includeClipboardImage: false,
        },
        "en",
      );

      expect(out).toContain("````text\n```ts\nconst x = 1;\n```\n````");
    });

    it("defensively redacts secrets if passed an unredacted snapshot directly", () => {
      const unredactedSnap: ContextSnapPayload = {
        ...sampleSnap,
        clipboardText: "export TOKEN=ghp_1234567890abcdef1234567890",
      };
      const out = formatContextSnapBlock(
        unredactedSnap,
        {
          includeApp: false,
          includeClipboardText: true,
          includeClipboardImage: false,
        },
        "en",
      );

      expect(out).toContain("export TOKEN=[REDACTED]");
      expect(out).not.toContain("ghp_");
    });
  });
});
