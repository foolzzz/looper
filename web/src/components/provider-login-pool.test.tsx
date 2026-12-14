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
  });
});
