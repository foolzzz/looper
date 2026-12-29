// @vitest-environment happy-dom
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BotGroupRoomPanel } from "@/components/bot-group-room-panel";
import * as collabApi from "@/lib/bot-collab-api";
import { createRealtimeHub } from "@/lib/realtime-hub";
import { V1Error } from "@/lib/v1";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const sampleRoom: collabApi.BotGroupRoom = {
  room_id: "bgr_112233445566",
  name: "Release Readiness War Room",
  topic: "Coordinate v2.19.0 integration checks",
  status: "active",
  work_item_id: "wi_556677889900",
  max_wakes_per_message: 2,
  max_auto_rounds: 6,
  auto_round_count: 1,
  created_at: "2026-12-29T10:00:00Z",
  updated_at: "2026-12-29T10:10:00Z",
};

const sampleMembers: collabApi.BotGroupRoomMember[] = [
  { bot_id: "bot-architect", name: "Architect", role: "coordinator", muted: false, enabled: true },
  { bot_id: "bot-reviewer", name: "Reviewer", role: "member", muted: false, enabled: true },
  { bot_id: "bot-observer", name: "Observer", role: "observer", muted: true, enabled: false },
];

const sampleRoomMessages: collabApi.BotGroupRoomMessage[] = [
  {
    message_id: "bgrm_001122334455",
    room_id: sampleRoom.room_id,
    sender_kind: "operator",
    sender_id: "operator",
    body: "@bot-architect @bot-reviewer please check contract parity",
    mentions: ["bot-architect", "bot-reviewer"],
    woken_bots: ["bot-architect", "bot-reviewer"],
    suppressed_bots: ["bot-observer"],
    wake_suppressed_reason: "fanout_capped",
    round_no: 1,
    created_at: "2026-12-29T10:01:00Z",
  },
  {
    message_id: "bgrm_001122334456",
    room_id: sampleRoom.room_id,
    sender_kind: "bot",
    sender_id: "bot-reviewer",
    body: "ack",
    mentions: [],
    woken_bots: [],
    suppressed_bots: [],
    wake_suppressed_reason: "polite_ack_echo",
    round_no: 2,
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
  el.selectionStart = value.length;
  el.selectionEnd = value.length;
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

describe("BotGroupRoomPanel", () => {
  it("does not fetch when closed (lazy load guard)", async () => {
    const listSpy = vi.spyOn(collabApi, "listBotRooms");
    await renderNode(<BotGroupRoomPanel open={false} onClose={() => {}} />);
    await flush();
    expect(listSpy).not.toHaveBeenCalled();
  });

  it("renders a clean zero-error disabled state when bot_collab.rooms.enabled is false (404/403)", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(collabApi, "listBotRooms").mockRejectedValue(
      new V1Error(404, "NOT_FOUND", "Endpoint not available"),
    );

    await renderNode(<BotGroupRoomPanel open={true} onClose={() => {}} />);
    await flush();

    expect(host.querySelector("[data-bot-rooms-disabled]")).not.toBeNull();
    expect(host.textContent).toContain("Multi-Bot Group Rooms are disabled");
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(errorSpy).not.toHaveBeenCalled();
  });

  it("renders member strip, woken/anti-echo badges, and supports @Bot autocomplete + message post", async () => {
    vi.spyOn(collabApi, "listBotRooms").mockResolvedValue({ rooms: [sampleRoom] });
    vi.spyOn(collabApi, "getBotRoom").mockResolvedValue({
      room: sampleRoom,
      members: sampleMembers,
      messages: sampleRoomMessages,
    });
    const postSpy = vi.spyOn(collabApi, "postBotRoomMessage").mockResolvedValue({
      message: {
        message_id: "bgrm_001122334457",
        room_id: sampleRoom.room_id,
        sender_kind: "operator",
        sender_id: "operator",
        body: "@bot-reviewer please approve",
        mentions: ["bot-reviewer"],
        woken_bots: ["bot-reviewer"],
        suppressed_bots: [],
        wake_suppressed_reason: null,
        round_no: 3,
        created_at: "2026-12-29T10:05:00Z",
      },
      woken_bots: ["bot-reviewer"],
      suppressed_bots: [],
    });

    await renderNode(
      <BotGroupRoomPanel open={true} initialRoomId={sampleRoom.room_id} onClose={() => {}} />,
    );
    await flush();

    // Member strip renders all 3 bots
    expect(host.querySelector('[data-bot-room-member="bot-architect"]')).not.toBeNull();
    expect(host.querySelector('[data-bot-room-member="bot-reviewer"]')).not.toBeNull();
    expect(host.querySelector('[data-bot-room-member="bot-observer"]')).not.toBeNull();

    // Woken & anti-echo badges rendered
    expect(host.querySelector('[data-woken-bot="bot-architect"]')).not.toBeNull();
    expect(host.querySelector('[data-suppressed-bot="bot-observer"]')).not.toBeNull();
    expect(host.querySelector('[data-room-wake-suppressed="polite_ack_echo"]')).not.toBeNull();

    // Trigger @Bot autocomplete in composer
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea[aria-label="Group room message input"]');
    expect(textarea).not.toBeNull();
    await act(async () => {
      setTextareaValue(textarea!, "@rev");
    });

    const listbox = host.querySelector('[role="listbox"]');
    expect(listbox).not.toBeNull();
    expect(listbox!.textContent).toContain("@bot-reviewer");

    // Select suggestion via Enter
    await act(async () => {
      textarea!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    expect(textarea!.value).toContain("@bot-reviewer ");

    // Append message and submit
    await act(async () => {
      setTextareaValue(textarea!, "@bot-reviewer please approve");
    });
    const form = host.querySelector<HTMLFormElement>("[data-bot-room-composer]");
    await act(async () => {
      form!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(postSpy).toHaveBeenCalledWith({
      room_id: sampleRoom.room_id,
      body: "@bot-reviewer please approve",
    });
    expect(host.textContent).toContain("@bot-reviewer please approve");
  });

  it("subscribes to bot_room.message SSE events cleanly", () => {
    const listeners = new Map<string, (ev: Event) => void>();
    const fakeEs = {
      addEventListener: vi.fn((type: string, cb: (ev: Event) => void) => {
        listeners.set(type, cb);
      }),
      close: vi.fn(),
    } as unknown as EventSource;
    const hub = createRealtimeHub({ eventSourceFactory: () => fakeEs, graceDisconnectMs: 0 });
    const received: collabApi.BotRoomMessageEvent[] = [];

    const unsub = collabApi.subscribeBotRoomMessages((ev) => received.push(ev), hub);
    listeners.get("bot_room.message")?.({
      data: JSON.stringify({
        type: "bot_room.message",
        room_id: "bgr_live99887766",
        message_id: "bgrm_live1",
        woken_bots: ["bot-architect"],
        auto_round_count: 2,
      }),
      lastEventId: "ep:2",
    } as MessageEvent);

    expect(received).toHaveLength(1);
    expect(received[0].room_id).toBe("bgr_live99887766");
    expect(received[0].woken_bots).toEqual(["bot-architect"]);
    expect(received[0].auto_round_count).toBe(2);

    unsub();
    hub.destroy();
  });
});
