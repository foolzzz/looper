// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ManagersSection } from "@/components/managers-settings";
import * as api from "@/lib/api";
import { MANAGER_EXAMPLE } from "@/lib/manager-example";
import * as v1 from "@/lib/v1";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  fetchManagers: vi.fn(),
  createManager: vi.fn(),
  updateManager: vi.fn(),
  confirmManagerUpdate: vi.fn(),
  deleteManager: vi.fn(),
  putManagerTemplate: vi.fn(),
  deleteManagerTemplate: vi.fn(),
  fetchProjects: vi.fn(async () => []),
  fetchRoleTemplates: vi.fn(async () => ({ templates: [] })),
  fetchRegistry: vi.fn(async () => ({ providers: [], profiles: [] })),
}));

vi.mock("@/lib/chat-bindings-api", () => ({
  fetchChatBindings: vi.fn(async () => []),
  listCapabilitySets: vi.fn(async () => []),
}));
vi.mock("@/lib/v1", async (original) => ({
  ...(await original<typeof import("@/lib/v1")>()),
  callV1: vi.fn(async (path: string) => {
    if (path === "/api/v1/manager_sessions/list") return { routing_enabled: false, sessions: [] };
    throw new Error("unavailable");
  }),
}));
vi.mock("@/lib/manager-installs-api", () => ({
  fetchManagerInstalls: vi.fn(async (manager_id: string) => ({ manager_id, installs: [] })),
}));

const m = vi.mocked(api);

function manager(patch: Partial<api.ManagerInfo> = {}): api.ManagerInfo {
  return {
    id: "manager-review", name: "Review", description: "", builtin: false, enabled: true, tools: "tasks",
    task_scope: "own", scope_project_ids: [], task_policy: "free", idle_timeout_seconds: 1800, system_prompt: "Review things.", profile_id: null, profile_name: null,
    templates: [], revision: 0, created_at: "2026-10-24T00:00:00Z", updated_at: "2026-10-24T00:00:00Z",
    state: { running: false, busy: false, healthy: true, sync: "ok" },
    spend: { today_usd: 0, last_7d_usd: 0, runs_today: 0 },
    ...patch,
  };
}

const DEFAULT = manager({ id: "manager", name: "Manager", builtin: true, tools: "all", task_scope: "all", idle_timeout_seconds: 0, system_prompt: null });

