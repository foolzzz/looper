// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DigitalEmployeeStudio } from "@/components/digital-employee-studio";
import * as api from "@/lib/api-digital-employees";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/api-digital-employees", async (original) => ({
  ...(await original<typeof import("@/lib/api-digital-employees")>()),
  listPlaybooks: vi.fn(),
  upsertPlaybook: vi.fn(),
  deletePlaybook: vi.fn(),
  matchPlaybooks: vi.fn(),
  listOwnedTriggers: vi.fn(),
  bindOwnedTrigger: vi.fn(),
  unbindOwnedTrigger: vi.fn(),
  listEntityWatches: vi.fn(),
  upsertEntityWatch: vi.fn(),
  transitionEntityWatch: vi.fn(),
  listTrustPolicies: vi.fn(),
  setTrustPolicy: vi.fn(),
  recordTrustOutcome: vi.fn(),
  listRoleTemplates: vi.fn(),
  applyRoleTemplate: vi.fn(),
  runScratchpadTidy: vi.fn(),
  undoScratchpadTidy: vi.fn(),
}));

const mocked = vi.mocked(api);

const SAMPLE_PLAYBOOK: api.DigitalEmployeePlaybook = {
  playbook_id: "pb-1",
  manager_id: "manager-ops",
  slug: "incident-triage",
  title: "Incident Triage",
  trigger_keywords: ["alert", "5xx"],
  sop_markdown: "1. Check error rate.",
  required_tools: ["read_logs"],
  stakes_level: "low",
  enabled: true,
  version: 2,
  updated_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_TRIGGER: api.OwnedTriggerBinding = {
  binding_id: "trg-1",
  manager_id: "manager-ops",
  trigger_kind: "webhook",
  trigger_id: "wh-pr-events",
  created_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_WATCH: api.EntityWatchRecord = {
  watch_id: "ew-1",
  manager_id: "manager-ops",
  entity_kind: "pull_request",
  entity_ref: "org/repo#42",
  state: "circuit_broken",
  last_fingerprint: "abc1234",
  attempt_count: 3,
  max_attempts: 3,
  human_takeover: false,
  bot_allowlist: ["github-actions[bot]"],
  metadata: { escalate_to_gate: true },
  updated_at: "2026-12-15T00:00:00Z",
  created_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_POLICY: api.TrustPolicyRecord = {
  policy_id: "tp-1",
  manager_id: "manager-ops",
  action_class: "code_fix_push",
  stakes_level: "high",
  autonomy_level: "L3_silent",
  consecutive_successes: 4,
  consecutive_rejections: 0,
  auto_demote_threshold: 2,
  updated_at: "2026-12-15T00:00:00Z",
  decision: {
    effective_autonomy: "L1_confirm",
    configured_autonomy: "L3_silent",
    stakes_level: "high",
    requires_gate: true,
    clamped_by_stakes: true,
    reason: "high stakes always require L1_confirm or stricter",
  },
};

const SAMPLE_TEMPLATE: api.RoleTemplateRecord = {
  template_id: "read_only_investigator",
  name: "Read-Only Investigator",
  summary: "Strictly read-only diagnostic and log-triage posture.",
  posture: "read_only_diagnostic",
  soul_markdown: "Read-only investigator SOUL.",
  read_only: true,
  playbooks: [],
  trust_policies: [],
};

describe("DigitalEmployeeStudio", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    mocked.listPlaybooks.mockResolvedValue([SAMPLE_PLAYBOOK]);
    mocked.listOwnedTriggers.mockResolvedValue([SAMPLE_TRIGGER]);
    mocked.listEntityWatches.mockResolvedValue([SAMPLE_WATCH]);
    mocked.listTrustPolicies.mockResolvedValue([SAMPLE_POLICY]);
    mocked.listRoleTemplates.mockResolvedValue([SAMPLE_TEMPLATE]);
    mocked.transitionEntityWatch.mockResolvedValue({
      watch: { ...SAMPLE_WATCH, state: "watching", attempt_count: 0 },
      circuit_breaker_tripped: false,
    });
    mocked.applyRoleTemplate.mockResolvedValue({
      manager_id: "manager-ops",
      template: SAMPLE_TEMPLATE,
      playbooks: [SAMPLE_PLAYBOOK],
      trust_policies: [SAMPLE_POLICY],
    });
    mocked.runScratchpadTidy.mockResolvedValue({
      manager_id: "manager-ops",
      dry_run: false,
      batch_id: "tidy-abc123",
      archived_count: 3,
      archive_entry_ids: ["sp-1", "sp-2", "sp-3"],
      kept_entry_ids: ["sp-pinned"],
      reasons: { "sp-1": "stale" },
      total_active_before: 4,
      total_active_after: 1,
    });
    mocked.undoScratchpadTidy.mockResolvedValue({
      batch_id: "tidy-abc123",
      restored_count: 3,
      restored_entry_ids: ["sp-1", "sp-2", "sp-3"],
    });
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  const button = (text: string) =>
    Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes(text))!;
  const click = (el: Element) => act(async () => (el as HTMLElement).click());

  it("stays collapsed by default without triggering network calls", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" />);
    });
    expect(mocked.listPlaybooks).not.toHaveBeenCalled();
    expect(mocked.listEntityWatches).not.toHaveBeenCalled();
    expect(host.textContent).toContain("Digital Employee Studio");
  });

  it("loads studio tabs on expand and supports watch breaker reset, trust matrix clamp badge, templates, and tidy undo", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" />);
    });
    await click(button("Digital Employee Studio"));
    expect(mocked.listPlaybooks).toHaveBeenCalledWith("manager-ops", expect.any(AbortSignal));
    expect(host.textContent).toContain("Incident Triage");

    // Watches tab: displays 3-strike breaker badge & resets circuit breaker.
    await click(button("Watches"));
    expect(host.textContent).toContain("org/repo#42");
    expect(host.textContent).toContain("3-strike breaker");
    await click(button("Reset breaker"));
    expect(mocked.transitionEntityWatch).toHaveBeenCalledWith(
      expect.objectContaining({
        watch_id: "ew-1",
        target_state: "watching",
        reset_attempts: true,
      }),
    );

    // Trust Matrix tab: shows clamped-to-L1 badge for high-stakes policy.
    await click(button("Trust Matrix"));
    expect(host.textContent).toContain("code_fix_push");
    expect(host.textContent).toContain("clamped to L1 Gate");

    // Role Templates tab: applies Read-Only Investigator template.
    await click(button("Role Templates"));
    expect(host.textContent).toContain("Read-Only Investigator");
    await click(button("Apply template"));
    expect(mocked.applyRoleTemplate).toHaveBeenCalledWith({
      manager_id: "manager-ops",
      template_id: "read_only_investigator",
    });

    // Scratchpad Tidy tab: runs tidy-up and undoes batch.
    await click(button("Scratchpad Tidy"));
    await click(button("Run Tidy-up"));
    expect(mocked.runScratchpadTidy).toHaveBeenCalledWith(
      expect.objectContaining({ manager_id: "manager-ops", dry_run: false }),
    );
    expect(host.textContent).toContain("tidy-abc123");
    await click(button("Undo last tidy"));
    expect(mocked.undoScratchpadTidy).toHaveBeenCalledWith({
      batch_id: "tidy-abc123",
      manager_id: "manager-ops",
    });
  });
});
