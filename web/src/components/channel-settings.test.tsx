// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChannelsSection } from "@/components/channel-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("Lark bot-token settings", () => {
  let container: HTMLDivElement;
  let root: Root;
  let bot: { name: string; app_id: string; open_id: string; profile: string } | null;

  beforeEach(() => {
    bot = { name: "Example bot", app_id: "cli_example", open_id: "ou_botexample", profile: "" };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/channel_configs/list") return Response.json({ status: "ok", result: { configs: [{
        channel_id: "channel-lark_bot", channel_type: "lark_bot", display_name: "Lark (bot token)",
        enabled: true, has_bot_token: true, created_at: "2026-10-18T00:00:00Z", updated_at: "2026-10-18T00:00:00Z",
        config: { app_id: "cli_example", domain: "feishu", allowed_open_ids: ["ou_example123"], allowlist_app_id: "cli_example", description: "" },
      }] } });
      if (url === "/api/v1/channels/status") return Response.json({ status: "ok", result: {
        bot, problem: bot ? null : "the platform rejected the app credentials: invalid secret", names: { ou_example123: "Allowed person" },
        rejected: [{ open_id: "ou_refused123", name: "Refused person", count: 1, last_at: "2026-10-18T00:00:00Z", chat_id: null }],
      } });
      if (url === "/api/v1/channels/people") return Response.json({ status: "ok", result: { people: [], complete: false } });
      if (url === "/api/v1/channel_configs/update") return Response.json({ status: "ok", result: {} });
      if (url === "/api/v1/gate_settings/get") return Response.json({ status: "ok", result: { targets: [], dashboard_target: null } });
      throw new Error(`Unexpected request: ${url}`);
    }));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("shows the bot app without a profile, masked secret, sender names and incomplete search warning", async () => {
    await act(async () => root.render(<ChannelsSection />));
    expect(container.textContent).toContain("Example bot (cli_example)");
    // A lark_bot channel has no lark-cli profile field and the empty bot profile is not rendered.
    expect(container.textContent).not.toContain("lark-cli's active profile");
    expect(container.textContent).not.toContain(", profile");
    expect([...container.querySelectorAll("label")].map((node) => node.textContent)).not.toContain("Profile");
    expect(container.textContent).toContain("Allowed person");
    expect(container.textContent).toContain("Refused person");
    const label = [...container.querySelectorAll("label")].find((node) => node.textContent === "App secret")!;
    const secret = document.getElementById(label.htmlFor) as HTMLInputElement;
    expect(secret.type).toBe("password");
    expect(secret.value).toBe("***");
    expect(container.querySelector('input[placeholder="cli_…"]')).not.toBeNull();
    expect(container.querySelector('input[placeholder="feishu"]')).not.toBeNull();
    const input = container.querySelector('input[placeholder="Name or email"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Example");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => {
      container.querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    expect(container.textContent).toContain("Nobody found");
    expect(container.textContent).toContain("Only part of the directory was searched: use the person's email.");
  });

  it("explains that My ID decides the operator's group session when the profile is on", async () => {
    await act(async () => root.render(<ChannelsSection />));
    const label = [...container.querySelectorAll("label")].find((node) => node.textContent === "My ID")!;
    const help = label.parentElement!.querySelector("p")!;
    expect(help.textContent).toContain("full-capability session");
    expect(help.textContent).toContain("restricted platform-tools session");
  });

  it("picks My ID among the allowlisted senders and saves it with the config", async () => {
    await act(async () => root.render(<ChannelsSection />));
    const label = [...container.querySelectorAll("label")].find((node) => node.textContent === "My ID")!;
    const select = document.getElementById(label.htmlFor) as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toEqual(["", "ou_example123"]);
    expect(select.value).toBe("");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(select, "ou_example123");
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const save = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Save")!;
    expect(save.disabled).toBe(false);
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    await act(async () => save.click());
    const update = calls.find(([url]) => String(url) === "/api/v1/channel_configs/update")!;
    expect(JSON.parse(String(update[1].body)).fields.config.operator_sender_id).toBe("ou_example123");
  });

  it.each([
    ["ou_abcdefgh", true], ["cli_abcdefgh", true], ["cli_short", false],
    ["cli_abc_defgh", false], ["cli_" + "a".repeat(65), false],
  ])("checks sender id %s against the API's user and app id format", async (sender, valid) => {
    await act(async () => root.render(<ChannelsSection />));
    const input = container.querySelector('input[aria-label^="Allowed sender 1"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, sender);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(input.getAttribute("aria-invalid")).toBe(String(!valid));
    const save = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Save")!;
    expect(save.disabled).toBe(!valid);
    expect(container.textContent).toContain("bot app IDs (cli_…)");
    expect(container.textContent).toContain("unless the chat is open to everyone");
  });

  it("explains when the platform rejects the app credentials", async () => {
    bot = null;
    await act(async () => root.render(<ChannelsSection />));
    expect(container.textContent).toContain("Bot: unknown, the platform rejected the app credentials");
  });

  it("saves reply_attribution and handoff_context_turns updates", async () => {
    await act(async () => root.render(<ChannelsSection />));
    const attrLabel = [...container.querySelectorAll("label")].find((node) => node.textContent === "Reply attribution")!;
    const attrSelect = document.getElementById(attrLabel.htmlFor) as HTMLSelectElement;
    const handoffLabel = [...container.querySelectorAll("label")].find(
      (node) => node.textContent === "Cross-Manager handoff turns",
    )!;
    const handoffSelect = document.getElementById(handoffLabel.htmlFor) as HTMLSelectElement;

    expect(attrSelect.value).toBe("prefix");
    expect(handoffSelect.value).toBe("0");

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(attrSelect, "hidden");
      attrSelect.dispatchEvent(new Event("change", { bubbles: true }));
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!.call(handoffSelect, "2");
      handoffSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const save = [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Save")!;
    expect(save.disabled).toBe(false);
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    await act(async () => save.click());
    const update = calls.find(([url]) => String(url) === "/api/v1/channel_configs/update")!;
    const fields = JSON.parse(String(update[1].body)).fields;
    expect(fields.reply_attribution).toBe("hidden");
    expect(fields.handoff_context_turns).toBe(2);
  });
});
