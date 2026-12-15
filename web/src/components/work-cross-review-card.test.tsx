// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  formatBlockingFixPrompt,
  formatConsensusBadge,
  formatLineRange,
  WorkCrossReviewCard,
  type CrossReviewPreset,
  type CrossReviewProfileOption,
  type CrossReviewSynthesis,
  type DispatchBlockingFindingsPayload,
} from "@/components/work-cross-review-card";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const PROFILES: CrossReviewProfileOption[] = [
  { id: "profile-alpha", name: "Reviewer Alpha", runtime_type: "runtime-a" },
  { id: "profile-beta", name: "Reviewer Beta", runtime_type: "runtime-b" },
  { id: "profile-arbiter", name: "Arbiter Omega", runtime_type: "runtime-c" },
];

const PRESET: CrossReviewPreset = {
  id: "dual-core",
  name: "Core Dual Review",
  reviewer_profile_ids: ["profile-alpha", "profile-beta"],
  arbiter_profile_id: "profile-arbiter",
  min_blocking_consensus: 2,
  require_head_sha_match: true,
};

const SYNTHESIS: CrossReviewSynthesis = {
  verdict: "changes_requested",
  head_sha: "a1b2c3d4e5f6",
  fingerprint: "cr-1234567890abcdef",
  reviewer_profile_ids: ["profile-alpha", "profile-beta"],
  arbiter_profile_id: "profile-arbiter",
  min_blocking_consensus: 2,
  blocking_count: 2,
  qualifying_blocking_count: 1,
  disputed_blocking_count: 1,
  advisory_count: 1,
  nit_count: 1,
  needs_arbiter: false,
  reason: "1 blocking finding(s) reached consensus (>= 2/2)",
  findings: [
    {
      finding_id: "crf-block-consensus",
      path: "looper/agents/cross_review.py",
      line_start: 42,
      line_end: 48,
      severity: "blocking",
      category: "security",
      summary: "Missing path traversal rejection",
      suggestion: "Reject normalized paths starting with ..",
      consensus_count: 2,
      total_reviewers: 2,
      consensus_tier: "unanimous",
      supporting_profiles: ["profile-alpha", "profile-beta"],
      supporting_summaries: ["Missing path traversal rejection"],
      merged_count: 2,
      qualifies_blocking: true,
    },
    {
      finding_id: "crf-block-single",
      path: "looper/agents/cross_review.py",
      line_start: 90,
      line_end: 90,
      severity: "blocking",
      category: "correctness",
      summary: "Potential tie-break instability",
      suggestion: "Sort by finding_id as final key.",
      consensus_count: 1,
      total_reviewers: 2,
      consensus_tier: "single",
      supporting_profiles: ["profile-alpha"],
      supporting_summaries: ["Potential tie-break instability"],
      merged_count: 1,
      qualifies_blocking: false,
    },
    {
      finding_id: "crf-adv-1",
      path: "looper/agents/v1_domains/cross_review.py",
      line_start: 120,
      line_end: 125,
      severity: "advisory",
      category: "maintainability",
      summary: "Extract shared schema constant",
      suggestion: "",
      consensus_count: 1,
      total_reviewers: 2,
      consensus_tier: "single",
      supporting_profiles: ["profile-beta"],
      supporting_summaries: ["Extract shared schema constant"],
      merged_count: 1,
      qualifies_blocking: false,
    },
    {
      finding_id: "crf-nit-1",
      path: "web/src/components/work-cross-review-card.tsx",
      line_start: 12,
      line_end: 12,
      severity: "nit",
      category: "style",
      summary: "Prefer explicit return type",
      suggestion: "",
      consensus_count: 2,
      total_reviewers: 2,
      consensus_tier: "unanimous",
      supporting_profiles: ["profile-alpha", "profile-beta"],
      supporting_summaries: ["Prefer explicit return type"],
      merged_count: 2,
      qualifies_blocking: false,
    },
  ],
};

async function settle() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

describe("WorkCrossReviewCard helpers", () => {
  it("formats consensus badges, line ranges, and blocking repair prompts", () => {
    expect(formatConsensusBadge({ consensus_count: 2, total_reviewers: 2 })).toBe("2/2 共识");
    expect(formatConsensusBadge({ consensus_count: 2, total_reviewers: 3 })).toBe("2/3 共识");
    expect(formatConsensusBadge({ consensus_count: 1, total_reviewers: 2 })).toBe("单模型提示");

    expect(formatLineRange({ line_start: 10, line_end: 10 })).toBe("L10");
    expect(formatLineRange({ line_start: 10, line_end: 15 })).toBe("L10-L15");

    const prompt = formatBlockingFixPrompt(
      SYNTHESIS,
      SYNTHESIS.findings.filter((item) => item.severity === "blocking"),
    );
    expect(prompt).toContain("a1b2c3d4e5f6");
    expect(prompt).toContain("looper/agents/cross_review.py:L42-L48");
    expect(prompt).toContain("2/2 共识");
    expect(prompt).toContain("单模型提示");
    expect(prompt).toContain("Missing path traversal rejection");
  });
});

