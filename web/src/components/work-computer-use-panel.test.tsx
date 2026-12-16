// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BrowserSettingsSection } from "@/components/browser-settings";
import { DesktopApprovalBanner } from "@/components/desktop-approval-banner";
import { WorkComputerUsePanel } from "@/components/work-computer-use-panel";
import { applyLocale } from "@/lib/i18n";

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
  window.localStorage.clear();
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
  delete (window as unknown as { looperDesktop?: unknown }).looperDesktop;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("WorkComputerUsePanel", () => {
  it("renders graceful bilingual disabled guide linking to #settings/browser on 404", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({ status: "error", error: { code: "not_found", message: "browser disabled" } }, { status: 404 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<WorkComputerUsePanel taskId="task-404" pollIntervalMs={60_000} />);
    });
    await settle();

    expect(host.querySelector("[data-computer-use-state='disabled']")).toBeTruthy();
    expect(host.textContent).toContain("前往开启受控浏览器与桌面操控");
    const link = host.querySelector<HTMLAnchorElement>('a[href="#settings/browser"]');
    expect(link).toBeTruthy();

    // Switching to English updates copy dynamically.
    act(() => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Enable Managed Browser & Desktop Control");
  });

  it("handles pending browser write, desktop grant, and desktop confirmation with digests and hashes", async () => {
    const calls: { url: string; body?: Record<string, unknown> }[] = [];
    let browserConfirmations = [
      {
        confirmation_id: "bc-1",
        session_id: 11,
        action_id: 101,
        tool: "browser_click",
        effect: "activate",
        level: "outside",
        tab: "t1",
        url: "http://127.0.0.1:5173/checkout",
        snapshot_hash: "snap-1",
        args_digest: "digest-xyz-789",
        summary: "Click Submit Order button",
      },
    ];
    let desktopGrants = [
      {
        grant_request_id: "dg-1",
        bundle_id: "com.apple.Notes",
        scope: "control",
        owner_key: "task:t-9",
        expires_at: 999_999,
      },
    ];
    let desktopConfirmations = [
      {
        confirmation_id: "dc-1",
        binding_hash: "bind-hash-456",
        effect: "submit",
        bundle_id: "com.apple.Notes",
        ref: "e7",
        role: "AXButton",
        is_secure: false,
        requires_foreground: true,
        model_stated_purpose: "Save updated draft note",
        bound_arguments: {},
        owner_key: "task:t-9",
        expires_at: 999_999,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
        calls.push({ url: String(url), body });
        if (String(url) === "/api/v1/browser/sessions_list") {
          return Response.json({ status: "ok", result: { sessions: [] } });
        }
        if (String(url) === "/api/v1/browser/confirmations_list") {
          return Response.json({ status: "ok", result: { confirmations: browserConfirmations } });
        }
        if (String(url) === "/api/v1/browser/desktop_pending_list") {
          return Response.json({
            status: "ok",
            result: { grants: desktopGrants, confirmations: desktopConfirmations },
          });
        }
        if (String(url) === "/api/v1/browser/confirm") {
          browserConfirmations = [];
          return Response.json({ status: "ok", result: { ok: true } });
        }
        if (String(url) === "/api/v1/browser/desktop_grant_decide") {
          desktopGrants = [];
          return Response.json({ status: "ok", result: { status: "ok" } });
        }
        if (String(url) === "/api/v1/browser/desktop_confirm") {
          desktopConfirmations = [];
          return Response.json({ status: "ok", result: { status: "ok" } });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(<WorkComputerUsePanel taskId="t-9" pollIntervalMs={60_000} />);
    });
    await settle();

    expect(calls.some((c) => c.url === "/api/v1/browser/sessions_list" && c.body?.task_id === "t-9")).toBe(true);
    expect(host.textContent).toContain("待审批操控请求 (3)");
    expect(host.textContent).toContain("http://127.0.0.1:5173/checkout");
    expect(host.textContent).toContain("com.apple.Notes");
    expect(host.textContent).toContain("Save updated draft note");

    // Approve Mode A browser write confirmation with expected_args_digest.
    const browserCard = host.querySelector<HTMLElement>('[data-pending-browser-confirm="bc-1"]')!;
    const approveBrowserBtn = [...browserCard.querySelectorAll("button")].find((b) => b.textContent === "批准")!;
    await act(async () => {
      approveBrowserBtn.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/confirm" &&
          c.body?.confirmation_id === "bc-1" &&
          c.body?.decision === "approve" &&
          c.body?.expected_args_digest === "digest-xyz-789",
      ),
    ).toBe(true);

    // Reject Mode C desktop app grant.
    const grantCard = host.querySelector<HTMLElement>('[data-pending-desktop-grant="dg-1"]')!;
    const rejectGrantBtn = [...grantCard.querySelectorAll("button")].find((b) => b.textContent === "拒绝")!;
    await act(async () => {
      rejectGrantBtn.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_grant_decide" &&
          c.body?.grant_request_id === "dg-1" &&
          c.body?.decision === "reject",
      ),
    ).toBe(true);

    // Approve Mode C bound desktop confirmation with expected_binding_hash.
    const desktopCard = host.querySelector<HTMLElement>('[data-pending-desktop-confirm="dc-1"]')!;
    const approveDesktopBtn = [...desktopCard.querySelectorAll("button")].find((b) => b.textContent === "批准")!;
    await act(async () => {
      approveDesktopBtn.click();
    });
    await settle();
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_confirm" &&
          c.body?.confirmation_id === "dc-1" &&
          c.body?.decision === "approve" &&
          c.body?.expected_binding_hash === "bind-hash-456",
      ),
    ).toBe(true);
  });

  it("shows live macOS trust pills, triggers emergency desktop stop, and previews audited action screenshots", async () => {
    let running = true;
    const stopMock = vi.fn(async () => {
      running = false;
      return { ok: true, running: false };
    });
    const statusMock = vi.fn(async () => ({
      running,
      accessibilityTrusted: true,
      screenRecordingTrusted: false,
    }));
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = {
      desktopService: {
        status: statusMock,
        start: vi.fn(async () => ({ ok: true, running: true })),
        stop: stopMock,
      },
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url) === "/api/v1/browser/sessions_list") {
          return Response.json({
            status: "ok",
            result: {
              sessions: [
                {
                  id: 42,
                  mode: "mode_a",
                  profile_id: "profile-a",
                  initiator: "operator",
                  task_id: "t-vis",
                  state: "open",
                  end_reason: null,
                  actions: 2,
                  screenshots: 1,
                  snapshot_chars: 1200,
                  started_at: "2026-12-16T08:00:00Z",
                  ended_at: null,
                },
              ],
            },
          });
        }
        if (String(url) === "/api/v1/browser/actions_list") {
          return Response.json({
            status: "ok",
            result: {
              actions: [
                {
                  id: 501,
                  session_id: 42,
                  seq: 1,
                  tool: "browser_navigate",
                  url: "http://localhost:5173/#work",
                  target: null,
                  kind: "read",
                  effect: "navigate",
                  level: "inside",
                  decision: "allow",
                  result: "ok",
                  screenshots: ["data:image/png;base64,iVBORw0KGgo="],
                  duration_ms: 145,
                  created_at: "2026-12-16T08:00:01Z",
                },
              ],
            },
          });
        }
        if (String(url) === "/api/v1/browser/confirmations_list") {
          return Response.json({ status: "ok", result: { confirmations: [] } });
        }
        if (String(url) === "/api/v1/browser/desktop_pending_list") {
          return Response.json({ status: "error", error: { code: "forbidden", message: "off" } }, { status: 403 });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    await act(async () => {
      root.render(<WorkComputerUsePanel taskId="t-vis" pollIntervalMs={60_000} />);
    });
    await settle();

    expect(host.textContent).toContain("Mode C 运行中");
    expect(host.textContent).toContain("辅助功能 Accessibility: 已授权");
    expect(host.textContent).toContain("屏幕录制 Screen Recording: 未授权");
    expect(host.textContent).toContain("browser_navigate");
    expect(host.textContent).toContain("145 ms");
    expect(host.textContent).toContain("http://localhost:5173/#work");

    // Open screenshot preview modal and close via Escape key.
    const thumbBtn = host.querySelector<HTMLButtonElement>("[data-screenshot-thumb]")!;
    expect(thumbBtn).toBeTruthy();
    await act(async () => {
      thumbBtn.click();
    });
    const dialog = host.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog).toBeTruthy();
    expect(dialog.querySelector("img")?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(host.querySelector('[role="dialog"]')).toBeNull();

    // Emergency Stop Desktop Control button calls desktopService.stop(), updates status badge, and notice is dismissible.
    const stopBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("紧急停止桌面操控"))!;
    await act(async () => {
      stopBtn.click();
    });
    await settle();
    expect(stopMock).toHaveBeenCalledOnce();
    expect(host.textContent).toContain("Mode C 未启动");
    const noticeBox = host.querySelector<HTMLElement>('[data-dismissible-notice="daemon"]')!;
    expect(noticeBox).toBeTruthy();
    const dismissNoticeBtn = noticeBox.querySelector<HTMLButtonElement>('button[aria-label="关闭提示"]')!;
    await act(async () => {
      dismissNoticeBtn.click();
    });
    expect(host.querySelector('[data-dismissible-notice="daemon"]')).toBeNull();
  });
});

