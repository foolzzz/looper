// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkAccountSwitcher } from "@/components/work-account-switcher";
import * as api from "@/lib/api";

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

    // Reopen and click "保存当前本机登录快照"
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
      el.textContent?.includes("保存当前本机登录快照"),
    );
    expect(snapBtn).toBeDefined();
    await act(async () => {
      snapBtn!.click();
    });
    await flush();

    expect(importMock).toHaveBeenCalledWith("prov-agy-login");
    expect(container.textContent).toContain("已保存本机登录快照「本机快照 C」");
  });
});
