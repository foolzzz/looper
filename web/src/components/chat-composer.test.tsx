// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatComposer } from "@/components/chat-composer";
import { applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("ChatComposer", () => {
  let container: HTMLDivElement;
  let root: Root;
  let onSend: ReturnType<typeof vi.fn>;
  let onStop: ReturnType<typeof vi.fn>;
  let onSteer: ReturnType<typeof vi.fn>;
  let onSteerUnavailable: ReturnType<typeof vi.fn>;
  let seen: { draft: string; staged: string[] };
  let setOuterDraft: (d: string) => void;

  function mount(init: { draft?: string; staged?: string[]; history?: string[]; replying?: boolean; canStop?: boolean;
    stopRefusal?: string; canSteer?: boolean; withSteer?: boolean; notice?: string }) {
    function Harness() {
      const [draft, setDraft] = useState(init.draft ?? "");
      const [staged, setStaged] = useState(init.staged ?? []);
      seen = { draft, staged };
      setOuterDraft = setDraft;
      return (
        <ChatComposer
          draft={draft}
          onDraft={setDraft}
          staged={staged}
          onStaged={setStaged}
          history={init.history ?? []}
          replying={init.replying ?? false}
          canStop={init.canStop ?? false}
          stopRefusal={init.stopRefusal}
          canSteer={init.canSteer}
          onSteer={init.withSteer ? (onSteer as (t: string, r: { staged: string[]; draft: string }) => void) : undefined}
          onSteerUnavailable={init.withSteer ? (onSteerUnavailable as () => void) : undefined}
          notice={init.notice}
          onSend={onSend as (t: string) => void}
          onStop={onStop as () => void}
        />
      );
    }
    act(() => root.render(<Harness />));
  }

  const input = () => container.querySelector("textarea") as HTMLTextAreaElement;
  const key = (k: string, extra: Record<string, unknown> = {}) =>
    act(() => {
      input().dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true, ...extra }));
    });
  const button = (label: string) =>
    [...container.querySelectorAll("button")].find((b) => b.textContent === label || b.getAttribute("aria-label") === label) as HTMLButtonElement;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    onSend = vi.fn();
    onStop = vi.fn();
    onSteer = vi.fn();
    onSteerUnavailable = vi.fn();
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    window.localStorage.clear();
  });

  it("Enter while replying stages, clears the draft, shows the item; remove and Edit work", () => {
    mount({ draft: "hello", replying: true });
    key("Enter");
    expect(seen).toEqual({ draft: "", staged: ["hello"] });
    expect(container.textContent).toContain("Queued · sent when the reply ends");
    expect(container.textContent).toContain("hello");
    act(() => button("Remove queued message").click());
    expect(seen.staged).toEqual([]);
    expect(container.textContent).not.toContain("Queued ·");

    mount({ staged: ["a", "b"], draft: "c", replying: true });
    act(() => button("Edit").click());
    expect(seen).toEqual({ draft: "a\n\nb\n\nc", staged: [] });
  });

  it("ArrowUp pulls back staged, else walks history; Escape restores the draft", () => {
    mount({ staged: ["a"], history: ["old"], replying: true });
    key("ArrowUp");
    expect(seen).toEqual({ draft: "a", staged: [] });

    mount({ draft: "mine", history: ["one", "two"] });
    key("ArrowUp");
    expect(seen.draft).toBe("two");
    key("ArrowUp");
    expect(seen.draft).toBe("one");
    key("Escape");
    expect(seen.draft).toBe("mine");
  });

  it("a draft handed back from outside ends history browsing, so Escape keeps it", () => {
    mount({ draft: "mine", history: ["one", "two"] });
    key("ArrowUp");
    expect(seen.draft).toBe("two");
    act(() => setOuterDraft("failed text"));
    key("Escape");
    expect(seen.draft).toBe("failed text");
  });

  it("Escape and the Stop button stop; the Queue button stages", () => {
    mount({ replying: true, canStop: true });
    key("Escape");
    expect(onStop).toHaveBeenCalledTimes(1);
    act(() => button("Stop the reply (Esc)").click());
    expect(onStop).toHaveBeenCalledTimes(2);

    mount({ draft: "later", replying: true, canStop: true });
    act(() => button("Queue message").click());
    expect(seen).toEqual({ draft: "", staged: ["later"] });
  });

  it("a runtime that cannot interrupt shows Stop disabled with why, and Escape does nothing", () => {
    const why = "This runtime cannot interrupt a reply.";
    mount({ draft: "later", replying: true, canStop: false, stopRefusal: why });
    const stop = button(`Stop the reply: ${why}`);
    expect(stop.disabled).toBe(true);
    expect(stop.parentElement?.getAttribute("title")).toBe(why);
    act(() => stop.click());
    key("Escape");
    expect(onStop).not.toHaveBeenCalled();
    expect(seen).toEqual({ draft: "later", staged: [] });
    expect(input().placeholder).toBe("Replying… Enter queues");
  });

  it("a touch user can stop the reply with text in the box: Stop sits beside Queue", () => {
    mount({ draft: "later", replying: true, canStop: true });
    expect(button("Queue message")).toBeTruthy();
    act(() => button("Stop the reply (Esc)").click());
    expect(onStop).toHaveBeenCalledTimes(1);
    expect(seen).toEqual({ draft: "later", staged: [] });
  });

  it("a long queue scrolls inside the staging area instead of pushing the thread off the screen", () => {
    mount({ staged: Array.from({ length: 20 }, (_, i) => `queued ${i + 1}`), replying: true, canStop: true });
    const list = container.querySelector("ul") as HTMLElement;
    expect(list.className).toMatch(/max-h-/);
    expect(list.className).toContain("overflow-y-auto");
  });

  it("does nothing while an input method is composing", () => {
    mount({ draft: "x", history: ["h"], staged: [], replying: true, canStop: true });
    for (const k of ["Enter", "ArrowUp", "Escape"]) key(k, { isComposing: true });
    expect(seen).toEqual({ draft: "x", staged: [] });
    expect(onSend).not.toHaveBeenCalled();
    expect(onStop).not.toHaveBeenCalled();
  });

  it("idle Enter sends the trimmed draft", () => {
    mount({ draft: "  hi  " });
    key("Enter");
    expect(onSend).toHaveBeenCalledWith("hi");
  });

  it("shows steer hint and >=44px mouse button only when replying and canSteer, and joins staged + draft in order", () => {
    mount({ draft: "c", staged: ["a", "b"], replying: true, canStop: true, withSteer: true, canSteer: true });
    expect(input().placeholder).toMatch(/Enter queues · (Ctrl|⌘)\+Enter merges now, Esc stops/);
    const steerBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Merge now") as HTMLButtonElement;
    expect(steerBtn).toBeTruthy();
    expect(steerBtn.className).toContain("h-11");
    expect(steerBtn.className).toContain("min-w-11");
    expect(steerBtn.getAttribute("aria-label")).toMatch(/^Merge now \((Ctrl|⌘)\+Enter\)$/);
    expect(steerBtn.disabled).toBe(false);

    act(() => steerBtn.click());
    expect(onSteer).toHaveBeenCalledWith("a\n\nb\n\nc", { staged: ["a", "b"], draft: "c" });
    expect(seen).toEqual({ draft: "", staged: [] });
  });

  it("enables the mouse steer button when only staged items exist", () => {
    mount({ draft: "", staged: ["queued-only"], replying: true, withSteer: true, canSteer: true });
    const steerBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "Merge now") as HTMLButtonElement;
    expect(steerBtn.disabled).toBe(false);
    act(() => steerBtn.click());
    expect(onSteer).toHaveBeenCalledWith("queued-only", { staged: ["queued-only"], draft: "" });
  });

  it("hides steer hint and button when canSteer is false, and Ctrl/Cmd+Enter keeps draft and notifies", () => {
    mount({ draft: "keep me", staged: ["q"], replying: true, withSteer: true, canSteer: false });
    expect(input().placeholder).toBe("Replying… Enter queues");
    expect([...container.querySelectorAll("button")].find((b) => b.textContent === "Merge now")).toBeUndefined();

    const ev = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true });
    act(() => { input().dispatchEvent(ev); });
    expect(ev.defaultPrevented).toBe(true);
    expect(onSteer).not.toHaveBeenCalled();
    expect(onSteerUnavailable).toHaveBeenCalledTimes(1);
    expect(seen).toEqual({ draft: "keep me", staged: ["q"] });
  });

  it("shows ⌘+Enter on macOS and Ctrl+Enter elsewhere in placeholder and mouse button aria-label", () => {
    const spy = vi.spyOn(window.navigator, "platform", "get");
    try {
      spy.mockReturnValue("MacIntel");
      mount({ draft: "x", replying: true, canStop: true, withSteer: true, canSteer: true });
      expect(input().placeholder).toBe("Replying… Enter queues · ⌘+Enter merges now, Esc stops");
      expect(button("Merge now (⌘+Enter)")).toBeTruthy();

      spy.mockReturnValue("Win32");
      mount({ draft: "x", replying: true, canStop: false, withSteer: true, canSteer: true });
      expect(input().placeholder).toBe("Replying… Enter queues · Ctrl+Enter merges now");
      expect(button("Merge now (Ctrl+Enter)")).toBeTruthy();
    } finally {
      spy.mockRestore();
    }
  });

  it("idle Ctrl+Enter with steer entry sends normally; repeat and composition do nothing", () => {
    mount({ draft: "hello", replying: false, withSteer: true, canSteer: false });
    key("Enter", { ctrlKey: true, repeat: true });
    expect(onSend).not.toHaveBeenCalled();
    key("Enter", { ctrlKey: true, isComposing: true });
    expect(onSend).not.toHaveBeenCalled();
    key("Enter", { ctrlKey: true });
    expect(onSend).toHaveBeenCalledWith("hello");
  });

  it("mounts WorkAccountSwitcher pill only when sessionKey is supplied and pool accounts exist", async () => {
    mount({ draft: "" });
    expect(container.querySelector('button[aria-label="切换当前会话 OAuth 账号"]')).toBeNull();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === "/api/v1/provider_pool/list") {
          return new Response(
            JSON.stringify({
              status: "ok",
              result: {
                accounts: [
                  {
                    account_id: "acct_aaaaaaaaaaaa",
                    provider_id: "prov-agy-login",
                    runtime_type: "agy",
                    label: "Work Agy",
                    email_hint: "work@example.com",
                    auth_slot: "unified",
                    status: "active",
                    priority: 10,
                    last_used_at: null,
                    last_quota_polled_at: null,
                    last_error: "",
                    created_at: null,
                    cooldowns: [],
                    windows: [],
                  },
                ],
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (url === "/api/v1/provider_pool/get_session_account") {
          return new Response(
            JSON.stringify({ status: "ok", result: { session_key: "manager:main", account_id: null } }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({ status: "ok", result: {} }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    try {
      await act(async () => {
        root.render(
          <ChatComposer
            draft=""
            onDraft={() => {}}
            staged={[]}
            onStaged={() => {}}
            history={[]}
            replying={false}
            canStop={false}
            onSend={onSend as (t: string) => void}
            onStop={onStop as () => void}
            sessionKey="manager:main"
            providerId="prov-agy-login"
            runtimeType="agy"
          />,
        );
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(container.querySelector('button[aria-label="切换当前会话 OAuth 账号"]')).not.toBeNull();
    } finally {
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    }
  });

  it("localizes default copy via useWorkLocale and supports priority-front fallback when steer is unavailable", () => {
    function FallbackHarness({ initDraft = "", initStaged = [] as string[] }) {
      const [draft, setDraft] = useState(initDraft);
      const [staged, setStaged] = useState(initStaged);
      seen = { draft, staged };
      return (
        <ChatComposer
          draft={draft}
          onDraft={setDraft}
          staged={staged}
          onStaged={setStaged}
          history={[]}
          replying
          canStop={false}
          canSteer={false}
          steerFallback
          onSteer={onSteer as (t: string, r: { staged: string[]; draft: string }) => void}
          onSend={onSend as (t: string) => void}
          onStop={onStop as () => void}
        />
      );
    }

    // Explicit Chinese locale renders Chinese default copy and prioritizes to index 0 on Ctrl+Enter.
    act(() => { applyLocale("zh"); });
    act(() => root.render(<FallbackHarness initDraft="紧急补充" initStaged={["普通排队"]} />));
    expect(input().placeholder).toBe("正在回复… 按 Enter 加入队列");
    const zhFallbackBtn = container.querySelector<HTMLButtonElement>("[data-steer-fallback-button]")!;
    expect(zhFallbackBtn.textContent).toBe("优先插队");
    key("Enter", { ctrlKey: true });
    expect(seen).toEqual({ draft: "", staged: ["紧急补充", "普通排队"] });
    expect(container.textContent).toContain("当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送");

    // Explicit English locale renders English copy and prioritizes on inline button click.
    act(() => { applyLocale("en"); });
    act(() => root.render(<FallbackHarness key="en" initDraft="urgent note" initStaged={["queued later"]} />));
    expect(input().placeholder).toBe("Replying… Enter queues");
    const enFallbackBtn = container.querySelector<HTMLButtonElement>("[data-steer-fallback-button]")!;
    expect(enFallbackBtn.textContent).toBe("Prioritize next");
    act(() => enFallbackBtn.click());
    expect(seen).toEqual({ draft: "", staged: ["urgent note", "queued later"] });
    expect(container.textContent).toContain("Runtime does not support live mid-turn steer; prioritized next in queue");
  });

  it("recalls a single queued message back into the composer without losing remaining queue items or current draft", () => {
    mount({
      draft: "current draft",
      staged: ["first queued", "second queued", "third queued"],
      replying: true,
    });

    const recallSecond = container.querySelector<HTMLButtonElement>('[data-recall-queued-item="1"]')!;
    expect(recallSecond).toBeTruthy();
    expect(recallSecond.getAttribute("aria-label")).toBe("Recall queued message to edit");

    act(() => { recallSecond.click(); });

    expect(seen).toEqual({
      draft: "second queued\n\ncurrent draft",
      staged: ["first queued", "third queued"],
    });
    expect(document.activeElement).toBe(input());

    // With empty draft and Chinese locale, recalling an item loads it cleanly without extra blank lines.
    act(() => { applyLocale("zh"); });
    mount({
      draft: "",
      staged: ["第一条", "第二条"],
      replying: true,
    });
    const recallFirstZh = container.querySelector<HTMLButtonElement>('[data-recall-queued-item="0"]')!;
    expect(recallFirstZh.getAttribute("aria-label")).toBe("撤回此条到输入框编辑");
    act(() => { recallFirstZh.click(); });
    expect(seen).toEqual({
      draft: "第一条",
      staged: ["第二条"],
    });
  });
});
