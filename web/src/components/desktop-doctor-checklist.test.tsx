// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DesktopDoctorChecklist,
  type DesktopDoctorBridge,
  type DesktopDoctorReportView,
} from "@/components/desktop-doctor-checklist";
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

function makeSevenChecks(overrides?: Partial<Record<string, Partial<DesktopDoctorReportView["checks"][number]>>>): DesktopDoctorReportView {
  const base: DesktopDoctorReportView["checks"] = [
    { id: "launch_agent_plist", status: "ok", ok: true, detail: "Aqua LaunchAgent plist installed" },
    { id: "launchctl_service", status: "ok", ok: true, detail: "LaunchAgent running (pid=4242)" },
    { id: "socket_ipc", status: "ok", ok: true, latencyMs: 3.2, detail: "Socket reachable (3.2 ms)" },
    { id: "helper_signature", status: "ok", ok: true, identifier: "com.looper.desktop", detail: "Signed helper verified" },
    { id: "accessibility_permission", status: "ok", ok: true, trusted: true, detail: "Accessibility (AX) permission granted" },
    { id: "screen_recording_permission", status: "ok", ok: true, trusted: true, detail: "Screen Recording permission granted" },
    { id: "machine_lease", status: "ok", ok: true, state: "idle", detail: "Machine lease is idle (available)" },
  ];
  const checks = base.map((item) => ({
    ...item,
    ...(overrides?.[item.id] ?? {}),
  }));
  const ok = checks.every((item) => item.ok);
  return {
    ok,
    label: "com.looper.desktop",
    platform: "darwin",
    checks,
    remediation: ok ? [] : ["Fix pending items"],
  };
}

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  window.localStorage.clear();
  act(() => {
    applyLocale("zh");
  });
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("DesktopDoctorChecklist", () => {
  it("collapses to a single green summary row when all 7 checks pass and expands on click", async () => {
    const bridge: DesktopDoctorBridge = {
      doctor: vi.fn(async () => makeSevenChecks()),
    };

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={bridge} />);
    });
    await settle();

    const container = host.querySelector<HTMLElement>("[data-desktop-doctor-checklist]")!;
    expect(container).toBeTruthy();
    expect(container.dataset.doctorState).toBe("ready");
    expect(host.textContent).toContain("Mode C 环境就绪（7/7）");
    expect(host.querySelector("[data-doctor-check-list]")).toBeNull();

    // Expand details to inspect all 7 status lights.
    const toggle = host.querySelector<HTMLButtonElement>("[data-doctor-toggle]")!;
    await act(async () => {
      toggle.click();
    });
    expect(host.querySelectorAll("[data-doctor-check]").length).toBe(7);
    expect(host.textContent).toContain("3.2 ms");
    expect(host.textContent).toContain("com.looper.desktop");

    // Bilingual switch updates copy immediately.
    act(() => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Mode C Ready (7/7)");
    expect(host.textContent).toContain("Accessibility (AX)");
  });

  it("auto-expands on missing TCC permissions, opens System Settings, and auto-rechecks on window focus", async () => {
    let axGranted = false;
    const doctorMock = vi.fn(async () =>
      makeSevenChecks(
        axGranted
          ? undefined
          : {
              accessibility_permission: {
                status: "fail",
                ok: false,
                trusted: false,
                detail: "Accessibility (AX) permission not granted",
              },
              screen_recording_permission: {
                status: "fail",
                ok: false,
                trusted: false,
                detail: "Screen Recording permission not granted",
              },
            },
      ),
    );
    const openSettingsMock = vi.fn(async () => ({ ok: true }));

    const bridge: DesktopDoctorBridge = {
      doctor: doctorMock,
      openSystemSettings: openSettingsMock,
    };

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={bridge} />);
    });
    await settle();

    expect(host.querySelector("[data-doctor-check-list]")).toBeTruthy();
    expect(host.textContent).toContain("Mode C 环境需处理（5/7）");

    const openAxBtn = host.querySelector<HTMLButtonElement>('[data-doctor-action="open-accessibility"]')!;
    expect(openAxBtn).toBeTruthy();
    expect(host.querySelector('[data-doctor-action="recheck-accessibility"]')).toBeTruthy();

    await act(async () => {
      openAxBtn.click();
    });
    await settle();

    expect(openSettingsMock).toHaveBeenCalledWith("accessibility");
    expect(host.querySelector("[data-doctor-notice]")).toBeTruthy();

    // Simulate user granting permissions in macOS System Settings and switching back to Looper.
    axGranted = true;
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    await settle();

    expect(doctorMock).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("Mode C 环境就绪（7/7）");
  });

  it("falls back to /api/v1/browser/desktop_doctor on Web and silently hides on 403/404", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url) === "/api/v1/browser/desktop_doctor") {
        return Response.json({
          status: "ok",
          result: makeSevenChecks({
            launch_agent_plist: { status: "fail", ok: false, detail: "LaunchAgent plist is not installed" },
          }),
        });
      }
      return Response.json({ status: "ok", result: {} });
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={null} />);
    });
    await settle();

    expect(fetchMock).toHaveBeenCalledWith("/api/v1/browser/desktop_doctor", expect.anything());
    expect(host.querySelector('[data-doctor-action="install-agent"]')?.textContent).toContain("复制安装命令");

    // 403 when Mode C is disabled hides the checklist cleanly.
    const forbiddenFetch = vi.fn(async () =>
      Response.json({ status: "error", error: { code: "forbidden", message: "off" } }, { status: 403 }),
    );
    vi.stubGlobal("fetch", forbiddenFetch);

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={null} refreshSignal={1} />);
    });
    await settle();

    expect(host.querySelector("[data-desktop-doctor-checklist]")).toBeNull();
  });

  it("shows Release Lease action when machine_lease is held and calls bridge.stop", async () => {
    const stopMock = vi.fn(async () => ({ ok: true, running: false }));
    let held = true;
    const bridge: DesktopDoctorBridge = {
      doctor: vi.fn(async () =>
        makeSevenChecks({
          machine_lease: held
            ? { state: "held", holderSessionId: "ds-stuck-1", detail: "Exclusive lease held" }
            : { state: "idle", holderSessionId: null, detail: "Machine lease is idle" },
          socket_ipc: { status: "warn", ok: false, detail: "Busy" },
        }),
      ),
      stop: stopMock,
    };

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={bridge} />);
    });
    await settle();

    const releaseBtn = host.querySelector<HTMLButtonElement>('[data-doctor-action="release-lease"]')!;
    expect(releaseBtn).toBeTruthy();
    held = false;
    await act(async () => {
      releaseBtn.click();
    });
    await settle();

    expect(stopMock).toHaveBeenCalledTimes(1);
  });

  it("triggers one-click requestPermissions registration from TCC permission rows", async () => {
    const requestPermissionsMock = vi.fn(async () => ({
      ok: true,
      prompted: true,
      accessibilityTrusted: false,
      screenRecordingTrusted: false,
    }));
    const doctorMock = vi.fn(async () =>
      makeSevenChecks({
        accessibility_permission: {
          status: "fail",
          ok: false,
          trusted: false,
          detail: "Accessibility (AX) permission not granted",
        },
        screen_recording_permission: {
          status: "fail",
          ok: false,
          trusted: false,
          detail: "Screen Recording permission not granted",
        },
      }),
    );

    const bridge: DesktopDoctorBridge = {
      doctor: doctorMock,
      requestPermissions: requestPermissionsMock,
      openSystemSettings: vi.fn(async () => ({ ok: true })),
    };

    await act(async () => {
      root.render(<DesktopDoctorChecklist bridge={bridge} />);
    });
    await settle();

    const registerBtn = host.querySelector<HTMLButtonElement>(
      '[data-doctor-action="request-permissions-accessibility"]',
    )!;
    expect(registerBtn).toBeTruthy();
    expect(registerBtn.textContent).toContain("请求系统授权");

    await act(async () => {
      registerBtn.click();
    });
    await settle();

    expect(requestPermissionsMock).toHaveBeenCalledTimes(1);
    expect(host.querySelector("[data-doctor-notice]")?.textContent).toContain("Looper Computer Use");
    expect(doctorMock).toHaveBeenCalledTimes(2);
  });
});
