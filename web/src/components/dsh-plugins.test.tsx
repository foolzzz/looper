// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DshPluginsSection } from "@/components/dsh-plugins";
import {
  DSH_PLUGIN_CONFIRM_CLI,
  DSH_PLUGIN_REGISTER_CLI,
  type DshPlugin,
} from "@/lib/api-dsh-plugins";
import { resetSessionGuard } from "@/lib/session";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const FP_V1 = "a".repeat(64);
const FP_V2 = "b".repeat(64);
const FP_OTHER = "c".repeat(64);

function samplePlugin(overrides: Partial<DshPlugin> = {}): DshPlugin {
  return {
    name: "@synthetic/ro",
    selected: FP_V2,
    versions: [
      {
        fingerprint: FP_V1,
        version: "0.0.1",
        tools: ["synthetic_ro"],
        config_keys: ["limit"],
        engines_dsh: "^0.2.2-rc.5",
        files: 4,
        registered_at: 1700000000,
      },
      {
        fingerprint: FP_V2,
        version: "0.0.2",
        tools: ["synthetic_ro", "synthetic_stat"],
        config_keys: ["limit"],
        engines_dsh: "^0.2.2-rc.5",
        files: 5,
        registered_at: 1700003600,
      },
    ],
    ...overrides,
  };
}

