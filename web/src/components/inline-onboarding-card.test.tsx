// @vitest-environment happy-dom
import { act } from "react";
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BotQuickOnboardingModal } from "./bot-quick-onboarding-modal";
import { InlineSetupCardList, InlineSoulDraftCard } from "./inline-onboarding-card";
import type { SetupCardRecord, SoulDraftRecord } from "@/lib/api-chat-onboarding";

const apiMocks = vi.hoisted(() => ({
  quickCreateBot: vi.fn(),
  applySoulDraft: vi.fn(),
  dismissSoulDraft: vi.fn(),
  dismissSetupCard: vi.fn(),
}));

vi.mock("@/lib/api-chat-onboarding", () => apiMocks);

describe("InlineOnboardingCard & BotQuickOnboardingModal", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    vi.clearAllMocks();
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  const sampleDraft: SoulDraftRecord = {
    draft_id: "sd_1234567890ab",
    bot_id: "manager-ops",
    bot_name: "Ops Bot",
    mission: "Monitor alerts and summarize root causes.",
    proposed_soul: "# SOUL\n\n## Mission\n- Monitor alerts.\n",
    diff_preview: "--- SOUL.md (current)\n+++ SOUL.md (draft)\n+# SOUL\n+- Monitor alerts.",
    created_at: "2026-10-20T00:00:00Z",
  };

  const sampleCards: SetupCardRecord[] = [
    {
      card_id: "sc_111111111111",
      kind: "connect_channel",
      title_zh: "绑定飞书渠道",
      title_en: "Connect Lark channel",
      summary_zh: "绑定后接收通知。",
      summary_en: "Receive notifications after connecting.",
      action: {
        type: "navigate",
        operation: "channel_configs.create",
        target_hash: "#settings/channels",
        payload_preview: { manager_id: "manager-ops" },
      },
    },
  ];

  it("renders SOUL.md draft diff, supports edit & apply, and dismisses cleanly", async () => {
    apiMocks.applySoulDraft.mockResolvedValue({
      bot_id: "manager-ops",
      onboarding_state: "completed",
      applied: true,
      soul_version: 1,
      soul_sha256: "a".repeat(64),
      guardrail_events: [],
    });
    apiMocks.dismissSoulDraft.mockResolvedValue({
      bot_id: "manager-ops",
      onboarding_state: "dismissed",
      dismissed: true,
    });

    const onApplied = vi.fn();
    const onDismissed = vi.fn();
    act(() => {
      root.render(
        <InlineSoulDraftCard
          draft={sampleDraft}
          onApplied={onApplied}
          onDismissed={onDismissed}
        />,
      );
    });

    expect(host.querySelector("[data-soul-draft-diff]")?.textContent).toContain("+# SOUL");

    // Toggle editor and edit content.
    const editBtn = host.querySelector("[data-soul-draft-edit-toggle]") as HTMLButtonElement;
    act(() => editBtn.click());
    const textarea = host.querySelector("[data-soul-draft-editor]") as HTMLTextAreaElement;
    expect(textarea).not.toBeNull();

    // Confirm & apply.
    const applyBtn = host.querySelector("[data-soul-draft-apply]") as HTMLButtonElement;
    await act(async () => {
      applyBtn.click();
    });
    expect(apiMocks.applySoulDraft).toHaveBeenCalledWith({
      bot_id: "manager-ops",
      draft_id: "sd_1234567890ab",
      content: sampleDraft.proposed_soul,
    });
    expect(onApplied).toHaveBeenCalledWith("manager-ops");

    // Dismiss.
    const dismissBtn = host.querySelector("[data-soul-draft-dismiss]") as HTMLButtonElement;
    await act(async () => {
      dismissBtn.click();
    });
    expect(apiMocks.dismissSoulDraft).toHaveBeenCalledWith({
      bot_id: "manager-ops",
      draft_id: "sd_1234567890ab",
    });
    expect(onDismissed).toHaveBeenCalledWith("manager-ops");
  });

  it("hides write controls in read-only mode for both SOUL draft and Setup cards", () => {
    act(() => {
      root.render(
        <>
          <InlineSoulDraftCard draft={sampleDraft} readOnly />
          <InlineSetupCardList botId="manager-ops" cards={sampleCards} readOnly />
        </>,
      );
    });

    expect(host.querySelector("[data-soul-draft-apply]")).toBeNull();
    expect(host.querySelector("[data-soul-draft-readonly]")).not.toBeNull();
    expect(host.querySelector('[data-setup-card-action="sc_111111111111"]')).toBeNull();
    expect(host.querySelector("[data-setup-card-readonly]")).not.toBeNull();
  });

  it("navigates and dismisses inline Setup cards", async () => {
    apiMocks.dismissSetupCard.mockResolvedValue({
      bot_id: "manager-ops",
      card_id: "sc_111111111111",
      dismissed_card_ids: ["sc_111111111111"],
    });
    const onNavigate = vi.fn();
    const onDismissed = vi.fn();

    act(() => {
      root.render(
        <InlineSetupCardList
          botId="manager-ops"
          cards={sampleCards}
          onNavigate={onNavigate}
          onDismissed={onDismissed}
        />,
      );
    });

    const actionBtn = host.querySelector('[data-setup-card-action="sc_111111111111"]') as HTMLButtonElement;
    act(() => actionBtn.click());
    expect(onNavigate).toHaveBeenCalledWith("#settings/channels");

    const dismissBtn = host.querySelector('[data-setup-card-dismiss="sc_111111111111"]') as HTMLButtonElement;
    await act(async () => {
      dismissBtn.click();
    });
    expect(apiMocks.dismissSetupCard).toHaveBeenCalledWith({
      bot_id: "manager-ops",
      card_id: "sc_111111111111",
    });
    expect(onDismissed).toHaveBeenCalledWith("sc_111111111111");
  });

  it("creates a Bot in one step via BotQuickOnboardingModal and allows switching to advanced form", async () => {
    apiMocks.quickCreateBot.mockResolvedValue({
      manager: { id: "manager-release", name: "Release Bot" },
      onboarding_state: "awaiting_first_task",
      work_hash: "#work/manager/manager-release",
    });
    const onCreated = vi.fn();
    const onSwitchToAdvanced = vi.fn();
    const onClose = vi.fn();

    act(() => {
      root.render(
        <BotQuickOnboardingModal
          onCreated={onCreated}
          onSwitchToAdvanced={onSwitchToAdvanced}
          onClose={onClose}
        />,
      );
    });

    const switchBtn = host.querySelector("[data-switch-advanced-form]") as HTMLButtonElement;
    act(() => switchBtn.click());
    expect(onSwitchToAdvanced).toHaveBeenCalledTimes(1);

    const textarea = host.querySelector("[data-quick-bot-goal]") as HTMLTextAreaElement;
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set;
      setter?.call(textarea, "Handle weekly release checks");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const form = host.querySelector("form") as HTMLFormElement;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });

    expect(apiMocks.quickCreateBot).toHaveBeenCalledWith({
      goal: "Handle weekly release checks",
      name: null,
      icon: "assistant",
    });
    expect(onCreated).toHaveBeenCalledWith("manager-release", "#work/manager/manager-release");
  });
});
