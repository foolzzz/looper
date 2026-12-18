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

describe("Resident Specialists Sidebar, Project Panel & Direct Worker Chat", () => {
  beforeEach(() => {
    applyLocale("zh");
    clearCommandPaletteCache();
    window.localStorage.clear();
    window.sessionStorage.clear();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("keeps WorkList Specialists section collapsed by default with zero initial fetch, then lazy-loads & warms Cmd+K on expand", async () => {
    let specialistListCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/specialists/list")) {
        specialistListCalls += 1;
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
    expect(specialistListCalls).toBe(0);

    // Expand section -> lazy fetches specialists and warms CommandPalette cache
    const toggleBtn = section!.querySelector<HTMLButtonElement>("button")!;
    await act(async () => {
      toggleBtn.click();
    });
    await settle();

    expect(specialistListCalls).toBe(1);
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

  it("supports ProjectSpecialistsPanel 4-section memory editing, draft approval, and revision rollback", async () => {
    const approveCalls: Record<string, unknown>[] = [];
    const rollbackCalls: Record<string, unknown>[] = [];
    let currentVersion = 2;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/specialists/list")) {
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
                pending_draft_count: 1,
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
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/memory/approve_draft")) {
        approveCalls.push(body);
        currentVersion = 3;
        return new Response(JSON.stringify({
          status: "ok",
          result: { memory: { specialist_id: "spec-1", version: 3, sections: {} } },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/memory/rollback")) {
        rollbackCalls.push(body);
        currentVersion = 4;
        return new Response(JSON.stringify({
          status: "ok",
          result: { memory: { specialist_id: "spec-1", version: 4, sections: {} } },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "ok", result: {} }), { status: 200 });
    }));

    await act(async () => {
      root.render(<ProjectSpecialistsPanel projectId="proj-1" />);
    });
    await settle();

    expect(host.querySelector("[data-memory-version-badge]")?.textContent).toContain("v2");
    expect(host.querySelector('[data-memory-section="architecture_map"]')).not.toBeNull();
    expect(host.querySelector('[data-memory-section="build_test_commands"]')).not.toBeNull();
    expect(host.querySelector('[data-memory-section="known_pitfalls"]')).not.toBeNull();
    expect(host.querySelector('[data-memory-section="recent_decisions"]')).not.toBeNull();

    // Approve draft
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-approve-draft-btn="103"]')!.click();
    });
    await settle();
    expect(approveCalls).toEqual([
      { specialist_id: "spec-1", revision_id: 103, version: 3, base_version: 2 },
    ]);

    // Rollback to v1
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-rollback-version-btn="1"]')!.click();
    });
    await settle();
    expect(rollbackCalls).toEqual([
      { specialist_id: "spec-1", target_version: 1 },
    ]);
  });

  it("surfaces 409 Conflict dirty/unmerged files in DirectWorkerChatView and requires explicit Force Close", async () => {
    const closeCalls: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (url.endsWith("/api/v1/specialists/get")) {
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
              active_dispatch_id: "disp-direct-99",
              memory_version: 5,
            },
            memory: { specialist_id: "spec-web-1", version: 5, sections: {} },
            revisions: [],
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/specialists/direct_chat/close")) {
        closeCalls.push(body);
        if (!body.force) {
          return new Response(JSON.stringify({
            status: "error",
            error: {
              code: "conflict",
              message: "Direct chat worktree has uncommitted changes.",
              details: {
                branch: "looper/spec-web-ui-disp-direct-99",
                dirty_files: ["web/src/App.tsx", "web/src/index.css"],
                unmerged_commits: ["a1b2c3d4 WIP layout tweak"],
              },
            },
          }), { status: 409 });
        }
        return new Response(JSON.stringify({
          status: "ok",
          result: { closed: true, dispatch_id: "disp-direct-99", cleaned_worktree: true },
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

    // Click Close Session -> hits 409 Conflict
    await act(async () => {
      host.querySelector<HTMLButtonElement>("[data-close-direct-chat]")!.click();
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
