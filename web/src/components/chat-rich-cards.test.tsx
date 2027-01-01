// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ChatCrossBotCollabCard,
  ChatInlineVisualTemplateCard,
  ChatNeedsYouDecisionCard,
} from "@/components/chat-rich-cards";
import { RemoteHostPicker, RemotePortForwardPopover } from "@/components/remote-host-picker";
import { listExecutionHosts } from "@/lib/api";
import { listRemotePortForwards, startRemotePortForward } from "@/lib/api-remote-worktree";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  listExecutionHosts: vi.fn(),
}));
vi.mock("@/lib/api-remote-worktree", async (original) => ({
  ...(await original<typeof import("@/lib/api-remote-worktree")>()),
  listRemotePortForwards: vi.fn(),
  startRemotePortForward: vi.fn(),
  stopRemotePortForward: vi.fn(),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("Chat rich cards & RemoteHostPicker", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("submits recommended option from ChatNeedsYouDecisionCard and renders visual/collab templates", async () => {
    const onSubmit = vi.fn();
    await act(async () => {
      root.render(
        <div>
          <ChatNeedsYouDecisionCard
            id="card-1"
            title="Select rollout strategy"
            options={[
              { key: "canary", label: "Canary 10%", recommended: true },
              { key: "full", label: "Full rollout" },
            ]}
            onSubmit={onSubmit}
          />
          <ChatInlineVisualTemplateCard
            template={{
              kind: "test_results",
              title: "Vitest Suite",
              passed: 20,
              failed: 0,
              durationLabel: "1.4s",
            }}
          />
          <ChatCrossBotCollabCard
            title="Release Train"
            currentOwner="WebBot"
            progressPct={65}
            participants={[{ botId: "b1", label: "WebBot", status: "working" }]}
          />
        </div>,
      );
    });

    const acceptBtn = container.querySelector<HTMLButtonElement>('[data-decision-accept-recommended=""]')!;
    await act(async () => {
      acceptBtn.click();
    });
    expect(onSubmit).toHaveBeenCalledWith({ selectedKeys: ["canary"] });
    expect(container.querySelector('[data-chat-visual-template="test_results"]')?.textContent).toContain("100%");
    expect(container.querySelector('[data-chat-collab-card=""]')?.textContent).toContain("65%");
  });

  it("selects remote host in RemoteHostPicker and opens forwarded loopback URL in RemotePortForwardPopover", async () => {
    vi.mocked(listExecutionHosts).mockResolvedValue({
      remote_execution_enabled: true,
      hosts: [
        {
          name: "devbox-eu",
          host_kind: "ssh_devbox",
          ssh_host: "devbox-eu.example",
          enabled: true,
          last_doctor_status: "pass",
        } as never,
      ],
    });
    vi.mocked(listRemotePortForwards).mockResolvedValue([]);
    vi.mocked(startRemotePortForward).mockResolvedValue({
      forward_id: "fw-1",
      host_id: "devbox-eu",
      remote_port: 3000,
      local_url: "http://127.0.0.1:43210",
    });

    const onHostChange = vi.fn();
    const onOpenLocalUrl = vi.fn();

    await act(async () => {
      root.render(
        <div>
          <RemoteHostPicker value="" onChange={onHostChange} />
          <RemotePortForwardPopover hostId="devbox-eu" taskId="t-1" onOpenLocalUrl={onOpenLocalUrl} />
        </div>,
      );
    });

    const remoteBtn = container.querySelector<HTMLButtonElement>('[data-host-option="devbox-eu"]')!;
    await act(async () => {
      remoteBtn.click();
    });
    expect(onHostChange).toHaveBeenCalledWith("devbox-eu");

    const trigger = container.querySelector<HTMLButtonElement>('[data-remote-port-forward-trigger=""]')!;
    await act(async () => {
      trigger.click();
    });
    const startBtn = container.querySelector<HTMLButtonElement>('[data-remote-port-start=""]')!;
    await act(async () => {
      startBtn.click();
    });

    expect(startRemotePortForward).toHaveBeenCalledWith({
      host_id: "devbox-eu",
      remote_port: 3000,
      task_id: "t-1",
      worktree_key: undefined,
    });
    expect(onOpenLocalUrl).toHaveBeenCalledWith("http://127.0.0.1:43210");
  });
});
