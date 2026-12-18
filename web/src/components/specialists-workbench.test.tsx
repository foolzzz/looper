// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CommandPalette, clearCommandPaletteCache } from "@/components/command-palette";
import { DirectWorkerChatView } from "@/components/direct-worker-chat-view";
import { ProjectSpecialistsPanel } from "@/components/project-specialists-panel";
import { WorkList } from "@/components/work-list";
import { WorkConversationStateProvider } from "@/lib/use-work-conversation-state";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 8; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

function setFieldValue(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = el instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("Resident Specialists Sidebar, Project Panel & Direct Worker Chat", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    applyLocale("zh");
    clearCommandPaletteCache();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("keeps WorkList Specialists section collapsed by default with zero initial fetch, then lazy-loads with closed=True payload & warms Cmd+K", async () => {
    const specialistListBodies: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/specialists/list")) {
        specialistListBodies.push(body);
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            specialists: [
              {
                id: "spec-global-sec",
                scope: "global",
                project_id: null,
                slug: "security-reviewer",
                display_name: "Security Reviewer",
                role_kind: "review",
                role_key: "reviewer",
                charter: "Audit auth & SQL safety",
                owned_paths: [],
                worktree_mode: "worktree",
                max_concurrency: 2,
                direct_chat_enabled: true,
                memory_distill_mode: "draft",
                active_dispatch_count: 0,
                has_pending_draft: false,
              },
              {
                id: "spec-proj-web",
                scope: "project",
                project_id: "proj-1",
                slug: "web-workbench",
                display_name: "Web Workbench Specialist",
                role_kind: "work",
                role_key: "web",
                charter: "Own React UI",
                owned_paths: ["web/src/"],
                worktree_mode: "worktree",
                max_concurrency: 2,
                direct_chat_enabled: true,
                memory_distill_mode: "auto",
                active_dispatch_count: 1,
                active_direct_chat_dispatch_id: "disp-dc-1",
                has_pending_draft: true,
              },
            ],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/project_admin/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { projects: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/work_list")) {
        return new Response(JSON.stringify({ status: "ok", result: { items: [], next_cursor: null } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/tasks/archived_list")) {
        return new Response(JSON.stringify({ status: "ok", result: { items: [] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/ops/gates/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { gates: [], total: 0, has_more: false } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/managers/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { managers: [{ id: "manager", name: "管家", enabled: true }] } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/operator_chat/sessions") || url.endsWith("/api/v1/manager_sessions/list")) {
        return new Response(JSON.stringify({ status: "ok", result: { sessions: [] } }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const onOpenSpecialist = vi.fn();
    await act(async () => {
      root.render(
        <WorkConversationStateProvider>
          <WorkList
            selection={{ kind: "manager" }}
            preferredProjectId={null}
            onOpenTask={vi.fn()}
            onOpenManager={vi.fn()}
            onOpenSpecialist={onOpenSpecialist}
            onFinder={vi.fn()}
            onFind={vi.fn()}
          />
        </WorkConversationStateProvider>,
      );
    });
    await settle();

    const section = host.querySelector<HTMLElement>('[data-work-section="specialists"]');
    expect(section).not.toBeNull();
    expect(section?.getAttribute("data-open")).toBe("false");
    // Browser stand-in guard: zero /api/v1/specialists/list requests on initial collapsed render!
    expect(specialistListBodies).toHaveLength(0);

    // Expand section -> lazy fetches specialists with strict Wave 2 closed=True payload
    const toggleBtn = section!.querySelector<HTMLButtonElement>("button")!;
    await act(async () => {
      toggleBtn.click();
    });
    await settle();

    expect(specialistListBodies).toEqual([{ scope: "all", status: "active" }]);
    expect(specialistListBodies[0]).not.toHaveProperty("include_global");
    expect(specialistListBodies[0]).not.toHaveProperty("include_archived");
    expect(section?.textContent).toContain("常驻专岗 · 2");
    expect(host.querySelector('[data-work-specialist-item="security-reviewer"]')?.textContent).toContain("全局");
    expect(host.querySelector('[data-work-specialist-item="web-workbench"]')?.textContent).toContain("项目");

    await act(async () => {
      host.querySelector<HTMLAnchorElement>('[data-work-specialist-item="web-workbench"]')!.click();
    });
    expect(onOpenSpecialist).toHaveBeenCalledWith(expect.objectContaining({ id: "spec-proj-web" }));

    // CommandPalette immediately sees the warmed specialists without waiting for HTTP
    const onNavigateWork = vi.fn();
    await act(async () => {
      root.render(
        <CommandPalette
          open={true}
          onClose={vi.fn()}
          onNavigatePage={vi.fn()}
          onNavigateWork={onNavigateWork}
          onOpenSettings={vi.fn()}
        />,
      );
    });
    expect(host.textContent).toContain("Security Reviewer");
    expect(host.textContent).toContain("Web Workbench Specialist");
  });

  it("enforces Wave 2 closed=True payloads for ProjectSpecialistsPanel memory update/approve/rollback, modal inline errors, and Escape close", async () => {
    const listBodies: Record<string, unknown>[] = [];
    const memoryUpdateBodies: Record<string, unknown>[] = [];
    const approveBodies: Record<string, unknown>[] = [];
    const rollbackBodies: Record<string, unknown>[] = [];
    let currentVersion = 2;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/specialists/list")) {
        listBodies.push(body);
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            specialists: [
              {
                id: "spec-1",
                scope: "project",
                project_id: "proj-1",
                slug: "backend-api",
                display_name: "Backend API",
                role_kind: "work",
                role_key: "backend",
                charter: "Own v1 endpoints",
                owned_paths: ["looper/agents/v1_domains/"],
                worktree_mode: "worktree",
                max_concurrency: 2,
                direct_chat_enabled: true,
                memory_distill_mode: "draft",
                memory_version: currentVersion,
                has_pending_draft: true,
                active_dispatch_count: 0,
              },
            ],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/get")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            specialist: {
              id: "spec-1",
              scope: "project",
              project_id: "proj-1",
              slug: "backend-api",
              display_name: "Backend API",
              role_kind: "work",
              role_key: "backend",
              charter: "Own v1 endpoints",
              owned_paths: ["looper/agents/v1_domains/"],
              worktree_mode: "worktree",
              max_concurrency: 2,
              direct_chat_enabled: true,
              memory_distill_mode: "draft",
            },
            memory: {
              specialist_id: "spec-1",
              version: currentVersion,
              sections: {
                architecture_map: "looper/agents/v1_domains/",
                build_test_commands: "uv run pytest",
                known_pitfalls: "Never mutate required fields",
                recent_decisions: "Use advisory lock",
              },
              updated_by: "distiller",
            },
            revisions: [
              {
                id: 103,
                specialist_id: "spec-1",
                version: 3,
                base_version: 2,
                state: "draft",
                diff_summary: "Added consensus schema notes",
                sections: {
                  architecture_map: "looper/agents/v1_domains/ + consensus",
                  build_test_commands: "uv run pytest",
                  known_pitfalls: "Never mutate required fields",
                  recent_decisions: "Use advisory lock",
                },
              },
              {
                id: 102,
                specialist_id: "spec-1",
                version: 2,
                base_version: 1,
                state: "applied",
                diff_summary: "Initial v2",
                sections: {
                  architecture_map: "looper/agents/v1_domains/",
                  build_test_commands: "uv run pytest",
                  known_pitfalls: "",
                  recent_decisions: "",
                },
              },
              {
                id: 101,
                specialist_id: "spec-1",
                version: 1,
                base_version: 0,
                state: "superseded",
                diff_summary: "Bootstrap v1",
                sections: {
                  architecture_map: "old",
                  build_test_commands: "",
                  known_pitfalls: "",
                  recent_decisions: "",
                },
              },
            ],
            active_dispatches: [],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/create")) {
        return new Response(JSON.stringify({
          status: "error",
          error: { code: "conflict", message: "slug 'backend-api' already exists in project" },
        }), { status: 409 });
      }
      if (url.endsWith("/api/v1/specialists/memory/update")) {
        memoryUpdateBodies.push(body);
        currentVersion = 3;
        return new Response(JSON.stringify({
          status: "ok",
          result: { memory: { specialist_id: "spec-1", version: 3, sections: body.sections } },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/memory/approve_draft")) {
        approveBodies.push(body);
        currentVersion = 4;
        return new Response(JSON.stringify({
          status: "ok",
          result: { memory: { specialist_id: "spec-1", version: 4, sections: {} } },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/memory/rollback")) {
        rollbackBodies.push(body);
        currentVersion = 5;
        return new Response(JSON.stringify({
          status: "ok",
          result: { memory: { specialist_id: "spec-1", version: 5, sections: {} } },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    await act(async () => {
      root.render(<ProjectSpecialistsPanel projectId="proj-1" />);
    });
    await settle();

    // Strict closed=True list payload
    expect(listBodies[0]).toEqual({ scope: "all", project_id: "proj-1", status: "active" });
    expect(listBodies[0]).not.toHaveProperty("include_global");

    expect(host.querySelector("[data-memory-version-badge]")?.textContent).toContain("v2");

    // Save memory -> strictly NO base_version in payload
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-save-memory-btn]")!.click();
    });
    await settle();
    expect(memoryUpdateBodies).toHaveLength(1);
    expect(memoryUpdateBodies[0]).not.toHaveProperty("base_version");
    expect(Object.keys(memoryUpdateBodies[0]).sort()).toEqual(["sections", "specialist_id"]);

    // Approve draft -> strictly ONLY { specialist_id, version }
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-approve-draft-btn="103"]')!.click();
    });
    await settle();
    expect(approveBodies).toEqual([{ specialist_id: "spec-1", version: 3 }]);
    expect(approveBodies[0]).not.toHaveProperty("revision_id");
    expect(approveBodies[0]).not.toHaveProperty("base_version");

    // Rollback to v1
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-rollback-version-btn="1"]')!.click();
    });
    await settle();
    expect(rollbackBodies).toEqual([{ specialist_id: "spec-1", target_version: 1 }]);

    // Create modal: submit error displays INSIDE modal, and Escape closes modal cleanly
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-create-specialist-btn]")!.click();
    });
    const modal = host.querySelector<HTMLElement>("[data-specialist-crud-modal]");
    expect(modal).not.toBeNull();
    const slugInput = modal!.querySelector<HTMLInputElement>('input[placeholder="backend-api"]')!;
    const nameInput = modal!.querySelector<HTMLInputElement>('input[placeholder="后端架构专岗"], input[placeholder="Backend Specialist"]')!;
    await act(async () => {
      setFieldValue(slugInput, "backend-api");
      setFieldValue(nameInput, "Duplicate Specialist");
    });
    await act(async () => {
      modal!.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await settle();

    // Error must appear INSIDE the modal dialog so it isn't obscured by overlay
    const modalError = modal!.querySelector("[data-specialist-modal-error]");
    expect(modalError).not.toBeNull();
    expect(modalError?.textContent).toContain("already exists");

    // Pressing Escape closes the modal
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(host.querySelector("[data-specialist-crud-modal]")).toBeNull();
  });

  it("separates answer.thinking from answer.delta, resolves direct_chat dispatch after send, and parses Wave 2 409 dirty worktree text + Force Close", async () => {
    const closeCalls: Record<string, unknown>[] = [];
    let getCalls = 0;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/specialists/get")) {
        getCalls += 1;
        return new Response(JSON.stringify({
          status: "ok",
          result: {
            specialist: {
              id: "spec-web-1",
              scope: "project",
              project_id: "proj-1",
              slug: "web-ui",
              display_name: "Web UI Specialist",
              role_kind: "work",
              role_key: "web",
              charter: "Own frontend",
              owned_paths: ["web/src/"],
              worktree_mode: "worktree",
              max_concurrency: 2,
              direct_chat_enabled: true,
              memory_distill_mode: "auto",
              memory_version: 5,
            },
            memory: { specialist_id: "spec-web-1", version: 5, sections: {} },
            revisions: [],
            // First mount has no active dispatch; after send, Wave 2 returns active_dispatches with direct_chat!
            active_dispatches:
              getCalls >= 2
                ? [
                    {
                      dispatch_id: "disp-direct-99",
                      dispatch_kind: "direct_chat",
                      state: "idle",
                      chat_session_id: "worker-chat:disp-direct-99",
                      memory_version_used: 5,
                    },
                  ]
                : [],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/operator_chat/send")) {
        return new Response(JSON.stringify({
          status: "ok",
          result: { correlation_id: "corr-direct-1" },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/operator_chat/reply_events")) {
        const sse = [
          "event: answer.thinking\ndata: {\"delta\":\"Internal chain-of-thought\"}\n\n",
          "event: answer.delta\ndata: {\"text\":\"Visible answer \"}\n\n",
          "event: answer.final\ndata: {\"text\":\"Visible answer complete.\",\"response\":{\"message\":\"Visible answer complete.\"},\"outcome\":\"answered\"}\n\n",
        ].join("");
        return new Response(sse, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      if (url.endsWith("/api/v1/specialists/direct_chat/close")) {
        closeCalls.push(body);
        if (!body.force) {
          // Exact Wave 2 409 error text format without structured details
          return new Response(JSON.stringify({
            status: "error",
            error: {
              code: "conflict",
              message:
                "direct-chat worktree has uncommitted changes or unmerged commits; pass force=true to discard (branch=looper/spec-web-ui-disp-direct-99, dirty_files=['web/src/App.tsx', 'web/src/index.css'], unmerged_commits=['a1b2c3d4 WIP layout tweak'])",
            },
          }), { status: 409 });
        }
        return new Response(JSON.stringify({
          status: "ok",
          result: { dispatch_id: "disp-direct-99", state: "released", worktree_removed: true },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    const onSessionClosed = vi.fn();
    await act(async () => {
      root.render(
        <DirectWorkerChatView
          specialistId="spec-web-1"
          projectId="proj-1"
          onSessionClosed={onSessionClosed}
        />,
      );
    });
    await settle();

    expect(host.querySelector("[data-direct-chat-memory-version]")?.textContent).toContain("v5");
    expect(host.querySelector("[data-close-direct-chat]")).toBeNull();

    // Send a direct chat message -> streams thinking separately from answer delta & refreshes active_dispatches
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="直聊输入内容"]')!;
    await act(async () => {
      setFieldValue(textarea, "Check the header layout");
    });
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-direct-chat-steer]")!.click();
    });
    await settle();

    // Thinking MUST stay inside [data-direct-chat-thinking] and NEVER leak into visible [data-direct-chat-body]
    const workerBubble = host.querySelector<HTMLElement>('[data-direct-chat-message="worker"]')!;
    expect(workerBubble.querySelector("[data-direct-chat-thinking]")?.textContent).toContain("Internal chain-of-thought");
    expect(workerBubble.querySelector("[data-direct-chat-body]")?.textContent).toBe("Visible answer complete.");
    expect(workerBubble.querySelector("[data-direct-chat-body]")?.textContent).not.toContain("Internal chain-of-thought");

    // Close Session button now appears because getSpecialist resolved active_dispatches[0].dispatch_id!
    const closeBtn = host.querySelector<HTMLButtonElement>("[data-close-direct-chat]");
    expect(closeBtn).not.toBeNull();

    // Click Close Session -> hits Wave 2 409 Conflict text format
    await act(async () => {
      closeBtn!.click();
    });
    await settle();

    expect(closeCalls).toEqual([{ dispatch_id: "disp-direct-99" }]);
    const conflictBox = host.querySelector("[data-direct-chat-dirty-conflict]");
    expect(conflictBox).not.toBeNull();
    expect(conflictBox?.textContent).toContain("looper/spec-web-ui-disp-direct-99");
    expect(conflictBox?.textContent).toContain("web/src/App.tsx");
    expect(conflictBox?.textContent).toContain("web/src/index.css");
    expect(conflictBox?.textContent).toContain("a1b2c3d4 WIP layout tweak");
    expect(onSessionClosed).not.toHaveBeenCalled();

    // Explicit Force Close sends force: true and closes session
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-force-close-direct-chat]")!.click();
    });
    await settle();

    expect(closeCalls).toEqual([
      { dispatch_id: "disp-direct-99" },
      { dispatch_id: "disp-direct-99", force: true },
    ]);
    expect(host.querySelector("[data-direct-chat-dirty-conflict]")).toBeNull();
    expect(onSessionClosed).toHaveBeenCalledWith("disp-direct-99");
  });
});
