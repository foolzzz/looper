// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkItemsDrawer } from "@/components/work-items-drawer";
import { NeedsYouCard } from "@/components/needs-you-card";
import { AutomationsPanel } from "@/components/automations-panel";
import { ContractGatesPanel } from "@/components/contract-gates-panel";
import { V1Error } from "@/lib/v1";
import * as api from "@/lib/api-work-items";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const sampleNeedsYouItem: api.WorkItem = {
  item_id: "wi_a1b2c3d4e5f6",
  title: "PR 测试连续失败 2 次，需要你决定下一步",
  summary: "自动修复已达熔断上限。",
  status: "needs_you",
  priority: "high",
  manager_id: "manager",
  project_id: null,
  session_key: null,
  worker_dispatch_id: null,
  source_kind: "watch_pr",
  source_ref: "aut_1234567890ab",
  asks: [
    {
      id: "q1",
      question: "希望怎么处理？",
      options: [
        { key: "retry", label: "继续排查", description: "增加 1 次预算" },
        { key: "takeover", label: "我来接管", description: "暂停自动监控" },
      ],
      recommended_index: 0,
      multi_select: false,
      allow_free_text: true,
    },
  ],
  answers: [],
  needs_you_since: "2026-12-27T00:00:00Z",
  wake_source_kind: null,
  wake_source_id: null,
  wake_at: null,
  wake_reason: "",
  wake_fired_at: null,
  version: 2,
  created_by: "system",
  created_at: "2026-12-27T00:00:00Z",
  updated_at: "2026-12-27T00:00:00Z",
  closed_at: null,
};

let root: Root;
let host: HTMLElement;

async function renderNode(node: ReactNode) {
  await act(async () => {
    root.render(node);
  });
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

function setInputValue(el: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  window.localStorage.setItem("looper.locale", "en");
});

afterEach(async () => {
  await act(async () => {
    root.unmount();
  });
  host.remove();
  vi.restoreAllMocks();
});

describe("WorkItemsDrawer & NeedsYouCard", () => {
  it("does not fetch when closed (lazy load guard)", async () => {
    const spy = vi.spyOn(api, "listWorkItems").mockResolvedValue({ items: [], total: 0, next_cursor: null });
    await renderNode(<WorkItemsDrawer open={false} onClose={() => {}} />);
    await flush();
    expect(spy).not.toHaveBeenCalled();
  });

  it("groups items in Needs you -> In progress -> Waiting -> Planned -> Done order", async () => {
    vi.spyOn(api, "listWorkItems").mockResolvedValue({
      items: [
        sampleNeedsYouItem,
        { ...sampleNeedsYouItem, item_id: "wi_prog00000001", title: "Running task", status: "in_progress", asks: [] },
        {
          ...sampleNeedsYouItem,
          item_id: "wi_wait00000001",
          title: "Waiting PR",
          status: "waiting",
          asks: [],
          wake_source_kind: "watch",
          wake_at: new Date(Date.now() + 3_600_000).toISOString(),
        },
        { ...sampleNeedsYouItem, item_id: "wi_plan00000001", title: "Planned work", status: "planned", asks: [] },
        { ...sampleNeedsYouItem, item_id: "wi_done00000001", title: "Finished work", status: "done", asks: [] },
      ],
      total: 5,
      next_cursor: null,
    });

    await renderNode(<WorkItemsDrawer open={true} onClose={() => {}} />);
    await flush();
    expect(host.textContent).toContain("PR 测试连续失败 2 次，需要你决定下一步");
    expect(host.textContent).toContain("Running task");
    expect(host.textContent).toContain("Waiting PR");
    expect(host.textContent).toContain("Planned work");
    // Done section is collapsed by default
    expect(host.textContent).not.toContain("Finished work");
  });

  it("submits structured answer with expected_version and handles 409 version_mismatch", async () => {
    const onAnswered = vi.fn();
    const answerSpy = vi
      .spyOn(api, "answerWorkItem")
      .mockRejectedValueOnce(
        new V1Error(409, "conflict", "version mismatch", { reason: "version_mismatch", current_version: 3 }),
      )
      .mockResolvedValueOnce({
        item: { ...sampleNeedsYouItem, status: "in_progress", version: 3 },
        event: {
          event_id: 1,
          item_id: sampleNeedsYouItem.item_id,
          event_type: "answered",
          actor_kind: "user",
          actor_id: "operator",
          via: "dashboard",
          from_status: "needs_you",
          to_status: "in_progress",
          payload: {},
          created_at: "2026-12-27T00:01:00Z",
        },
        woke: true,
      });

    await renderNode(<NeedsYouCard item={sampleNeedsYouItem} onAnswered={onAnswered} onReload={vi.fn()} />);
    expect(host.textContent).toContain("Recommended");

    const optBtn = host.querySelector<HTMLButtonElement>('[data-ask-option="q1:retry"]');
    expect(optBtn).not.toBeNull();
    await act(async () => {
      optBtn!.click();
    });

    const submitBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Submit decision"),
    );
    expect(submitBtn).toBeDefined();

    // First submit triggers 409 conflict alert
    await act(async () => {
      submitBtn!.click();
    });
    await flush();
    expect(host.querySelector('[role="alert"]')?.textContent).toMatch(/updated elsewhere/i);

    // Retry succeeds
    await act(async () => {
      submitBtn!.click();
    });
    await flush();
    expect(onAnswered).toHaveBeenCalledTimes(1);
    expect(answerSpy).toHaveBeenCalledWith(
      sampleNeedsYouItem.item_id,
      [{ ask_id: "q1", selected: ["retry"] }],
      { expected_version: 2, via: "dashboard" },
    );
  });
});

