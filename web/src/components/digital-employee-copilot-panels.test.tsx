// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DigitalEmployeeStudio } from "@/components/digital-employee-studio";
import * as api from "@/lib/api-digital-employees";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api-digital-employees", async (original) => ({
  ...(await original<typeof import("@/lib/api-digital-employees")>()),
  listPlaybooks: vi.fn(),
  listOwnedTriggers: vi.fn(),
  listEntityWatches: vi.fn(),
  listTrustPolicies: vi.fn(),
  listRoleTemplates: vi.fn(),
  generateWarRoom: vi.fn(),
  generateMeetingBrief: vi.fn(),
  exportEmployeeBlueprint: vi.fn(),
  importEmployeeBlueprint: vi.fn(),
  rollbackEmployeeBlueprint: vi.fn(),
}));

const mocked = vi.mocked(api);

const SAMPLE_WARROOM: api.WarRoomResult = {
  generated_at: "2026-12-16T12:00:00+00:00",
  elapsed_ms: 42,
  budget_seconds: 30,
  partial: true,
  degraded_sources: [{ source: "inbound_events", reason: "timed out after 30.00s" }],
  manager_id: "manager-ops",
  project_id: null,
  symptom: "gateway 5xx",
  lookback_hours: 24,
  authenticity: {
    verdict: "confirmed_incident",
    active_incident_count: 1,
    recent_incident_count: 1,
    open_incident_count: 1,
    acknowledged_incident_count: 0,
    critical_or_error_count: 1,
    severity_breakdown: { critical: 1, error: 0, warn: 0, info: 0 },
    source_breakdown: { health_probe: 1 },
    repeat_patterns: [
      {
        incident_id: "inc-1",
        component: "api-gateway",
        dedup_key: "gw:5xx",
        occurrences: 4,
        severity: "critical",
        summary: "5xx spike on gateway",
      },
    ],
    summary: "Confirmed active alert load: 1 critical incident.",
  },
  blast_radius: {
    severity_tier: "P0",
    affected_projects: [{ project_id: "proj-1", project_name: "gateway", failed_count: 2, blocked_count: 0 }],
    affected_components: ["api-gateway"],
    affected_watches: [],
    affected_tasks: [],
    summary: "Tier P0: 1 component, 1 project impacted.",
  },
  root_cause_hypotheses: [
    {
      rank: 1,
      confidence: "high",
      category: "incident",
      title: "api-gateway: 5xx spike on gateway",
      evidence: ["Incident inc-1 (critical, occurrences=4)"],
      refs: ["inc-1"],
    },
  ],
  stop_loss_actions: [
    {
      priority: "P0",
      action_type: "incident_mitigation",
      title: "Contain api-gateway incident (inc-1)",
      detail: "Rollback canary deployment immediately.",
      target_ref: "inc-1",
      requires_confirmation: true,
    },
  ],
  markdown: "# Oncall Three-Diagnostics War-Room (P0)",
};

const SAMPLE_BRIEF: api.MeetingBriefResult = {
  generated_at: "2026-12-16T12:00:00+00:00",
  title: "Release Sync",
  topic: "checkout latency",
  manager_id: "manager-ops",
  project_id: null,
  participants: ["Alice"],
  lookback_hours: 48,
  headline: "Release Sync: 1 progress, 1 risk(s), 1 decision(s) (48h); top risk: checkout-db lag",
  recent_progress: ["[completed] Ship checkout cache"],
  open_risks: ["[incident/error] checkout-db: Replica lag"],
  decisions_needed: ["[L-0042 decision] Approve replica failover threshold"],
  suggested_questions: ["What is the ETA for checkout-db lag mitigation?"],
  correlated_counts: { tasks: 2, watches: 0, incidents: 1, ledger_items: 1 },
  partial: false,
  degraded_sources: [],
  markdown: "# Pre-Meeting Brief: Release Sync",
};

