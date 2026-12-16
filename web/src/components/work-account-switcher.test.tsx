// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resolvePoolRotationState, WorkAccountSwitcher } from "@/components/work-account-switcher";
import * as api from "@/lib/api";
import { applyLocale } from "@/lib/i18n";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const flush = () =>
  act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });

const SAMPLE_ACCOUNTS: api.ProviderPoolAccount[] = [
  {
    account_id: "acct_aaaaaaaaaaaa",
    provider_id: "prov-agy-login",
    runtime_type: "agy",
    label: "主力账号 A",
    email_hint: "alpha@example.com",
    auth_slot: "unified",
    status: "active",
    priority: 10,
    last_used_at: null,
    last_quota_polled_at: null,
    last_error: "",
    created_at: null,
    cooldowns: [],
    windows: [
      {
        window_name: "agy_gemini_models_5h",
        quota_group: "gemini",
        status: "allowed",
        utilization: 0.2,
        resets_at: null,
        window_minutes: 300,
        source: "agy_usage",
        observed_at: null,
      },
    ],
  },
  {
    account_id: "acct_bbbbbbbbbbbb",
    provider_id: "prov-agy-login",
    runtime_type: "agy",
    label: "备用账号 B",
    email_hint: "beta@example.com",
    auth_slot: "unified",
    status: "active",
    priority: 20,
    last_used_at: null,
    last_quota_polled_at: null,
    last_error: "",
    created_at: null,
    cooldowns: [],
    windows: [],
  },
];

