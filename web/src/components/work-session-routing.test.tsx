// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  resetBotOwnerRosterCache,
  SessionBotOwnerPicker,
  SessionProjectPicker,
} from "@/components/session-project-picker";
import { WorkMessageRow } from "@/components/work-activity-feed";
import { WorkRouteCapsules } from "@/components/work-route-capsule";
import type { Project } from "@/lib/api";
import {
  parseRouteCapsuleBlocks,
  routeTargetHref,
} from "@/lib/api-session-routing";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const PROJECTS = [
  {
    project_id: "proj-alpha",
    name: "Alpha Repo",
    description: "Primary backend",
    work_dir: "/tmp/alpha",
    task_count: 1,
    active_count: 1,
    created_at: "2026-12-01T00:00:00Z",
  },
] as unknown as Project[];

function okJson(result: unknown) {
  return new Response(JSON.stringify({ status: "ok", result }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function errJson(status: number, code: string, message: string) {
  return new Response(JSON.stringify({ status: "error", error: { code, message } }), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

let host: HTMLDivElement;
let root: Root;

async function settle(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

describe("Session-Level Routing & Route Capsule UI", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = "";
    resetBotOwnerRosterCache();
    applyLocale("zh");
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    host.remove();
    vi.restoreAllMocks();
  });

  it("parseRouteCapsuleBlocks extracts capsules and proposals while preserving prose and ignoring malformed JSON", () => {
    const raw = [
      "已帮你分派给后端负责人。",
      "",
      '[ROUTE_CAPSULE #sre-111]{"event_id":"sre-111","state":"routed","route_kind":"auto_route","from_bot_id":"manager","from_bot_name":"秘书","to_bot_id":"bot-api","to_bot_name":"API Bot","target_session_key":"workspace:web:ws-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","chat_session_id":"ws-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","target_mode":"new_session","subject":"Fix latency","hop_depth":1}',
      "[ROUTE_CAPSULE #sre-bad]{not-json",
      '[ROUTE_PROPOSAL #sre-222]{"event_id":"sre-222","state":"needs_you","needs_you":true,"reason":"hop_limit_exceeded","from_bot_id":"bot-api","from_bot_name":"API Bot","subject":"Escalated","hop_depth":3,"max_hops":2,"candidates":[{"to_bot_id":"bot-infra","to_bot_name":"Infra Bot","target_session_key":"new"}]}',
    ].join("\n");

    const parsed = parseRouteCapsuleBlocks(raw);
    expect(parsed.prose).toContain("已帮你分派给后端负责人。");
    expect(parsed.prose).toContain("[ROUTE_CAPSULE #sre-bad]{not-json");
    expect(parsed.prose).not.toContain("sre-111");
    expect(parsed.prose).not.toContain("sre-222");
    expect(parsed.blocks).toHaveLength(2);
    expect(parsed.blocks[0].kind).toBe("capsule");
    expect(parsed.blocks[1].kind).toBe("proposal");
    if (parsed.blocks[1].kind === "proposal") {
      expect(parsed.blocks[1].needs_you).toBe(true);
      expect(parsed.blocks[1].candidates).toHaveLength(1);
    }
  });

  it("routeTargetHref builds canonical work hash URLs for workspace, task, and main sessions", () => {
    expect(routeTargetHref("bot-api", "workspace:web:ws-123", "ws-123", null)).toBe(
      "#work/manager/bot-api/session/ws-123",
    );
    expect(routeTargetHref("manager", "workspace:web:ws-123", "ws-123", null)).toBe(
      "#work/manager/session/ws-123",
    );
    expect(routeTargetHref("bot-api", "task:web:task-9", "task-chat:task-9", "task-9")).toBe(
      "#work/task/task-9",
    );
    expect(routeTargetHref("bot-api", "main", null, null)).toBe("#work/manager/bot-api");
  });

  it("renders interactive Route Capsule inside WorkMessageRow supporting Open, Reroute popover, and Recall", async () => {
    const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
      calls.push({ url, body });

      if (url.endsWith("/api/v1/managers/list")) {
        return okJson({
          managers: [
            { id: "manager", name: "秘书", enabled: true },
            { id: "bot-api", name: "API Bot", enabled: true },
            { id: "bot-ui", name: "UI Bot", enabled: true },
          ],
        });
      }
      if (url.endsWith("/api/v1/chat/targets")) {
        return okJson({ targets: [] });
      }
      if (url.endsWith("/api/v1/sessions/list")) {
        return okJson({
          items: [
            {
              bot_id: "bot-ui",
              bot_name: "UI Bot",
              session_key: "workspace:web:ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              chat_session_id: "ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              kind: "workspace",
              channel: "web",
              title: "Checkout UI Fixes",
              project_id: null,
              project_name: null,
              worker_project_ids: [],
              lifecycle_state: "active",
              runtime_state: "idle",
              status: "idle",
              last_error: null,
              primary_work_dir: null,
              worktree_path: null,
              worktree_branch: null,
              auto_archive_idle_seconds: null,
              legacy_task_id: null,
              task_status: null,
              coordinator_mode: null,
              waiting_gates: 0,
              active_worker_count: 0,
              total_worker_count: 0,
              created_at: null,
              last_active_at: null,
              archived_at: null,
            },
          ],
          next_cursor: null,
        });
      }
      if (url.endsWith("/api/v1/session_routing/reroute")) {
        return okJson({
          original_event: { id: "sre-100", state: "rerouted" },
          new_event: {
            id: "sre-101",
            to_bot_id: "bot-ui",
            target_session_key: "workspace:web:ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            state: "routed",
          },
          target_session: {
            bot_id: "bot-ui",
            bot_name: "UI Bot",
            session_key: "workspace:web:ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            chat_session_id: "ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            legacy_task_id: null,
          },
          stopped_previous: true,
          learning_tag: "routing_correction:bot-api->bot-ui",
        });
      }
      if (url.endsWith("/api/v1/session_routing/recall")) {
        return okJson({
          event: { id: "sre-101", state: "recalled" },
          stopped_target: true,
        });
      }
      return okJson({});
    });

    const content = [
      "已派发给 API Bot 处理。",
      '[ROUTE_CAPSULE #sre-100]{"event_id":"sre-100","state":"routed","route_kind":"auto_route","from_bot_id":"manager","from_bot_name":"秘书","to_bot_id":"bot-api","to_bot_name":"API Bot","target_session_key":"workspace:web:ws-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","chat_session_id":"ws-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","target_mode":"new_session","subject":"Fix checkout bug","hop_depth":1}',
    ].join("\n\n");

    await act(async () => {
      root.render(
        <WorkMessageRow
          message={{ id: "m-1", role: "assistant", content }}
        />,
      );
    });
    await settle();

    // Verify Open Session link.
    const openLink = host.querySelector<HTMLAnchorElement>('[data-route-capsule-open="sre-100"]');
    expect(openLink).not.toBeNull();
    expect(openLink?.getAttribute("href")).toBe("#work/manager/bot-api/session/ws-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");

    // Open Reroute popover -> select UI Bot + existing session -> confirm.
    const rerouteToggle = host.querySelector<HTMLButtonElement>('[data-route-capsule-reroute-toggle="sre-100"]');
    expect(rerouteToggle).not.toBeNull();
    await act(async () => {
      rerouteToggle?.click();
    });
    await settle();

    const botSelect = host.querySelector<HTMLSelectElement>("[data-route-reroute-bot]");
    expect(botSelect).not.toBeNull();
    await act(async () => {
      if (botSelect) {
        botSelect.value = "bot-ui";
        botSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
    await settle();

    const sessSelect = host.querySelector<HTMLSelectElement>("[data-route-reroute-session]");
    expect(sessSelect?.textContent).toContain("Checkout UI Fixes");
    await act(async () => {
      if (sessSelect) {
        sessSelect.value = "workspace:web:ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        sessSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
    await settle();

    const confirmBtn = host.querySelector<HTMLButtonElement>("[data-route-reroute-confirm]");
    await act(async () => {
      confirmBtn?.click();
    });
    await settle();

    const rerouteCall = calls.find((c) => c.url.endsWith("/api/v1/session_routing/reroute"));
    expect(rerouteCall?.body).toMatchObject({
      event_id: "sre-100",
      to_bot_id: "bot-ui",
      target_session_key: "workspace:web:ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    });

    // Capsule now points to sre-101 on UI Bot.
    const updatedLink = host.querySelector<HTMLAnchorElement>('[data-route-capsule-open="sre-101"]');
    expect(updatedLink?.getAttribute("href")).toBe("#work/manager/bot-ui/session/ws-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");

    // Click Recall -> transitions to recalled state.
    const recallBtn = host.querySelector<HTMLButtonElement>('[data-route-capsule-recall="sre-101"]');
    await act(async () => {
      recallBtn?.click();
    });
    await settle();

    const capsuleEl = host.querySelector('[data-work-route-capsule="capsule"]');
    expect(capsuleEl?.getAttribute("data-route-state")).toBe("recalled");
    expect(host.querySelector('[data-route-capsule-open="sre-101"]')).toBeNull();
  });

  it("renders 1-click Disambiguation Proposal Pills in EN and transitions to active capsule on confirm", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "en");
    applyLocale("en");

    let confirmCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/session_routing/confirm_proposal")) {
        confirmCalls += 1;
        if (confirmCalls === 1) {
          return errJson(500, "internal", "temporary dispatch failure");
        }
        return okJson({
          event: {
            id: "sre-prop-1",
            to_bot_id: "bot-api",
            target_session_key: "workspace:web:ws-cccccccccccccccccccccccccccccccc",
            state: "routed",
          },
          target_session: {
            bot_id: "bot-api",
            bot_name: "API Bot",
            session_key: "workspace:web:ws-cccccccccccccccccccccccccccccccc",
            chat_session_id: "ws-cccccccccccccccccccccccccccccccc",
            legacy_task_id: null,
          },
          correlation_id: "corr-1",
        });
      }
      return okJson({});
    });

    const parsed = parseRouteCapsuleBlocks(
      '[ROUTE_PROPOSAL #sre-prop-1]{"event_id":"sre-prop-1","state":"proposed","needs_you":false,"reason":"low_confidence","from_bot_id":"manager","from_bot_name":"Secretary","subject":"Investigate 502 spike","confidence":0.48,"hop_depth":1,"candidates":[{"to_bot_id":"bot-api","to_bot_name":"API Bot","target_session_key":"new","label":"API Bot · New session","reason":"gateway logs"},{"to_bot_id":"bot-ui","to_bot_name":"UI Bot","target_session_key":"new","label":"UI Bot · New session"}]}',
    );

    await act(async () => {
      root.render(<WorkRouteCapsules blocks={parsed.blocks} />);
    });
    await settle();

    expect(host.textContent).toContain("Low routing confidence");
    const pill = host.querySelector<HTMLButtonElement>('[data-route-proposal-pill="bot-api"]');
    expect(pill).not.toBeNull();

    // First click fails -> shows dismissible + retryable alert.
    await act(async () => {
      pill?.click();
    });
    await settle();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("temporary dispatch failure");

    // Click Retry -> succeeds and turns into routed capsule with Open Session link.
    const retryBtn = host.querySelector<HTMLButtonElement>('[data-route-proposal-retry="sre-prop-1"]');
    await act(async () => {
      retryBtn?.click();
    });
    await settle();

    expect(host.querySelector('[data-work-route-capsule="capsule"]')).not.toBeNull();
    expect(host.querySelector('[data-route-capsule-open="sre-prop-1"]')?.getAttribute("href")).toBe(
      "#work/manager/bot-api/session/ws-cccccccccccccccccccccccccccccccc",
    );
  });

  it("mounts SessionBotOwnerPicker beside SessionProjectPicker, transfers ownership, handles errors, and hides when <= 1 Bot", async () => {
    const onUpdated = vi.fn();
    let failNext = true;
    const calledUrls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      calledUrls.push(url);
      if (url.endsWith("/api/v1/sessions/get")) {
        return okJson({
          session: {
            bot_id: "bot-api",
            session_key: "workspace:web:ws-11111111111111111111111111111111",
            project_id: "proj-alpha",
          },
        });
      }
      if (url.endsWith("/api/v1/managers/list")) {
        return okJson({
          managers: [
            { id: "manager", name: "秘书", enabled: true },
            { id: "bot-api", name: "API Bot", enabled: true },
            { id: "bot-ui", name: "UI Bot", enabled: true },
          ],
        });
      }
      if (url.endsWith("/api/v1/chat/targets")) {
        return okJson({ targets: [] });
      }
      if (url.endsWith("/api/v1/session_routing/reassign_bot")) {
        if (failNext) {
          failNext = false;
          return errJson(500, "internal", "transfer busy");
        }
        return okJson({
          session: {
            bot_id: "bot-ui",
            bot_name: "UI Bot",
            session_key: "workspace:web:ws-11111111111111111111111111111111",
            chat_session_id: "ws-11111111111111111111111111111111",
            legacy_task_id: null,
          },
          route_event: { id: "sre-r1", route_kind: "reassigned", state: "routed" },
          chat_session_id: "ws-11111111111111111111111111111111",
          handoff_brief: "[SESSION OWNERSHIP TRANSFER HANDOFF]",
          learning_tag: "routing_correction:bot-api->bot-ui",
        });
      }
      return okJson({});
    });

    await act(async () => {
      root.render(
        <SessionProjectPicker
          botId="bot-api"
          sessionKey="workspace:web:ws-11111111111111111111111111111111"
          initialProjectId="proj-alpha"
          projects={PROJECTS}
          onUpdated={onUpdated}
        />,
      );
    });
    await settle();

    expect(host.querySelector("[data-session-project-picker]")).not.toBeNull();
    const botSelect = host.querySelector<HTMLSelectElement>("[data-session-bot-picker]");
    expect(botSelect).not.toBeNull();
    expect(botSelect?.value).toBe("bot-api");

    // First transfer attempt fails -> rolls back value and renders dismissible/retryable alert.
    await act(async () => {
      if (botSelect) {
        botSelect.value = "bot-ui";
        botSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
    await settle();

    expect(botSelect?.value).toBe("bot-api");
    expect(host.querySelector("[data-session-bot-picker-error]")?.textContent).toContain("transfer busy");

    // Click Retry -> succeeds, calls onUpdated, updates hash.
    const retryBtn = host.querySelector<HTMLButtonElement>("[data-session-bot-picker-retry]");
    await act(async () => {
      retryBtn?.click();
    });
    await settle();

    expect(botSelect?.value).toBe("bot-ui");
    expect(onUpdated).toHaveBeenCalledTimes(1);
    expect(window.location.hash).toBe("#work/manager/bot-ui/session/ws-11111111111111111111111111111111");

    // When sessionKey is null (e.g., non-session views like #gates), nothing is rendered and no routing calls fire.
    calledUrls.length = 0;
    await act(async () => {
      root.render(<SessionBotOwnerPicker botId="manager" sessionKey={null} />);
    });
    await settle();
    expect(host.querySelector("[data-session-bot-picker]")).toBeNull();
    expect(calledUrls.some((u) => u.includes("/api/v1/session_routing/"))).toBe(false);
  });

  it("hides SessionBotOwnerPicker gracefully when only 1 Bot exists", async () => {
    resetBotOwnerRosterCache();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/managers/list")) {
        return okJson({ managers: [{ id: "manager", name: "秘书", enabled: true }] });
      }
      if (url.endsWith("/api/v1/chat/targets")) {
        return okJson({ targets: [] });
      }
      return okJson({});
    });

    await act(async () => {
      root.render(
        <SessionBotOwnerPicker
          botId="manager"
          sessionKey="workspace:web:ws-11111111111111111111111111111111"
        />,
      );
    });
    await settle();
    expect(host.querySelector("[data-session-bot-picker]")).toBeNull();
  });

  it("closes ReroutePopover on Escape, re-syncs RouteCapsuleCard when block changes, and shows disabled current Bot fallback option", async () => {
    let resolveReassign!: (res: Response) => void;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/managers/list")) {
        return okJson({
          managers: [
            { id: "manager", name: "秘书", enabled: true },
            { id: "bot-ui", name: "UI Bot", enabled: true },
          ],
        });
      }
      if (url.endsWith("/api/v1/chat/targets")) {
        return okJson({ targets: [] });
      }
      if (url.endsWith("/api/v1/sessions/list")) {
        return okJson({ items: [], next_cursor: null });
      }
      if (url.endsWith("/api/v1/session_routing/reassign_bot")) {
        return new Promise<Response>((resolve) => {
          resolveReassign = resolve;
        });
      }
      return okJson({});
    });

    const parsed1 = parseRouteCapsuleBlocks(
      '[ROUTE_CAPSULE #sre-esc]{"event_id":"sre-esc","state":"routed","route_kind":"auto_route","from_bot_id":"manager","to_bot_id":"bot-api","to_bot_name":"API Bot","target_session_key":"workspace:web:ws-11111111111111111111111111111111","chat_session_id":"ws-11111111111111111111111111111111","target_mode":"new_session","subject":"Initial","hop_depth":1}',
    );
    await act(async () => {
      root.render(<WorkRouteCapsules blocks={parsed1.blocks} />);
    });
    await settle();

    // Open popover, press Escape -> closes cleanly.
    const toggle = host.querySelector<HTMLButtonElement>('[data-route-capsule-reroute-toggle="sre-esc"]');
    await act(async () => {
      toggle?.click();
    });
    await settle();
    const popover = host.querySelector<HTMLDivElement>('[data-route-reroute-popover="sre-esc"]');
    expect(popover).not.toBeNull();
    expect(host.querySelector<HTMLInputElement>("[data-route-reroute-note]")?.getAttribute("aria-label")).toBeTruthy();

    await act(async () => {
      popover?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    await settle();
    expect(host.querySelector('[data-route-reroute-popover="sre-esc"]')).toBeNull();

    // Re-render with updated block -> local state re-syncs cleanly.
    const parsed2 = parseRouteCapsuleBlocks(
      '[ROUTE_CAPSULE #sre-esc]{"event_id":"sre-esc","state":"routed","route_kind":"auto_route","from_bot_id":"manager","to_bot_id":"bot-ui","to_bot_name":"UI Bot","target_session_key":"workspace:web:ws-22222222222222222222222222222222","chat_session_id":"ws-22222222222222222222222222222222","target_mode":"new_session","subject":"Updated","hop_depth":1}',
    );
    await act(async () => {
      root.render(<WorkRouteCapsules blocks={parsed2.blocks} />);
    });
    await settle();
    expect(host.querySelector('[data-route-capsule-open="sre-esc"]')?.getAttribute("href")).toBe(
      "#work/manager/bot-ui/session/ws-22222222222222222222222222222222",
    );

    // Disabled current Bot appears as fallback option, and mid-reassign session switch ignores stale response.
    const onReassigned = vi.fn();
    await act(async () => {
      root.render(
        <SessionBotOwnerPicker
          botId="bot-retired"
          sessionKey="workspace:web:ws-11111111111111111111111111111111"
          onReassigned={onReassigned}
        />,
      );
    });
    await settle();

    const botSelect = host.querySelector<HTMLSelectElement>("[data-session-bot-picker]");
    expect(botSelect?.value).toBe("bot-retired");
    expect(botSelect?.textContent).toContain("bot-retired");

    // Start reassign on session 1, then switch to session 2 before it resolves.
    await act(async () => {
      if (botSelect) {
        botSelect.value = "bot-ui";
        botSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });
    await act(async () => {
      root.render(
        <SessionBotOwnerPicker
          botId="manager"
          sessionKey="workspace:web:ws-22222222222222222222222222222222"
          onReassigned={onReassigned}
        />,
      );
    });
    await act(async () => {
      resolveReassign(
        okJson({
          session: {
            bot_id: "bot-ui",
            bot_name: "UI Bot",
            session_key: "workspace:web:ws-11111111111111111111111111111111",
            chat_session_id: "ws-11111111111111111111111111111111",
            legacy_task_id: null,
          },
          route_event: { id: "sre-stale", route_kind: "reassigned", state: "routed" },
          chat_session_id: "ws-11111111111111111111111111111111",
          handoff_brief: "stale",
          learning_tag: "routing_correction:bot-retired->bot-ui",
        }),
      );
    });
    await settle();

    // Session 2 keeps its own Bot ("manager") and stale onReassigned callback was NOT called!
    expect(host.querySelector<HTMLSelectElement>("[data-session-bot-picker]")?.value).toBe("manager");
    expect(onReassigned).not.toHaveBeenCalled();
  });
});
