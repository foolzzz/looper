// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  buildCliResumeCommand,
  extractTerminalErrorSnippet,
  stripAnsi,
  TerminalOutputDrainQueue,
  WorkTerminalDrawer,
  type DesktopTerminalBridge,
} from "@/components/work-terminal-drawer";
import * as api from "@/lib/api";
import { LOCALE_STORAGE_KEY } from "@/lib/i18n";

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
  window.localStorage.removeItem(LOCALE_STORAGE_KEY);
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

  it("derives grok and existing native CLI resume commands safely", () => {
    expect(buildCliResumeCommand("grok", "sess_grok-99")).toBe("grok --continue sess_grok-99");
    expect(buildCliResumeCommand("GROK", "  sess.1:2  ")).toBe("grok --continue sess.1:2");
    expect(buildCliResumeCommand("grok", null)).toBe("grok");
    expect(buildCliResumeCommand("grok", "bad; rm -rf /")).toBe("grok");
    expect(buildCliResumeCommand("claude-code", "sess-1")).toBe("claude --resume sess-1");
    expect(buildCliResumeCommand("codex", "thread-1")).toBe("codex resume thread-1");
    expect(buildCliResumeCommand("agy", "ignored")).toBe("agy");
    expect(buildCliResumeCommand("unknown", "sid")).toBeNull();
  });

  it("extracts terminal error snippets cleanly across tracebacks, test failures, fallbacks, and length caps", () => {
    expect(extractTerminalErrorSnippet("")).toBeNull();
    expect(extractTerminalErrorSnippet("\x1b[32m   \x1b[0m\n\n")).toBeNull();
    expect(extractTerminalErrorSnippet("Error: boom", 0)).toBeNull();

    // Strips ANSI and extracts Python traceback from block start through final exception.
    const pyOutput = [
      "collecting tests...",
      "test_ok PASSED",
      "\x1b[31mTraceback (most recent call last):\x1b[0m",
      '  File "app.py", line 14, in <module>',
      "    run()",
      '  File "app.py", line 8, in run',
      '    raise TypeError("bad arg")',
      "\x1b[1;31mTypeError: bad arg\x1b[0m",
    ].join("\n");
    const pySnippet = extractTerminalErrorSnippet(pyOutput);
    expect(pySnippet).toBe(
      [
        "Traceback (most recent call last):",
        '  File "app.py", line 14, in <module>',
        "    run()",
        '  File "app.py", line 8, in run',
        '    raise TypeError("bad arg")',
        "TypeError: bad arg",
      ].join("\n"),
    );

    // Extracts Vitest / Jest FAIL block without earlier passing lines.
    const vitestOutput = [
      "✓ src/ok.test.ts (3)",
      "✓ src/other.test.ts (2)",
      "\x1b[31mFAIL  src/broken.test.tsx > Suite > fails\x1b[0m",
      "AssertionError: expected 1 to be 2",
      "  at src/broken.test.tsx:18:5",
      "Test Files  1 failed (3)",
    ].join("\n");
    const vitestSnippet = extractTerminalErrorSnippet(vitestOutput);
    expect(vitestSnippet).toContain("FAIL  src/broken.test.tsx > Suite > fails");
    expect(vitestSnippet).toContain("AssertionError: expected 1 to be 2");
    expect(vitestSnippet).not.toContain("src/ok.test.ts");

    // Falls back to trailing 40 non-empty lines when no error marker is present.
    const plainLines = Array.from({ length: 55 }, (_, i) => `log-line-${i + 1}`);
    const fallbackSnippet = extractTerminalErrorSnippet(plainLines.join("\n\n"))!;
    const fallbackResultLines = fallbackSnippet.split("\n");
    expect(fallbackResultLines).toHaveLength(40);
    expect(fallbackResultLines[0]).toBe("log-line-16");
    expect(fallbackResultLines[39]).toBe("log-line-55");

    // Respects maxChars cap while retaining error start and final failure message.
    const longError = [
      "Traceback (most recent call last):",
      ...Array.from({ length: 40 }, (_, i) => `  File "mod_${i}.py", line ${i + 1}, in fn_${i}`),
      "TypeError: final-boom",
    ].join("\n");
    const capped = extractTerminalErrorSnippet(longError, 140)!;
    expect(capped.length).toBeLessThanOrEqual(140);
    expect(capped).toContain("Traceback (most recent call last):");
    expect(capped).toContain("TypeError: final-boom");
  });

  it("sends terminal error snippets via onSendToAgent callback and prioritizes active selection", async () => {
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-cb", cwd: "/tmp/repo" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };
    const onSendToAgent = vi.fn().mockResolvedValue(undefined);

    await act(async () => {
      root.render(
        <WorkTerminalDrawer cwd="/tmp/repo" open onClose={vi.fn()} onSendToAgent={onSendToAgent} />,
      );
    });
    await settle();

    const sendBtn = () => host.querySelector<HTMLButtonElement>('button[aria-label="报错发给智能体"]')!;
    expect(sendBtn().disabled).toBe(true);

    act(() => {
      for (const cb of dataListeners) {
        cb({
          sessionId: "term-cb",
          data: "boot ok\n\x1b[31mError: module not found\x1b[0m\nexit code 1\n",
        });
      }
    });
    expect(sendBtn().disabled).toBe(false);

    await act(async () => { sendBtn().click(); });
    await settle();

    expect(onSendToAgent).toHaveBeenCalledTimes(1);
    const sentPrompt = onSendToAgent.mock.calls[0][0] as string;
    expect(sentPrompt).toContain("```text");
    expect(sentPrompt).toContain("Error: module not found");
    expect(sentPrompt).toContain("/tmp/repo");
    expect(host.querySelector('[role="status"]')?.textContent).toContain("已发送报错给智能体");

    // Selection takes priority over full output buffer when present.
    vi.spyOn(window, "getSelection").mockReturnValue({
      toString: () => "\x1b[31mselected-error-line\x1b[0m",
      anchorNode: null,
    } as unknown as Selection);
    await act(async () => { sendBtn().click(); });
    await settle();

    expect(onSendToAgent).toHaveBeenCalledTimes(2);
    expect(onSendToAgent.mock.calls[1][0]).toContain("selected-error-line");
    expect(onSendToAgent.mock.calls[1][0]).not.toContain("module not found");
  });

  it("delivers error snippets to taskId via steer first and falls back to queued sendChat", async () => {
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-task", cwd: "/tmp/repo" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    const sendChatSpy = vi.spyOn(api, "sendChat")
      .mockRejectedValueOnce(new Error("Mid-turn input is off"))
      .mockResolvedValueOnce({ correlation_id: "corr-fallback" });

    await act(async () => {
      root.render(<WorkTerminalDrawer cwd="/tmp/repo" open onClose={vi.fn()} taskId="task-42" />);
    });
    await settle();

    act(() => {
      for (const cb of dataListeners) {
        cb({ sessionId: "term-task", data: "npm ERR! code ENOENT\nnpm ERR! missing script\n" });
      }
    });

    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="报错发给智能体"]')!;
    await act(async () => { sendBtn.click(); });
    await settle();

    expect(sendChatSpy).toHaveBeenCalledTimes(2);
    expect(sendChatSpy.mock.calls[0][0]).toContain("npm ERR! code ENOENT");
    expect(sendChatSpy.mock.calls[0][1]).toBe("task-chat:task-42");
    expect(sendChatSpy.mock.calls[0][3]).toEqual({ kind: "task", task_id: "task-42" });
    expect(sendChatSpy.mock.calls[0][4]).toEqual({ delivery: "steer" });

    expect(sendChatSpy.mock.calls[1][0]).toContain("npm ERR! code ENOENT");
    expect(sendChatSpy.mock.calls[1][1]).toBe("task-chat:task-42");
    expect(sendChatSpy.mock.calls[1][3]).toEqual({ kind: "task", task_id: "task-42" });
    expect(sendChatSpy.mock.calls[1][4]).toBeUndefined();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("已发送报错给智能体");
  });

  it("falls back to copying formatted diagnostic prompt to clipboard when no callback or taskId is provided", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-clip", cwd: "/tmp/repo" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    await act(async () => {
      root.render(<WorkTerminalDrawer cwd="/tmp/repo" open onClose={vi.fn()} />);
    });
    await settle();

    act(() => {
      for (const cb of dataListeners) {
        cb({ sessionId: "term-clip", data: "panic: runtime error: index out of range\n" });
      }
    });

    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Send Error to Agent"]')!;
    expect(sendBtn.disabled).toBe(false);
    await act(async () => { sendBtn.click(); });
    await settle();

    expect(writeText).toHaveBeenCalledTimes(1);
    const copiedPrompt = writeText.mock.calls[0][0] as string;
    expect(copiedPrompt).toContain("Please diagnose and fix the following terminal error");
    expect(copiedPrompt).toContain("```text");
    expect(copiedPrompt).toContain("panic: runtime error: index out of range");
    expect(host.querySelector('[role="status"]')?.textContent).toContain("Error prompt copied to clipboard");
  });

  it("renders worktree app launcher via listApps/openPath with error feedback and supports Copy Path", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const listApps = vi.fn().mockResolvedValue([
      { id: "cursor", label: "Cursor" },
      { id: "vscode", label: "VS Code" },
      { id: "finder", label: "Finder" },
    ]);
    const openPath = vi.fn()
      .mockResolvedValueOnce({ ok: true })
      .mockResolvedValueOnce({ ok: false, error: "VS Code binary not found" });

    const bridge: DesktopTerminalBridge = {
      open: vi.fn().mockResolvedValue({ ok: true, sessionId: "term-app", cwd: "/tmp/worktree-a" }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn(() => () => {}),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = {
      terminal: bridge,
      getContext: vi.fn().mockResolvedValue({
        isDesktop: true,
        isLocalServer: true,
        serverId: "local",
        serverName: "Local",
      }),
      listApps,
      openPath,
    };

    await act(async () => {
      root.render(<WorkTerminalDrawer cwd="/tmp/worktree-a" open onClose={vi.fn()} />);
    });
    await settle();

    expect(listApps).toHaveBeenCalledTimes(1);

    // Copy Path copies cwd directly to clipboard.
    const copyPathBtn = host.querySelector<HTMLButtonElement>('button[aria-label="复制目录"]')!;
    await act(async () => { copyPathBtn.click(); });
    await settle();
    expect(writeText).toHaveBeenCalledWith("/tmp/worktree-a");

    // Default launcher opens first app (Cursor).
    const openCursorBtn = host.querySelector<HTMLButtonElement>('button[aria-label="在 Cursor 中打开"]')!;
    await act(async () => { openCursorBtn.click(); });
    await settle();
    expect(openPath).toHaveBeenCalledWith("/tmp/worktree-a", "cursor");

    // Switch app selector to VS Code and verify inline error feedback on openPath failure.
    const appSelect = host.querySelector<HTMLSelectElement>('select[aria-label="选择打开目录的应用"]')!;
    await act(async () => {
      appSelect.value = "vscode";
      appSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const openVscodeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="在 VS Code 中打开"]')!;
    await act(async () => { openVscodeBtn.click(); });
    await settle();

    expect(openPath).toHaveBeenCalledWith("/tmp/worktree-a", "vscode");
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("VS Code binary not found");
  });

  it("keeps PTY sessions alive across drawer collapse and task switches, and evicts LRU at pool cap", async () => {
    let seq = 0;
    const dataListeners = new Set<(ev: { sessionId: string; data: string }) => void>();
    const bridge: DesktopTerminalBridge = {
      open: vi.fn(async (cwd: string) => {
        seq += 1;
        return { ok: true, sessionId: `term-pool-${seq}`, cwd };
      }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn((cb) => { dataListeners.add(cb); return () => { dataListeners.delete(cb); }; }),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    // Open terminal for task-a.
    await act(async () => {
      root.render(
        <WorkTerminalDrawer taskId="task-a" cwd="/tmp/repo-a" open maxPoolSessions={2} onClose={vi.fn()} />,
      );
    });
    await settle();
    expect(bridge.open).toHaveBeenCalledTimes(1);

    act(() => {
      for (const cb of dataListeners) cb({ sessionId: "term-pool-1", data: "task-a-live-buffer\n" });
    });
    expect(host.textContent).toContain("task-a-live-buffer");

    // Collapse drawer -> PTY stays alive (bridge.close NOT called).
    await act(async () => {
      root.render(
        <WorkTerminalDrawer taskId="task-a" cwd="/tmp/repo-a" open={false} maxPoolSessions={2} onClose={vi.fn()} />,
      );
    });
    await settle();
    expect(bridge.close).not.toHaveBeenCalled();

    // Switch to task-b and open drawer -> opens term-pool-2 without killing term-pool-1.
    await act(async () => {
      root.render(
        <WorkTerminalDrawer taskId="task-b" cwd="/tmp/repo-b" open maxPoolSessions={2} onClose={vi.fn()} />,
      );
    });
    await settle();
    expect(bridge.open).toHaveBeenCalledTimes(2);
    expect(bridge.close).not.toHaveBeenCalled();

    // Switch back to task-a -> restores live buffer instantaneously with 0 new bridge.open calls,
    // and promotes task-a to MRU so task-b becomes the LRU eviction candidate.
    await act(async () => {
      root.render(
        <WorkTerminalDrawer taskId="task-a" cwd="/tmp/repo-a" open maxPoolSessions={2} onClose={vi.fn()} />,
      );
    });
    await settle();
    expect(bridge.open).toHaveBeenCalledTimes(2);
    expect(bridge.close).not.toHaveBeenCalled();
    expect(host.textContent).toContain("task-a-live-buffer");

    // Open task-c at maxPoolSessions=2 -> evicts LRU session (task-b: term-pool-2), keeps task-a alive.
    await act(async () => {
      root.render(
        <WorkTerminalDrawer taskId="task-c" cwd="/tmp/repo-c" open maxPoolSessions={2} onClose={vi.fn()} />,
      );
    });
    await settle();
    expect(bridge.open).toHaveBeenCalledTimes(3);
    expect(bridge.close).toHaveBeenCalledWith("term-pool-2");
    expect(bridge.close).not.toHaveBeenCalledWith("term-pool-1");
  });

  it("drains large PTY output bursts cooperatively within the per-frame time budget", () => {
    let clock = 0;
    const frames: Array<() => void> = [];
    const drained: string[] = [];

    const queue = new TerminalOutputDrainQueue(
      (chunk) => {
        drained.push(chunk);
        // Simulate 5ms write cost per slice so an 8ms budget drains at most 2 slices per frame.
        clock += 5;
      },
      {
        budgetMs: 8,
        sliceChars: 64,
        now: () => clock,
        scheduleFrame: (cb) => {
          frames.push(cb);
          return frames.length;
        },
        cancelFrame: () => {},
      },
    );

    // A 320-char burst splits into five 64-char slices -> schedules frame without blocking synchronously.
    queue.enqueue("A".repeat(64) + "B".repeat(64) + "C".repeat(64) + "D".repeat(64) + "E".repeat(64));
    expect(drained).toHaveLength(0);
    expect(queue.pendingCount()).toBe(5);
    expect(frames).toHaveLength(1);

    // Frame 1 drains 2 slices (10ms >= 8ms budget) and yields the remaining 3 slices to frame 2.
    frames.shift()!();
    expect(drained).toHaveLength(2);
    expect(drained[0][0]).toBe("A");
    expect(drained[1][0]).toBe("B");
    expect(queue.pendingCount()).toBe(3);
    expect(frames).toHaveLength(1);

    // Frame 2 drains 2 more slices (C, D) and schedules frame 3 for E.
    frames.shift()!();
    expect(drained).toHaveLength(4);
    expect(queue.pendingCount()).toBe(1);
    expect(frames).toHaveLength(1);

    // Frame 3 drains the final slice E.
    frames.shift()!();
    expect(drained).toHaveLength(5);
    expect(drained[4][0]).toBe("E");
    expect(queue.pendingCount()).toBe(0);
    expect(frames).toHaveLength(0);

    queue.dispose();
  });

  it("localizes TerminalTabPane placeholder, aria-label, connecting, exited, and error strings in en locale", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    const exitListeners = new Set<(ev: { sessionId: string; code: number | null }) => void>();
    const bridge: DesktopTerminalBridge = {
      open: vi.fn()
        .mockResolvedValueOnce({ ok: true, sessionId: "term-en-1", cwd: "/tmp/en-repo" })
        .mockResolvedValueOnce({ ok: false }),
      write: vi.fn().mockResolvedValue(true),
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn(() => () => {}),
      onExit: vi.fn((cb) => { exitListeners.add(cb); return () => { exitListeners.delete(cb); }; }),
    };
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = { terminal: bridge };

    await act(async () => {
      root.render(<WorkTerminalDrawer taskId="t-en" cwd="/tmp/en-repo" open onClose={vi.fn()} />);
    });
    await settle();

    expect(host.textContent).toContain("Connecting to terminal…");
    const input = host.querySelector<HTMLInputElement>('input[aria-label="Terminal command input"]')!;
    expect(input).not.toBeNull();
    expect(input.placeholder).toBe("Type a command and press Enter…");

    act(() => {
      for (const cb of exitListeners) cb({ sessionId: "term-en-1", code: 0 });
    });
    expect(input.placeholder).toBe("Terminal exited. Click Restart above to reopen.");

    // Failed open shows localized English fallback error message.
    await act(async () => {
      root.render(<WorkTerminalDrawer taskId="t-en-err" cwd="/tmp/en-err" open onClose={vi.fn()} />);
    });
    await settle();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Unable to start local terminal");
  });
});