const SAMPLE_EXPORT: api.BlueprintExportResult = {
  blueprint: {
    schema_version: "looper-employee-blueprint/v1",
    sha256: "a".repeat(64),
    payload: { employee: { source_id: "manager-ops", name: "Ops" }, playbooks: [], trust_policies: [] },
  },
  filename: "manager-ops.looper-employee.json",
  sha256: "a".repeat(64),
  redaction_summary: { redacted_count: 3, categories: ["local_path", "secret"] },
};

const SAMPLE_DRYRUN: api.BlueprintImportResult = {
  dry_run: true,
  applied: false,
  target_employee_id: "manager-ops",
  schema_version: "looper-employee-blueprint/v1",
  sha256: "a".repeat(64),
  diff: {
    added: [{ kind: "playbook", key: "warroom-sop", summary: "add playbook 'War-Room SOP'" }],
    updated: [{ kind: "trust_policy", key: "prod_deploy", summary: "update trust policy 'prod_deploy'" }],
    unchanged: [{ kind: "employee_field", key: "description", summary: "description unchanged" }],
  },
  warnings: ["trust_policy 'prod_deploy' (high) will remain clamped to L1_confirm"],
  rollback_snapshot_id: null,
};

const SAMPLE_APPLIED: api.BlueprintImportResult = {
  ...SAMPLE_DRYRUN,
  dry_run: false,
  applied: true,
  rollback_snapshot_id: "bpsnap-123456abcdef",
};

