// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelChatAdmissions } from "@/components/channel-chat-admissions";
import * as chatBindingsApi from "@/lib/chat-bindings-api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/lib/chat-bindings-api", async (original) => ({
  ...(await original<typeof import("@/lib/chat-bindings-api")>()),
  fetchChatAdmissions: vi.fn(),
  putChatAdmission: vi.fn(),
  confirmChatAdmission: vi.fn(),
  deleteChatAdmission: vi.fn(),
  listCapabilitySets: vi.fn(async () => [
    { id: "chat_only", name: "Chat only", builtin: true, current_version: 1, items: [] },
    { id: "task_reader", name: "Task reader", builtin: true, current_version: 1, items: [] },
    { id: "full", name: "Full", builtin: true, current_version: 1, items: [] },
  ]),
}));

const api = vi.mocked(chatBindingsApi);

describe("ChannelChatAdmissions", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.clearAllMocks();
    api.fetchChatAdmissions.mockResolvedValue([]);
    api.putChatAdmission.mockResolvedValue({
      admission: {
        channel_id: "channel-lark_bot",
        chat_id: "oc_abc123",
        admit_mode: "ambient",
        sender_policy: "chat",
        allowed_senders: [],
        scope_cap_id: "task_reader",
        ambient_min_conf: 0.75,
        ambient_rate_limit: 20,
        updated_at: "2026-12-12T00:00:00Z",
      },
    });
    api.confirmChatAdmission.mockResolvedValue({
      admission: {
        channel_id: "channel-lark_bot",
        chat_id: "oc_abc123",
        admit_mode: "ambient",
        sender_policy: "chat",
        allowed_senders: [],
        scope_cap_id: "task_reader",
        ambient_min_conf: 0.75,
        ambient_rate_limit: 20,
        updated_at: "2026-12-12T00:00:00Z",
      },
    });
    api.deleteChatAdmission.mockResolvedValue({ channel_id: "channel-lark_bot", chat_id: "oc_abc123", deleted: true });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = async (channelType = "lark_bot") => {
    await act(async () => {
      root.render(<ChannelChatAdmissions channelId={`channel-${channelType}`} channelType={channelType} />);
    });
  };

  it("hides full/legacy scope caps and handles loosening confirmation", async () => {
    api.putChatAdmission.mockRejectedValueOnce(
      new chatBindingsApi.ChatBindingConfirmation({
        status: "needs_confirmation",
        confirmation_id: "conf-1",
        session: "sess-1",
        impact: "Enable ambient mode on chat oc_abc123?",
        expires_in_seconds: 300,
      }),
    );

    await render("lark_bot");
    expect(container.textContent).not.toContain("Full (full)");
    expect(container.textContent).toContain("Task reader (task_reader)");

    const input = container.querySelector("input") as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "oc_abc123");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save chat admission"),
    )!;
    await act(async () => {
      saveBtn.click();
    });

    expect(container.textContent).toContain("Enable ambient mode on chat oc_abc123?");
    const confirmBtn = Array.from(container.querySelectorAll("button")).find((b) => b.textContent === "Confirm")!;
    await act(async () => {
      confirmBtn.click();
    });
    expect(api.confirmChatAdmission).toHaveBeenCalledTimes(1);
  });

  it("omits chat sender_policy option for Telegram", async () => {
    await render("telegram");
    expect(container.textContent).not.toContain("Everyone in chat");
  });
});
