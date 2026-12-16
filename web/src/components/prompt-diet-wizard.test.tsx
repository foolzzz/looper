// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PromptDietWizard } from "@/components/prompt-diet-wizard";
import { applyLocale, LOCALE_STORAGE_KEY } from "@/lib/i18n";
import * as v1 from "@/lib/v1";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/v1", async (original) => ({
  ...(await original<typeof import("@/lib/v1")>()),
  callV1: vi.fn(),
}));

const mockCallV1 = vi.mocked(v1.callV1);

const SAMPLE_PREVIEW = {
  manager_id: "manager-ops",
  manager_name: "Ops Assistant",
  max_soul_chars: 800,
  before_chars: 2400,
  after_soul_chars: 600,
  saved_chars: 1800,
  saved_ratio: 0.75,
  estimated_tokens_saved_per_turn: 720,
  already_lean: false,
  soul_prompt: "You are an Ops Assistant.\n\nDetailed domain workflows live in on-demand Playbooks.",
  playbooks: [
    {
      slug: "diet-incident-triage",
      title: "Incident Triage",
      trigger_keywords: ["alert", "5xx", "prometheus"],
      sop_markdown: "1. Check error rate.\n2. Correlate recent deploys.",
      required_tools: [],
      stakes_level: "medium" as const,
      enabled: true,
      action: "create" as const,
    },
  ],
};

const SAMPLE_SNAPSHOT = {
  snapshot_id: "pd-abc123def456",
  created_at: "2026-12-15T12:00:00+00:00",
  manager_id: "manager-ops",
  before_chars: 2400,
  after_soul_chars: 600,
  playbook_count: 1,
  previous_playbook_count: 0,
};

describe("PromptDietWizard", () => {
  let container: HTMLDivElement;
  let root: Root;

  const click = (el: Element) => act(async () => (el as HTMLElement).click());
  const type = async (el: HTMLInputElement | HTMLTextAreaElement, value: string) => {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    await act(async () => {
      Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, value);
      el.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };
  const button = (text: string) =>
    Array.from(container.querySelectorAll("button")).find((b) => b.textContent?.includes(text))!;

  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    applyLocale("en");
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
  });

  it("renders nothing when system_prompt is empty and no snapshots exist", async () => {
    mockCallV1.mockResolvedValue({ manager_id: "manager", snapshots: [] });
    await act(async () => {
      root.render(<PromptDietWizard managerId="manager" managerName="Manager" systemPrompt={null} />);
    });
    expect(container.querySelector("[data-prompt-diet-wizard]")).toBeNull();
  });

  it("renders rollback snapshots even when system_prompt is empty", async () => {
    mockCallV1.mockResolvedValue({ manager_id: "manager-ops", snapshots: [SAMPLE_SNAPSHOT] });
    await act(async () => {
      root.render(<PromptDietWizard managerId="manager-ops" managerName="Ops" systemPrompt="" />);
    });
    expect(container.querySelector("[data-prompt-diet-wizard]")).not.toBeNull();
    expect(container.textContent).toContain("pd-abc123def456");
    expect(button("Rollback")).toBeDefined();
  });

  it("previews decomposition, expands playbook SOP, applies edited SOUL, and rolls back", async () => {
    const onApplied = vi.fn();
    let snapshotsState: (typeof SAMPLE_SNAPSHOT)[] = [];

    mockCallV1.mockImplementation(async (path: string) => {
      if (path === "/api/v1/prompt_diet/snapshots") {
        return { manager_id: "manager-ops", snapshots: snapshotsState };
      }
      if (path === "/api/v1/prompt_diet/preview") {
        return SAMPLE_PREVIEW;
      }
      if (path === "/api/v1/prompt_diet/apply") {
        snapshotsState = [SAMPLE_SNAPSHOT];
        return {
          ...SAMPLE_PREVIEW,
          dry_run: false,
          applied: true,
          changed: true,
          snapshot_id: SAMPLE_SNAPSHOT.snapshot_id,
          soul_prompt: "Edited lean SOUL.",
          after_soul_chars: 17,
        };
      }
      if (path === "/api/v1/prompt_diet/rollback") {
        return {
          manager_id: "manager-ops",
          snapshot_id: SAMPLE_SNAPSHOT.snapshot_id,
          restored: true,
          restored_system_prompt_chars: 2400,
          restored_playbooks: [],
          deleted_playbooks: ["diet-incident-triage"],
        };
      }
      throw new Error(`unexpected v1 path: ${path}`);
    });

    await act(async () => {
      root.render(
        <PromptDietWizard
          managerId="manager-ops"
          managerName="Ops Assistant"
          systemPrompt={"x".repeat(2400)}
          onApplied={onApplied}
        />,
      );
    });

    expect(container.textContent).toContain("Prompt Diet & Playbook Decomposer");
    expect(container.textContent).toContain("2400 chars · ~960 tokens/turn");

    // Change max_soul_chars and run Preview Diet.
    const maxInput = container.querySelector<HTMLInputElement>('input[type="number"]')!;
    await type(maxInput, "600");
    await click(button("Preview Diet"));

    expect(mockCallV1).toHaveBeenCalledWith("/api/v1/prompt_diet/preview", {
      manager_id: "manager-ops",
      max_soul_chars: 600,
    });
    expect(container.querySelector("[data-diet-savings]")?.textContent).toContain("2400 →");
    expect(container.textContent).toContain("Incident Triage");
    expect(container.textContent).toContain("alert");

    // Expand Playbook card to verify SOP preview.
    expect(container.textContent).not.toContain("Check error rate.");
    await click(button("Incident Triage"));
    expect(container.textContent).toContain("Check error rate.");

    // Edit SOUL textarea and click Apply Decomposition.
    const soulEditor = container.querySelector<HTMLTextAreaElement>("textarea")!;
    await type(soulEditor, "Edited lean SOUL.");
    await click(button("Apply Decomposition"));

    expect(mockCallV1).toHaveBeenCalledWith("/api/v1/prompt_diet/apply", {
      manager_id: "manager-ops",
      max_soul_chars: 600,
      dry_run: false,
      soul_prompt: "Edited lean SOUL.",
      playbooks: [
        {
          slug: "diet-incident-triage",
          title: "Incident Triage",
          trigger_keywords: ["alert", "5xx", "prometheus"],
          sop_markdown: "1. Check error rate.\n2. Correlate recent deploys.",
          required_tools: [],
          stakes_level: "medium",
          enabled: true,
        },
      ],
    });
    expect(onApplied).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain(SAMPLE_SNAPSHOT.snapshot_id);

    // One-click Rollback restores snapshot and invokes onApplied.
    await click(button("Rollback"));
    expect(mockCallV1).toHaveBeenCalledWith("/api/v1/prompt_diet/rollback", {
      manager_id: "manager-ops",
      snapshot_id: SAMPLE_SNAPSHOT.snapshot_id,
    });
    expect(onApplied).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Rolled back to snapshot");
  });

  it("renders Chinese copy when locale is zh", async () => {
    applyLocale("zh");
    mockCallV1.mockResolvedValue({ manager_id: "manager-ops", snapshots: [SAMPLE_SNAPSHOT] });
    await act(async () => {
      root.render(
        <PromptDietWizard
          managerId="manager-ops"
          managerName="运维助手"
          systemPrompt="你是运维助手。"
        />,
      );
    });
    expect(container.textContent).toContain("Prompt 瘦身与 Playbook 拆解向导");
    expect(container.textContent).toContain("瘦身预览");
    expect(container.textContent).toContain("回滚快照");
    expect(container.textContent).toContain("一键回滚");
  });
});
