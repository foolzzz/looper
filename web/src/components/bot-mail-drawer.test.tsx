// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BotMailDrawer } from "@/components/bot-mail-drawer";
import { WorkItemsDrawer } from "@/components/work-items-drawer";
import * as collabApi from "@/lib/bot-collab-api";
import * as workItemsApi from "@/lib/api-work-items";
import { createRealtimeHub } from "@/lib/realtime-hub";
import { V1Error } from "@/lib/v1";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const sampleThreadQuestion: collabApi.BotMailThread = {
  thread_id: "bmt_aaa111222333",
  subject: "Verify schema migration edge cases",
  kind: "question",
  status: "open",
  initiator_bot_id: "bot-architect",
  current_owner_bot_id: "bot-reviewer",
  work_item_id: "wi_111122223333",
  hop_count: 1,
  max_hops: 3,
  created_at: "2026-12-29T10:00:00Z",
  updated_at: "2026-12-29T10:05:00Z",
};

const sampleThreadHandoff: collabApi.BotMailThread = {
  thread_id: "bmt_bbb444555666",
  subject: "Handoff release verification",
  kind: "handoff",
  status: "circuit_broken",
  initiator_bot_id: "bot-architect",
  current_owner_bot_id: "bot-qa",
  work_item_id: "wi_999988887777",
  hop_count: 3,
  max_hops: 3,
  circuit_break_reason: "hop_limit_reached",
  created_at: "2026-12-29T09:00:00Z",
  updated_at: "2026-12-29T09:30:00Z",
};

const sampleMessages: collabApi.BotMailMessage[] = [
  {
    message_id: "bmm_000111222333",
    thread_id: sampleThreadQuestion.thread_id,
    parent_message_id: null,
    from_bot_id: "bot-architect",
    to_bot_id: "bot-reviewer",
    message_kind: "question",
    body: "Could you verify index idempotency on empty DB?",
    hop_no: 1,
    wakes_target: true,
    wake_suppressed_reason: null,
    created_at: "2026-12-29T10:00:00Z",
  },
  {
    message_id: "bmm_000111222334",
    thread_id: sampleThreadQuestion.thread_id,
    parent_message_id: "bmm_000111222333",
    from_bot_id: "bot-reviewer",
    to_bot_id: "bot-architect",
    message_kind: "reply",
    body: "ack, thanks",
    hop_no: 2,
    wakes_target: false,
    wake_suppressed_reason: "polite_ack_echo",
    created_at: "2026-12-29T10:02:00Z",
  },
];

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
    await Promise.resolve();
  });
}

