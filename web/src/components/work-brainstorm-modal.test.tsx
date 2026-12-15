// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkBrainstormModal } from "@/components/work-brainstorm-modal";
import type { AgentProfile, BrainstormRoom, Project } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const PROJECTS: Pick<Project, "project_id" | "name">[] = [
  { project_id: "proj-1", name: "Core Platform" },
];

const PROFILES: AgentProfile[] = [
  {
    profile_id: "prof-dyn-a",
    name: "Configured Architect Profile",
    runtime_id: "rt-1",
    runtime_name: "Runtime A",
    runtime_type: "claude-code",
    provider: { provider_id: "prov-1", name: "Provider A", vendor_type: "anthropic", auth: "api_key", enabled: true },
    model_id: "model-a",
    model: { model_id: "model-a", name: "Model A", protocol: "anthropic-messages", provider_id: "prov-1" },
    effort: "high",
    agent_teams: false,
    web_search: false,
    model_path: "direct",
    custom_prompt: "",
    roles: ["advisor", "worker"],
    builtin: false,
    used_by: { global: false, roles: [], projects: [], project_roles: [], tasks: [] },
    cost: { pricing: "configured", input: 1, output: 2, cache_read: 0.1, cache_write: 0.2 },
    warnings: [],
    fallback_profile_id: null,
  } as unknown as AgentProfile,
  {
    profile_id: "prof-dyn-b",
    name: "Configured Skeptic Profile",
    runtime_id: "rt-2",
    runtime_name: "Runtime B",
    runtime_type: "codex",
    provider: { provider_id: "prov-2", name: "Provider B", vendor_type: "openai", auth: "api_key", enabled: true },
    model_id: "model-b",
    model: { model_id: "model-b", name: "Model B", protocol: "openai-responses", provider_id: "prov-2" },
    effort: "high",
    agent_teams: false,
    web_search: false,
    model_path: "direct",
    custom_prompt: "",
    roles: ["advisor", "worker"],
    builtin: false,
    used_by: { global: false, roles: [], projects: [], project_roles: [], tasks: [] },
    cost: { pricing: "configured", input: 1, output: 2, cache_read: 0.1, cache_write: 0.2 },
    warnings: [],
    fallback_profile_id: null,
  } as unknown as AgentProfile,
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

function v1Ok(result: unknown) {
  return new Response(JSON.stringify({ status: "ok", result }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

describe("WorkBrainstormModal", () => {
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
        <WorkBrainstormModal
          open={false}
          onClose={() => {}}
          projects={PROJECTS}
          preferredProjectId="proj-1"
          onOpenTask={() => {}}
        />,
      );
    });
    await settle();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(host.textContent).toBe("");
  });

  it("creates a room, runs blind Round 1, critique, @seat ask, synthesis, ERD export and task conversion", async () => {
    const baseRoom: BrainstormRoom = {
      room_id: "bsr-ui-1",
      title: "缓存一致性权衡",
      topic: "双写与延迟双删在高并发下的取舍",
      project_id: "proj-1",
      status: "draft",
      seats: [
        { seat_id: "architect", label: "架构权衡", profile_id: "prof-dyn-a", lens: "架构视角" },
        { seat_id: "skeptic", label: "风险对抗", profile_id: "prof-dyn-b", lens: "风险视角" },
      ],
      moderator_profile_id: null,
      max_hops: 2,
      budget_cap_usd: 2.0,
      spent_usd: 0.0,
      consensus_markdown: "",
      converted_task_id: null,
      created_at: "2026-12-15T00:00:00Z",
      updated_at: "2026-12-15T00:00:00Z",
    };

    const r1Msgs = [
      {
        message_id: "bsm-1",
        room_id: "bsr-ui-1",
        round_no: 1,
        author_kind: "seat" as const,
        seat_id: "architect",
        profile_id: "prof-dyn-a",
        hop: 0,
        blind: true,
        content: "盲写提案 A：采用 Binlog 异步失效。",
        cost_usd: 0.12,
        record_id: 11,
        status: "completed" as const,
        created_at: "2026-12-15T00:00:01Z",
      },
      {
        message_id: "bsm-2",
        room_id: "bsr-ui-1",
        round_no: 1,
        author_kind: "seat" as const,
        seat_id: "skeptic",
        profile_id: "prof-dyn-b",
        hop: 0,
        blind: true,
        content: "盲写提案 B：警惕主从复制延迟导致脏读。",
        cost_usd: 0.1,
        record_id: 12,
        status: "completed" as const,
        created_at: "2026-12-15T00:00:02Z",
      },
    ];

    const r2Msgs = [
      ...r1Msgs,
      {
        message_id: "bsm-3",
        room_id: "bsr-ui-1",
        round_no: 2,
        author_kind: "seat" as const,
        seat_id: "architect",
        profile_id: "prof-dyn-a",
        hop: 0,
        blind: false,
        content: "交叉评议：同意补齐版本戳校验。",
        cost_usd: 0.08,
        record_id: 13,
        status: "completed" as const,
        created_at: "2026-12-15T00:00:03Z",
      },
    ];

    const askMsgs = [
      ...r2Msgs,
      {
        message_id: "bsm-4",
        room_id: "bsr-ui-1",
        round_no: 3,
        author_kind: "operator" as const,
        seat_id: null,
        profile_id: null,
        hop: 1,
        blind: false,
        content: "@skeptic 主从延迟超过 2 秒怎么兜底？",
        cost_usd: 0,
        record_id: null,
        status: "completed" as const,
        created_at: "2026-12-15T00:00:04Z",
      },
      {
        message_id: "bsm-5",
        room_id: "bsr-ui-1",
        round_no: 3,
        author_kind: "seat" as const,
        seat_id: "skeptic",
        profile_id: "prof-dyn-b",
        hop: 1,
        blind: false,
        content: "强制走主库读并触发降级开关。",
        cost_usd: 0.06,
        record_id: 14,
        status: "completed" as const,
        created_at: "2026-12-15T00:00:05Z",
      },
    ];

    const consensusMd = "## 共识结论\n\n采用 Binlog 失效 + 版本戳防旧值回写。\n\n## 推荐方案\n\n灰度上线并监控脏读率。";

    const calls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/api/v1/profiles/list")) {
        return v1Ok({ profiles: PROFILES });
      }
      if (url.endsWith("/api/v1/brainstorm/list")) {
        return v1Ok({ rooms: [] });
      }
      if (url.endsWith("/api/v1/brainstorm/create")) {
        return v1Ok({ room: baseRoom, messages: [], current_hop: 0, remaining_budget_usd: 2.0 });
      }
      if (url.endsWith("/api/v1/brainstorm/run_round1")) {
        return v1Ok({
          room: { ...baseRoom, status: "round1_ready", spent_usd: 0.22 },
          messages: r1Msgs,
          new_messages: r1Msgs,
          current_hop: 0,
          remaining_budget_usd: 1.78,
        });
      }
      if (url.endsWith("/api/v1/brainstorm/run_critique")) {
        return v1Ok({
          room: { ...baseRoom, status: "critiqued", spent_usd: 0.3 },
          messages: r2Msgs,
          new_messages: [r2Msgs[2]],
          current_hop: 0,
          remaining_budget_usd: 1.7,
        });
      }
      if (url.endsWith("/api/v1/brainstorm/ask")) {
        return v1Ok({
          room: { ...baseRoom, status: "discussing", spent_usd: 0.36 },
          messages: askMsgs,
          new_messages: askMsgs.slice(3),
          targeted_seat_ids: ["skeptic"],
          hop: 1,
          current_hop: 1,
          remaining_budget_usd: 1.64,
        });
      }
      if (url.endsWith("/api/v1/brainstorm/synthesize")) {
        return v1Ok({
          room: { ...baseRoom, status: "completed", spent_usd: 0.45, consensus_markdown: consensusMd },
          message: {
            message_id: "bsm-6",
            room_id: "bsr-ui-1",
            round_no: 4,
            author_kind: "moderator",
            seat_id: null,
            profile_id: "prof-dyn-a",
            hop: 0,
            blind: false,
            content: consensusMd,
            cost_usd: 0.09,
            record_id: 15,
            status: "completed",
            created_at: "2026-12-15T00:00:06Z",
          },
          consensus_markdown: consensusMd,
          messages: askMsgs,
          current_hop: 1,
          remaining_budget_usd: 1.55,
        });
      }
      if (url.endsWith("/api/v1/brainstorm/export_erd")) {
        return v1Ok({
          room_id: "bsr-ui-1",
          filename: "cache-erd.md",
          markdown: `# ERD: 缓存一致性权衡\n\n${consensusMd}`,
          saved_path: "docs/cache-erd.md",
        });
      }
      if (url.endsWith("/api/v1/brainstorm/convert_task")) {
        return v1Ok({
          room: {
            ...baseRoom,
            status: "completed",
            spent_usd: 0.45,
            consensus_markdown: consensusMd,
            converted_task_id: "task-bs-99",
          },
          task_id: "task-bs-99",
          status: "draft",
          project_id: "proj-1",
          title: "缓存一致性权衡",
          created_at: "2026-12-15T00:00:07Z",
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const onOpenTask = vi.fn();
    await act(async () => {
      root.render(
        <WorkBrainstormModal
          open={true}
          onClose={() => {}}
          projects={PROJECTS}
          preferredProjectId="proj-1"
          onOpenTask={onOpenTask}
        />,
      );
    });
    await settle();

    // Fill title and topic
    const titleInput = host.querySelector<HTMLInputElement>("#bs-title")!;
    const topicInput = host.querySelector<HTMLTextAreaElement>("#bs-topic")!;
    await act(async () => {
      setFieldValue(titleInput, "缓存一致性权衡");
      setFieldValue(topicInput, "双写与延迟双删在高并发下的取舍");
    });

    // Click Create & Run Round 1
    const startBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("创建并启动盲写提案"))!;
    await act(async () => {
      startBtn.click();
    });
    await settle();

    expect(host.textContent).toContain("盲写提案 A：采用 Binlog 异步失效。");
    expect(host.textContent).toContain("Configured Architect Profile");
    expect(host.textContent).toContain("预算 $0.22 / $2.00");

    // Click Cross-Critique
    const critiqueBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "交叉评议")!;
    await act(async () => {
      critiqueBtn.click();
    });
    await settle();
    expect(host.textContent).toContain("交叉评议：同意补齐版本戳校验。");

    // Send @skeptic follow-up
    const askInput = host.querySelector<HTMLInputElement>('input[aria-label="追问内容"]')!;
    await act(async () => {
      setFieldValue(askInput, "@skeptic 主从延迟超过 2 秒怎么兜底？");
    });
    const sendAskBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("发送追问"))!;
    await act(async () => {
      sendAskBtn.click();
    });
    await settle();
    expect(host.textContent).toContain("跳数 1/2");
    expect(host.textContent).toContain("强制走主库读并触发降级开关。");

    // Click Synthesize
    const synthBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "收敛共识")!;
    await act(async () => {
      synthBtn.click();
    });
    await settle();
    expect(host.textContent).toContain("采用 Binlog 失效 + 版本戳防旧值回写。");

    // Click Export ERD
    const exportBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("导出 ERD 文档"))!;
    await act(async () => {
      exportBtn.click();
    });
    await settle();
    expect(host.textContent).toContain("docs/cache-erd.md");

    // Click Convert to Task
    const convertBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("转为开发任务"))!;
    await act(async () => {
      convertBtn.click();
    });
    await settle();
    const taskLink = host.querySelector<HTMLAnchorElement>('a[href="#work/task/task-bs-99"]')!;
    expect(taskLink).not.toBeNull();
    await act(async () => {
      taskLink.click();
    });
    expect(onOpenTask).toHaveBeenCalledWith("task-bs-99");
    expect(calls.some((u) => u.endsWith("/api/v1/brainstorm/synthesize"))).toBe(true);
  });
});