describe("WorkAccountSwitcher", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("stays invisible when sessionKey is omitted or pool API fails", async () => {
    await act(async () => {
      root.render(<WorkAccountSwitcher />);
    });
    await flush();
    expect(container.innerHTML).toBe("");

    vi.spyOn(api, "fetchProviderPoolAccounts").mockRejectedValue(new Error("unavailable"));
    vi.spyOn(api, "getSessionPoolAccount").mockRejectedValue(new Error("unavailable"));
    await act(async () => {
      root.render(<WorkAccountSwitcher sessionKey="manager:main" providerId="prov-agy-login" />);
    });
    await flush();
    expect(container.innerHTML).toBe("");
  });

  it("hot-switches accounts via pin_session_account, supports Auto Pool, and saves host login snapshot", async () => {
    const fetchMock = vi.spyOn(api, "fetchProviderPoolAccounts").mockResolvedValue(SAMPLE_ACCOUNTS);
    vi.spyOn(api, "getSessionPoolAccount").mockResolvedValue({
      session_key: "manager:op-42",
      account_id: null,
    });
    const pinMock = vi.spyOn(api, "pinSessionPoolAccount").mockImplementation(async (sk, aid) => ({
      session_key: sk,
      account_id: aid,
    }));
    const importMock = vi.spyOn(api, "importHostPoolAccount").mockResolvedValue({
      account: {
        ...SAMPLE_ACCOUNTS[0],
        account_id: "acct_cccccccccccc",
        label: "本机快照 C",
        email_hint: "host@example.com",
      },
      imported_from: "file:unified",
    });

    await act(async () => {
      root.render(
        <WorkAccountSwitcher
          sessionKey="manager:op-42"
          providerId="prov-agy-login"
          runtimeType="agy"
        />,
      );
    });
    await flush();

    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]');
    expect(trigger).not.toBeNull();
    expect(trigger!.textContent).toContain("自动轮转");

    // Open dropdown and hot-switch to 备用账号 B
    await act(async () => {
      trigger!.click();
    });
    await flush();

    expect(container.textContent).toContain("自动轮转 (Auto Pool)");
    expect(container.textContent).toContain("主力账号 A");
    expect(container.textContent).toContain("备用账号 B");
    expect(container.querySelector('a[href="#settings/providers"]')).not.toBeNull();

    const optionB = [...container.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((el) =>
      el.textContent?.includes("备用账号 B"),
    );
    expect(optionB).toBeDefined();
    await act(async () => {
      optionB!.click();
    });
    await flush();

    expect(pinMock).toHaveBeenCalledWith("manager:op-42", "acct_bbbbbbbbbbbb");
    expect(container.textContent).toContain("已热切换至 备用账号 B，不影响其他运行中会话");
    expect(container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]')!.textContent).toContain(
      "备用账号 B",
    );

    // Reopen and switch back to Auto Pool
    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]')!.click();
    });
    await flush();

    const autoOpt = [...container.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((el) =>
      el.textContent?.includes("自动轮转 (Auto Pool)"),
    );
    await act(async () => {
      autoOpt!.click();
    });
    await flush();
    expect(pinMock).toHaveBeenLastCalledWith("manager:op-42", null);

    // Reopen and click "+ 导入本机登录"
    fetchMock.mockResolvedValue([
      ...SAMPLE_ACCOUNTS,
      {
        ...SAMPLE_ACCOUNTS[0],
        account_id: "acct_cccccccccccc",
        label: "本机快照 C",
        email_hint: "host@example.com",
      },
    ]);
    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]')!.click();
    });
    await flush();

    const snapBtn = [...container.querySelectorAll<HTMLButtonElement>("button")].find((el) =>
      el.textContent?.includes("+ 导入本机登录"),
    );
    expect(snapBtn).toBeDefined();
    await act(async () => {
      snapBtn!.click();
    });
    await flush();

    expect(importMock).toHaveBeenCalledWith("prov-agy-login");
    expect(container.textContent).toContain("已导入本机登录「本机快照 C」");
  });

  it("starts isolated browser OAuth login from dropdown, refreshes list on completion, and switches immediately", async () => {
    vi.useFakeTimers();
    const newAccount: api.ProviderPoolAccount = {
      ...SAMPLE_ACCOUNTS[0],
      account_id: "acct_dddddddddddd",
      label: "gamma@example.com",
      email_hint: "gamma@example.com",
      priority: 100,
    };
    const fetchMock = vi
      .spyOn(api, "fetchProviderPoolAccounts")
      .mockResolvedValueOnce(SAMPLE_ACCOUNTS)
      .mockResolvedValueOnce([...SAMPLE_ACCOUNTS, newAccount]);
    vi.spyOn(api, "getSessionPoolAccount").mockResolvedValue({
      session_key: "manager:op-77",
      account_id: null,
    });
    const startMock = vi.spyOn(api, "startPoolOAuthLogin").mockResolvedValue({
      job_id: "oauth_quick1",
      provider_id: "prov-agy-login",
      runtime_type: "agy",
      state: "awaiting_auth",
      auth_url: "https://accounts.google.com/o/oauth2/v2/auth?state=quick1",
      message: "已在浏览器发起隔离登录（也可点击下方链接完成授权）",
      needs_code: false,
    });
    const pollMock = vi.spyOn(api, "pollPoolOAuthLogin").mockResolvedValue({
      job_id: "oauth_quick1",
      state: "completed",
      auth_url: "https://accounts.google.com/o/oauth2/v2/auth?state=quick1",
      account_id: "acct_dddddddddddd",
      message: "已成功导入账号「gamma@example.com」",
      error: null,
      needs_code: false,
    });
    const pinMock = vi.spyOn(api, "pinSessionPoolAccount").mockResolvedValue({
      session_key: "manager:op-77",
      account_id: "acct_dddddddddddd",
    });

    await act(async () => {
      root.render(
        <WorkAccountSwitcher
          sessionKey="manager:op-77"
          providerId="prov-agy-login"
          runtimeType="agy"
        />,
      );
    });
    await flush();

    // Open dropdown and click "+ 登录新账号"
    await act(async () => {
      container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]')!.click();
    });
    await flush();

    const loginBtn = [...container.querySelectorAll<HTMLButtonElement>("button")].find((el) =>
      el.textContent?.includes("+ 登录新账号"),
    );
    expect(loginBtn).toBeDefined();

    await act(async () => {
      loginBtn!.click();
    });
    await flush();

    expect(startMock).toHaveBeenCalledWith("prov-agy-login", { mode: "browser" });
    const link = container.querySelector<HTMLAnchorElement>(
      'a[href="https://accounts.google.com/o/oauth2/v2/auth?state=quick1"]',
    );
    expect(link).not.toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1300);
    });
    await flush();

    expect(pollMock).toHaveBeenCalledWith("oauth_quick1", expect.any(AbortSignal));
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // New account appears highlighted right inside the dropdown and can be clicked to switch
    const newOption = [...container.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((el) =>
      el.textContent?.includes("gamma@example.com"),
    );
    expect(newOption).toBeDefined();
    expect(newOption!.getAttribute("data-highlighted")).toBe("true");

    await act(async () => {
      newOption!.click();
    });
    await flush();

    expect(pinMock).toHaveBeenCalledWith("manager:op-77", "acct_dddddddddddd");
    expect(container.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话 OAuth 账号"]')!.textContent).toContain(
      "gamma@example.com",
    );
  });

  it("renders a subtle account rotation pill with hover detail when the pool rotates or uses pooled accounts", async () => {
    const cooledPrimary: api.ProviderPoolAccount = {
      ...SAMPLE_ACCOUNTS[0],
      cooldowns: [
        {
          quota_group: "gemini",
          reason: "rate_limited",
          cooldown_until: "2026-10-16T01:00:00Z",
          until_known: true,
          backoff_step: 1,
        },
      ],
    };
    const backupActive: api.ProviderPoolAccount = {
      ...SAMPLE_ACCOUNTS[1],
      last_used_at: "2026-10-16T00:05:00Z",
    };

    // Pure helper verifies rotated state when primary is cooling down.
    const rotation = resolvePoolRotationState([cooledPrimary, backupActive], null);
    expect(rotation.mode).toBe("rotated");
    expect(rotation.activeAccount?.account_id).toBe("acct_bbbbbbbbbbbb");
    expect(rotation.rotatedFromLabel).toBe("主力账号 A");
    expect(rotation.rotatedReason).toBe("cooldown");

    vi.spyOn(api, "fetchProviderPoolAccounts").mockResolvedValue([cooledPrimary, backupActive]);
    vi.spyOn(api, "getSessionPoolAccount").mockResolvedValue({
      session_key: "manager:main",
      account_id: null,
    });

    act(() => { applyLocale("zh"); });
    await act(async () => {
      root.render(
        <WorkAccountSwitcher
          sessionKey="manager:main"
          providerId="prov-agy-login"
          runtimeType="agy"
        />,
      );
    });
    await flush();

    const pill = container.querySelector<HTMLButtonElement>("[data-account-rotation-pill]")!;
    expect(pill).not.toBeNull();
    expect(pill.dataset.rotationMode).toBe("rotated");
    expect(pill.textContent).toContain("备用账号 B");
    expect(pill.getAttribute("title")).toContain("主力账号 A");
    expect(pill.getAttribute("title")).toContain("备用账号 B");
    expect(pill.getAttribute("title")).toContain("冷却中");

    // Clicking the subtle pill opens the account selector dropdown without jarring banners.
    await act(async () => { pill.click(); });
    await flush();
    expect(container.querySelector('[role="listbox"]')).not.toBeNull();

    // English locale renders localized hover detail.
    act(() => { applyLocale("en"); });
    await flush();
    const enPill = container.querySelector<HTMLButtonElement>("[data-account-rotation-pill]")!;
    expect(enPill.getAttribute("title")).toContain("Pool auto-rotated");
    expect(enPill.getAttribute("title")).toContain("cooling down");
  });
});