function setTextareaValue(el: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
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

describe("BotMailDrawer", () => {
  it("does not fetch when closed (lazy load guard)", async () => {
    const listSpy = vi.spyOn(collabApi, "listBotMailThreads");
    const dirSpy = vi.spyOn(collabApi, "listPeerBotDirectory");
    await renderNode(<BotMailDrawer open={false} onClose={() => {}} />);
    await flush();
    expect(listSpy).not.toHaveBeenCalled();
    expect(dirSpy).not.toHaveBeenCalled();
  });

  it("renders a clean zero-error disabled state when bot_collab.mail.enabled is false (403/404)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(collabApi, "listBotMailThreads").mockRejectedValue(
      new V1Error(403, "FORBIDDEN", "Feature disabled", { reason: "feature_disabled" }),
    );
    vi.spyOn(collabApi, "listPeerBotDirectory").mockRejectedValue(
      new V1Error(403, "FORBIDDEN", "Feature disabled", { reason: "feature_disabled" }),
    );

    await renderNode(<BotMailDrawer open={true} onClose={() => {}} />);
    await flush();

    expect(host.querySelector("[data-bot-mail-disabled]")).not.toBeNull();
    expect(host.textContent).toContain("Async Bot Mail is disabled");
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(errorSpy).not.toHaveBeenCalled();
  });

  it("lists and filters threads by kind and status, and triggers Work Item navigation", async () => {
    vi.spyOn(collabApi, "listBotMailThreads").mockResolvedValue({
      threads: [sampleThreadQuestion, sampleThreadHandoff],
      next_cursor: null,
    });
    vi.spyOn(collabApi, "listPeerBotDirectory").mockResolvedValue({
      bots: [
        { id: "bot-architect", name: "Architect" },
        { id: "bot-reviewer", name: "Reviewer" },
        { id: "bot-qa", name: "QA" },
      ],
      total: 3,
    });
    const onOpenWorkItem = vi.fn();

    await renderNode(<BotMailDrawer open={true} onClose={() => {}} onOpenWorkItem={onOpenWorkItem} />);
    await flush();

    expect(host.textContent).toContain("Verify schema migration edge cases");
    expect(host.textContent).toContain("Handoff release verification");
    expect(host.textContent).toContain("1/3");
    expect(host.textContent).toContain("3/3");

    // Filter to handoff only
    const handoffBtn = host.querySelector<HTMLButtonElement>('[data-mail-kind-filter="handoff"]');
    await act(async () => {
      handoffBtn!.click();
    });
    expect(host.textContent).not.toContain("Verify schema migration edge cases");
    expect(host.textContent).toContain("Handoff release verification");

    // Click linked Work Item chip
    const wiChip = host.querySelector<HTMLButtonElement>('[data-thread-work-item-chip="wi_999988887777"]');
    expect(wiChip).not.toBeNull();
    await act(async () => {
      wiChip!.click();
    });
    expect(onOpenWorkItem).toHaveBeenCalledWith("wi_999988887777");
  });

  it("opens thread detail, displays anti-echo wake badge, and submits reply", async () => {
    vi.spyOn(collabApi, "listBotMailThreads").mockResolvedValue({
      threads: [sampleThreadQuestion],
      next_cursor: null,
    });
    vi.spyOn(collabApi, "listPeerBotDirectory").mockResolvedValue({
      bots: [
        { id: "bot-architect", name: "Architect" },
        { id: "bot-reviewer", name: "Reviewer" },
      ],
      total: 2,
    });
    vi.spyOn(collabApi, "getBotMailThread").mockResolvedValue({
      thread: sampleThreadQuestion,
      messages: sampleMessages,
    });
    const replySpy = vi.spyOn(collabApi, "replyBotMail").mockResolvedValue({
      thread: { ...sampleThreadQuestion, status: "answered", hop_count: 2 },
      message: {
        message_id: "bmm_000111222335",
        thread_id: sampleThreadQuestion.thread_id,
        parent_message_id: "bmm_000111222334",
        from_bot_id: "bot-architect",
        to_bot_id: "bot-reviewer",
        message_kind: "reply",
        body: "Verified on fresh DB, looks good.",
        hop_no: 2,
        wakes_target: true,
        wake_suppressed_reason: null,
        created_at: "2026-12-29T10:06:00Z",
      },
      deduplicated: false,
    });

    await renderNode(
      <BotMailDrawer open={true} initialThreadId={sampleThreadQuestion.thread_id} onClose={() => {}} />,
    );
    await flush();

    expect(host.querySelector('[data-wake-suppressed="polite_ack_echo"]')).not.toBeNull();
    expect(host.textContent).toContain("Echo suppressed");

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Reply body"]');
    expect(textarea).not.toBeNull();
    await act(async () => {
      setTextareaValue(textarea!, "Verified on fresh DB, looks good.");
    });

    const form = host.querySelector<HTMLFormElement>("[data-bot-mail-reply-form]");
    await act(async () => {
      form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(replySpy).toHaveBeenCalledWith({
      message_id: "bmm_000111222334",
      from_bot_id: "bot-architect",
      body: "Verified on fresh DB, looks good.",
    });
    expect(host.textContent).toContain("Verified on fresh DB, looks good.");
  });

  it("composes a new bot mail thread", async () => {
    vi.spyOn(collabApi, "listBotMailThreads").mockResolvedValue({ threads: [], next_cursor: null });
    vi.spyOn(collabApi, "listPeerBotDirectory").mockResolvedValue({
      bots: [
        { id: "bot-architect", name: "Architect" },
        { id: "bot-reviewer", name: "Reviewer" },
      ],
      total: 2,
    });
    const sendSpy = vi.spyOn(collabApi, "sendBotMail").mockResolvedValue({
      thread: sampleThreadQuestion,
      message: sampleMessages[0],
      deduplicated: false,
    });

    await renderNode(<BotMailDrawer open={true} onClose={() => {}} />);
    await flush();

    const composeBtn = host.querySelector<HTMLButtonElement>("[data-bot-mail-compose-toggle]");
    await act(async () => {
      composeBtn!.click();
    });

    const subjectInput = host.querySelector<HTMLInputElement>('input[placeholder*="Brief subject"]');
    const bodyTextarea = host.querySelector<HTMLTextAreaElement>('textarea[placeholder*="Provide context"]');
    await act(async () => {
      setInputValue(subjectInput!, "Check API contract");
      setTextareaValue(bodyTextarea!, "Please check /api/v1/bot_mail/send fields.");
    });

    const form = host.querySelector<HTMLFormElement>("[data-bot-mail-compose-form]");
    await act(async () => {
      form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(sendSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        from_bot_id: "bot-architect",
        to_bot_id: "bot-reviewer",
        kind: "question",
        subject: "Check API contract",
      }),
    );
  });

  it("subscribes to bot_mail.updated SSE events cleanly", () => {
    const listeners = new Map<string, (ev: Event) => void>();
    const fakeEs = {
      addEventListener: vi.fn((type: string, cb: (ev: Event) => void) => {
        listeners.set(type, cb);
      }),
      close: vi.fn(),
    } as unknown as EventSource;
    const hub = createRealtimeHub({ eventSourceFactory: () => fakeEs, graceDisconnectMs: 0 });
    const received: collabApi.BotMailUpdatedEvent[] = [];

    const unsub = collabApi.subscribeBotMailUpdates((ev) => received.push(ev), hub);
    listeners.get("bot_mail.updated")?.({
      data: JSON.stringify({
        type: "bot_mail.updated",
        thread_id: "bmt_live12345678",
        status: "answered",
        wakes_target: true,
      }),
      lastEventId: "ep:1",
    } as MessageEvent);

    expect(received).toHaveLength(1);
    expect(received[0].thread_id).toBe("bmt_live12345678");
    expect(received[0].status).toBe("answered");

    unsub();
    hub.destroy();
  });
});

describe("WorkItemsDrawer bot collaboration linkage", () => {
  it("renders bot_mail_thread and bot_group_room badges and navigates on click", async () => {
    const sampleItem: workItemsApi.WorkItem = {
      item_id: "wi_collab000001",
      title: "Cross-bot schema audit",
      summary: "Owned by bot-reviewer",
      status: "in_progress",
      priority: "normal",
      manager_id: "bot-reviewer",
      project_id: null,
      session_key: null,
      worker_dispatch_id: null,
      source_kind: "bot_mail_thread",
      source_ref: "bmt_aaa111222333",
      asks: [],
      answers: [],
      needs_you_since: null,
      wake_source_kind: null,
      wake_source_id: null,
      wake_at: null,
      wake_reason: "",
      wake_fired_at: null,
      version: 1,
      created_by: "bot-architect",
      created_at: "2026-12-29T10:00:00Z",
      updated_at: "2026-12-29T10:00:00Z",
      closed_at: null,
    };

    vi.spyOn(workItemsApi, "listWorkItems").mockResolvedValue({
      items: [sampleItem],
      total: 1,
      next_cursor: null,
    });
    vi.spyOn(workItemsApi, "getWorkItem").mockResolvedValue({
      item: sampleItem,
      links: [
        {
          link_id: 1,
          item_id: sampleItem.item_id,
          target_kind: "bot_group_room",
          target_ref: "bgr_room11223344",
          relation: "related",
          metadata: {},
          created_at: "2026-12-29T10:01:00Z",
        },
      ],
      events: [],
    });

    const onOpenBotMail = vi.fn();
    const onOpenBotRoom = vi.fn();

    await renderNode(
      <WorkItemsDrawer
        open={true}
        onClose={() => {}}
        onOpenBotMail={onOpenBotMail}
        onOpenBotRoom={onOpenBotRoom}
      />,
    );
    await flush();

    // Direct source_kind badge
    const directMailBtn = host.querySelector<HTMLButtonElement>('[data-work-item-bot-mail="bmt_aaa111222333"]');
    expect(directMailBtn).not.toBeNull();
    await act(async () => {
      directMailBtn!.click();
    });
    expect(onOpenBotMail).toHaveBeenCalledWith("bmt_aaa111222333", "wi_collab000001");

    // Expand lazy collaboration links to reveal linked bot_group_room
    const toggleBtn = host.querySelector<HTMLButtonElement>('[data-work-item-collab-toggle="wi_collab000001"]');
    await act(async () => {
      toggleBtn!.click();
    });
    await flush();

    const roomLinkBtn = host.querySelector<HTMLButtonElement>('[data-work-item-link-ref="bgr_room11223344"]');
    expect(roomLinkBtn).not.toBeNull();
    await act(async () => {
      roomLinkBtn!.click();
    });
    expect(onOpenBotRoom).toHaveBeenCalledWith("bgr_room11223344", "wi_collab000001");
  });
});