describe("Bilingual BrowserSettingsSection & DesktopApprovalBanner", () => {
  it("applies 1-Click Localhost Visual Smoke Preset, shows Mode C readiness checklist, and switches EN locale", async () => {
    const calls: { url: string; body?: Record<string, unknown> }[] = [];
    (window as unknown as { looperDesktop?: unknown }).looperDesktop = {
      desktopService: {
        status: vi.fn(async () => ({
          running: true,
          accessibilityTrusted: true,
          screenRecordingTrusted: false,
        })),
        start: vi.fn(async () => ({ ok: true, running: true })),
        stop: vi.fn(async () => ({ ok: true, running: false })),
      },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
        calls.push({ url: String(url), body });
        if (String(url) === "/api/v1/browser/settings_get") {
          return Response.json({
            status: "ok",
            result: { enabled: true, user_chrome: false, desktop: true, retention_days: 7 },
          });
        }
        if (String(url) === "/api/v1/browser/profile_get") {
          return Response.json({
            status: "ok",
            result: {
              id: "profile-a",
              directory: "browser/profile-a",
              login_state: "never",
              login_url: null,
              login_hosts: [],
              allowed_hosts: [],
              write_hosts: [],
              write_policy: "read_only",
              external_web: false,
              logged_in_at: null,
              updated_at: "2026-12-16T00:00:00Z",
            },
          });
        }
        if (String(url) === "/api/v1/browser/profile_update") {
          return Response.json({
            status: "ok",
            result: {
              id: "profile-a",
              directory: "browser/profile-a",
              login_state: "never",
              login_url: null,
              login_hosts: [],
              allowed_hosts: body?.allowed_hosts ?? [],
              write_hosts: [],
              write_policy: body?.write_policy ?? "confirm_each",
              external_web: false,
              logged_in_at: null,
              updated_at: "2026-12-16T00:00:01Z",
            },
          });
        }
        if (String(url) === "/api/v1/browser/sessions_list") {
          return Response.json({ status: "ok", result: { sessions: [] } });
        }
        if (String(url) === "/api/v1/project_admin/list") {
          return Response.json({ status: "ok", result: { projects: [] } });
        }
        if (String(url) === "/api/v1/browser/confirmations_list") {
          return Response.json({ status: "ok", result: { confirmations: [] } });
        }
        if (String(url) === "/api/v1/browser/desktop_pending_list") {
          return Response.json({ status: "ok", result: { grants: [], confirmations: [] } });
        }
        return Response.json({ status: "ok", result: {} });
      }),
    );

    act(() => {
      applyLocale("en");
    });
    await act(async () => {
      root.render(<BrowserSettingsSection />);
    });
    await settle();

    expect(host.textContent).toContain("macOS Mode C Readiness Checklist");
    expect(host.textContent).toContain("1-Click Localhost Visual Smoke Preset");

    const presetBtn = host.querySelector<HTMLButtonElement>("[data-localhost-smoke-preset]")!;
    await act(async () => {
      presetBtn.click();
    });
    const saveProfileBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Save profile policy")!;
    await act(async () => {
      saveProfileBtn.click();
    });
    await settle();

    const updateCall = calls.find((c) => c.url === "/api/v1/browser/profile_update");
    expect(updateCall?.body?.allowed_hosts).toEqual(["localhost", "127.0.0.1"]);
    expect(updateCall?.body?.write_policy).toBe("confirm_each");
  });

  it("localizes DesktopApprovalBanner in English when locale is en", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json({
          status: "ok",
          result: {
            grants: [
              {
                grant_request_id: "g-en",
                bundle_id: "com.apple.Safari",
                scope: "control",
                owner_key: "manager:default",
                expires_at: 999_999,
              },
            ],
            confirmations: [],
          },
        }),
      ),
    );
    act(() => {
      applyLocale("en");
    });
    await act(async () => {
      root.render(<DesktopApprovalBanner pollIntervalMs={60_000} />);
    });
    await settle();

    expect(host.textContent).toContain("Pending Desktop Approvals (1)");
    expect(host.textContent).toContain("App Grant");
    expect(host.textContent).toContain("Control (turn)");
    expect(host.textContent).toContain("Approve");
    expect(host.textContent).toContain("Reject");
  });
});
