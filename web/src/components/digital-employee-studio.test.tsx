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
  listInboundEvents: vi.fn(),
  ingestInboundEvent: vi.fn(),
  ingestGitHubEvent: vi.fn(),
  listLearningProposals: vi.fn(),
  createLearningProposal: vi.fn(),
  decideLearningProposal: vi.fn(),
  detectRuleOfThree: vi.fn(),
  listCollabRequests: vi.fn(),
  sendCollabRequest: vi.fn(),
  respondCollabRequest: vi.fn(),
  listLedgerHeartbeatHistory: vi.fn(),
  runLedgerHeartbeat: vi.fn(),
  listConnectorCredentials: vi.fn(),
  upsertConnectorCredential: vi.fn(),
  deleteConnectorCredential: vi.fn(),
  authorizeConnectorCredential: vi.fn(),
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

const SAMPLE_EVENT: api.InboundEventLogRecord = {
  event_id: "iev-1",
  dedupe_key: "github:deliv-42",
  source_kind: "github",
  source_ref: "github:org/repo",
  subject_key: "github:org/repo#42",
  author_id: "alice",
  is_self_bot: false,
  routed_manager_id: "manager-ops",
  watch_id: "ew-1",
  decision: "human_takeover_paused",
  payload_summary: { github_event: "pull_request", action: "synchronize" },
  created_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_PROPOSAL: api.LearningProposalRecord = {
  proposal_id: "lp-1",
  manager_id: "manager-ops",
  target_kind: "playbook",
  target_ref: "incident-triage",
  title: "Add timeout triage step",
  rationale: "Operator feedback after latency incident",
  base_sha256: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  proposed_diff: "--- playbook/incident-triage (current)\n+++ playbook/incident-triage (proposed)\n@@ -1 +1,2 @@\n 1. Check error rate.\n+2. Check upstream timeout.\n",
  proposed_content: "1. Check error rate.\n2. Check upstream timeout.\n",
  status: "pending",
  reviewer_note: "",
  created_at: "2026-12-15T00:00:00Z",
  updated_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_COLLAB: api.EmployeeCollabRequestRecord = {
  collab_id: "col-1",
  from_manager_id: "manager-ops",
  to_manager_id: "manager-release",
  collab_kind: "question",
  caller_tier: "manager",
  hop_depth: 1,
  subject: "Confirm canary status",
  payload: {},
  effective_capabilities: ["chat", "files.read"],
  state: "open",
  response_text: "",
  created_at: "2026-12-15T00:00:00Z",
  updated_at: "2026-12-15T00:00:00Z",
};

const SAMPLE_HEARTBEAT_RUN: api.LedgerHeartbeatRunRecord = {
  run_id: "hb-1",
  manager_id: "manager-ops",
  checked_at: "2026-12-15T12:00:00Z",
  due_count: 0,
  escalated_count: 0,
  outcome: "HEARTBEAT_OK",
  details: { scanned_count: 2 },
};

const SAMPLE_CREDENTIAL: api.HostConnectorCredentialRecord = {
  credential_id: "cred-1",
  connector_kind: "github",
  display_name: "GitHub Webhook Secret",
  secret_digest: "sha256:abcd",
  secret_hint: "whsec_ab…89",
  allowed_managers: ["manager-ops"],
  action_policy: "ask",
  rotated_at: "2026-12-15T00:00:00Z",
  created_at: "2026-12-15T00:00:00Z",
};

describe("DigitalEmployeeStudio", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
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
    mocked.listInboundEvents.mockResolvedValue([SAMPLE_EVENT]);
    mocked.listLearningProposals.mockResolvedValue([SAMPLE_PROPOSAL]);
    mocked.decideLearningProposal.mockResolvedValue({
      proposal: { ...SAMPLE_PROPOSAL, status: "applied", reviewer_note: "Looks good" },
      applied_playbook: { ...SAMPLE_PLAYBOOK, version: 3 },
      ready_for_vault_apply: false,
      verified_base_sha256: SAMPLE_PROPOSAL.base_sha256,
    });
    mocked.detectRuleOfThree.mockResolvedValue({
      threshold: 3,
      scanned_count: 3,
      candidates: [
        {
          manager_id: "manager-ops",
          target_kind: "playbook",
          normalized_tag: "incident-triage",
          count: 3,
          threshold: 3,
          recommendation: "promote_to_deterministic_rule",
          status_breakdown: { pending: 2, applied: 1 },
          proposal_ids: ["lp-1", "lp-2", "lp-3"],
          sample_titles: ["Add timeout triage step"],
          latest_updated_at: "2026-12-15T00:00:00Z",
        },
      ],
    });
    mocked.listCollabRequests.mockResolvedValue([SAMPLE_COLLAB]);
    mocked.respondCollabRequest.mockResolvedValue({
      ...SAMPLE_COLLAB,
      state: "answered",
      response_text: "Canary is healthy",
    });
    mocked.listLedgerHeartbeatHistory.mockResolvedValue([SAMPLE_HEARTBEAT_RUN]);
    mocked.runLedgerHeartbeat.mockResolvedValue({
      run_id: "hb-2",
      manager_id: "manager-ops",
      outcome: "HEARTBEAT_OK",
      notify: false,
      checked_at: "2026-12-15T12:05:00Z",
      scanned_count: 2,
      due_count: 0,
      escalated_count: 0,
      sla_hours: 24,
      escalated: [],
    });
    mocked.listConnectorCredentials.mockResolvedValue([SAMPLE_CREDENTIAL]);
    mocked.authorizeConnectorCredential.mockResolvedValue({
      credential_id: "cred-1",
      manager_id: "manager-ops",
      decision: "ask",
      reason: "manager 'manager-ops' requires operator confirmation (ask policy)",
      credential: SAMPLE_CREDENTIAL,
    });
    mocked.deleteConnectorCredential.mockResolvedValue(SAMPLE_CREDENTIAL);
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.clear();
  });

  const button = (text: string) =>
    Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes(text))!;
  const click = (el: Element) => act(async () => (el as HTMLElement).click());

  it("stays collapsed by default without triggering network calls and translates toggle label across zh/en", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" />);
    });
    expect(mocked.listPlaybooks).not.toHaveBeenCalled();
    expect(mocked.listEntityWatches).not.toHaveBeenCalled();
    expect(mocked.listInboundEvents).not.toHaveBeenCalled();
    expect(mocked.listLearningProposals).not.toHaveBeenCalled();
    expect(mocked.listCollabRequests).not.toHaveBeenCalled();
    expect(mocked.listLedgerHeartbeatHistory).not.toHaveBeenCalled();
    expect(mocked.listConnectorCredentials).not.toHaveBeenCalled();
    expect(host.textContent).toContain("数字员工工作台");

    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Digital Employee Studio");

    await act(async () => {
      applyLocale("zh");
    });
    expect(host.textContent).toContain("数字员工工作台");
  });

  it("loads studio tabs on expand in EN locale and supports watch breaker reset, trust matrix clamp badge, templates, and tidy undo", async () => {
    applyLocale("en");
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

    // Event Bus and Learning tabs stay lazy until clicked.
    expect(mocked.listInboundEvents).not.toHaveBeenCalled();
    expect(mocked.listLearningProposals).not.toHaveBeenCalled();

    // Event Bus tab: lazy-loads inbound event log entries.
    await click(button("Event Bus"));
    expect(mocked.listInboundEvents).toHaveBeenCalledWith("manager-ops", expect.any(AbortSignal), { limit: 50 });
    expect(host.textContent).toContain("github:org/repo#42");
    expect(host.textContent).toContain("human_takeover_paused");

    // Learning Proposals tab: lazy-loads proposals, renders unified diff, and approves.
    await click(button("Learning Proposals"));
    expect(mocked.listLearningProposals).toHaveBeenCalledWith("manager-ops", expect.any(AbortSignal), { limit: 100 });
    expect(host.textContent).toContain("Add timeout triage step");
    expect(host.textContent).toContain("+2. Check upstream timeout.");
    await click(button("Approve"));
    expect(mocked.decideLearningProposal).toHaveBeenCalledWith({
      proposal_id: "lp-1",
      decision: "approve",
      reviewer_note: "",
    });
    await click(button("Rule of Three Check"));
    expect(mocked.detectRuleOfThree).toHaveBeenCalledWith({
      manager_id: "manager-ops",
      threshold: 3,
    });
    expect(host.textContent).toContain("promote_to_deterministic_rule");

    // Collab & Heartbeat and Host Vault tabs stay lazy until clicked.
    expect(mocked.listCollabRequests).not.toHaveBeenCalled();
    expect(mocked.listLedgerHeartbeatHistory).not.toHaveBeenCalled();
    expect(mocked.listConnectorCredentials).not.toHaveBeenCalled();

    // Collab & Heartbeat tab: lazy-loads collaboration & heartbeat runs, runs quiet HEARTBEAT_OK patrol, answers question.
    await click(button("Collab & Heartbeat"));
    expect(mocked.listCollabRequests).toHaveBeenCalledWith("manager-ops", expect.any(AbortSignal), { limit: 50 });
    expect(mocked.listLedgerHeartbeatHistory).toHaveBeenCalledWith("manager-ops", expect.any(AbortSignal), { limit: 20 });
    expect(host.textContent).toContain("Confirm canary status");
    expect(host.textContent).toContain("HEARTBEAT_OK");
    await click(button("Run Heartbeat"));
    expect(mocked.runLedgerHeartbeat).toHaveBeenCalledWith({
      manager_id: "manager-ops",
      sla_hours: 24,
      persist: true,
    });
    await click(button("Answer"));
    expect(mocked.respondCollabRequest).toHaveBeenCalledWith({
      collab_id: "col-1",
      state: "answered",
      response_text: "",
    });

    // Host Connector Vault tab: lazy-loads redacted credentials and checks manager access gate.
    await click(button("Connector Vault"));
    expect(mocked.listConnectorCredentials).toHaveBeenCalledWith(expect.any(AbortSignal), { limit: 100 });
    expect(host.textContent).toContain("GitHub Webhook Secret");
    expect(host.textContent).toContain("whsec_ab…89");
    await click(button("Check Access"));
    expect(mocked.authorizeConnectorCredential).toHaveBeenCalledWith({
      credential_id: "cred-1",
      manager_id: "manager-ops",
    });
    expect(host.textContent).toContain("requires operator confirmation");
  });

  it("renders pure Chinese tabs, badges, and buttons in default ZH locale and translates live to EN", async () => {
    await act(async () => {
      root.render(<DigitalEmployeeStudio managerId="manager-ops" managerName="Ops" defaultOpen />);
    });
    expect(host.textContent).toContain("职责手册");
    expect(host.textContent).toContain("实体盯防");
    expect(host.textContent).toContain("信任矩阵");
    expect(host.textContent).toContain("角色模板");
    expect(host.textContent).toContain("学习提案");
    expect(host.textContent).toContain("宿主凭据库");

    await click(button("实体盯防"));
    expect(host.textContent).toContain("3次熔断");
    expect(host.textContent).toContain("重置熔断");

    await click(button("信任矩阵"));
    expect(host.textContent).toContain("已限制为 L1 门禁");

    await act(async () => {
      applyLocale("en");
    });
    expect(host.textContent).toContain("Trust Matrix");
    expect(host.textContent).toContain("clamped to L1 Gate");
  });
});