describe("WorkCrossReviewCard", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.restoreAllMocks();
  });

  it("renders presets, groups findings by severity with consensus badges, and dispatches blocking fixes", async () => {
    const dispatched: DispatchBlockingFindingsPayload[] = [];
    await act(async () => {
      root.render(
        <WorkCrossReviewCard
          profiles={PROFILES}
          initialPresets={[PRESET]}
          synthesis={SYNTHESIS}
          onDispatchBlockingFindings={(payload) => {
            dispatched.push(payload);
          }}
        />,
      );
    });

    expect(host.textContent).toContain("Core Dual Review");
    expect(host.textContent).toContain("Reviewer Alpha + Reviewer Beta");
    expect(host.textContent).toContain("Arbiter Omega");
    expect(host.textContent).toContain("HEAD a1b2c3d");
    expect(host.textContent).toContain("需修改");

    const blockingGroup = host.querySelector('[data-severity-group="blocking"]');
    const advisoryGroup = host.querySelector('[data-severity-group="advisory"]');
    const nitGroup = host.querySelector('[data-severity-group="nit"]');
    expect(blockingGroup?.textContent).toContain("2/2 共识");
    expect(blockingGroup?.textContent).toContain("单模型提示");
    expect(blockingGroup?.textContent).toContain("待仲裁");
    expect(advisoryGroup?.textContent).toContain("Extract shared schema constant");
    expect(nitGroup?.textContent).toContain("Prefer explicit return type");

    const dispatchButton = Array.from(host.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("派发阻塞项给任务 Agent 修复"),
    );
    expect(dispatchButton).toBeTruthy();
    expect(dispatchButton?.disabled).toBe(false);

    await act(async () => {
      dispatchButton?.click();
    });
    await settle();

    expect(dispatched).toHaveLength(1);
    expect(dispatched[0].findings).toHaveLength(2);
    expect(dispatched[0].prompt).toContain("Missing path traversal rejection");
    expect(host.textContent).toContain("已将 2 条阻塞项派发给任务 Agent 修复");
  });

  it("creates a preset dynamically from configured profiles without hardcoded models", async () => {
    const onSavePreset = vi.fn(async (payload) => ({
      id: "new-preset-1",
      name: payload.name,
      reviewer_profile_ids: payload.reviewer_profile_ids,
      arbiter_profile_id: payload.arbiter_profile_id ?? null,
      min_blocking_consensus: payload.min_blocking_consensus ?? 1,
      require_head_sha_match: payload.require_head_sha_match ?? true,
    }));

    await act(async () => {
      root.render(
        <WorkCrossReviewCard
          profiles={PROFILES}
          initialPresets={[]}
          onSavePreset={onSavePreset}
        />,
      );
    });

    const createBtn = Array.from(host.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("新建预设"),
    );
    await act(async () => {
      createBtn?.click();
    });

    const nameInput = host.querySelector<HTMLInputElement>("#cr-preset-name");
    expect(nameInput).toBeTruthy();
    await act(async () => {
      if (nameInput) {
        const setter = Object.getOwnPropertyDescriptor(
          window.HTMLInputElement.prototype,
          "value",
        )?.set;
        setter?.call(nameInput, "Strict Tri-Profile");
        nameInput.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });

    const arbiterSelect = host.querySelector<HTMLSelectElement>("#cr-arbiter-select");
    await act(async () => {
      if (arbiterSelect) {
        arbiterSelect.value = "profile-arbiter";
        arbiterSelect.dispatchEvent(new Event("change", { bubbles: true }));
      }
    });

    const saveBtn = Array.from(host.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("保存预设"),
    );
    await act(async () => {
      saveBtn?.click();
    });
    await settle();

    expect(onSavePreset).toHaveBeenCalledTimes(1);
    expect(onSavePreset).toHaveBeenCalledWith({
      name: "Strict Tri-Profile",
      reviewer_profile_ids: ["profile-alpha", "profile-beta"],
      arbiter_profile_id: "profile-arbiter",
      min_blocking_consensus: 1,
      require_head_sha_match: true,
    });
    expect(host.textContent).toContain("Strict Tri-Profile");
  });

  it("disables the dispatch button when there are no blocking findings", async () => {
    const approvedSynthesis: CrossReviewSynthesis = {
      ...SYNTHESIS,
      verdict: "approved",
      blocking_count: 0,
      qualifying_blocking_count: 0,
      disputed_blocking_count: 0,
      findings: SYNTHESIS.findings.filter((item) => item.severity !== "blocking"),
      reason: "no blocking findings across reviewers",
    };

    await act(async () => {
      root.render(
        <WorkCrossReviewCard
          profiles={PROFILES}
          initialPresets={[PRESET]}
          synthesis={approvedSynthesis}
          onDispatchBlockingFindings={vi.fn()}
        />,
      );
    });

    expect(host.textContent).toContain("已通过");
    const dispatchButton = Array.from(host.querySelectorAll("button")).find((btn) =>
      btn.textContent?.includes("派发阻塞项给任务 Agent 修复"),
    );
    expect(dispatchButton?.disabled).toBe(true);
  });
});