describe("AutomationsPanel", () => {
  it("hides gracefully on 404/403 with zero errors", async () => {
    vi.spyOn(api, "listAutomations").mockRejectedValue(new V1Error(404, "not_found", "not found"));
    vi.spyOn(api, "listAutomationRuns").mockRejectedValue(new V1Error(404, "not_found", "not found"));
    await renderNode(<AutomationsPanel />);
    await flush();
    expect(host.firstChild).toBeNull();
  });

  it("renders precheck skips, folded counts, and creates watch-pr automation", async () => {
    vi.spyOn(api, "listAutomations").mockResolvedValue({
      automations: [
        {
          automation_id: "aut_111111111111",
          name: "PR Watch #42",
          kind: "watch_pr",
          enabled: true,
          manager_id: "manager",
          project_id: null,
          cron: null,
          timezone: "UTC",
          event_source: "entity_watch",
          event_filter: {},
          precheck_command: "test -f .dirty",
          precheck_timeout_sec: 30,
          precheck_work_dir: "",
          subject_key_template: "pr:owner/repo#42",
          once: false,
          deadline_at: null,
          fired_once_at: null,
          target_session_key: null,
          origin_dispatch_id: null,
          work_item_id: null,
          prompt_template: "",
          entity_ref: "owner/repo#42",
          max_fix_attempts: 2,
          fix_attempts_used: 1,
          who_can_ask: ["alice"],
          owner_gate: true,
          next_fire_at: null,
          last_fired_at: null,
          metadata: {},
          created_at: null,
          updated_at: null,
        },
      ],
    });
    vi.spyOn(api, "listAutomationRuns").mockResolvedValue({
      runs: [
        {
          run_id: "arun_111111111111",
          automation_id: "aut_111111111111",
          subject_key: "pr:owner/repo#42",
          status: "skipped_precheck",
          trigger_reason: "event",
          folded_count: 3,
          folded_events: [],
          precheck_exit_code: 1,
          precheck_stdout_tail: "",
          precheck_stderr_tail: "",
          llm_tokens_used: 0,
          target_ref: "",
          error: "",
          started_at: null,
          finished_at: null,
        },
      ],
    });
    const watchSpy = vi.spyOn(api, "watchPrAutomation").mockResolvedValue({
      automation: {
        automation_id: "aut_222222222222",
        name: "Watch owner/repo#99",
        kind: "watch_pr",
        enabled: true,
        manager_id: "manager",
        project_id: null,
        cron: null,
        timezone: "UTC",
        event_source: "entity_watch",
        event_filter: {},
        precheck_command: null,
        precheck_timeout_sec: 30,
        precheck_work_dir: "",
        subject_key_template: "",
        once: false,
        deadline_at: null,
        fired_once_at: null,
        target_session_key: null,
        origin_dispatch_id: null,
        work_item_id: null,
        prompt_template: "",
        entity_ref: "owner/repo#99",
        max_fix_attempts: 2,
        fix_attempts_used: 0,
        who_can_ask: [],
        owner_gate: true,
        next_fire_at: null,
        last_fired_at: null,
        metadata: {},
        created_at: null,
        updated_at: null,
      },
      watch: {
        watch_id: "w_1",
        manager_id: "manager",
        entity_kind: "pr",
        entity_ref: "owner/repo#99",
        state: "watching",
        max_attempts: 2,
      },
      created: true,
    });

    await renderNode(<AutomationsPanel />);
    await flush();
    expect(host.textContent).toContain("PR Watch #42");
    expect(host.textContent).toContain("Skipped precheck (0 tokens)");
    expect(host.textContent).toContain("Folded +3");

    const openBtn = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Watch PR"));
    await act(async () => {
      openBtn!.click();
    });
    const refInput = host.querySelector<HTMLInputElement>('input[placeholder="owner/repo#123"]');
    expect(refInput).not.toBeNull();
    await act(async () => {
      setInputValue(refInput!, "owner/repo#99");
    });
    const form = host.querySelector("form[data-watch-pr-form]");
    await act(async () => {
      form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();
    expect(watchSpy).toHaveBeenCalledWith(expect.objectContaining({ entity_ref: "owner/repo#99" }));
  });
});

describe("ContractGatesPanel", () => {
  it("hides gracefully on 403/404", async () => {
    vi.spyOn(api, "listMergePreapprovals").mockRejectedValue(new V1Error(403, "forbidden", "forbidden"));
    vi.spyOn(api, "listDecisionLedger").mockRejectedValue(new V1Error(403, "forbidden", "forbidden"));
    await renderNode(<ContractGatesPanel />);
    await flush();
    expect(host.firstChild).toBeNull();
  });

  it("renders preapprovals, decision ledger demotions, and evaluates change packages", async () => {
    vi.spyOn(api, "listMergePreapprovals").mockResolvedValue({
      preapprovals: [
        {
          preapproval_id: "mpre_111111111111",
          repo: "foolzzz/looper",
          work_item_id: null,
          branch_pattern: "codex/*",
          allowed_paths: ["web/src/**"],
          acceptance_criteria: "All tests green",
          max_files_changed: 20,
          status: "active",
          approved_by: "operator",
          expires_at: "2027-01-01T00:00:00Z",
          consumed_by_pkg_id: null,
          created_at: null,
          updated_at: null,
        },
      ],
    });
    vi.spyOn(api, "listDecisionLedger").mockResolvedValue({
      decisions: [
        {
          decision_id: "dec_111111111111",
          manager_id: "manager",
          session_key: null,
          work_item_id: null,
          action_class: "pr.merge",
          requested_level: "L2_act_notify",
          level_applied: "L1_confirm",
          basis_kind: "none",
          basis_ref: "",
          demoted: true,
          demote_reason: "no_basis_auto_demote",
          outcome: "escalated_needs_you",
          payload_summary: {},
          created_at: null,
        },
      ],
    });
    vi.spyOn(api, "evaluateMergeGate").mockResolvedValue({
      gate_decision: "needs_you",
      gate_reasons: ["no_ci_jobs_executed"],
      allowed: false,
      package: {
        package_id: "cpkg_111111111111",
        repo: "foolzzz/looper",
        branch: "codex/test",
        head_sha: "abc1234",
        pr_number: 1,
        pr_url: null,
        task_id: null,
        work_item_id: null,
        preapproval_id: null,
        changed_paths: ["web/src/App.tsx"],
        executed_ci_jobs_count: 0,
        ci_green: false,
        review_clean: true,
        open_review_threads: 0,
        behaviour_change: false,
        security_relevant: false,
        gate_decision: "needs_you",
        gate_reasons: ["no_ci_jobs_executed"],
        created_at: null,
        updated_at: null,
      },
      policy: {
        repo: "foolzzz/looper",
        policy: "confirm_each",
        require_ci_green: true,
        require_review_clean: true,
        protected_paths: [],
        updated_by: "operator",
        updated_at: null,
        is_default: true,
      },
      preapproval: null,
      exceeded_preapproval_id: null,
    });

    await renderNode(<ContractGatesPanel />);
    await flush();
    expect(host.textContent).toContain("foolzzz/looper");
    expect(host.textContent).toContain("Demoted");
    expect(host.textContent).toContain("pr.merge");

    const pkgInput = host.querySelector<HTMLInputElement>('input[placeholder="cpkg_..."]');
    expect(pkgInput).not.toBeNull();
    await act(async () => {
      setInputValue(pkgInput!, "cpkg_111111111111");
    });
    const evalForm = pkgInput!.closest("form");
    await act(async () => {
      evalForm!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();
    expect(host.textContent).toContain("No CI jobs executed");
  });
});