function setNativeValue(el: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("DigitalEmployeeStudio W16-B Copilot & Blueprint panels", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    vi.clearAllMocks();
    mocked.listPlaybooks.mockResolvedValue([]);
    mocked.listOwnedTriggers.mockResolvedValue([]);
    mocked.listEntityWatches.mockResolvedValue([]);
    mocked.listTrustPolicies.mockResolvedValue([]);
    mocked.listRoleTemplates.mockResolvedValue([]);
    mocked.generateWarRoom.mockResolvedValue(SAMPLE_WARROOM);
    mocked.generateMeetingBrief.mockResolvedValue(SAMPLE_BRIEF);
    mocked.exportEmployeeBlueprint.mockResolvedValue(SAMPLE_EXPORT);
    mocked.importEmployeeBlueprint.mockImplementation(async (input) =>
      input.dry_run === false ? SAMPLE_APPLIED : SAMPLE_DRYRUN,
    );
    mocked.rollbackEmployeeBlueprint.mockResolvedValue({
      snapshot_id: "bpsnap-123456abcdef",
      employee_id: "manager-ops",
      restored_playbooks: [],
      removed_playbooks: ["warroom-sop"],
      restored_trust_policies: ["prod_deploy"],
      restored_employee_fields: ["description"],
    });

    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.clear();
  });

  const click = (el: Element | null) =>
    act(async () => {
      if (!el) throw new Error("element not found");
      (el as HTMLElement).click();
    });

  it("stays lazy on mount and tab switch, renders bilingual labels, and supports dismissible banners", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" defaultOpen />);
    });

    // ZH tab labels visible
    expect(host.textContent).toContain("值班三诊");
    expect(host.textContent).toContain("会前简报");
    expect(host.textContent).toContain("蓝图导入/导出");

    // Switching tabs triggers ZERO API calls until explicit user action
    await click(host.querySelector('[data-studio-tab="warroom"]'));
    await click(host.querySelector('[data-studio-tab="brief"]'));
    await click(host.querySelector('[data-studio-tab="blueprint"]'));
    expect(mocked.generateWarRoom).not.toHaveBeenCalled();
    expect(mocked.generateMeetingBrief).not.toHaveBeenCalled();
    expect(mocked.exportEmployeeBlueprint).not.toHaveBeenCalled();
    expect(mocked.importEmployeeBlueprint).not.toHaveBeenCalled();

    // Live switch to EN
    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Oncall War-Room");
    expect(host.textContent).toContain("Pre-Meeting Brief");
    expect(host.textContent).toContain("Portable Blueprint");

    // Trigger War-Room generation and verify 4 sections + dismissible partial warning + dismissible status notice
    await click(host.querySelector('[data-studio-tab="warroom"]'));
    await click(host.querySelector("[data-warroom-generate]"));
    expect(mocked.generateWarRoom).toHaveBeenCalledWith(expect.objectContaining({ manager_id: "manager-ops" }));
    expect(host.textContent).toContain("1. Alert Verification (Authenticity)");
    expect(host.textContent).toContain("2. Blast Radius");
    expect(host.textContent).toContain("3. Root Cause Hypotheses");
    expect(host.textContent).toContain("4. Immediate Stop-Loss Actions");
    expect(host.textContent).toContain("Rollback canary deployment immediately.");
    expect(host.textContent).toContain("inbound_events");

    // Dismiss partial warning banner via its <X /> button
    await click(host.querySelector('button[aria-label="Dismiss partial warning"]'));
    expect(host.textContent).not.toContain("inbound_events");

    // Dismiss top status notice via its <X /> button
    await click(host.querySelector('button[aria-label="Dismiss notice"]'));
    expect(host.textContent).not.toContain("War-Room card generated");
  });

  it("generates <=200-char pre-meeting brief on user click", async () => {
    applyLocale("en");
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" defaultOpen />);
    });

    await click(host.querySelector('[data-studio-tab="brief"]'));
    await click(host.querySelector("[data-brief-generate]"));
    expect(mocked.generateMeetingBrief).toHaveBeenCalledWith(expect.objectContaining({ manager_id: "manager-ops" }));
    const headline = host.querySelector("[data-brief-headline]")?.textContent ?? "";
    expect(headline.length).toBeGreaterThan(10);
    expect(headline.length).toBeLessThanOrEqual(200);
    expect(host.textContent).toContain("Ship checkout cache");
    expect(host.textContent).toContain("Approve replica failover threshold");
  });

  it("enforces mandatory dry-run diff preview before blueprint apply and supports rollback", async () => {
    applyLocale("en");
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" defaultOpen />);
    });

    await click(host.querySelector('[data-studio-tab="blueprint"]'));

    // 1. Export blueprint
    await click(host.querySelector("[data-blueprint-export]"));
    expect(mocked.exportEmployeeBlueprint).toHaveBeenCalledWith({ employee_id: "manager-ops" });
    expect(host.textContent).toContain("manager-ops.looper-employee.json");
    expect(host.textContent).toContain("3 redacted");

    // 2. Paste JSON -> Apply button stays disabled until Dry-Run succeeds
    const textarea = host.querySelector("textarea") as HTMLTextAreaElement;
    const applyBtn = () => host.querySelector("[data-blueprint-apply]") as HTMLButtonElement;
    expect(applyBtn().disabled).toBe(true);

    await act(async () => {
      setNativeValue(textarea, JSON.stringify(SAMPLE_EXPORT.blueprint));
    });
    expect(applyBtn().disabled).toBe(true);

    // 3. Dry-Run Preview
    await click(host.querySelector("[data-blueprint-dryrun]"));
    expect(mocked.importEmployeeBlueprint).toHaveBeenCalledWith(
      expect.objectContaining({ target_employee_id: "manager-ops", dry_run: true }),
    );
    expect(host.textContent).toContain("Dry-Run Preview (Read-Only)");
    expect(host.textContent).toContain("warroom-sop");
    expect(host.textContent).toContain("clamped to L1_confirm");
    expect(applyBtn().disabled).toBe(false);

    // 4. Confirm & Apply -> displays rollback_snapshot_id
    await click(applyBtn());
    expect(mocked.importEmployeeBlueprint).toHaveBeenCalledWith(
      expect.objectContaining({ target_employee_id: "manager-ops", dry_run: false }),
    );
    expect(host.querySelector("[data-rollback-snapshot-id]")?.textContent).toBe("bpsnap-123456abcdef");

    // 5. Rollback snapshot
    await click(host.querySelector("[data-blueprint-rollback]"));
    expect(mocked.rollbackEmployeeBlueprint).toHaveBeenCalledWith({ snapshot_id: "bpsnap-123456abcdef" });
    expect(host.querySelector("[data-rollback-snapshot-id]")).toBeNull();
  });
});
