// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { stripAnsi, WorkTerminalDrawer, type DesktopTerminalBridge } from "@/components/work-terminal-drawer";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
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
  vi.unstubAllGlobals();
});

describe("WorkTerminalDrawer", () => {
  it("strips ANSI escape codes cleanly", () => {
    expect(stripAnsi("\x1b[32mPASS\x1b[0m all tests")).toBe("PASS all tests");
  });

  it("connects to window.looperDesktop.terminal, streams output, sends commands and closes on unmount", async () => {
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-1", cwd: "/tmp/repo" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    const onClose = vi.fn();
    await act(async () => {
      root.render(<WorkTerminalDrawer cwd="/tmp/repo" open onClose={onClose} />);
    });
    await settle();

    expect(bridge.open).toHaveBeenCalledWith("/tmp/repo");
    act(() => {
      for (const cb of dataListeners) cb({ sessionId: "term-1", data: "\x1b[36mhello-worktree\x1b[0m\n" });
    });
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

  it("supports multiple tabs, 1-click Resume Agent CLI tab, clear/copy actions, and resize IPC", async () => {
    let seq = 0;
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const resizeCallbacks: Array<() => void> = [];

    class FakeResizeObserver {
      constructor(cb: () => void) {
        resizeCallbacks.push(cb);
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal("ResizeObserver", FakeResizeObserver);

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const resizeMock = vi.fn().mockResolvedValue(true);
    const bridge: DesktopTerminalBridge = {
      open: vi.fn(async (cwd: string) => {
        seq += 1;
        return { ok: true, sessionId: `term-${seq}`, cwd };
      }),
      write: vi.fn().mockResolvedValue(true),
      resize: resizeMock,
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    await act(async () => {
      root.render(
        <WorkTerminalDrawer
          cwd="/tmp/repo"
          open
          onClose={vi.fn()}
          resumeCommand="claude --resume sess-42"
        />,
      );
    });
    await settle();

    // Initial tab is Shell 1.
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(1);
    expect(host.textContent).toContain("Shell 1");

    // Stream output to Shell 1 and trigger ResizeObserver -> bridge.resize.
    act(() => {
      for (const cb of dataListeners) cb({ sessionId: "term-1", data: "out-from-shell-1\n" });
    });
    const pane1Container = host.querySelector<HTMLElement>('[data-terminal-tab-pane="tab-1"] > div')!;
    vi.spyOn(pane1Container, "getBoundingClientRect").mockReturnValue({
      width: 800,
      height: 360,
      top: 0,
      left: 0,
      bottom: 360,
      right: 800,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    });
    await act(async () => {
      for (const cb of resizeCallbacks) cb();
    });
    expect(resizeMock).toHaveBeenCalledWith("term-1", 100, 20);

    // Copy action copies Shell 1 output to clipboard.
    const copyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="复制终端输出"]')!;
    await act(async () => { copyBtn.click(); });
    await settle();
    expect(writeText).toHaveBeenCalledWith("out-from-shell-1\n");

    // Clear action wipes visible output.
    const clearBtn = host.querySelector<HTMLButtonElement>('button[aria-label="清空终端"]')!;
    await act(async () => { clearBtn.click(); });
    expect(host.textContent).not.toContain("out-from-shell-1");

    // Add Shell 2 tab.
    const addBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建终端标签"]')!;
    await act(async () => { addBtn.click(); });
    await settle();
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(2);
    expect(bridge.open).toHaveBeenCalledTimes(2);

    // Open 1-click Resume Agent CLI tab.
    const resumeBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("接管原生 CLI"))!;
    await act(async () => { resumeBtn.click(); });
    await settle();
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(3);
    expect(host.textContent).toContain("Agent CLI");
    expect(bridge.write).toHaveBeenCalledWith("term-3", "claude --resume sess-42\r");

    // Close Shell 2 tab -> closes term-2 without closing the drawer.
    const closeShell2 = host.querySelector<HTMLButtonElement>('button[aria-label="关闭标签 Shell 2"]')!;
    await act(async () => { closeShell2.click(); });
    await settle();
    expect(bridge.close).toHaveBeenCalledWith("term-2");
    expect(host.querySelectorAll('[role="tab"]')).toHaveLength(2);
  });
});
