// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ExecutionHostsPanel } from "@/components/execution-hosts-panel";
import {
  deleteExecutionHost,
  listExecutionHosts,
  reapExecutionHostOrphans,
  runExecutionHostDoctor,
  upsertExecutionHost,
  type ExecutionHost,
  type ExecutionHostDoctorReport,
} from "@/lib/api";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  listExecutionHosts: vi.fn(),
  upsertExecutionHost: vi.fn(),
  deleteExecutionHost: vi.fn(),
  runExecutionHostDoctor: vi.fn(),
  reapExecutionHostOrphans: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SAMPLE_HOST: ExecutionHost = {
  host_id: "eh_0123456789ab",
  name: "devbox-a",
  host_kind: "ssh_devbox",
  ssh_host: "dev@devbox.example.com",
  remote_workdir: "/workspace",
  container_image: "",
  recipe_config_json: {},
  broker_tunnel_required: true,
  max_concurrent_runs: 4,
  enabled: true,
  last_doctor_status: "pass",
  last_doctor_at: "2026-12-27T00:00:00Z",
  last_doctor_json: {},
  created_at: "2026-12-27T00:00:00Z",
  updated_at: "2026-12-27T00:00:00Z",
};

const SAMPLE_REPORT: ExecutionHostDoctorReport = {
  host_id: SAMPLE_HOST.host_id,
  host_name: SAMPLE_HOST.name,
  host_kind: "ssh_devbox",
  status: "pass",
  duration_ms: 42,
  checks: [
    {
      check_id: "ssh_connectivity",
      status: "pass",
      summary: "SSH connection succeeded.",
      fix_hint: "",
      details: {},
      duration_ms: 12,
    },
  ],
};

describe("ExecutionHostsPanel", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  it("renders registered hosts and triggers doctor diagnostics", async () => {
    vi.mocked(listExecutionHosts).mockResolvedValue({
      remote_execution_enabled: true,
      hosts: [SAMPLE_HOST],
    });
    vi.mocked(runExecutionHostDoctor).mockResolvedValue(SAMPLE_REPORT);

    await act(async () => {
      root.render(<ExecutionHostsPanel projectId="demo" />);
    });

    expect(container.textContent).toContain("devbox-a");
    expect(container.textContent).toContain("remote_execution: ON");

    const doctorBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Doctor",
    );
    expect(doctorBtn).toBeTruthy();

    await act(async () => {
      doctorBtn!.click();
    });

    expect(runExecutionHostDoctor).toHaveBeenCalledWith({
      host: "devbox-a",
      project_id: "demo",
      persist: true,
    });
    expect(container.textContent).toContain("ssh_connectivity");
  });

  it("scans orphans in dry-run mode and deletes a host", async () => {
    vi.mocked(listExecutionHosts).mockResolvedValue({
      remote_execution_enabled: false,
      hosts: [SAMPLE_HOST],
    });
    vi.mocked(reapExecutionHostOrphans).mockResolvedValue({
      dry_run: true,
      scanned: 2,
      reaped: 0,
      failed: 0,
      skipped: 0,
      escalated: 0,
      candidates: [],
      results: [],
    });
    vi.mocked(deleteExecutionHost).mockResolvedValue(true);

    await act(async () => {
      root.render(<ExecutionHostsPanel />);
    });

    const scanBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.includes("Scan Orphans"),
    );
    expect(scanBtn).toBeTruthy();
    await act(async () => {
      scanBtn!.click();
    });
    expect(reapExecutionHostOrphans).toHaveBeenCalledWith({ dry_run: true, stale_minutes: 60 });
    expect(container.textContent).toContain("scanned=2");

    const removeBtn = container.querySelector('button[aria-label="Remove devbox-a"]') as HTMLButtonElement;
    expect(removeBtn).toBeTruthy();
    await act(async () => {
      removeBtn.click();
    });
    expect(deleteExecutionHost).toHaveBeenCalledWith("devbox-a");
    expect(upsertExecutionHost).not.toHaveBeenCalled();
  });
});
