import { describe, expect, it } from "vitest";
import { locateLooperBinary, resolveServeLogPath, runLooperServiceAction } from "./local-service";

describe("local-service", () => {
  it("locates looper binary via LOOPER_BIN override or standard paths", () => {
    expect(locateLooperBinary({ LOOPER_BIN: "/custom/looper" }, (p) => p === "/custom/looper")).toBe(
      "/custom/looper",
    );
    expect(locateLooperBinary({}, (p) => p === "/opt/homebrew/bin/looper")).toBe(
      "/opt/homebrew/bin/looper",
    );
    expect(locateLooperBinary({}, () => false)).toBe("looper");
    expect(resolveServeLogPath("/tmp/looper-rt")).toBe("/tmp/looper-rt/logs/serve.log");
  });

  it("invokes looper service <action> via execFile only for allowlisted actions", async () => {
    const calls: Array<{ file: string; args: readonly string[] }> = [];
    const res = await runLooperServiceAction("restart", {
      env: { LOOPER_BIN: "/bin/looper-mock" },
      existsFn: (p) => p === "/bin/looper-mock",
      execFileFn: (file, args, _opts, cb) => {
        calls.push({ file, args });
        cb(null, "restarted", "");
      },
    });
    expect(res).toEqual({ ok: true, stdout: "restarted", stderr: "" });
    expect(calls).toEqual([{ file: "/bin/looper-mock", args: ["service", "restart"] }]);
  });
});
