// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkMessageRow } from "@/components/work-activity-feed";
import { ProviderLoginPool } from "@/components/provider-login-pool";
import { ComposerProfilePill } from "@/components/composer-profile-pill";
import {
  WorkTerminalDrawer,
  buildCliResumeCommand,
  type DesktopTerminalBridge,
} from "@/components/work-terminal-drawer";
import * as api from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle(ticks = 6) {
  for (let i = 0; i < ticks; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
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
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("Manager message forking", () => {
  it("renders a fork button when onFork is supplied and invokes it with the message", async () => {
    const onFork = vi.fn();
    const message = { id: "msg-42", role: "assistant", content: "Here is the architecture plan." };
    await act(async () => {
      root.render(<WorkMessageRow message={message} onFork={onFork} />);
    });

    const forkBtn = host.querySelector<HTMLButtonElement>('button[aria-label="分叉会话"]');
    expect(forkBtn).not.toBeNull();
    await act(async () => {
      forkBtn!.click();
    });
    expect(onFork).toHaveBeenCalledTimes(1);
    expect(onFork).toHaveBeenCalledWith(message);
  });

  it("hides the fork button when streaming or when onFork is omitted", async () => {
    await act(async () => {
      root.render(
        <WorkMessageRow
          message={{ id: "m-1", role: "assistant", content: "Working…", streaming: true }}
          onFork={vi.fn()}
        />,
      );
    });
    expect(host.querySelector('button[aria-label="分叉会话"]')).toBeNull();

    await act(async () => {
      root.render(<WorkMessageRow message={{ id: "m-2", role: "user", content: "Hello" }} />);
    });
    expect(host.querySelector('button[aria-label="分叉会话"]')).toBeNull();
  });
});

describe("ProviderLoginPool isolated OAuth flow", () => {
  it("starts isolated OAuth login, shows auth URL, polls until completed and refreshes accounts", async () => {
    vi.useFakeTimers();
    const account: api.ProviderPoolAccount = {
      account_id: "acct_111122223333",
      provider_id: "prov-agy-login",
      runtime_type: "agy",
      label: "Work Agy",
      email_hint: "work@example.com",
      auth_slot: "unified",
      status: "active",
      priority: 100,
      last_used_at: null,
      last_quota_polled_at: null,
      last_error: "",
      created_at: null,
      cooldowns: [],
      windows: [],
    };
    const fetchMock = vi
      .spyOn(api, "fetchProviderPoolAccounts")
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([account]);
    const startMock = vi.spyOn(api, "startPoolOAuthLogin").mockResolvedValue({
      job_id: "oauth_abc123",
      provider_id: "prov-agy-login",
      runtime_type: "agy",
      state: "awaiting_auth",
      auth_url: "https://auth.example.com/login?state=1",
      message: "请打开下方授权链接完成登录",
    });
    const pollMock = vi.spyOn(api, "pollPoolOAuthLogin").mockResolvedValue({
      job_id: "oauth_abc123",
      state: "completed",
      auth_url: "https://auth.example.com/login?state=1",
      account_id: "acct_111122223333",
      message: "已成功导入账号「Work Agy」",
      error: null,
    });

    await act(async () => {
      root.render(<ProviderLoginPool providerId="prov-agy-login" providerName="Agy Login" />);
    });
    await settle();

    const oauthBtn = [...host.querySelectorAll("button")].find((btn) =>
      btn.textContent?.includes("浏览器登录新账号"),
    );
    expect(oauthBtn).toBeDefined();

    await act(async () => {
      oauthBtn!.click();
    });
    await settle();

    expect(startMock).toHaveBeenCalledWith("prov-agy-login", { mode: "browser" });
    const link = host.querySelector<HTMLAnchorElement>('a[href="https://auth.example.com/login?state=1"]');
    expect(link).not.toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1300);
    });
    await settle();

    expect(pollMock).toHaveBeenCalledWith("oauth_abc123", expect.any(AbortSignal));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("Work Agy");
  });
});

