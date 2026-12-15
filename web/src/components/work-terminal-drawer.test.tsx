// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { stripAnsi, WorkTerminalDrawer, type DesktopTerminalBridge } from "@/components/work-terminal-drawer";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 4; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  vi.restoreAllMocks();
});

describe("WorkTerminalDrawer", () => {
  it("strips ANSI escape codes cleanly", () => {
    expect(stripAnsi("\x1b[32mPASS\x1b[0m all tests")).toBe("PASS all tests");
  });

  it("connects to window.looperDesktop.terminal, streams output, sends commands and closes on unmount", async () => {
    let dataCb: ((ev: { sessionId: string; data: string }) => void) | null = null;
    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-1", cwd: "/tmp/repo" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataCb = cb; return () => { dataCb = null; }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    const onClose = vi.fn();
    await act(async () => {
      root.render(<WorkTerminalDrawer cwd="/tmp/repo" open onClose={onClose} />);
    });
    await settle();

    expect(bridge.open).toHaveBeenCalledWith("/tmp/repo");
    act(() => { dataCb?.({ sessionId: "term-1", data: "\x1b[36mhello-worktree\x1b[0m\n" }); });
    expect(host.textContent).toContain("hello-worktree");

    const input = host.querySelector<HTMLInputElement>('input[aria-label="终端命令输入"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "git status");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      host.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(bridge.write).toHaveBeenCalledWith("term-1", "git status\n");

    act(() => root.unmount());
    root = createRoot(host);
    expect(bridge.close).toHaveBeenCalledWith("term-1");
  });
});
