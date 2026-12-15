// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectWorkspaceEnvCard } from "@/components/project-workspace-env";
import {
  fetchProjectWorkspaceEnv,
  listWorkspaceEnvInstances,
  provisionWorkspaceEnvTest,
  reapWorkspaceEnvInstance,
  updateProjectWorkspaceEnv,
  type WorkspaceEnvConfig,
  type WorkspaceEnvInstance,
} from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  fetchProjectWorkspaceEnv: vi.fn(),
  updateProjectWorkspaceEnv: vi.fn(),
  listWorkspaceEnvInstances: vi.fn(),
  provisionWorkspaceEnvTest: vi.fn(),
  reapWorkspaceEnvInstance: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const BASE_CONFIG: WorkspaceEnvConfig = {
  project_id: "demo",
  hooks_enabled: false,
  copy_files: [],
  setup_command: "",
  teardown_command: "",
  hook_timeout_seconds: 120,
  provider_kind: "local",
  ssh_host: "",
  remote_workdir: "",
  create_command: "",
  resume_command: "",
  suspend_command: "",
  destroy_command: "",
  updated_at: null,
};

const READY_INSTANCE: WorkspaceEnvInstance = {
  instance_id: "env-abc123def456",
  project_id: "demo",
  task_id: null,
  provider_kind: "ssh_devbox",
  state: "ready",
  endpoint_meta: { ssh_host: "dev@box.example.com", remote_workdir: "/workspace/demo" },
  last_error: "",
  created_at: "2026-12-15T00:00:00Z",
  updated_at: "2026-12-15T00:00:00Z",
};

function setInputValue(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const proto = Object.getPrototypeOf(el);
  const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
  descriptor?.set?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
}

describe("ProjectWorkspaceEnvCard", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("loads config, toggles hooks, switches provider to ssh_devbox, saves, tests and reaps", async () => {
    vi.mocked(fetchProjectWorkspaceEnv).mockResolvedValue({
      config: BASE_CONFIG,
      repo_yaml: { found: false, source: null, error: null },
    });
    vi.mocked(listWorkspaceEnvInstances).mockResolvedValue([]);

    await act(async () => {
      root.render(<ProjectWorkspaceEnvCard projectId="demo" />);
    });

    expect(container.textContent).toContain("Worktree 钩子与执行环境");
    expect(container.textContent).toContain("暂无环境实例记录");

    // Toggle hooks_enabled switch
    const toggle = container.querySelector<HTMLButtonElement>('button[role="switch"]');
    expect(toggle).not.toBeNull();
    await act(async () => {
      toggle!.click();
    });

    // Switch provider_kind to ssh_devbox and enter ssh_host
    const select = container.querySelector<HTMLSelectElement>("select");
    expect(select).not.toBeNull();
    await act(async () => {
      setInputValue(select!, "ssh_devbox");
    });

    const hostInput = container.querySelector<HTMLInputElement>('input[placeholder="dev@devbox.example.com"]');
    expect(hostInput).not.toBeNull();
    await act(async () => {
      setInputValue(hostInput!, "dev@box.example.com");
    });

    const savedConfig: WorkspaceEnvConfig = {
      ...BASE_CONFIG,
      hooks_enabled: true,
      provider_kind: "ssh_devbox",
      ssh_host: "dev@box.example.com",
    };
    vi.mocked(updateProjectWorkspaceEnv).mockResolvedValue(savedConfig);
    vi.mocked(fetchProjectWorkspaceEnv).mockResolvedValue({
      config: savedConfig,
      repo_yaml: { found: true, source: ".looper/workspace.yaml", error: null },
    });

    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("保存配置"),
    );
    expect(saveBtn).toBeDefined();
    await act(async () => {
      saveBtn!.click();
    });

    expect(updateProjectWorkspaceEnv).toHaveBeenCalledWith(
      "demo",
      expect.objectContaining({
        hooks_enabled: true,
        provider_kind: "ssh_devbox",
        ssh_host: "dev@box.example.com",
      }),
    );
    expect(container.textContent).toContain("已保存工作区环境配置");
    expect(container.textContent).toContain(".looper/workspace.yaml");

    // Trigger 1-click provision test
    vi.mocked(provisionWorkspaceEnvTest).mockResolvedValue({
      ok: true,
      instance: READY_INSTANCE,
      stdout: "/workspace/demo",
      stderr: "",
      error: "",
      duration_ms: 42,
    });
    vi.mocked(listWorkspaceEnvInstances).mockResolvedValue([READY_INSTANCE]);

    const testBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("测试连通/建环境"),
    );
    expect(testBtn).toBeDefined();
    await act(async () => {
      testBtn!.click();
    });

    expect(provisionWorkspaceEnvTest).toHaveBeenCalledWith("demo");
    expect(container.textContent).toContain("测试通过");
    expect(container.textContent).toContain("env-abc123def456");

    // Trigger 1-click reap instance
    const destroyedInstance: WorkspaceEnvInstance = { ...READY_INSTANCE, state: "destroyed" };
    vi.mocked(reapWorkspaceEnvInstance).mockResolvedValue({
      ok: true,
      instance: destroyedInstance,
      stdout: "",
      stderr: "",
      error: "",
    });
    vi.mocked(listWorkspaceEnvInstances).mockResolvedValue([destroyedInstance]);

    const reapBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("回收实例"),
    );
    expect(reapBtn).toBeDefined();
    await act(async () => {
      reapBtn!.click();
    });

    expect(reapWorkspaceEnvInstance).toHaveBeenCalledWith("env-abc123def456");
    expect(container.textContent).toContain("已回收");
  });
});
