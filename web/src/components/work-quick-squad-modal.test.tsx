// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkQuickSquadModal } from "@/components/work-quick-squad-modal";
import type { AgentProfile, Project, QuickSquadPreset } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const PROJECTS: Pick<Project, "project_id" | "name">[] = [
  {
    project_id: "proj-1",
    name: "Alpha Project",
  },
];

const PROFILES: AgentProfile[] = [
  {
    profile_id: "prof-dyn-1",
    name: "Configured Reasoning Profile",
    runtime_id: "rt-1",
    runtime_name: "Claude Code",
    runtime_type: "claude-code",
    provider: { provider_id: "prov-1", name: "Configured Provider", vendor_type: "anthropic", auth: "api_key", enabled: true },
    model_id: "model-1",
    model: { model_id: "model-1", name: "Configured Model A", protocol: "anthropic-messages", provider_id: "prov-1" },
    effort: "high",
    agent_teams: false,
    web_search: false,
    model_path: "direct",
    custom_prompt: "",
    roles: ["worker", "reviewer"],
    builtin: false,
    used_by: { global: false, roles: [], projects: [], project_roles: [], tasks: [] },
    cost: { pricing: "configured", input: 1, output: 2, cache_read: 0.1, cache_write: 0.2 },
    warnings: [],
    fallback_profile_id: null,
  } as unknown as AgentProfile,
];

