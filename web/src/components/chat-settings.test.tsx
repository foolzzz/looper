// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatSettingsSection } from "@/components/chat-settings";
import { LOCALE_STORAGE_KEY, applyLocale } from "@/lib/i18n";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SUMMARY = {
  window_hours: 24, total: 6, by_state: { delivered: 3, fallback: 2, skipped: 1 },
  by_reason: { turn_timeout: 1, queue_deadline: 1, group_chat: 1 }, turn_cost_usd: 0.0412, pending: 0,
  oldest_pending_seconds: null, failing: false,
};

const ROUTING_NOTICE = "Direct chats with these bots stay in the main session until you set \"My ID\" in Settings → Channels";
const LEDGER_NOTICE = "In direct chats with these bots, your decisions are recorded as relayed until you set \"My ID\" in Settings → Channels";
const RESTRICTED_WARNING = {
  reason: "restricted_sessions_unsupported",
  message: "Restricted sessions can occur now, but this runtime does not declare the platform-tools launch mode.",
  fixes: ["Set the bot's operator id in Settings → Channels (My ID).",
          "Choose an Agent Profile whose runtime declares the platform-tools launch mode."],
};

describe("Chat settings", () => {
  let container: HTMLDivElement;
  let root: Root;
  let persona: { name: string; address: string; tone: string; notes: string };
  let personaPuts: unknown[];
  let refusePersona: string | null;
  let stored: Record<string, unknown>;
  let routing: Record<string, unknown>;
  let routingPuts: unknown[];
  let routingWarning: Record<string, unknown> | null;
  let context: Record<string, unknown>;
  let missing: { channel_id: string; channel_type: string; name: string }[];
  let summary: Record<string, unknown> | null;
  let puts: unknown[];
  let outbound: boolean;
  let outboundError: boolean;
  let midTurnInput: boolean;
  let midTurnOnDemand: boolean;
  let midTurnError: boolean;
  let midTurnInputUpdateError: boolean;
  let midTurnSteerUpdateError: boolean;
  let midTurnPuts: { operation: string; body: Record<string, unknown> }[];
  let metrics = false;
  let metricsError = false;
  let metricsPuts: unknown[];

  beforeEach(() => {
    stored = {
      stop_enabled: false, completion_turns: "dm_only", completion_turns_is_default: true, ledger_enabled: false,
    };
    routing = { session_routing_enabled: false, max_resident: 2 };
    routingPuts = [];
    routingWarning = null;
    context = { turn_context_enabled: false, timezone: null, server_timezone: "America/Los_Angeles",
      reply_language: "zh-CN", missing_operator_ids: [] };
    missing = [];
    summary = SUMMARY;
    puts = [];
    outbound = false;
    outboundError = false;
    midTurnInput = false;
    midTurnOnDemand = false;
    midTurnError = false;
    midTurnInputUpdateError = false;
    midTurnSteerUpdateError = false;
    midTurnPuts = [];
    metrics = false;
    metricsError = false;
    metricsPuts = [];
    persona = { name: "", address: "", tone: "", notes: "" };
    personaPuts = [];
    refusePersona = null;
    vi.stubGlobal("confirm", vi.fn(() => true));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path.startsWith("/api/v1/outbound_gateway/")) {
        if (outboundError) return Response.json({ status: "error", error: { code: "unavailable", message: "gateway unavailable" } }, { status: 503 });
        if (path.endsWith("/update")) {
          const body = JSON.parse(String(init?.body));
          puts.push({ operation: "outbound_gateway.update", ...body });
          outbound = body.outbound_enabled;
        }
        return Response.json({ status: "ok", result: { outbound_enabled: outbound, send_qps: 5, write_qps: 15, edit_interval_seconds: 1, max_in_flight: 4 } });
      }
      if (path.startsWith("/api/v1/mid_turn_input/")) {
        if (midTurnError) return Response.json({ status: "error", error: { code: "unavailable", message: "mid-turn unavailable" } }, { status: 503 });
        if (path.endsWith("/update")) {
          const body = JSON.parse(String(init?.body));
          midTurnPuts.push({ operation: "mid_turn_input.update", body });
          if (midTurnInputUpdateError) {
            return Response.json({ status: "error", error: { code: "unavailable", message: "input save failed" } }, { status: 503 });
          }
          midTurnInput = Boolean(body.enabled);
        }
        return Response.json({ status: "ok", result: { enabled: midTurnInput } });
      }
      if (path.startsWith("/api/v1/mid_turn_steer/")) {
        if (midTurnError) return Response.json({ status: "error", error: { code: "unavailable", message: "mid-turn unavailable" } }, { status: 503 });
        if (path.endsWith("/update")) {
          const body = JSON.parse(String(init?.body));
          midTurnPuts.push({ operation: "mid_turn_steer.update", body });
          if (midTurnSteerUpdateError) {
            return Response.json({ status: "error", error: { code: "unavailable", message: "steer save failed" } }, { status: 503 });
          }
          midTurnOnDemand = Boolean(body.on_demand);
        }
        return Response.json({ status: "ok", result: { on_demand: midTurnOnDemand } });
      }
      if (path.startsWith("/api/v1/manager_metrics_settings/")) {
        if (path.endsWith("/update")) {
          metricsPuts.push(JSON.parse(String(init?.body)));
          if (metricsError) return Response.json({ status: "error", error: { code: "unavailable", message: "Save failed" } }, { status: 503 });
          metrics = JSON.parse(String(init?.body)).enabled;
        }
        return Response.json({ status: "ok", result: { enabled: metrics } });
      }
      if (path === "/api/v1/manager_events/summary") {
        if (summary === null) {
          return Response.json({ status: "error", error: { code: "forbidden", message: "operator only" } },
                               { status: 403 });
        }
        return Response.json({ status: "ok", result: summary });
      }
      if (path === "/api/v1/manager_persona/get") {
        return Response.json({ status: "ok", result: persona });
      }
      if (path === "/api/v1/manager_persona/update") {
        const body = JSON.parse(String(init?.body));
        personaPuts.push(body);
        if (refusePersona) {
          return Response.json({ status: "error", error: { code: "invalid", message: refusePersona } },
                               { status: 400 });
        }
        persona = { ...persona, ...body };
        return Response.json({ status: "ok", result: persona });
      }
      if (path.startsWith("/api/v1/turn_context_settings/")) {
        if (path.endsWith("/update")) {
          const body = JSON.parse(String(init?.body));
          expect(Object.keys(body).every((key) => ["turn_context_enabled", "timezone", "reply_language"].includes(key))).toBe(true);
          puts.push(body);
          context = { ...context, ...body };
        }
        return Response.json({ status: "ok", result: context });
      }
      if (path.startsWith("/api/v1/session_routing/")) {
        let body: { session_routing_enabled?: boolean; max_resident?: number | null } = {};
        if (path.endsWith("/update")) {
          body = JSON.parse(String(init?.body));
          expect(Object.keys(body).every((key) => ["session_routing_enabled", "max_resident"].includes(key))).toBe(true);
          routingPuts.push(body);
          routing = { ...routing, ...body,
            max_resident: body.max_resident === undefined ? routing.max_resident : body.max_resident ?? 2 };
        }
        return Response.json({ status: "ok", result: { ...routing,
          ...(body.session_routing_enabled === true ? { missing_operator_ids: missing } : {}),
          ...(body.session_routing_enabled === true && routingWarning ? { warnings: [routingWarning] } : {}) } });
      }
      if (!["/api/v1/chat_settings/get", "/api/v1/chat_settings/update"].includes(path)) {
        throw new Error(`Unexpected request: ${input}`);
      }
      type Body = { ledger_enabled?: boolean };
      let body: Body = {};
      if (path === "/api/v1/chat_settings/update") {
        body = JSON.parse(String(init?.body));
        expect(Object.keys(body!).every((key) => ["stop_enabled", "completion_turns", "research_order", "ledger_enabled"].includes(key))).toBe(true);
        puts.push(body);
        stored = { ...stored, ...body };
        if ("completion_turns" in body) {  // the server: null clears the stored value and restores the default
          const cleared = body.completion_turns === null;
          stored = { ...stored, completion_turns: cleared ? "dm_only" : body.completion_turns, completion_turns_is_default: cleared };
        }
      }
      const lists = body.ledger_enabled === true;
      const result = { ...stored, ...(lists ? { missing_operator_ids: missing } : {}) };
      return Response.json({ status: "ok", result });
    }));
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("saves metrics through its own operator setting and preserves it across chat writes", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[id$='-metrics']") as HTMLInputElement;
    expect(box).not.toBeNull();
    expect(box.checked).toBe(false);
    await act(async () => box.click());
    expect(metricsPuts).toEqual([{ enabled: true }]);
    expect(puts).toEqual([]);
    await act(async () => (container.querySelector("input[id$='-stop']") as HTMLInputElement).click());
    expect(puts).toEqual([{ stop_enabled: true }]);
    expect(box.checked).toBe(true);
    await act(async () => (container.querySelector("input[aria-label='Per-turn context']") as HTMLInputElement).click());
    expect(puts).toEqual([{ stop_enabled: true }, { turn_context_enabled: true }]);
    expect(box.checked).toBe(true);
    expect(metricsPuts).toEqual([{ enabled: true }]);
  });

  it("names the metrics switch the way the dashboard's off line points to it", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[id$='-metrics']") as HTMLInputElement;
    expect(box.closest("label")!.textContent).toBe("Record Bot experience metrics");
    await act(async () => { applyLocale("zh"); });
    expect(box.closest("label")!.textContent).toBe("记录 Bot 体验指标");
  });

  it("keeps the metrics value when a change is cancelled or fails", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[id$='-metrics']") as HTMLInputElement;
    expect(box).not.toBeNull();
    vi.mocked(confirm).mockReturnValue(false);
    await act(async () => box.click());
    expect(metricsPuts).toEqual([]);
    expect(box.checked).toBe(false);
    vi.mocked(confirm).mockReturnValue(true);
    metricsError = true;
    await act(async () => box.click());
    expect(box.checked).toBe(false);
    expect(container.querySelector("[role=alert]")?.textContent).toContain("Save failed");
  });

  it("shows Stop with its default-on note, and toggles it", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[type=checkbox]") as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(container.textContent).toContain("On by default");
    await act(async () => box.click());
    expect(puts).toEqual([{ stop_enabled: true }]);
    expect((container.querySelector("input[type=checkbox]") as HTMLInputElement).checked).toBe(true);
  });

  it("enables outbound retries without changing the other chat settings", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[id$=-outbound]") as HTMLInputElement;
    expect(box.checked).toBe(false);
    expect(container.textContent).toContain("Unified outbound rate limiting and retries (Lark, Telegram)");
    await act(async () => box.click());
    expect(puts).toEqual([{ operation: "outbound_gateway.update", outbound_enabled: true }]);
    expect(stored).not.toHaveProperty("outbound_enabled");
    expect(box.checked).toBe(true);
  });

  it("keeps chat settings usable when the outbound gateway is unavailable", async () => {
    outboundError = true;
    await act(async () => root.render(<ChatSettingsSection />));
    expect(container.textContent).toContain("gateway unavailable");
    expect(container.querySelector("input[id$=-outbound]")).toBeNull();
    const box = container.querySelector("input[id$=-stop]") as HTMLInputElement;
    await act(async () => box.click());
    expect(puts).toEqual([{ stop_enabled: true }]);
  });

  it("retains the outbound value after an update fails", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    outboundError = true;
    const box = container.querySelector("input[id$=-outbound]") as HTMLInputElement;
    await act(async () => box.click());
    expect(box.checked).toBe(false);
    expect(container.textContent).toContain("gateway unavailable");
    expect(puts).toEqual([]);
  });

  it("keeps gateway, metrics and turn-context settings independent across writes", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const gateway = container.querySelector("input[id$=-outbound]") as HTMLInputElement;
    const metricsBox = container.querySelector("input[id$=-metrics]") as HTMLInputElement;
    const contextBox = container.querySelector("input[aria-label='Per-turn context']") as HTMLInputElement;
    await act(async () => metricsBox.click());
    await act(async () => contextBox.click());
    await act(async () => gateway.click());
    const language = container.querySelector("select[aria-label='Reply language']") as HTMLSelectElement;
    await act(async () => {
      language.value = "en";
      language.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => (container.querySelector("input[id$=-stop]") as HTMLInputElement).click());
    expect(gateway.checked).toBe(true);
    expect(metricsBox.checked).toBe(true);
    expect(contextBox.checked).toBe(true);
    expect(language.value).toBe("en");
    expect(metricsPuts).toEqual([{ enabled: true }]);
    expect(puts).toEqual([{ turn_context_enabled: true },
      { operation: "outbound_gateway.update", outbound_enabled: true },
      { reply_language: "en" }, { stop_enabled: true }]);
    expect(stored).toEqual({ stop_enabled: true, completion_turns: "dm_only", completion_turns_is_default: true, ledger_enabled: false });
    expect(context).not.toHaveProperty("outbound_enabled");
    expect(context).not.toHaveProperty("enabled");
  });

  it("retries gateway reads alone and preserves the other settings and an unsaved time zone", async () => {
    outboundError = true;
    await act(async () => root.render(<ChatSettingsSection />));
    const metricsBox = container.querySelector("input[id$=-metrics]") as HTMLInputElement;
    const contextBox = container.querySelector("input[aria-label='Per-turn context']") as HTMLInputElement;
    await act(async () => metricsBox.click());
    await act(async () => contextBox.click());
    const zone = container.querySelector("input[aria-label='Time zone']") as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(zone, "Asia/Shanghai");
      zone.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const before = vi.mocked(fetch).mock.calls.length;
    outboundError = false;
    const retry = [...container.querySelectorAll("button")].find((button) => button.textContent === "Retry outbound settings")!;
    await act(async () => retry.click());
    expect(vi.mocked(fetch).mock.calls.slice(before).map(([url]) => String(url)))
      .toEqual(["/api/v1/outbound_gateway/get"]);
    expect(metricsBox.checked).toBe(true);
    expect(contextBox.checked).toBe(true);
    expect(zone.value).toBe("Asia/Shanghai");
    expect(container.textContent).not.toContain("gateway unavailable");
    expect((container.querySelector("input[id$=-outbound]") as HTMLInputElement).checked).toBe(false);
  });

  it("shows the completion setting as default, explicit dm_only or off, and saves each as its own payload", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const select = () => container.querySelector("select") as HTMLSelectElement;
    const choose = async (value: string) => act(async () => {
      select().value = value;
      select().dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(select().value).toBe("default");  // unset: the default, not an explicit dm_only
    expect(select().textContent).toContain("Default (direct chats and the console; scheduled runs excluded)");
    expect(select().textContent).toContain("Direct chats, the console and scheduled runs");
    expect(container.textContent).not.toContain("Off by default");
    expect(container.textContent).toContain("3 told by the Manager");
    expect(container.textContent).toContain("2 sent as the notice after a turn (it took over 2 minutes 1, waited 15 minutes 1)");
    expect(container.textContent).toContain("1 notice without a turn");
    expect(container.textContent).toContain("$0.04 on turns");
    expect(container.textContent).not.toContain("fell back");
    await choose("dm_only");  // an explicit dm_only can be stored from the default
    expect(puts).toEqual([{ completion_turns: "dm_only" }]);
    expect(select().value).toBe("dm_only");
    await choose("off");
    expect(puts.at(-1)).toEqual({ completion_turns: "off" });
    expect(select().value).toBe("off");
    await choose("default");  // choosing the default clears the stored value
    expect(puts.at(-1)).toEqual({ completion_turns: null });
    expect(select().value).toBe("default");
    expect(puts).toHaveLength(3);
  });

  it("says the ledger, metrics and turn context ship on", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const text = container.textContent ?? "";
    expect(text).toContain("On by default when unset. Turning it off stops recording new entries");
    expect(text).toContain("On by default when unset. Records ack latency");
    expect(text).toContain("On by default. Attaches local time, speaker, and reply language");
    await act(async () => { applyLocale("zh"); });
    const zhText = container.textContent ?? "";
    expect(zhText).toContain("默认打开。没有存过这一项时是开的；关掉后不再登记新的，已经记下的还在。显式关掉的安装升级后仍是关。");
    expect(zhText).toContain("默认打开。没有存过这一项时是开的。每轮记下回执");
    expect(zhText).toContain("默认打开。每条用户消息带上本地时间、说话人和回复语言。关掉后模型看不到这段，但代码仍按说话人拒绝非操作者的高风险确认。显式关掉的安装升级后仍是关。");
    expect(zhText).not.toContain("每轮上下文功能接入后");
    expect(zhText).not.toContain("默认关闭。打开后开始登记");
  });

  it("enables turn context alone and lists bots that cannot identify the operator", async () => {
    context.missing_operator_ids = [{ channel_id: "channel-example", name: "Example bot", channel_type: "lark" }];
    await act(async () => root.render(<ChatSettingsSection />));
    const box = container.querySelector("input[aria-label='Per-turn context']") as HTMLInputElement;
    expect(box.checked).toBe(false);
    await act(async () => box.click());
    expect(puts).toEqual([{ turn_context_enabled: true }]);
    expect(container.textContent).toContain("Example bot");
    expect(container.textContent).toContain("actions requiring operator approval will be rejected");
    const ledger = container.querySelector("input[aria-describedby$='-ledger-help']") as HTMLInputElement;
    await act(async () => ledger.click());
    expect(box.checked).toBe(true);
    const language = container.querySelector("select[aria-label='Reply language']") as HTMLSelectElement;
    await act(async () => {
      language.value = "en";
      language.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(puts).toEqual([{ turn_context_enabled: true }, { ledger_enabled: true }, { reply_language: "en" }]);
    expect(box.checked).toBe(true);
    expect(ledger.checked).toBe(true);
    expect(container.textContent).toContain("Example bot");
  });

  it("saves the time zone, clears it to the server default, and saves the reply language alone", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const zone = container.querySelector("input[aria-label='Time zone']") as HTMLInputElement;
    expect(zone.placeholder).toBe("America/Los_Angeles");
    const setInput = (value: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(zone, value);
      zone.dispatchEvent(new Event("input", { bubbles: true }));
    };
    await act(async () => setInput("Asia/Shanghai"));
    await act(async () => (container.querySelector("button[type=submit]") as HTMLButtonElement).click());
    expect(puts).toEqual([{ timezone: "Asia/Shanghai" }]);
    await act(async () => setInput(""));
    await act(async () => (container.querySelector("button[type=submit]") as HTMLButtonElement).click());
    expect(puts.at(-1)).toEqual({ timezone: null });
    const language = container.querySelector("select[aria-label='Reply language']") as HTMLSelectElement;
    await act(async () => {
      language.value = "en";
      language.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(puts.at(-1)).toEqual({ reply_language: "en" });
  });

  it("warns when the last turns all fell back, and says when the counts cannot be read", async () => {
    summary = { ...SUMMARY, failing: true };
    await act(async () => root.render(<ChatSettingsSection />));
    expect(container.textContent).toContain("The last 5 turns all fell back to the notice");
    act(() => root.unmount());
    summary = null;
    root = createRoot(container);
    await act(async () => root.render(<ChatSettingsSection />));
    expect(container.textContent).toContain("Task-end counts are unavailable");
    expect((container.querySelector("select") as HTMLSelectElement).value).toBe("default");
  });

  it("turns the ledger on and names the bots that have no operator id", async () => {
    missing = [{ channel_id: "channel-lark", channel_type: "lark", name: "Example Lark" }];
    await act(async () => root.render(<ChatSettingsSection />));
    const ledger = container.querySelector("input[aria-describedby$='-ledger-help']") as HTMLInputElement;
    expect(ledger.checked).toBe(false);
    await act(async () => ledger.click());
    expect(puts).toEqual([{ ledger_enabled: true }]);
    const notice = container.querySelector("[role=status]") as HTMLElement;
    expect(notice.textContent).toContain(LEDGER_NOTICE);
    expect(notice.querySelector("a")?.getAttribute("href")).toBe("#settings/channels");
    expect(notice.querySelector("li")?.textContent).toBe("Example Lark");
    expect(notice.textContent).not.toContain("channel-lark");
  });

  it("saves turn context independently while keeping the ledger enabled", async () => {
    stored.ledger_enabled = true;
    await act(async () => root.render(<ChatSettingsSection />));
    const context = container.querySelector("input[aria-label='Per-turn context']") as HTMLInputElement;
    await act(async () => context.click());
    expect(puts).toEqual([{ turn_context_enabled: true }]);
    expect((container.querySelector("input[aria-describedby$='-ledger-help']") as HTMLInputElement).checked).toBe(true);
    expect(context.checked).toBe(true);
  });

  it("lists a bot by its channel id when the display name is empty", async () => {
    missing = [{ channel_id: "channel-lark", channel_type: "lark", name: "" }];
    await act(async () => root.render(<ChatSettingsSection />));
    const ledger = container.querySelector("input[aria-describedby$='-ledger-help']") as HTMLInputElement;
    await act(async () => ledger.click());
    const item = container.querySelector("[role=status] li");
    expect(item?.textContent).toBe("channel-lark");
  });

  it("shows no notice when turning the ledger on lists no bots", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const ledger = container.querySelector("input[aria-describedby$='-ledger-help']") as HTMLInputElement;
    await act(async () => ledger.click());
    expect(puts).toEqual([{ ledger_enabled: true }]);
    expect(container.querySelector("[role=status]")).toBeNull();
    expect(container.textContent).not.toContain(LEDGER_NOTICE);
  });

  it("counts a persona as it is typed, saves it, and shows a refusal", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const name = container.querySelector('input[placeholder="Manager"]') as HTMLInputElement;
    expect(container.textContent).toContain("Manager persona");
    expect(container.textContent).toContain("Total 0/600");
    expect(container.textContent).toContain("Set the default Manager's name, how it addresses you, tone, and notes.");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(name, "管家");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(container.textContent).toContain("2/20");
    expect(container.textContent).toContain("Total 2/600");
    const save = [...container.querySelectorAll("button")].find((button) =>
      button.type === "button" && button.textContent === "Save")!;
    await act(async () => save.click());
    expect(personaPuts).toEqual([{ name: "管家", address: "", tone: "", notes: "" }]);

    refusePersona = "manager.persona is 601 characters; the limit is 600";
    await act(async () => save.click());
    expect(container.textContent).toContain("manager.persona is 601 characters; the limit is 600");
    expect((container.querySelector('input[placeholder="Manager"]') as HTMLInputElement).value).toBe("管家");
  });

  it("turns session routing on, names the bots whose direct chats stay in the main session", async () => {
    missing = [{ channel_id: "channel-lark", channel_type: "lark", name: "Example Lark" }];
    await act(async () => root.render(<ChatSettingsSection />));
    expect(container.querySelector("input[type=number]")).toBeNull();
    const routing = container.querySelectorAll("input[type=checkbox]")[2] as HTMLInputElement;
    expect(routing.checked).toBe(false);
    await act(async () => routing.click());
    expect(routingPuts).toEqual([{ session_routing_enabled: true }]);
    expect(puts).toEqual([]);
    await act(async () => (container.querySelector("input[id$='-stop']") as HTMLInputElement).click());
    expect(routing.checked).toBe(true);
    const notice = container.querySelector("[role=status]") as HTMLElement;
    expect(notice.textContent).toContain(ROUTING_NOTICE);
    expect(notice.querySelector("a")?.getAttribute("href")).toBe("#settings/channels");
    expect(notice.querySelector("li")?.textContent).toBe("Example Lark");
    expect(container.querySelector("input[type=number]")).not.toBeNull();
  });

  it("shows the restricted-session warning when routing turns on, and clears it when routing turns off", async () => {
    routingWarning = RESTRICTED_WARNING;
    await act(async () => root.render(<ChatSettingsSection />));
    const routingBox = container.querySelectorAll("input[type=checkbox]")[2] as HTMLInputElement;
    expect(routingBox.checked).toBe(false);
    expect(container.querySelector("[data-setting-warnings]")).toBeNull();
    await act(async () => routingBox.click());
    expect(routingPuts).toEqual([{ session_routing_enabled: true }]);
    const warning = container.querySelector("[data-setting-warnings]") as HTMLElement;
    expect(warning).not.toBeNull();
    expect(warning.textContent).toContain("运行时不支持受限会话（仅平台工具）");
    expect(warning.textContent).toContain(RESTRICTED_WARNING.message);
    expect(warning.querySelectorAll("li")).toHaveLength(2);
    // Turning routing off clears the client-side warning even though the switch value was stored.
    await act(async () => routingBox.click());
    expect(routingPuts.at(-1)).toEqual({ session_routing_enabled: false });
    expect(container.querySelector("[data-setting-warnings]")).toBeNull();
  });

  it("sends max_resident as an integer, rejects out-of-range values and restores the default with null", async () => {
    routing.session_routing_enabled = true;
    await act(async () => root.render(<ChatSettingsSection />));
    const input = container.querySelector("input[type=number]") as HTMLInputElement;
    expect(input.value).toBe("2");
    const type = async (value: string) => {
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
        setter.call(input, value);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    };
    const button = (label: string) =>
      [...container.querySelectorAll("button")].find((b) => b.textContent === label) as HTMLButtonElement;
    for (const bad of ["0", "17", "1.5", ""]) {
      await type(bad);
      await act(async () => button("Save").click());
      expect(container.querySelector("[role=alert]")?.textContent).toContain("1 to 16");
    }
    expect(puts).toEqual([]);
    await type("5");
    await act(async () => button("Save").click());
    expect(routingPuts).toEqual([{ max_resident: 5 }]);
    expect(input.value).toBe("5");
    await act(async () => button("Restore default").click());
    expect(routingPuts).toEqual([{ max_resident: 5 }, { max_resident: null }]);
    expect(input.value).toBe("2");
  });

  it("reads and updates mid-turn input mode across off, on_demand and all via dedicated v1 ops", async () => {
    await act(async () => root.render(<ChatSettingsSection />));
    const select = () => container.querySelector("select[aria-label='Mid-turn input']") as HTMLSelectElement;
    const choose = async (value: string) => act(async () => {
      select().value = value;
      select().dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(select().value).toBe("off");
    await choose("on_demand");
    expect(midTurnPuts).toEqual([{ operation: "mid_turn_steer.update", body: { on_demand: true } }]);
    expect(select().value).toBe("on_demand");
    await choose("all");
    expect(midTurnPuts.slice(1)).toEqual([
      { operation: "mid_turn_input.update", body: { enabled: true } },
      { operation: "mid_turn_steer.update", body: { on_demand: false } },
    ]);
    expect(select().value).toBe("all");
    await choose("on_demand");
    expect(midTurnPuts.slice(3)).toEqual([
      { operation: "mid_turn_steer.update", body: { on_demand: true } },
      { operation: "mid_turn_input.update", body: { enabled: false } },
    ]);
    expect(select().value).toBe("on_demand");
    await choose("off");
    expect(midTurnPuts.slice(5)).toEqual([{ operation: "mid_turn_steer.update", body: { on_demand: false } }]);
    expect(select().value).toBe("off");
    expect(puts).toEqual([]);
  });

  it("keeps chat settings usable when mid-turn settings fail to load and retries them alone", async () => {
    midTurnError = true;
    await act(async () => root.render(<ChatSettingsSection />));
    expect(container.querySelector("select[aria-label='Mid-turn input']")).toBeNull();
    expect(container.textContent).toContain("mid-turn unavailable");
    const before = vi.mocked(fetch).mock.calls.length;
    midTurnError = false;
    const retry = [...container.querySelectorAll("button")].find((b) => b.textContent === "Retry mid-turn settings")!;
    await act(async () => retry.click());
    expect(vi.mocked(fetch).mock.calls.slice(before).map(([url]) => String(url)).sort())
      .toEqual(["/api/v1/mid_turn_input/get", "/api/v1/mid_turn_steer/get"]);
    expect((container.querySelector("select[aria-label='Mid-turn input']") as HTMLSelectElement).value).toBe("off");
  });

  it("preserves persisted mid-turn state and reports an error on partial mode-switch failure", async () => {
    midTurnInput = true;
    await act(async () => root.render(<ChatSettingsSection />));
    const select = () => container.querySelector("select[aria-label='Mid-turn input']") as HTMLSelectElement;
    expect(select().value).toBe("all");
    midTurnInputUpdateError = true;
    await act(async () => {
      select().value = "on_demand";
      select().dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(midTurnOnDemand).toBe(true);
    expect(midTurnInput).toBe(true);
    expect(select().value).toBe("all");
    expect(container.querySelector("[role=alert]")?.textContent).toContain("input save failed");
  });

  it("renders all sections consistently in zh and switches live between zh and en", async () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
    await act(async () => root.render(<ChatSettingsSection />));
    const zh = container.textContent ?? "";
    expect(zh).toContain("允许停止回复");
    expect(zh).toContain("任务结束时的通知方式");
    expect(zh).toContain("最近 24 小时：");
    expect(zh).toContain("账本：登记等你确认的事、决定和谁在做什么");
    expect(zh).toContain("分会话：群和其他人的私聊各用一个会话");
    expect(zh).toContain("记录 Bot 体验指标");
    expect(zh).toContain("每轮上下文");
    expect(zh).toContain("时区");
    expect(zh).toContain("回复语言");
    expect(zh).toContain("出站统一限流和重试（飞书、Telegram）");
    expect(zh).toContain("回复中途输入");
    expect(zh).toContain("管家人格");
    expect(zh).toContain("合计 0/600");

    await act(async () => { applyLocale("en"); });
    const en = container.textContent ?? "";
    expect(en).toContain("Allow stopping a reply");
    expect(en).toContain("When a task ends");
    expect(en).toContain("Last 24 hours:");
    expect(en).toContain("Mid-turn input");
    expect(en).toContain("Manager persona");
    expect(en).toContain("Total 0/600");
  });
});