describe("DSH Plugins section on Agent Runtimes", () => {
  let container: HTMLDivElement;
  let root: Root;
  let plugins: DshPlugin[];
  let switchEnabled: boolean;
  let calls: { url: string; body: Record<string, unknown>; session: string | null }[];
  let unregisterRefusal: { status: number; message: string; reason?: string } | null;
  let confirmUnregisterRefusal: { status: number; message: string; reason?: string } | null;
  let selectError: string | null;
  let listError: { status: number; code: string; message: string } | null;
  let switchUpdateError: { status: number; code: string; message: string } | null;
  let switchConfirmError: { status: number; code: string; message: string } | null;
  let selectResolvers: Record<string, () => void>;
  let pendingSessions: Record<string, { action: string; payload: Record<string, unknown>; session: string | null }>;

  beforeEach(() => {
    resetSessionGuard();
    plugins = [samplePlugin()];
    switchEnabled = false;
    calls = [];
    unregisterRefusal = null;
    confirmUnregisterRefusal = null;
    selectError = null;
    listError = null;
    switchUpdateError = null;
    switchConfirmError = null;
    selectResolvers = {};
    pendingSessions = {};

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      const headers = (init?.headers ?? {}) as Record<string, string>;
      const session = headers["X-Looper-Session"] ?? null;
      calls.push({ url, body, session });

      if (url === "/api/v1/dsh_plugins/switch_get") {
        if (listError?.status === 403) {
          return Response.json({ status: "error", error: { code: "forbidden", message: listError.message } }, { status: 403 });
        }
        return Response.json({ status: "ok", result: { enabled: switchEnabled } });
      }
      if (url === "/api/v1/dsh_plugins/switch_update") {
        if (switchUpdateError) {
          return Response.json(
            { status: "error", error: { code: switchUpdateError.code, message: switchUpdateError.message } },
            { status: switchUpdateError.status },
          );
        }
        const id = "confirm-switch-1";
        pendingSessions[id] = { action: "switch", payload: body, session };
        return Response.json({
          status: "needs_confirmation",
          confirmation_id: id,
          expires_in_seconds: 300,
          impact: `把实验开关「Agent Profile 的 DSH 插件」设为${body.enabled ? "开" : "关"}。插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。`,
        }, { status: 202 });
      }
      if (url === "/api/v1/dsh_plugins/list") {
        if (listError) {
          return Response.json(
            { status: "error", error: { code: listError.code, message: listError.message } },
            { status: listError.status },
          );
        }
        return Response.json({
          status: "ok",
          result: { plugins: structuredClone(plugins), builtin_allowlist: ["@deepseek-ai/dsh-tool-str-replace-editor"] },
        });
      }
      if (url === "/api/v1/dsh_plugins/select") {
        if (body.name in selectResolvers) {
          await new Promise<void>((resolve) => {
            selectResolvers[String(body.name)] = resolve;
          });
        }
        if (selectError) {
          return Response.json(
            { status: "error", error: { code: "not_found", message: selectError, details: { reason: "not_found" } } },
            { status: 404 },
          );
        }
        const target = plugins.find((p) => p.name === body.name);
        if (!target) {
          return Response.json({ status: "error", error: { code: "not_found", message: "not found" } }, { status: 404 });
        }
        target.selected = body.fingerprint;
        return Response.json({ status: "ok", result: { name: body.name, selected: body.fingerprint } });
      }
      if (url === "/api/v1/dsh_plugins/unregister") {
        if (unregisterRefusal) {
          return Response.json({
            status: "error",
            error: {
              code: "conflict",
              message: unregisterRefusal.message,
              ...(unregisterRefusal.reason ? { details: { reason: unregisterRefusal.reason } } : {}),
            },
          }, { status: unregisterRefusal.status });
        }
        const id = `confirm-unreg-${body.name}`;
        pendingSessions[id] = { action: "unregister", payload: body, session };
        const entry = plugins.find((p) => p.name === body.name);
        return Response.json({
          status: "needs_confirmation",
          confirmation_id: id,
          expires_in_seconds: 300,
          impact: `删除已登记的插件 ${body.name}：${entry?.versions.length ?? 0} 个版本的存储目录会被删除。正在运行的会话如果还在用某个版本，需要先结束。`,
        }, { status: 202 });
      }
      if (url === "/api/v1/confirm") {
        const pending = pendingSessions[body.confirmation_id];
        if (!pending || pending.session !== session) {
          return Response.json({ status: "error", error: { code: "not_found", message: "confirmation not found" } }, { status: 404 });
        }
        delete pendingSessions[body.confirmation_id];
        if (pending.action === "switch") {
          if (switchConfirmError) {
            return Response.json(
              { status: "error", error: { code: switchConfirmError.code, message: switchConfirmError.message } },
              { status: switchConfirmError.status },
            );
          }
          switchEnabled = Boolean(pending.payload.enabled);
          return Response.json({ status: "ok", result: { enabled: switchEnabled } });
        }
        if (pending.action === "unregister") {
          if (confirmUnregisterRefusal) {
            return Response.json({
              status: "error",
              error: {
                code: "conflict",
                message: confirmUnregisterRefusal.message,
                ...(confirmUnregisterRefusal.reason ? { details: { reason: confirmUnregisterRefusal.reason } } : {}),
              },
            }, { status: confirmUnregisterRefusal.status });
          }
          const name = String(pending.payload.name);
          const existing = plugins.find((p) => p.name === name);
          plugins = plugins.filter((p) => p.name !== name);
          return Response.json({ status: "ok", result: { name, removed_versions: existing?.versions.length ?? 0 } });
        }
      }
      throw new Error(`unexpected ${url}`);
    }));

    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  const renderSection = async () => {
    await act(async () => root.render(<DshPluginsSection />));
  };

  it("shows the experimental label, exact CLI registration commands, and registered plugins with name, version, short fingerprint, tools and selected version", async () => {
    await renderSection();
    expect(container.textContent).toContain("Experimental");
    expect(container.textContent).toContain("实验");
    expect(container.textContent).toContain(DSH_PLUGIN_REGISTER_CLI);
    expect(container.textContent).toContain(DSH_PLUGIN_CONFIRM_CLI);
    expect(container.textContent).toContain("@synthetic/ro");
    expect(container.textContent).toContain("0.0.1");
    expect(container.textContent).toContain("0.0.2");
    expect(container.textContent).toContain(FP_V1.slice(0, 12));
    expect(container.textContent).toContain(FP_V2.slice(0, 12));
    expect(container.textContent).not.toContain(FP_V2); // short fingerprint shown, not raw 64-char text
    expect(container.textContent).toContain("synthetic_ro");
    expect(container.textContent).toContain("synthetic_stat");
    expect(container.textContent).toContain("已选用");
  });

  it("shows an empty state when no plugins are registered", async () => {
    plugins = [];
    await renderSection();
    expect(container.textContent).toContain("尚未登记任何本地 DSH 插件");
    expect(container.textContent).toContain(DSH_PLUGIN_REGISTER_CLI);
  });

  it("selects another registered version and updates the selected indicator", async () => {
    await renderSection();
    const selectButton = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("选用此版本"))!;
    expect(selectButton).toBeTruthy();
    await act(async () => selectButton.click());

    expect(calls).toContainEqual(expect.objectContaining({
      url: "/api/v1/dsh_plugins/select",
      body: { name: "@synthetic/ro", fingerprint: FP_V1 },
    }));
    expect(container.textContent).toContain(`0.0.1`);
    expect(container.textContent).toContain(FP_V1.slice(0, 12));
  });

  it("displays an inline error when selecting a version fails", async () => {
    selectError = "@synthetic/ro has no registered version with that fingerprint";
    await renderSection();
    const selectButton = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("选用此版本"))!;
    await act(async () => selectButton.click());

    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain(selectError);
  });

  it("shows the server's refusal inline when unregistering a plugin referenced by a Profile without opening confirmation", async () => {
    unregisterRefusal = {
      status: 409,
      reason: "referenced",
      message: "@synthetic/ro is used by Profiles: Worker A, Worker B",
    };
    await renderSection();
    const unregButton = container.querySelector<HTMLButtonElement>('button[aria-label="卸载 @synthetic/ro"]')!;
    await act(async () => unregButton.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "@synthetic/ro is used by Profiles: Worker A, Worker B",
    );
    expect(calls.some((c) => c.url === "/api/v1/confirm")).toBe(false);
    expect(plugins).toHaveLength(1);
  });

  it("asks for confirmation with server impact before unregistering and removes the plugin after confirming", async () => {
    await renderSection();
    const unregButton = container.querySelector<HTMLButtonElement>('button[aria-label="卸载 @synthetic/ro"]')!;
    await act(async () => unregButton.click());

    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog).toBeTruthy();
    expect(dialog!.textContent).toContain("删除已登记的插件 @synthetic/ro：2 个版本的存储目录会被删除");
    // Cancel leaves plugin intact
    const cancelBtn = [...dialog!.querySelectorAll("button")].find((b) => b.textContent === "取消")!;
    await act(async () => cancelBtn.click());
    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(calls.some((c) => c.url === "/api/v1/confirm")).toBe(false);

    // Confirm removes plugin
    await act(async () => unregButton.click());
    const confirmBtn = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")]
      .find((b) => b.textContent === "确认卸载")!;
    await act(async () => confirmBtn.click());

    expect(calls.some((c) => c.url === "/api/v1/confirm")).toBe(true);
    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.textContent).toContain("尚未登记任何本地 DSH 插件");
  });

  it("shows a late server refusal inline when a Profile references the plugin between staging and confirm", async () => {
    confirmUnregisterRefusal = {
      status: 409,
      reason: "referenced",
      message: "@synthetic/ro is used by Profiles: Late binder",
    };
    await renderSection();
    await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="卸载 @synthetic/ro"]')!.click());
    const confirmBtn = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")]
      .find((b) => b.textContent === "确认卸载")!;
    await act(async () => confirmBtn.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Late binder");
    expect(container.textContent).toContain("@synthetic/ro");
  });

  it("toggles the experimental switch through server confirmation", async () => {
    plugins = [samplePlugin({ name: "@synthetic/other", selected: FP_OTHER, versions: [{
      fingerprint: FP_OTHER, version: "1.0.0", tools: [], config_keys: [], engines_dsh: "^0.2.2-rc.5", files: 2, registered_at: 1700000000,
    }] })];
    await renderSection();
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    await act(async () => toggle.click());

    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog).toBeTruthy();
    expect(dialog!.textContent).toContain("在准入网关上线之前，插件还能读到这个 Profile 的模型 API key");
    const confirmBtn = [...dialog!.querySelectorAll("button")].find((b) => b.textContent === "确认更改")!;
    await act(async () => confirmBtn.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.querySelector<HTMLButtonElement>('[role="switch"]')!.getAttribute("aria-checked")).toBe("true");
  });

  it("shows an operator-only alert when the server answers 403", async () => {
    listError = { status: 403, code: "forbidden", message: "operator identity is required" };
    await renderSection();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("仅操作者");
  });

  it("disables the switch while confirmation is open and leaves it unchanged on Cancel or Escape without calling confirm", async () => {
    await renderSection();
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(toggle.disabled).toBe(false);

    // Open confirmation dialog and cancel via button
    await act(async () => toggle.click());
    expect(container.querySelector('[role="dialog"]')).toBeTruthy();
    expect(toggle.disabled).toBe(true);
    const cancelBtn = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")]
      .find((b) => b.textContent === "取消")!;
    await act(async () => cancelBtn.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(toggle.disabled).toBe(false);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(calls.some((c) => c.url === "/api/v1/confirm")).toBe(false);

    // Open confirmation dialog and cancel via Escape
    await act(async () => toggle.click());
    expect(container.querySelector('[role="dialog"]')).toBeTruthy();
    expect(toggle.disabled).toBe(true);
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(toggle.disabled).toBe(false);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(calls.some((c) => c.url === "/api/v1/confirm")).toBe(false);
  });

  it("shows an inline alert when switch_update fails and leaves the switch unchanged", async () => {
    switchUpdateError = { status: 500, code: "unavailable", message: "switch store unavailable" };
    await renderSection();
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    await act(async () => toggle.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("switch store unavailable");
    expect(toggle.getAttribute("aria-checked")).toBe("false");
  });

  it("shows an inline alert when confirming the switch fails and leaves the switch unchanged", async () => {
    switchConfirmError = { status: 404, code: "not_found", message: "confirmation expired" };
    await renderSection();
    const toggle = container.querySelector<HTMLButtonElement>('[role="switch"]')!;
    await act(async () => toggle.click());
    const confirmBtn = [...container.querySelector('[role="dialog"]')!.querySelectorAll("button")]
      .find((b) => b.textContent === "确认更改")!;
    await act(async () => confirmBtn.click());

    expect(container.querySelector('[role="dialog"]')).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("confirmation expired");
    expect(toggle.getAttribute("aria-checked")).toBe("false");
  });

  it("tracks busy state per plugin so finishing one plugin action does not unlock another in-flight plugin", async () => {
    const FP_OTHER_V1 = "d".repeat(64);
    plugins = [
      samplePlugin(),
      samplePlugin({
        name: "@synthetic/other",
        selected: FP_OTHER,
        versions: [
          {
            fingerprint: FP_OTHER_V1,
            version: "0.9.0",
            tools: ["other_old"],
            config_keys: [],
            engines_dsh: "^0.2.2-rc.5",
            files: 2,
            registered_at: 1700000000,
          },
          {
            fingerprint: FP_OTHER,
            version: "1.0.0",
            tools: ["other_new"],
            config_keys: [],
            engines_dsh: "^0.2.2-rc.5",
            files: 2,
            registered_at: 1700001000,
          },
        ],
      }),
    ];
    selectResolvers = { "@synthetic/ro": () => {}, "@synthetic/other": () => {} };
    await renderSection();

    const roCard = [...container.querySelectorAll('ul[aria-label="已登记的 DSH 插件"] > li')]
      .find((li) => li.textContent?.includes("@synthetic/ro"))!;
    const otherCard = [...container.querySelectorAll('ul[aria-label="已登记的 DSH 插件"] > li')]
      .find((li) => li.textContent?.includes("@synthetic/other"))!;
    const roSelectBtn = [...roCard.querySelectorAll("button")].find((b) => b.textContent?.includes("选用此版本"))!;
    const otherSelectBtn = [...otherCard.querySelectorAll("button")].find((b) => b.textContent?.includes("选用此版本"))!;
    const roUnregBtn = roCard.querySelector<HTMLButtonElement>('button[aria-label="卸载 @synthetic/ro"]')!;
    const otherUnregBtn = otherCard.querySelector<HTMLButtonElement>('button[aria-label="卸载 @synthetic/other"]')!;

    await act(async () => { roSelectBtn.click(); });
    await act(async () => { otherSelectBtn.click(); });

    expect(roUnregBtn.disabled).toBe(true);
    expect(otherUnregBtn.disabled).toBe(true);

    // Finish @synthetic/other first: @synthetic/ro must remain disabled while still in flight
    await act(async () => { selectResolvers["@synthetic/other"](); });
    expect(otherUnregBtn.disabled).toBe(false);
    expect(roUnregBtn.disabled).toBe(true);

    await act(async () => { selectResolvers["@synthetic/ro"](); });
    expect(roUnregBtn.disabled).toBe(false);
  });
});