describe("Managers settings", () => {
  let container: HTMLDivElement;
  let root: Root;

  const render = async () => {
    await act(async () => root.render(<ManagersSection />));
  };
  const find = <T extends Element>(selector: string) => container.querySelector(selector) as T;
  const byLabel = (text: string) =>
    Array.from(container.querySelectorAll("label")).find((l) => l.textContent?.startsWith(text))!;
  const field = <T extends HTMLElement>(label: string) =>
    container.querySelector(`#${CSS.escape(byLabel(label).htmlFor)}`) as T;
  const button = (text: string) =>
    Array.from(container.querySelectorAll("button")).find((b) => b.textContent?.includes(text))!;
  const type = async (el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) => {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
      : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    await act(async () => {
      Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
      el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
    });
  };
  const click = (el: Element) => act(async () => (el as HTMLElement).click());

  beforeEach(() => {
    vi.clearAllMocks();
    m.fetchManagers.mockResolvedValue([DEFAULT]);
    m.createManager.mockResolvedValue({ manager: manager() });
    m.updateManager.mockResolvedValue({ manager: manager() });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("renders the default Manager without Delete and with the Roles link", async () => {
    await render();
    expect(container.textContent).toContain("all tools");
    expect(container.textContent).toContain("every task");
    expect(container.querySelector('[aria-label^="Delete"]')).toBeNull();
    await click(button("Edit"));
    expect(find<HTMLAnchorElement>('a[href="#settings/roles"]')).not.toBeNull();
    expect(container.textContent).not.toContain("Task visibility");
    expect(container.textContent).not.toContain("Idle timeout");
  });

  it("creates a Manager with tools tasks and own tasks by default", async () => {
    await render();
    await click(button("Add Manager"));
    await type(field("Key"), "review");
    await type(field("Name"), "Review");
    await type(field("Responsibility prompt"), "Review things.");
    await type(field("Tools"), "tasks");
    await click(button("Save"));
    expect(m.createManager).toHaveBeenCalledWith(expect.objectContaining({
      key: "review", name: "Review", system_prompt: "Review things.", tools: "tasks", task_scope: "own",
      task_policy: "free", idle_timeout_seconds: 1800, enabled: true,
    }));
  });

  it("sends tools all with every task", async () => {
    await render();
    await click(button("Add Manager"));
    await type(field("Key"), "wide");
    await type(field("Name"), "Wide");
    await type(field("Responsibility prompt"), "Do all.");
    await type(field("Tools"), "all");
    await type(field("Task visibility"), "all");
    await click(button("Save"));
    expect(m.createManager).toHaveBeenCalledWith(expect.objectContaining({ tools: "all", task_scope: "all" }));
  });

  it("edits own to all and the badge changes after the refetch", async () => {
    m.fetchManagers.mockResolvedValueOnce([DEFAULT, manager()]);
    await render();
    expect(container.textContent).toContain("own tasks");
    m.fetchManagers.mockResolvedValue([DEFAULT, manager({ task_scope: "all" })]);
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Task visibility"), "all");
    await click(button("Save"));
    expect(m.updateManager).toHaveBeenCalledWith("manager-review", { task_scope: "all" });
    expect(container.textContent).not.toContain("own tasks");
  });

  const pending = { status: "needs_confirmation" as const, confirmation_id: "open-chats", session: "manager-edit",
    expires_in_seconds: 600, impact: "2 chats are open to everyone; anyone in them can then reach a Manager with all tools" };

  it("keeps an all-tools update pending until explicit confirmation, then reloads and closes", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.updateManager.mockRejectedValueOnce(new api.ManagerUpdateConfirmation(pending));
    m.confirmManagerUpdate.mockResolvedValueOnce({ manager: manager({ tools: "all" }) });
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Tools"), "all");
    await click(button("Save"));
    expect(m.confirmManagerUpdate).not.toHaveBeenCalled();
    expect(m.fetchManagers).toHaveBeenCalledTimes(1);
    expect(container.querySelector("form")).not.toBeNull();
    expect([...container.querySelectorAll("p")].find((p) => p.textContent === pending.impact)?.classList.contains("text-warning")).toBe(true);
    await click(button("Confirm all tools"));
    expect(m.confirmManagerUpdate).toHaveBeenCalledWith(pending);
    expect(m.fetchManagers).toHaveBeenCalledTimes(2);
    expect(container.querySelector("form")).toBeNull();
  });

  it.each(["cancel", "edit"])("discards the pending all-tools update on %s without applying it", async (action) => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.updateManager.mockRejectedValueOnce(new api.ManagerUpdateConfirmation(pending));
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Tools"), "all");
    await click(button("Save"));
    if (action === "cancel") await click(button("Cancel"));
    else await type(field("Name"), "Renamed");
    expect(button("Confirm all tools")).toBeUndefined();
    expect(m.confirmManagerUpdate).not.toHaveBeenCalled();
    expect(container.querySelector("form")).not.toBeNull();
  });

  it("does not restore stale confirmation after the draft changes during save", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    let reject!: (error: Error) => void;
    m.updateManager.mockReturnValueOnce(new Promise((_resolve, no) => { reject = no; }));
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Tools"), "all");
    await click(button("Save"));
    await type(field("Name"), "Renamed");
    await act(async () => reject(new api.ManagerUpdateConfirmation(pending)));
    expect(button("Confirm all tools")).toBeUndefined();
    expect(field<HTMLInputElement>("Name").value).toBe("Renamed");
    expect(m.fetchManagers).toHaveBeenCalledTimes(1);
  });

  it("keeps the draft and server conflict visible when confirmation is refused", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.updateManager.mockRejectedValueOnce(new api.ManagerUpdateConfirmation(pending));
    m.confirmManagerUpdate.mockRejectedValueOnce(new Error("Open chats changed; save again"));
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Tools"), "all");
    await click(button("Save"));
    await click(button("Confirm all tools"));
    expect(container.textContent).toContain("Open chats changed; save again");
    expect(field<HTMLSelectElement>("Tools").value).toBe("all");
    expect(m.fetchManagers).toHaveBeenCalledTimes(1);
  });

  it("chosen projects forces Tasks only and requires a project before saving both scope fields", async () => {
    m.fetchProjects.mockResolvedValue([{ project_id: "proj-a", name: "Reviews" }] as api.Project[]);
    m.fetchManagers.mockResolvedValue([DEFAULT, manager({ tools: "all" })]);
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Task visibility"), "projects");
    expect(field<HTMLSelectElement>("Tools").value).toBe("tasks");
    expect(field<HTMLSelectElement>("Tools").disabled).toBe(true);
    await click(button("Save"));
    expect(container.textContent).toContain("Choose at least one project.");
    expect(m.updateManager).not.toHaveBeenCalled();
    await click(container.querySelector('fieldset input[type="checkbox"]')!);
    await click(button("Save"));
    expect(m.updateManager).toHaveBeenCalledWith("manager-review", {
      tools: "tasks", task_scope: "projects", scope_project_ids: ["proj-a"],
    });
  });

  it("sends both scope fields when only the chosen projects change", async () => {
    m.fetchProjects.mockResolvedValue([{ project_id: "proj-a", name: "Reviews" },
      { project_id: "proj-b", name: "Maintenance" }] as api.Project[]);
    m.fetchManagers.mockResolvedValue([DEFAULT, manager({ task_scope: "projects", scope_project_ids: ["proj-a"] })]);
    await render();
    expect(container.textContent).toContain("projects: Reviews");
    await click(find('[aria-label="Edit Manager Review"]'));
    await click(container.querySelectorAll('fieldset input[type="checkbox"]')[1]);
    await click(button("Save"));
    expect(m.updateManager).toHaveBeenCalledWith("manager-review", {
      task_scope: "projects", scope_project_ids: ["proj-a", "proj-b"],
    });
  });

  it("warns when the Manager's last scope project was deleted", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager({ task_scope: "projects" })]);
    await render();
    const warning = find('[title="Its projects were deleted: it sees and creates no task until you choose them."]');
    expect(warning.textContent).toBe("no projects");
    await click(find('[aria-label="Edit Manager Review"]'));
    expect(container.textContent).toContain("Its projects were deleted: it sees and creates no task until you choose them.");
    await type(field("Name"), "Renamed");
    await click(button("Save"));
    expect(m.updateManager).toHaveBeenCalledWith("manager-review", { name: "Renamed" });
  });

  it.each([0, 60, 86400])("saves idle timeout %s as an integer", async (seconds) => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    expect(field<HTMLInputElement>("Idle timeout").value).toBe("1800");
    await type(field("Idle timeout"), String(seconds));
    await click(button("Save"));
    expect(m.updateManager).toHaveBeenCalledWith("manager-review", { idle_timeout_seconds: seconds });
  });

  it.each(["", "59", "60.5", "86401", "-1"])("refuses idle timeout %s before sending", async (value) => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Idle timeout"), value);
    await act(async () => { container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
    expect(m.updateManager).not.toHaveBeenCalled();
    expect(container.textContent).toContain("Idle timeout must be 0 (off)");
  });

  it("keeps an idle timeout server error and the edited value visible", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.updateManager.mockRejectedValueOnce(new Error("Idle timeout could not be saved"));
    await render();
    await click(find('[aria-label="Edit Manager Review"]'));
    await type(field("Idle timeout"), "60");
    await click(button("Save"));
    expect(container.textContent).toContain("Idle timeout could not be saved");
    expect(field<HTMLInputElement>("Idle timeout").value).toBe("60");
  });

  it("shows a pending sync with its reason and clears it on the next fetch", async () => {
    vi.useFakeTimers();
    m.fetchManagers.mockResolvedValueOnce([DEFAULT, manager({
      state: { running: false, busy: false, healthy: true, sync: "pending", sync_error: "database unavailable" },
    })]);
    await render();
    expect(container.textContent).toContain("Not in force yet");
    expect(container.textContent).toContain("database unavailable");
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(container.textContent).not.toContain("Not in force yet");
  });

  it("shows the server's 400 on template save and keeps the form open", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.putManagerTemplate.mockRejectedValue(new Error("unknown placeholder {{x}}"));
    await render();
    await click(button("Add template"));
    await type(field("Key"), "t1");
    await type(field("Name"), "T1");
    await type(field("Requirement"), "Do {{x}}");
    await click(button("Save template"));
    expect(container.textContent).toContain("unknown placeholder {{x}}");
    expect(container.querySelector("form")).not.toBeNull();
  });

  it("fills the create form from the example without saving", async () => {
    await render();
    await click(button("New from example"));
    expect(field<HTMLInputElement>("Name").value).toBe(MANAGER_EXAMPLE.manager.name);
    expect(field<HTMLTextAreaElement>("Responsibility prompt").value).toBe(MANAGER_EXAMPLE.manager.system_prompt);
    expect(m.createManager).not.toHaveBeenCalled();
  });

  it("adds and removes input rows and sends inputs in order", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    m.putManagerTemplate.mockResolvedValue({ managers: [manager()], max_enabled: 8 });
    await render();
    await click(button("Add template"));
    await type(field("Key"), "t1");
    await type(field("Name"), "T1");
    await type(field("Requirement"), "Do {{a}} {{c}}");
    for (let i = 0; i < 3; i++) await click(button("Add input"));
    const keys = () => Array.from(container.querySelectorAll<HTMLInputElement>('input[aria-label="Input key"]'));
    await type(keys()[0], "a");
    await type(keys()[1], "b");
    await type(keys()[2], "c");
    await click(find('[aria-label="Remove input 2"]'));
    expect(keys().map((k) => k.value)).toEqual(["a", "c"]);
    await click(button("Save template"));
    const body = m.putManagerTemplate.mock.calls[0][2];
    expect(m.putManagerTemplate.mock.calls[0].slice(0, 2)).toEqual(["manager-review", "t1"]);
    expect(body.inputs.map((i) => i.key)).toEqual(["a", "c"]);
  });

  it("keeps the example constant equal to the JSON file", async () => {
    // The app's tsconfig has no Node types, so the module name is not a literal.
    const fsModule = "node:fs";
    const fs = await import(/* @vite-ignore */ fsModule);
    // happy-dom's URL cannot build a file: URL, so the path is relative to web/, where vitest runs.
    const file = "../docs/examples/manager-github-pr-review.json";
    expect(MANAGER_EXAMPLE).toEqual(JSON.parse(fs.readFileSync(file, "utf8")));
  });

  it("hides consolidation panel when no scenario Managers exist", async () => {
    m.fetchManagers.mockResolvedValue([DEFAULT]);
    await render();
    expect(container.querySelector("[data-manager-consolidation]")).toBeNull();
  });

  it("previews and applies consolidation with explicit_only unchecked by default and reloads on confirm", async () => {
    const mockCallV1 = vi.mocked(v1.callV1);
    const previewResponse = {
      dry_run: true,
      applied: false,
      target_manager_id: "manager",
      sources_to_consolidate: [
        { manager_id: "manager-review", name: "Review", routing_mode: "global", enabled: true, already_retired: false },
      ],
      skipped_sources: [
        { manager_id: "manager-priv", name: "Private", routing_mode: "explicit_only", enabled: true, reason: "explicit_only" },
      ],
      playbooks_to_upsert: [
        { source_manager_id: "manager-review", slug: "consolidated-review", title: "Review", trigger_keywords: ["review"], sop_markdown: "Review things.", action: "create" },
      ],
      templates_to_migrate: [],
      routing_updates: [],
      trigger_updates: [],
      ledger_items_to_merge: [],
      aliases_to_add: ["review"],
      aliases_overflow: [],
      rename_default: { from: "Manager", to: "数字员工", will_rename: true, skipped_reason: null },
      retired_manager_ids: ["manager-review"],
    };
    const applyResponse = { ...previewResponse, dry_run: false, applied: true };
    mockCallV1.mockImplementation(async (path: string, body?: unknown) => {
      if (path === "/api/v1/manager_sessions/list") return { routing_enabled: false, sessions: [] };
      if (path === "/api/v1/digital_employees/consolidate_managers") {
        const req = (body ?? {}) as { dry_run?: boolean };
        return req.dry_run ? previewResponse : applyResponse;
      }
      throw new Error("unavailable");
    });

    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    await render();

    const panel = container.querySelector("[data-manager-consolidation]")!;
    expect(panel).not.toBeNull();
    expect(panel.textContent).toContain("归并至默认 Bot（秘书）");

    const explicitCheckbox = panel.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(explicitCheckbox.checked).toBe(false);
    expect(button("确认执行归并")).toBeUndefined();

    // 1. Preview dry_run=true, include_explicit_only=false.
    await click(button("预览归并方案"));
    expect(mockCallV1).toHaveBeenCalledWith(
      "/api/v1/digital_employees/consolidate_managers",
      { dry_run: true, include_explicit_only: false },
    );
    expect(panel.textContent).toContain("归并预览（未写入）");
    expect(panel.textContent).toContain("manager-review");
    expect(panel.textContent).toContain("仅显式调用 (explicit_only)");
    expect(panel.textContent).toContain("Manager → 数字员工");
    expect(button("确认执行归并")).toBeDefined();

    // 2. Toggling explicit_only clears stale preview and sends include_explicit_only=true.
    await click(explicitCheckbox);
    expect(explicitCheckbox.checked).toBe(true);
    expect(button("确认执行归并")).toBeUndefined();
    await click(button("预览归并方案"));
    expect(mockCallV1).toHaveBeenCalledWith(
      "/api/v1/digital_employees/consolidate_managers",
      { dry_run: true, include_explicit_only: true },
    );

    // 3. Confirming runs dry_run=false and triggers reload.
    await click(button("确认执行归并"));
    expect(mockCallV1).toHaveBeenCalledWith(
      "/api/v1/digital_employees/consolidate_managers",
      { dry_run: false, include_explicit_only: true },
    );
    expect(panel.textContent).toContain("归并已完成");
    expect(m.fetchManagers).toHaveBeenCalledTimes(2);
  });

  it("mounts PromptDietWizard only for Managers with a system_prompt or snapshots", async () => {
    const mockCallV1 = vi.mocked(v1.callV1);
    mockCallV1.mockImplementation(async (path: string) => {
      if (path === "/api/v1/manager_sessions/list") return { routing_enabled: false, sessions: [] };
      if (path === "/api/v1/prompt_diet/snapshots") return { manager_id: "manager", snapshots: [] };
      throw new Error("unavailable");
    });

    m.fetchManagers.mockResolvedValue([DEFAULT, manager()]);
    await render();

    expect(container.querySelector('[data-prompt-diet-wizard="manager"]')).toBeNull();
    expect(container.querySelector('[data-prompt-diet-wizard="manager-review"]')).not.toBeNull();
  });
});
