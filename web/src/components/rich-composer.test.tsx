// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatComposer } from "@/components/chat-composer";
import { computeComposerSuggestions } from "@/components/composer-autocomplete";
import { ComposerProfilePill } from "@/components/composer-profile-pill";
import { formatQuotedSelection } from "@/components/selection-quote-button";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await Promise.resolve(); });
}

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("UX-2 rich composer", () => {
  it("computes slash commands for prefixes while leaving exact commands unobstructed, and resolves @ mentions", () => {
    const partial = computeComposerSuggestions("/st", 3, "manager", []);
    expect(partial?.items.map((i) => i.label)).toEqual(["/status", "/stop"]);

    // Exact commands like /stop must not intercept Enter.
    expect(computeComposerSuggestions("/stop", 5, "manager", [])).toBeNull();
    expect(computeComposerSuggestions("/new", 4, "manager", [])).toBeNull();

    const mention = computeComposerSuggestions("检查 @Be", 6, "manager", [
      { id: "p1", label: "Beta", insertText: "@Beta", description: "/repo/beta" },
      { id: "p2", label: "Alpha", insertText: "@Alpha", description: "/repo/alpha" },
    ]);
    expect(mention?.items.map((i) => i.insertText)).toEqual(["@Beta"]);
  });

  it("formats multiline text selections as markdown quotes", () => {
    expect(formatQuotedSelection("第一行\n第二行")).toBe("> 第一行\n> 第二行\n\n");
  });

  it("renders ComposerProfilePill and switches session profile on click", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      calls.push({ url: String(url), body });
      const baseView = {
        session: { active: true, runtime: "claude_cli", profile_id: "p-sonnet" },
        selected: { profile_id: "p-sonnet", name: "Sonnet" },
        effective: {
          profile: { profile_id: "p-sonnet", name: "Sonnet", runtime: "claude_cli", provider: "anthropic", model: "claude-sonnet", effort: null },
          source: "session",
        },
        problem: null,
        follow_settings: { name: "Opus", effect: "new_session" },
        choices: [
          { number: 1, profile_id: "p-sonnet", name: "Sonnet", runtime: "claude_cli", provider: "anthropic", model: "claude-sonnet", effect: "current", problem: null },
          { number: 2, profile_id: "p-opus", name: "Opus", runtime: "claude_cli", provider: "anthropic", model: "claude-opus", effect: "resumes", problem: null },
        ],
      };
      if (String(url).includes("/manager_session/select_profile")) {
        return Response.json({
          status: "ok",
          result: {
            ...baseView,
            selected: { profile_id: "p-opus", name: "Opus" },
            effective: {
              profile: { profile_id: "p-opus", name: "Opus", runtime: "claude_cli", provider: "anthropic", model: "claude-opus", effort: null },
              source: "session",
            },
            effect: "resumes",
            text: "已切换",
          },
        });
      }
      return Response.json({ status: "ok", result: baseView });
    }));

    await act(async () => {
      root.render(<ComposerProfilePill managerId="manager" />);
    });
    await settle();

    const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="切换当前会话模型配置"]')!;
    expect(trigger.textContent).toContain("Sonnet");
    await act(async () => { trigger.click(); });
    const opusOpt = [...host.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((b) => b.textContent?.includes("Opus") && !b.textContent?.includes("跟随"))!;
    await act(async () => { opusOpt.click(); });
    await settle();

    expect(calls.some((c) => c.url.includes("/manager_session/select_profile") && c.body.profile_id === "p-opus")).toBe(true);
    expect(host.querySelector('button[aria-label="切换当前会话模型配置"]')?.textContent).toContain("Opus");
  });

  it("applies slash suggestion on Tab and sends text with plain signature when no attachments exist", async () => {
    const onSend = vi.fn();
    function Harness() {
      const [draft, setDraft] = useState("/st");
      const [staged, setStaged] = useState<string[]>([]);
      return (
        <ChatComposer
          draft={draft}
          onDraft={setDraft}
          staged={staged}
          onStaged={setStaged}
          history={[]}
          replying={false}
          canStop={false}
          autocompleteMode="manager"
          attachmentsEnabled
          onSend={onSend}
          onStop={vi.fn()}
        />
      );
    }

    await act(async () => { root.render(<Harness />); });
    const textarea = host.querySelector("textarea")!;
    expect(host.querySelector('[role="listbox"]')?.textContent).toContain("/status");

    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true }));
    });
    expect(textarea.value).toBe("/status");

    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    expect(onSend).toHaveBeenCalledWith("/status");
  });
});
