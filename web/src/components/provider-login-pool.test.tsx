// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProviderLoginPool } from "@/components/provider-login-pool";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });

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

function mockV1(handler: (path: string, body: Record<string, unknown>) => unknown) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const body = init?.body ? JSON.parse(String(init.body)) : {};
    const result = handler(url, body);
    return new Response(JSON.stringify({ status: "ok", result }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }));
}

describe("ProviderLoginPool", () => {
  it("renders pooled accounts with quota bars, cooldowns, and supports host import and clear cooldown", async () => {
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    let accounts = [
      {
        account_id: "acct_111111111111",
        provider_id: "prov-agy-login",
        runtime_type: "agy",
        label: "Primary Agy",
        email_hint: "dev1@example.com",
        auth_slot: "unified",
        status: "active",
        priority: 10,
        last_used_at: "2026-12-14T12:00:00+00:00",
        last_quota_polled_at: "2026-12-14T12:05:00+00:00",
        last_error: "",
        created_at: "2026-12-14T10:00:00+00:00",
        cooldowns: [
          {
            quota_group: "3p",
            reason: "rate_limit",
            cooldown_until: "2026-12-14T14:00:00+00:00",
            until_known: true,
            backoff_step: 0,
          },
        ],
        windows: [
          {
            window_name: "agy_gemini_models_5h",
            quota_group: "gemini",
            status: "allowed",
            utilization: 0.25,
            resets_at: "2026-12-14T16:00:00+00:00",
            window_minutes: 300,
            source: "agy_usage",
            observed_at: "2026-12-14T12:05:00+00:00",
          },
        ],
      },
    ];

    mockV1((path, body) => {
      calls.push({ path, body });
      if (path === "/api/v1/provider_pool/list") return { accounts };
      if (path === "/api/v1/provider_pool/clear_cooldown") {
        accounts = [{ ...accounts[0], cooldowns: [] }];
        return { account: accounts[0] };
      }
      if (path === "/api/v1/provider_pool/import_host") {
        const added = {
          ...accounts[0],
          account_id: "acct_222222222222",
          label: "Backup Agy",
          email_hint: "dev2@example.com",
          cooldowns: [],
        };
        accounts = [...accounts, added];
        return { account: added, imported_from: "keychain:unified" };
      }
      return {};
    });

    await act(async () => {
      root.render(<ProviderLoginPool providerId="prov-agy-login" providerName="agy-login" />);
    });
    await flush();

    expect(container.textContent).toContain("Primary Agy");
    expect(container.textContent).toContain("unified");
    expect(container.textContent).toContain("Cooling down");
    expect(container.textContent).toContain("25% used");
    expect(container.textContent).toContain("looper provider-pool login --provider prov-agy-login");

    const clearBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Clear cooldown"),
    );
    expect(clearBtn).toBeTruthy();
    await act(async () => { clearBtn!.click(); });
    await flush();

    expect(calls.some((c) => c.path === "/api/v1/provider_pool/clear_cooldown")).toBe(true);
    expect(container.textContent).not.toContain("Cooling down");

    const importBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Import host login"),
    );
    await act(async () => { importBtn!.click(); });
    await flush();

    expect(calls.some((c) => c.path === "/api/v1/provider_pool/import_host")).toBe(true);
    expect(container.textContent).toContain("Backup Agy");
    expect(container.textContent).toContain("浏览器登录新账号 (隔离，不影响当前登录)");
    expect(container.textContent).toContain("授权码登录 (远端无浏览器)");
    expect(container.textContent).toContain("导入本机当前 AGY 登录");
    expect(container.textContent).toContain("进程级隔离热切换");
  });

  it("supports AGY code-mode login with oauth_submit_code and highlights the newly imported account", async () => {
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    let accounts: Record<string, unknown>[] = [];

    mockV1((path, body) => {
      calls.push({ path, body });
      if (path === "/api/v1/provider_pool/list") return { accounts };
      if (path === "/api/v1/provider_pool/oauth_start") {
        return {
          job_id: "oauth_code99",
          provider_id: "prov-agy-login",
          runtime_type: "agy",
          state: "awaiting_auth",
          auth_url: "https://accounts.google.com/o/oauth2/v2/auth?state=code99",
          message: "请打开下方授权链接完成登录，并将授权码粘贴到下方提交",
          needs_code: true,
        };
      }
      if (path === "/api/v1/provider_pool/oauth_submit_code") {
        accounts = [
          {
            account_id: "acct_333333333333",
            provider_id: "prov-agy-login",
            runtime_type: "agy",
            label: "remote@example.com",
            email_hint: "remote@example.com",
            auth_slot: "unified",
            status: "active",
            priority: 100,
            last_used_at: null,
            last_quota_polled_at: null,
            last_error: "",
            created_at: null,
            cooldowns: [],
            windows: [],
          },
        ];
        return {
          job_id: "oauth_code99",
          state: "completed",
          auth_url: "https://accounts.google.com/o/oauth2/v2/auth?state=code99",
          account_id: "acct_333333333333",
          message: "已成功导入账号「remote@example.com」",
          error: null,
          needs_code: true,
        };
      }
      if (path === "/api/v1/profiles/list") return { profiles: [] };
      if (path === "/api/v1/provider_pool/profile_bindings") return { bindings: {} };
      return {};
    });

    await act(async () => {
      root.render(
        <ProviderLoginPool providerId="prov-agy-login" providerName="agy-login" runtimeType="agy" />,
      );
    });
    await flush();

    const codeLoginBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("授权码登录 (远端无浏览器)"),
    );
    expect(codeLoginBtn).toBeTruthy();

    await act(async () => {
      codeLoginBtn!.click();
    });
    await flush();

    expect(
      calls.some(
        (c) =>
          c.path === "/api/v1/provider_pool/oauth_start" &&
          c.body.provider_id === "prov-agy-login" &&
          c.body.mode === "code",
      ),
    ).toBe(true);

    const codeInput = container.querySelector<HTMLInputElement>('input[aria-label="粘贴 OAuth 授权码"]');
    expect(codeInput).not.toBeNull();
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    await act(async () => {
      nativeSetter?.call(codeInput, "4/0A-sample-code");
      codeInput!.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();

    const submitBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("提交授权码"),
    );
    expect(submitBtn).toBeTruthy();
    await act(async () => {
      submitBtn!.click();
    });
    await flush();

    expect(
      calls.some(
        (c) =>
          c.path === "/api/v1/provider_pool/oauth_submit_code" &&
          c.body.job_id === "oauth_code99" &&
          c.body.code === "4/0A-sample-code",
      ),
    ).toBe(true);
    expect(container.textContent).toContain("remote@example.com");
    const highlightedRow = container.querySelector('li[data-highlighted="true"]');
    expect(highlightedRow).not.toBeNull();
    expect(highlightedRow!.textContent).toContain("remote@example.com");
  });

  it("renders Agent Profile default account binding section and calls bind_profile_account", async () => {
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    const accounts = [
      {
        account_id: "acct_111111111111",
        provider_id: "prov-agy-login",
        runtime_type: "agy",
        label: "Primary Agy",
        email_hint: "dev1@example.com",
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
    ];
    let bindings: Record<string, string> = {};

    mockV1((path, body) => {
      calls.push({ path, body });
      if (path === "/api/v1/provider_pool/list") return { accounts };
      if (path === "/api/v1/profiles/list") {
        return {
          profiles: [
            {
              profile_id: "prof-agy-main",
              name: "Agy Main",
              model: { model_id: "m-1", name: "gemini-4", protocol: "openai-responses", provider_id: "prov-agy-login" },
              provider: { provider_id: "prov-agy-login", name: "agy-login", vendor_type: "google", auth: "oauth", enabled: true },
              runtime_type: "agy",
            },
          ],
        };
      }
      if (path === "/api/v1/provider_pool/profile_bindings") return { bindings };
      if (path === "/api/v1/provider_pool/bind_profile_account") {
        const pid = String(body.profile_id);
        const aid = body.account_id ? String(body.account_id) : null;
        if (aid) bindings = { ...bindings, [pid]: aid };
        else {
          const next = { ...bindings };
          delete next[pid];
          bindings = next;
        }
        return { profile_id: pid, account_id: aid };
      }
      return {};
    });

    await act(async () => {
      root.render(<ProviderLoginPool providerId="prov-agy-login" providerName="agy-login" />);
    });
    await flush();

    expect(container.textContent).toContain("Agent Profile 默认账号绑定");
    const select = container.querySelector<HTMLSelectElement>('select[aria-label="为 Agy Main 绑定默认账号"]');
    expect(select).not.toBeNull();
    expect(select!.value).toBe("");

    await act(async () => {
      select!.value = "acct_111111111111";
      select!.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();

    expect(
      calls.some(
        (c) =>
          c.path === "/api/v1/provider_pool/bind_profile_account" &&
          c.body.profile_id === "prof-agy-main" &&
          c.body.account_id === "acct_111111111111",
      ),
    ).toBe(true);
    expect(container.textContent).toContain("已将 Profile「Agy Main」默认绑定至「Primary Agy」");
  });

  it("formats Claude & GPT labels accurately, sorts Gemini first, toggles remaining/used, and auto-polls stale quota once", async () => {
    window.localStorage.clear();
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    const staleAccounts = [
      {
        account_id: "acct_aaaaaaaaaaaa",
        provider_id: "prov-agy-login",
        runtime_type: "agy",
        label: "sample@example.com",
        email_hint: "sample@example.com",
        auth_slot: "unified",
        status: "active",
        priority: 100,
        last_used_at: "2026-12-16T00:31:32+00:00",
        last_quota_polled_at: "2026-12-16T00:30:00+00:00",
        last_error: "",
        created_at: "2026-12-16T00:00:00+00:00",
        cooldowns: [],
        windows: [
          {
            window_name: "agy_claude_and_gpt_models_5h",
            quota_group: "3p",
            status: "allowed",
            utilization: 0.0,
            resets_at: null,
            window_minutes: 300,
            source: "agy_usage",
            observed_at: "2026-12-16T00:30:00+00:00",
          },
          {
            window_name: "agy_claude_and_gpt_models_weekly",
            quota_group: "3p",
            status: "allowed",
            utilization: 0.0,
            resets_at: null,
            window_minutes: 10080,
            source: "agy_usage",
            observed_at: "2026-12-16T00:30:00+00:00",
          },
          {
            window_name: "agy_gemini_models_weekly",
            quota_group: "gemini",
            status: "warning",
            utilization: 0.97,
            resets_at: "2099-12-18T03:03:28+00:00",
            window_minutes: 10080,
            source: "agy_usage",
            observed_at: "2026-12-16T00:30:00+00:00",
          },
          {
            window_name: "agy_gemini_models_5h",
            quota_group: "gemini",
            status: "allowed",
            utilization: 0.12,
            resets_at: "2099-12-16T03:51:24+00:00",
            window_minutes: 300,
            source: "agy_usage",
            observed_at: "2026-12-16T00:30:00+00:00",
          },
        ],
      },
    ];

    mockV1((path, body) => {
      calls.push({ path, body });
      if (path === "/api/v1/provider_pool/list") return { accounts: staleAccounts };
      if (path === "/api/v1/provider_pool/poll_usage") return { accounts: staleAccounts };
      if (path === "/api/v1/profiles/list") return { profiles: [] };
      if (path === "/api/v1/provider_pool/profile_bindings") return { bindings: {} };
      return {};
    });

    await act(async () => {
      root.render(<ProviderLoginPool providerId="prov-agy-login" providerName="agy-login" runtimeType="agy" />);
    });
    await flush();

    // Auto-polled stale quota exactly once on mount.
    expect(calls.filter((c) => c.path === "/api/v1/provider_pool/poll_usage")).toHaveLength(1);

    const bars = Array.from(container.querySelectorAll<HTMLElement>('[role="progressbar"]'));
    expect(bars.map((b) => b.getAttribute("aria-label"))).toEqual([
      "Gemini Models · 5h",
      "Gemini Models · Weekly",
      "Claude & GPT Models · 5h",
      "Claude & GPT Models · Weekly",
    ]);
    expect(container.textContent).not.toContain("And Gpt Models");
    expect(container.textContent).toContain("剩余 88% (12% used)");
    expect(container.textContent).toContain("剩余 3% (97% used)");
    expect(container.textContent).toContain("剩余 100% (0% used) · 未使用");
    expect(bars[0].getAttribute("aria-valuenow")).toBe("88");
    expect(bars[1].getAttribute("aria-valuenow")).toBe("3");

    // Toggle to "used" display mode and verify persistence.
    const usedBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("显示已用"),
    );
    expect(usedBtn).toBeTruthy();
    await act(async () => { usedBtn!.click(); });
    await flush();

    expect(window.localStorage.getItem("looper.pool.quotaDisplayMode")).toBe("used");
    expect(container.textContent).toContain("12% used (剩余 88%)");
    expect(bars[0].getAttribute("aria-valuenow")).toBe("12");
    expect(bars[1].getAttribute("aria-valuenow")).toBe("97");
  });
});