describe("ComposerProfilePill per-session account pinning", () => {
  it("shows account selector when pooled accounts exist and pins selected account", async () => {
    vi.spyOn(api, "fetchManagerSession").mockResolvedValue({
      session: { active: true, runtime: "agy", profile_id: "prof-1" },
      selected: null,
      effective: {
        profile: {
          profile_id: "prof-1",
          name: "Default Agy",
          runtime: "agy",
          provider: "prov-agy-login",
          model: "gemini-pro",
          effort: null,
        },
        source: "system",
      },
      problem: null,
      follow_settings: { name: "Default Agy", effect: "current" },
      choices: [
        {
          number: 1,
          profile_id: "prof-1",
          name: "Default Agy",
          runtime: "agy",
          provider: "prov-agy-login",
          model: "gemini-pro",
          effect: "current",
          problem: null,
        },
      ],
    });
    vi.spyOn(api, "fetchProviderPoolAccounts").mockResolvedValue([
      {
        account_id: "acct_aaaa1111bbbb",
        provider_id: "prov-agy-login",
        runtime_type: "agy",
        label: "主力账号",
        email_hint: "main@example.com",
        auth_slot: "unified",
        status: "active",
        priority: 10,
        last_used_at: null,
        last_quota_polled_at: null,
        last_error: "",
        created_at: null,
        cooldowns: [],
        windows: [],
      },
    ]);
    vi.spyOn(api, "getSessionPoolAccount").mockResolvedValue({
      session_key: "manager:op-session-1",
      account_id: null,
    });
    const pinMock = vi.spyOn(api, "pinSessionPoolAccount").mockResolvedValue({
      session_key: "manager:op-session-1",
      account_id: "acct_aaaa1111bbbb",
    });

    await act(async () => {
      root.render(<ComposerProfilePill managerId="manager" sessionId="op-session-1" />);
    });
    await settle();

    const accountBtn = host.querySelector<HTMLButtonElement>('button[aria-label="选择当前会话登录账号"]');
    expect(accountBtn).not.toBeNull();
    expect(accountBtn!.textContent).toContain("自动轮转");

    await act(async () => {
      accountBtn!.click();
    });
    await settle();

    const option = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((el) =>
      el.textContent?.includes("主力账号"),
    );
    expect(option).toBeDefined();

    await act(async () => {
      option!.click();
    });
    await settle();

    expect(pinMock).toHaveBeenCalledWith("manager:op-session-1", "acct_aaaa1111bbbb");
    expect(host.querySelector<HTMLButtonElement>('button[aria-label="选择当前会话登录账号"]')!.textContent).toContain(
      "主力账号",
    );
  });
});

describe("WorkTerminalDrawer native CLI handoff", () => {
  it("derives safe native CLI resume commands per runtime", () => {
    expect(buildCliResumeCommand("claude-code", "sess_abc-123")).toBe("claude --resume sess_abc-123");
    expect(buildCliResumeCommand("codex", "thread_42")).toBe("codex resume thread_42");
    expect(buildCliResumeCommand("agy", "ignored-sid")).toBe("agy");
    expect(buildCliResumeCommand("claude-code", "bad; rm -rf /")).toBe("claude");
    expect(buildCliResumeCommand("unknown-runtime", "sid")).toBeNull();
  });

  it("writes the resume command with carriage return when clicking 接管原生 CLI", async () => {
    const writeMock = vi.fn().mockResolvedValue(true);
    const openMock = vi.fn().mockResolvedValue({ ok: true, sessionId: "pty-99", cwd: "/tmp/work" });
    const bridge: DesktopTerminalBridge = {
      open: openMock,
      write: writeMock,
      close: vi.fn().mockResolvedValue(true),
      onData: vi.fn(() => () => {}),
      onExit: vi.fn(() => () => {}),
    };
    (window as unknown as { looperDesktop?: { terminal: DesktopTerminalBridge } }).looperDesktop = {
      terminal: bridge,
    };

    await act(async () => {
      root.render(
        <WorkTerminalDrawer
          cwd="/tmp/work"
          open={true}
          onClose={vi.fn()}
          resumeCommand="claude --resume sess-77"
        />,
      );
    });
    await settle();

    expect(openMock).toHaveBeenCalledWith("/tmp/work");

    const handoffBtn = [...host.querySelectorAll("button")].find((btn) =>
      btn.textContent?.includes("接管原生 CLI"),
    );
    expect(handoffBtn).toBeDefined();

    await act(async () => {
      handoffBtn!.click();
    });
    await settle();

    expect(writeMock).toHaveBeenCalledWith("pty-99", "claude --resume sess-77\r");
  });
});
