// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConsensusStatusBadge } from "@/components/consensus-badge";
import { LiveWorkerPanel, clearLiveWorkerPanelCache } from "@/components/live-worker-panel";
import { WorkRoomPanel } from "@/components/work-room-panel";
import type { RoomView } from "@/lib/api";
import type { LiveWorkerConsensus, LiveWorkerSummary } from "@/lib/api-live-workers";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeRoomView(messages: RoomView["messages"]): RoomView {
  return {
    enabled: true,
    counts: {
      messages: messages.length,
      by_kind: {},
      questions: messages.filter((m) => m.kind === "question").length,
      unanswered: messages.filter((m) => m.kind === "question" && !m.answered).length,
    },
    by_step: {},
    seats: [
      { seat: "backend", role: "backend", kind: "work", step: "live", step_status: "running", presence: "online" },
      { seat: "web", role: "web", kind: "work", step: "live", step_status: "running", presence: "online" },
      { seat: "reviewer", role: "reviewer", kind: "review", step: "live", step_status: "running", presence: "online" },
    ],
    messages,
    more: false,
    consults: { total: 0, answered: 0, by_reason: {}, cost_usd: 0, list: [] },
  };
}

function makeWorker(overrides: Partial<LiveWorkerSummary> = {}): LiveWorkerSummary {
  return {
    dispatch_id: "disp-backend-1",
    task_id: "task-auto-1",
    manager_id: "manager",
    seat_key: "backend",
    role_kind: "work",
    role_key: "backend",
    role_charter: "Own backend API endpoints",
    title: "Backend API Worker",
    state: "idle",
    transport_mode: "duplex_chat",
    worktree_mode: "worktree",
    work_dir: "/workspace/repo",
    owned_paths: ["looper/agents/"],
    turn_count: 3,
    cached_input_tokens: 8000,
    total_input_tokens: 10000,
    cache_hit_ratio: 0.8,
    review_mode: "async",
    review_verdict: null,
    last_reviewed_sha: null,
    fast_fix_rounds: 0,
    last_outcome: "succeeded",
    last_summary: "Implemented API routes.",
    files_modified: ["looper/agents/room.py"],
    keep_open: true,
    idle_expires_at: null,
    created_at: "2026-12-18T10:00:00Z",
    updated_at: "2026-12-18T10:05:00Z",
    ended_at: null,
    ...overrides,
  };
}

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function setTextarea(el: HTMLTextAreaElement, value: string, caret = value.length) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
  setter?.call(el, value);
  el.setSelectionRange(caret, caret);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("Autonomous Room @mention, Circuit-Break, Consensus & Promote", () => {
  beforeEach(() => {
    applyLocale("zh");
    clearLiveWorkerPanelCache();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("handles @mention keyboard navigation and ignores keys during Chinese IME composition", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({ status: "ok", result: makeRoomView([]) }), { status: 200 }),
    ));

    await act(async () => {
      root.render(
        <WorkRoomPanel
          taskId="task-ime"
          task={{ status: "running", coordinator_mode: "employee" }}
        />,
      );
    });
    await settle();

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="协作室指令内容"]')!;
    await act(async () => {
      setTextarea(textarea, "请帮忙检查 @re");
    });

    const popup = host.querySelector("[data-room-mention-popup]");
    expect(popup).not.toBeNull();
    expect(popup?.textContent).toContain("@reviewer");

    // During IME composition, Enter must NOT insert the suggestion
    await act(async () => {
      textarea.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    expect(textarea.value).toBe("请帮忙检查 @re");

    // End composition, navigate with ArrowDown/ArrowUp, and insert with Tab
    await act(async () => {
      textarea.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }));
    });
    await act(async () => {
      setTextarea(textarea, "请对齐 @");
    });
    const options = host.querySelectorAll("[data-room-mention-option]");
    expect(options.length).toBeGreaterThanOrEqual(3);

    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true, cancelable: true }));
    });
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true, cancelable: true }));
    });
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    expect(textarea.value).toBe("请对齐 @backend ");
    expect(host.querySelector("[data-room-mention-popup]")).toBeNull();

    // Typing @ again and pressing Escape dismisses popup cleanly
    await act(async () => {
      setTextarea(textarea, "请对齐 @backend @we");
    });
    expect(host.querySelector("[data-room-mention-popup]")).not.toBeNull();
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-room-mention-popup]")).toBeNull();
  });

  it("renders thread_id, round_no, 3-round circuit-break badge, delivery_state, resolved_by, and operator_direct", async () => {
    const messages: RoomView["messages"] = [
      {
        id: 10,
        from: "reviewer",
        to: ["backend"],
        kind: "question",
        body: "Please verify CAS locking on memory update",
        thread_id: 10,
        round_no: 3,
        delivery_state: "circuit_broken",
        reason: "ping_pong_circuit_break",
        resolved_by: "coordinator",
        cc_planner: true,
        answered: true,
        at: "2026-12-18T10:10:00Z",
      },
      {
        id: 11,
        from: "operator",
        to: ["backend", "lead"],
        kind: "info",
        body: "Use pg_advisory_xact_lock as decided",
        thread_id: 10,
        round_no: 4,
        delivery_state: "steered",
        via: "operator_direct",
        resolved_by: "operator",
        cc_planner: true,
        answered: false,
        at: "2026-12-18T10:11:00Z",
      },
    ];
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({ status: "ok", result: makeRoomView(messages) }), { status: 200 }),
    ));

    await act(async () => {
      root.render(
        <WorkRoomPanel
          taskId="task-meta"
          task={{ status: "running", coordinator_mode: "employee" }}
        />,
      );
    });
    await settle();

    expect(host.querySelector('[data-room-thread-chip="10"]')).not.toBeNull();
    expect(host.querySelector('[data-room-round-badge="3"]')).not.toBeNull();
    expect(host.querySelector("[data-room-circuit-break-badge]")).not.toBeNull();
    expect(host.querySelector('[data-room-delivery-state="steered"]')).not.toBeNull();
    expect(host.querySelector('[data-room-resolved-by="coordinator"]')).not.toBeNull();
    expect(host.querySelector('[data-room-resolved-by="operator"]')).not.toBeNull();
    expect(host.querySelector('[data-room-via="operator_direct"]')).not.toBeNull();
  });

  it("renders ConsensusStatusBadge ready green pill and expandable Peer Critic open concerns", async () => {
    const readyConsensus: LiveWorkerConsensus = {
      ready: true,
      agreed_seats: ["backend", "web"],
      working_seats: [],
      open_concerns: [],
    };
    await act(async () => {
      root.render(<ConsensusStatusBadge consensus={readyConsensus} />);
    });
    expect(host.querySelector('[data-consensus-state="ready"]')).not.toBeNull();
    expect(host.textContent).toContain("全员共识就绪");

    const pendingConsensus: LiveWorkerConsensus = {
      ready: false,
      agreed_seats: ["web"],
      working_seats: ["backend"],
      open_concerns: [
        {
          thread_id: 21,
          message_id: 22,
          from: "reviewer",
          to: ["backend"],
          body_preview: "Missing 409 conflict details when worktree is dirty",
        },
      ],
    };
    await act(async () => {
      root.render(<ConsensusStatusBadge consensus={pendingConsensus} />);
    });
    expect(host.querySelector('[data-consensus-state="pending"]')).not.toBeNull();
    expect(host.querySelector("[data-consensus-details]")).toBeNull();

    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-consensus-toggle]")!.click();
    });
    const details = host.querySelector("[data-consensus-details]");
    expect(details).not.toBeNull();
    expect(details?.textContent).toContain("@reviewer");
    expect(details?.textContent).toContain("Missing 409 conflict details when worktree is dirty");
  });

  it("promotes a live worker to a Resident Specialist via 1-click modal in LiveWorkerPanel", async () => {
    const promoteCalls: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/live_workers/read")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: { worker: makeWorker(), events: [], room_messages: [] },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/promote_from_dispatch")) {
        promoteCalls.push(body);
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            specialist: {
              id: "spec-backend-1",
              scope: body.scope,
              project_id: body.project_id ?? null,
              slug: body.slug,
              display_name: body.display_name,
              role_kind: "work",
              role_key: "backend",
              charter: body.charter ?? "",
              owned_paths: body.owned_paths ?? [],
              worktree_mode: "worktree",
              max_concurrency: 2,
              direct_chat_enabled: true,
              memory_distill_mode: body.memory_distill_mode ?? "auto",
            },
          },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const onPromoted = vi.fn();
    await act(async () => {
      root.render(
        <LiveWorkerPanel
          taskId="task-auto-1"
          projectId="proj-1"
          worker={makeWorker()}
          consensus={{
            ready: true,
            agreed_seats: ["backend"],
            working_seats: [],
            open_concerns: [],
          }}
          onPromoted={onPromoted}
        />,
      );
    });
    await settle();

    // Consensus badge renders in header and exactly ONE promote button exists
    expect(host.querySelector("[data-consensus-badge]")).not.toBeNull();
    expect(host.querySelectorAll("[data-live-worker-promote]")).toHaveLength(1);

    // Open Promote modal & verify Escape closes it cleanly
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-live-worker-promote]")!.click();
    });
    expect(document.body.querySelector("[data-promote-specialist-modal]")).not.toBeNull();
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(document.body.querySelector("[data-promote-specialist-modal]")).toBeNull();

    // Re-open Promote modal, switch scope to Global, and submit
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-live-worker-promote]")!.click();
    });
    const modal = document.body.querySelector("[data-promote-specialist-modal]");
    expect(modal).not.toBeNull();

    // Switch scope to Global and submit
    await act(async () => {
      modal!.querySelector<HTMLButtonElement>('[data-promote-scope="global"]')!.click();
    });
    await act(async () => {
      modal!.querySelector<HTMLButtonElement>("[data-promote-submit]")!.click();
    });
    await settle();

    expect(promoteCalls).toHaveLength(1);
    expect(promoteCalls[0]).toMatchObject({
      dispatch_id: "disp-backend-1",
      scope: "global",
      slug: "backend",
      memory_distill_mode: "auto",
    });
    expect(onPromoted).toHaveBeenCalledTimes(1);
    expect(host.querySelector("[data-live-worker-notice]")?.textContent).toContain("@backend");
  });

  it("omits broadcast to=['all'] when @mention targets a specific seat and keeps single promote button on error", async () => {
    const sentPayloads: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/tasks/room")) {
        return new Response(JSON.stringify({ status: "ok", result: makeRoomView([]) }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/room_post")) {
        sentPayloads.push(body);
        return new Response(JSON.stringify({ status: "ok", result: { id: 99 } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/live_workers/read")) {
        return new Response(JSON.stringify({ status: "error", error: { message: "boom" } }), { status: 500 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    await act(async () => {
      root.render(
        <WorkRoomPanel
          taskId="task-mention-route"
          task={{ status: "running", coordinator_mode: "employee" }}
        />,
      );
    });
    await settle();

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="协作室指令内容"]')!;
    await act(async () => {
      setTextarea(textarea, "请 @backend 先跑一遍单测");
    });
    const sendBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find(
      (btn) => btn.textContent?.includes("发送指令") || btn.textContent?.includes("Send"),
    )!;
    await act(async () => {
      sendBtn.click();
    });
    await settle();

    expect(sentPayloads).toHaveLength(1);
    expect(sentPayloads[0]).not.toHaveProperty("to");
    expect(sentPayloads[0]).toMatchObject({ task_id: "task-mention-route", body: "请 @backend 先跑一遍单测" });

    // Even when LiveWorkerPanel renders an error alert, only ONE promote button exists
    await act(async () => {
      root.render(
        <LiveWorkerPanel
          taskId="task-auto-1"
          projectId="proj-1"
          worker={makeWorker()}
        />,
      );
    });
    await settle();
    expect(host.querySelectorAll("[data-live-worker-promote]")).toHaveLength(1);
  });
});