const INITIAL_PRESETS: QuickSquadPreset[] = [
  {
    id: "builtin-fullstack-duo",
    name: "全栈双人组",
    description: "前后端并行 + 质量评审",
    builtin: true,
    updated_at: null,
    members: [
      { name: "frontend_dev", kind: "work", profile_id: null, instructions: "实现前端页面与单测" },
      { name: "backend_dev", kind: "work", profile_id: null, instructions: "实现后端接口与单测" },
    ],
  },
  {
    id: "builtin-impl-security-review",
    name: "实现 + 安全双审",
    description: "实现与安全/架构双审",
    builtin: true,
    updated_at: null,
    members: [
      { name: "implementer", kind: "work", profile_id: null, instructions: "实现功能" },
      { name: "security_reviewer", kind: "review", profile_id: null, instructions: "审计安全边界" },
    ],
  },
];

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function setFieldValue(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto =
    el instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : el instanceof HTMLSelectElement
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("WorkQuickSquadModal", () => {
  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    host.remove();
    vi.restoreAllMocks();
  });

  it("makes zero API calls when closed", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(
        <WorkQuickSquadModal
          open={false}
          onClose={() => {}}
          projects={PROJECTS}
          preferredProjectId="proj-1"
          onLaunched={() => {}}
        />,
      );
    });
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("loads profiles dynamically from /api/v1/profiles/list and launches a 3-field custom agent", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      calls.push({ url, body });
      if (url.endsWith("/api/v1/profiles/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { profiles: PROFILES } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/presets_list")) {
        return new Response(JSON.stringify({ status: "ok", result: { presets: INITIAL_PRESETS } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/launch")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            task_id: "task-single-1",
            status: "init",
            created_at: "2026-12-15T00:00:00Z",
            project_id: "proj-1",
            title: body.title,
            members: [{ role_key: "security_auditor", name: "security_auditor", kind: "work", profile_id: "prof-dyn-1" }],
            saved_preset: null,
          },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const onLaunched = vi.fn();
    await act(async () => {
      root.render(
        <WorkQuickSquadModal
          open={true}
          onClose={() => {}}
          projects={PROJECTS}
          preferredProjectId="proj-1"
          onLaunched={onLaunched}
        />,
      );
    });
    await settle();

    expect(calls.some((c) => c.url.endsWith("/api/v1/profiles/list"))).toBe(true);
    expect(calls.some((c) => c.url.endsWith("/api/v1/quick_squad/presets_list"))).toBe(true);

    const profileSelect = host.querySelector<HTMLSelectElement>('select[aria-label="Agent Profile"]')!;
    expect(profileSelect.textContent).toContain("Configured Reasoning Profile");

    await act(async () => {
      setFieldValue(host.querySelector<HTMLInputElement>('input[aria-label="角色名称"]')!, "security_auditor");
      setFieldValue(profileSelect, "prof-dyn-1");
      setFieldValue(host.querySelector<HTMLTextAreaElement>('textarea[aria-label="职责与任务指令"]')!, "检查所有写入端点鉴权");
    });

    const launchBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("立即启动 Agent"))!;
    await act(async () => {
      launchBtn.click();
    });
    await settle();

    const launchCall = calls.find((c) => c.url.endsWith("/api/v1/quick_squad/launch"));
    expect(launchCall).toBeTruthy();
    expect(launchCall?.body).toMatchObject({
      project_id: "proj-1",
      goal: "检查所有写入端点鉴权",
      members: [{
        name: "security_auditor",
        kind: "work",
        profile_id: "prof-dyn-1",
        instructions: "检查所有写入端点鉴权",
      }],
    });
    expect(onLaunched).toHaveBeenCalledWith("task-single-1");
  });

  it("supports Quick Squad templates, saving/deleting custom presets, and launching a squad", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    let currentPresets = [...INITIAL_PRESETS];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      calls.push({ url, body });
      if (url.endsWith("/api/v1/profiles/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { profiles: PROFILES } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/presets_list")) {
        return new Response(JSON.stringify({ status: "ok", result: { presets: currentPresets } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/presets_save")) {
        const created: QuickSquadPreset = {
          id: "preset-custom-1",
          name: String(body.name),
          description: String(body.description || ""),
          builtin: false,
          updated_at: "2026-12-15T00:00:00Z",
          members: body.members as QuickSquadPreset["members"],
        };
        currentPresets = [...currentPresets, created];
        return new Response(JSON.stringify({ status: "ok", result: { preset: created, presets: currentPresets } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/presets_delete")) {
        currentPresets = currentPresets.filter((p) => p.id !== body.id);
        return new Response(JSON.stringify({ status: "ok", result: { deleted: body.id, presets: currentPresets } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/quick_squad/launch")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            task_id: "task-squad-2",
            status: "init",
            created_at: "2026-12-15T00:00:00Z",
            project_id: "proj-1",
            title: body.title,
            members: [],
            saved_preset: null,
          },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const onLaunched = vi.fn();
    await act(async () => {
      root.render(
        <WorkQuickSquadModal
          open={true}
          onClose={() => {}}
          projects={PROJECTS}
          preferredProjectId="proj-1"
          onLaunched={onLaunched}
        />,
      );
    });
    await settle();

    // Switch to Quick Squad tab
    const squadTab = [...host.querySelectorAll('[role="tab"]')].find((b) => b.textContent?.includes("快速组队")) as HTMLButtonElement;
    await act(async () => {
      squadTab.click();
    });

    // Apply starter template
    const templateBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("实现 + 安全双审"))!;
    await act(async () => {
      templateBtn.click();
    });

    // Fill goal & save custom preset
    await act(async () => {
      setFieldValue(host.querySelector<HTMLTextAreaElement>('textarea[aria-label="整体任务目标"]')!, "上线支付安全加固");
      setFieldValue(host.querySelector<HTMLInputElement>('input[aria-label="自定义预设名称"]')!, "我的安全小队");
    });

    const savePresetBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("保存预设"))!;
    await act(async () => {
      savePresetBtn.click();
    });
    await settle();

    expect(calls.some((c) => c.url.endsWith("/api/v1/quick_squad/presets_save"))).toBe(true);
    const deletePresetBtn = host.querySelector<HTMLButtonElement>('button[aria-label="删除预设 我的安全小队"]');
    expect(deletePresetBtn).toBeTruthy();

    await act(async () => {
      deletePresetBtn!.click();
    });
    await settle();
    expect(calls.some((c) => c.url.endsWith("/api/v1/quick_squad/presets_delete"))).toBe(true);

    // Launch squad
    const launchBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("启动 Quick Squad"))!;
    await act(async () => {
      launchBtn.click();
    });
    await settle();

    expect(onLaunched).toHaveBeenCalledWith("task-squad-2");
  });
});
