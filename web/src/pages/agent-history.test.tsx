// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentHistoryPage, HISTORY_ROLES, RunCard, historyHref, parseHistoryRoute, sourceName } from "@/pages/agent-history";
import { LOCALE_STORAGE_KEY, applyLocale } from "@/lib/i18n";
import { exportLlmRequests, runProfile, type LlmRecord, type LlmRecordSummary, type LlmRequest } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function render(mode?: "append" | "replace", metadata: object = {}, extra: object = {}) {
  const record = {
    id: 1, agent_id: "worker", status: "completed", created_at: "2026-10-18T10:00:00Z", duration_ms: 10,
    input_text: null, output_text: null,
    metadata: { presentation: { system_prompt: { text: "Looper prompt", mode: mode ?? null, sha256: null } }, ...metadata }, ...extra,
  } as LlmRecord;
  return renderToStaticMarkup(<RunCard initial={record} defaultOpen />);
}

describe("run system prompt mode", () => {
  it.each([{}, { input_tokens: 100, cache_read_tokens: 0, cache_creation_tokens: 0 }])(
    "hides cache hits while the run is still running", (usage) => {
      const html = render(undefined, {}, { status: "running", ...usage });
      expect(html).toContain("Waiting for the first event");
      expect(html).not.toContain("cache hit");
      expect(html).not.toContain("this runtime does not report cache usage");
    });

  it.each([
    [100, 80, 20, "40%"], [100, 0, 0, "0%"], [0, 0, 0, "–"], [100, null, 20, "–"],
    [100, null, null, "–"], [100, undefined, undefined, "–"],
  ])("shows run cache hits from recorded prompt tokens", (input_tokens, cache_read_tokens, cache_creation_tokens, hit) => {
    const html = render(undefined, {}, { input_tokens, cache_read_tokens, cache_creation_tokens });
    expect(html).toContain(`cache hit ${hit}`);
    expect(html).toContain(hit === "–" && input_tokens !== 0
      ? "this runtime does not report cache usage" : "cache_read / (input + cache_read + cache_write)");
  });

  it("shows a replaced default badge with an explanation for replace runs", () => {
    const html = render("replace");
    expect(html).toContain("replaced default");
    expect(html).toContain('title="Looper replaced the runtime&#x27;s default system prompt for this run"');
    expect(html).not.toContain("appended by Looper");
  });

  it.each(["append", undefined] as const)("shows only the evidenced mode for %s runs", (mode) => {
    const html = render(mode);
    expect(html).toContain(mode ? "appended by Looper" : "mode unknown");
    expect(html).toContain("hash unknown");
    expect(html).not.toContain("replaced default");
  });
  it("warns when the recorded TTADK sign-in check was inconclusive", () => {
    const html = render(undefined, { ttadk_check: "timed out or failed; the run started anyway" });
    const host = document.createElement("div");
    host.innerHTML = html;
    const warning = [...host.querySelectorAll("p")].find((item) => item.textContent?.includes("TTADK sign-in check"))!;
    expect(warning.textContent).toBe("TTADK sign-in check before this run started: timed out or failed; the run started anyway");
    expect(warning.querySelector("svg")).not.toBeNull();
    expect(html).not.toContain("could not finish");
    expect(html).not.toContain("check_failed");
    expect(render()).not.toContain("TTADK sign-in check");
  });

  it("uses normalized sources and canonical Profiles without interpreting historical labels", () => {
    expect(sourceName({ code: null, label: "Manager override" })).toBe("Manager override");
    expect(sourceName({ code: "planner_step", label: null })).toBe("Planner's choice for this step");
    expect(sourceName({ code: "ladder_strong", label: null })).toBe("escalation ladder strong profile");
    expect(sourceName({ code: null, label: null })).toBe("unknown");
    expect(runProfile({ metadata: { profile: { name: "Custom runtime" } } } as LlmRecord)?.name).toBe("Custom runtime");
  });
  it("keeps absent-transcript output and the current waiting state", () => {
    expect(render(undefined, {}, { output_text: "retained evidence" })).toContain("retained evidence");
    expect(render(undefined, {}, { status: "running" })).toContain("Waiting for the first event");
  });
  it("shows runtime catalog skips beside the loaded library, and no section without them", () => {
    const shown = render(undefined, { runtime_catalog: { runtime: "pi", skipped: [
      "skill demo: pi does not load catalog MCP servers, skills or plugins",
      { name: "plugin/hooks", reason: "Claude plugin component is not translated" },
    ] } });
    expect(shown).toContain("Runtime catalog skips · 2");
    expect(shown).toContain("skill demo: pi does not load catalog MCP servers, skills or plugins");
    expect(shown).toContain("plugin/hooks: Claude plugin component is not translated");
    for (const metadata of [
      {},
      { runtime_catalog: { runtime: "pi", skipped: [] } },
      { runtime_catalog: { runtime: "codex", skills_as_documents: ["demo-lib:hello"] } },
    ]) {
      expect(render(undefined, metadata)).not.toContain("Runtime catalog skips");
    }
  });
  it("renders unknown library evidence and historical labels from the DTO", async () => {
    const host = document.createElement("div"), root = createRoot(host);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ status: "ok", result: { events: [] } })));
    const record = { id: 1, status: "completed", created_at: "2026-10-18T10:00:00Z", input_text: null, output_text: null, metadata: {
      profile: { source: "project" },
      presentation: { sources: { profile: { code: null, label: "Manager override" } },
        system_prompt: { text: "stored evidence", mode: null, sha256: null },
        library: { items: [{ kind: "skill", name: "old", plugin: null, scope: null, project_id: null, sha256: null }],
          sha256: null, error: null, project_error: "unavailable" } },
    } } as LlmRecord;
    try {
      await act(async () => { root.render(<RunCard initial={record} defaultOpen />); });
      await act(async () => { for (const button of host.querySelectorAll("button")) {
        if (/System prompt|Plugins & skills/.test(button.textContent ?? "")) button.click();
      } });
      for (const value of ["unknown plugin:old", "Unknown scope or kind", "hash unknown", "Manager override", "mode unknown", "stored evidence", "unknown runtime", "unknown provider"])
        expect(host.textContent).toContain(value);
      expect(host.textContent).not.toContain("Skills (global)");
    } finally { await act(async () => root.unmount()); vi.unstubAllGlobals(); }
  });
});

function capturedRequest(id = 1, extra: Partial<LlmRequest> = {}): LlmRequest {
  return {
    id, route_id: "route-a", proxy_instance: "proxy-a", proxy_seq: id, record_id: 7, after_record_id: null,
    agent_id: "worker", task_id: "task-a", started_at: `2026-11-01T10:00:0${id}Z`, method: "POST", path: "/v1/messages",
    kind: "model", model: "recorded-model", stream: true, status: 200, outcome: "completed", error: null,
    ttfb_ms: 30, duration_ms: 120, request_headers: { authorization: "<redacted>", "content-type": "application/json" },
    response_headers: {}, request_bytes: 1200, response_bytes: 400, request_sha256: "request-hash",
    input_tokens: 100, cache_read_tokens: 80, cache_write_tokens: 20, output_tokens: 15,
    usage: { input_tokens: 100, output_tokens: 15 }, record_gap: null, body_sanitized: false,
    request_body: { model: "recorded-model", system: [{ type: "text", text: "Stored system instructions" }],
      tools: [{ name: "read_file", input_schema: { type: "object" } }],
      messages: [{ role: "user", content: [{ type: "text", text: "Earlier message" }] },
        { role: "assistant", content: [{ type: "thinking", thinking: "New reasoning" }] }] },
    response_body: { content: [{ type: "text", text: "Stored reply" }], stop_reason: "end_turn" },
    response_raw: null, new_from_index: 1,
    route: { id: "route-a", agent_id: "worker", task_id: "task-a", step_id: "step-a", role: "worker",
      runtime_type: "claude-code", provider_id: "provider-a", protocol: "anthropic-messages", model: "recorded-model",
      upstream_host: "api.example.test", upstream_path: "/v1/messages" }, ...extra,
  };
}

describe("run details on expand", () => {
  let host: HTMLDivElement, root: Root;
  let fetcher: ReturnType<typeof vi.fn<typeof fetch>>;
  const summary = { id: 20, agent_id: "worker-example", status: "completed", created_at: "2026-11-01T10:00:00Z",
    input_summary: "Prompt preview", output_summary: "Result preview", input_chars: 300, output_chars: 300,
    metadata: null } as LlmRecordSummary;
  const full = { ...summary, input_text: "Complete prompt beyond the preview", output_text: "Complete result beyond the preview" };
  const detailsCalls = () => fetcher.mock.calls.filter(([url]) => String(url).endsWith("runs/get"));
  const toggle = async () => act(async () => host.querySelector("button")!.click());

  beforeEach(() => {
    host = document.createElement("div");
    root = createRoot(host);
    fetcher = vi.fn<typeof fetch>(async (url) => Response.json({ status: "ok", result:
      String(url).endsWith("runs/get") ? { record: full } : { events: [] } }));
    vi.stubGlobal("fetch", fetcher);
  });
  afterEach(async () => { await act(async () => root.unmount()); vi.useRealTimers(); vi.unstubAllGlobals(); });

  it("shows the source of an outside-mode profile in a collapsed run", async () => {
    const selection = {
      outside_mode: true, mode_id: "claude", use_id: "worker", assigned_profile_id: "default",
      chosen_profile_id: "other", source: "planner", runtime_differs: false, provider_differs: false,
    } as const;
    await act(async () => root.render(<RunCard initial={{ ...summary, mode_selection: selection }} defaultOpen={false} />));
    expect(host.textContent).toContain("Outside the mode · Planner");
    await act(async () => root.render(<RunCard initial={summary} defaultOpen={false} />));
    expect(host.textContent).not.toContain("Outside the mode");
  });

  it("shows previews without fetching and caches full text across collapse and re-expand", async () => {
    await act(async () => root.render(<RunCard initial={summary} defaultOpen={false} />));
    expect(host.textContent).toContain(summary.input_summary);
    expect(host.textContent).toContain(summary.output_summary);
    expect(fetcher).not.toHaveBeenCalled();
    await toggle();
    expect(host.textContent).toContain(full.input_text);
    expect(host.textContent).toContain(full.output_text);
    await toggle();
    await toggle();
    expect(detailsCalls()).toHaveLength(1);
    expect(JSON.parse(String(detailsCalls()[0][1]?.body))).toEqual({ record_id: summary.id });
    expect(host.textContent).toContain(full.output_text);
  });

  it("shows loading, keeps an in-flight fetch on re-expand, and offers retry after failure", async () => {
    let reject!: (error: Error) => void;
    fetcher.mockImplementationOnce(() => new Promise<Response>((_resolve, fail) => { reject = fail; }));
    await act(async () => root.render(<RunCard initial={summary} defaultOpen={false} />));
    // Start the detail request before the transcript request.
    await toggle();
    expect(host.textContent).toContain("Loading run");
    await toggle();
    await toggle();
    expect(detailsCalls()).toHaveLength(1);
    await act(async () => reject(new Error("Connection interrupted")));
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Could not load this run: Connection interrupted");
    const retry = [...host.querySelectorAll("button")].find((button) => button.textContent === "Retry")!;
    expect(retry).toBeTruthy();
    await act(async () => retry.click());
    expect(detailsCalls()).toHaveLength(2);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.textContent).toContain(full.output_text);
  });

  it("advances a collapsed running run's clock and accepts fresh summaries", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(summary.created_at));
    await act(async () => root.render(<RunCard initial={{ ...summary, status: "running" }} defaultOpen={false} />));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(host.textContent).toContain("last output 2s ago");
    expect(host.querySelector("button")?.textContent).toContain("2s");
    await act(async () => root.render(<RunCard initial={{ ...summary, output_summary: "Finished result" }} defaultOpen={false} />));
    expect(host.textContent).toContain("completed");
    expect(host.textContent).not.toContain("running");
    expect(host.textContent).toContain("Finished result");
    expect(fetcher).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("keeps loaded full text when the parent reads a new summary", async () => {
    await act(async () => root.render(<RunCard initial={summary} defaultOpen />));
    await act(async () => root.render(<RunCard initial={{ ...summary, output_summary: "Fresh preview" }} defaultOpen />));
    expect(host.textContent).toContain(full.input_text);
    expect(host.textContent).toContain(full.output_text);
    expect(detailsCalls()).toHaveLength(1);
  });

  it("refreshes a previously loaded running body when a collapsed run ends", async () => {
    let status: LlmRecord["status"] = "running";
    fetcher.mockImplementation(async (url) => Response.json({ status: "ok", result:
      String(url).endsWith("runs/get") ? { record: { ...full, status,
        output_text: status === "running" ? "Partial output" : "Final output" } } : { events: [] } }));
    await act(async () => root.render(<RunCard initial={{ ...summary, status }} defaultOpen />));
    await toggle();
    status = "completed";
    await act(async () => root.render(<RunCard initial={{ ...summary, status }} defaultOpen />));
    expect(host.textContent).toContain("completed");
    await toggle();
    expect(host.textContent).toContain("Final output");
    expect(detailsCalls()).toHaveLength(2);
  });

  it("polls a running run only while expanded and stops when it completes", async () => {
    vi.useFakeTimers();
    let status: LlmRecord["status"] = "running";
    fetcher.mockImplementation(async (url) => Response.json({ status: "ok", result:
      String(url).endsWith("runs/get") ? { record: { ...full, status } } : { events: [] } }));
    await act(async () => root.render(<RunCard initial={{ ...summary, status: "running" }} defaultOpen={false} />));
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    expect(fetcher).not.toHaveBeenCalled();
    await toggle();
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    expect(detailsCalls()).toHaveLength(2);
    await toggle();
    await act(async () => vi.advanceTimersByTimeAsync(4100));
    expect(detailsCalls()).toHaveLength(2);
    status = "completed";
    await toggle();
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    expect(host.textContent).toContain("completed");
    await act(async () => vi.advanceTimersByTimeAsync(4100));
    expect(detailsCalls()).toHaveLength(3);
  });
});

describe("agent history summary polling", () => {
  it("refreshes collapsed running runs and stops polling once all listed runs end", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-01T10:00:00Z"));
    const host = document.createElement("div"), root = createRoot(host);
    let status: LlmRecord["status"] = "running";
    const completed = { id: 21, agent_id: "worker-example", status: "completed", created_at: new Date().toISOString(),
      metadata: null, input_summary: "Latest run", output_summary: "Done", input_chars: 0, output_chars: 0 };
    const fetcher = vi.fn<typeof fetch>(async (url) => Response.json({ status: "ok", result:
      String(url).endsWith("runs/list") ? { records: [completed, { ...completed, id: 20, status }] } :
      String(url).endsWith("runs/get") ? { record: { ...completed, input_text: null, output_text: null } } :
      { events: [], requests: [], enabled: false } }));
    vi.stubGlobal("fetch", fetcher);
    const listCalls = () => fetcher.mock.calls.filter(([url]) => String(url).endsWith("runs/list"));
    try {
      await act(async () => root.render(<AgentHistoryPage sub="worker-example" />));
      expect(listCalls()).toHaveLength(1);
      expect(JSON.parse(String(listCalls()[0][1]?.body))).toEqual({ agent_id: "worker-example", limit: 50 });
      await act(async () => vi.advanceTimersByTimeAsync(2000));
      expect(listCalls()).toHaveLength(2);
      expect(host.textContent).toContain("last output 2s ago");
      status = "completed";
      await act(async () => vi.advanceTimersByTimeAsync(2000));
      expect(listCalls()).toHaveLength(3);
      expect(host.textContent).not.toContain("running");
      await act(async () => vi.advanceTimersByTimeAsync(6000));
      expect(listCalls()).toHaveLength(3);
      expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("runs/get"))).toHaveLength(1);
    } finally {
      await act(async () => root.unmount());
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });
});

describe("history role filter", () => {
  it("keeps agent links and reads a role only from the typed list", () => {
    expect(historyHref("planner-1", "task 1")).toBe("#history/planner-1?task=task%201");
    expect(historyHref("", null, "manager")).toBe("#history?role=manager");
    expect(parseHistoryRoute("planner-1?task=task%201")).toEqual({
      agentId: "planner-1", taskId: "task 1", role: null,
    });
    expect(parseHistoryRoute("", "role=worker").role).toBe("worker");
    expect(parseHistoryRoute("?role=processor").role).toBe("processor");
    expect(parseHistoryRoute("", "role=consult").role).toBeNull();
    expect([...HISTORY_ROLES]).toEqual(["manager", "planner", "worker", "reviewer", "processor"]);
  });

  it("lists one role's runs, opens the newest, and does not fetch an unknown role", async () => {
    const host = document.createElement("div"), root = createRoot(host);
    const summary = {
      id: 20, agent_id: "worker-7", task_id: "task 1", status: "completed", created_at: "2026-11-01T10:00:00Z",
      input_summary: "Role prompt", metadata: null, task_role: { id: "fe_rd", kind: "work", version: 1 },
    } as LlmRecordSummary;
    const full = {
      ...summary, input_text: "Complete prompt", output_text: "Complete result",
      metadata: { presentation: { library: { items: [{ kind: "plugin", name: "loaded-plugin", plugin: null, scope: null,
        project_id: null, sha256: null }], sha256: null, error: null, project_error: null } } },
    };
    const fetcher = vi.fn<typeof fetch>(async (url) => Response.json({ status: "ok", result:
      String(url).endsWith("runs/list") ? { records: [summary] } :
      String(url).endsWith("runs/get") ? { record: full } : { events: [] } }));
    vi.stubGlobal("fetch", fetcher);
    const listCalls = () => fetcher.mock.calls.filter(([url]) => String(url).endsWith("runs/list"));
    try {
      await act(async () => root.render(<AgentHistoryPage sub="" query="role=worker" />));
      expect(JSON.parse(String(listCalls()[0][1]?.body))).toEqual({ role: "worker", limit: 100 });
      expect(listCalls()).toHaveLength(1);
      const nav = host.querySelector('nav[aria-label="Roles"]')!;
      expect([...nav.querySelectorAll("a")].map((link) => link.getAttribute("href"))).toEqual(
        HISTORY_ROLES.map((role) => historyHref("", null, role)),
      );
      expect(nav.querySelector('[aria-current="page"]')?.getAttribute("href")).toBe("#history?role=worker");
      expect(host.querySelector('a[href="#history/worker-7?task=task%201"]')?.textContent).toBe("worker-7");
      expect(host.querySelector('a[href="#tasks/task%201"]')?.textContent).toContain("task 1");
      expect(host.textContent).toContain("fe_rd · work");
      expect(host.textContent).toContain("Complete prompt");
      expect(host.textContent).toContain("Plugins & skills · 1 plugin, 0 skills");
      await act(async () => root.render(<AgentHistoryPage sub="" query="role=consult" />));
      expect(listCalls()).toHaveLength(1);
      expect(host.textContent).toContain("Pick a role to see its runs.");
      expect(host.querySelector('[aria-current="page"]')).toBeNull();
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
});

describe("recorded model requests", () => {
  let host: HTMLDivElement, root: Root;
  let fetcher: ReturnType<typeof vi.fn<typeof fetch>>;
  let row: LlmRequest;
  let latest: LlmRecord;
  const record = (metadata: object = { llmrec: { state: "recording" } }, status = "completed") => ({
    id: 7, agent_id: "worker", status, created_at: "2026-11-01T10:00:00Z", duration_ms: 120, metadata,
    input_text: null, output_text: null,
  } as LlmRecord);
  const ok = (result: object) => Response.json({ status: "ok", result });
  const button = (text: string) => {
    const match = [...host.querySelectorAll("button")].find((item) => item.textContent?.includes(text));
    expect(match, text).toBeTruthy();
    return match!;
  };
  const click = async (text: string) => act(async () => button(text).click());
  const show = async (initial = record()) => act(async () => root.render(<RunCard initial={initial} defaultOpen />));
  const listCalls = () => fetcher.mock.calls.filter(([url]) => String(url).endsWith("llm_requests/list"));

  beforeEach(() => {
    row = capturedRequest();
    latest = record();
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
    fetcher = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input), body = JSON.parse(String(init?.body ?? "{}"));
      if (url.endsWith("runs/events")) return ok({ events: [] });
      if (url.endsWith("runs/get")) return ok({ record: latest });
      if (url.endsWith("llm_requests/list")) return ok({ requests: body.between_turns
        ? [capturedRequest(2, { model: "after-turn-model", record_id: null, after_record_id: 7 })] : [row] });
      if (url.endsWith("llm_requests/get")) return ok({ request: row });
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetcher);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("hides the section when recording metadata is absent, and explains skipped recording", async () => {
    await show(record({}));
    expect(host.textContent).not.toContain("Model requests");
    expect(listCalls()).toHaveLength(0);
    // The run card owns its initial record; remount to represent another historical run.
    await act(async () => root.render(<RunCard key="skipped" initial={record({ llmrec: {
      state: "skipped", reason: "oauth_disabled", detail: "subscription" } })} defaultOpen />));
    expect(host.textContent).toContain("Requests not recorded: oauth_disabled (subscription)");
    expect(listCalls()).toHaveLength(0);
  });

  it("starts collapsed and shows rows, timing, token counts and requests after the turn in order", async () => {
    await show();
    expect(button("Model requests · 2").getAttribute("aria-expanded")).toBe("false");
    expect(host.textContent).not.toContain("after-turn-model");
    await click("Model requests · 2");
    for (const text of ["recorded-model", "200 · completed", "TTFB 30 ms", "Duration 120 ms", "100 / 80 / 20 / 15",
      "Request", "Response", "After the turn ended", "after-turn-model"]) expect(host.textContent).toContain(text);
    const text = host.textContent!;
    expect(text.indexOf("recorded-model")).toBeLessThan(text.indexOf("After the turn ended"));
    expect(text.indexOf("After the turn ended")).toBeLessThan(text.indexOf("after-turn-model"));
    expect(listCalls().slice(0, 2).map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { record_id: 7, limit: 500 }, { record_id: 7, between_turns: true, limit: 500 }]);
  });

  it.each([
    [null, false, false],
    [{ common_prefix_bytes: 300, upstream_request_bytes: 1000 }, false, false],
    [{ common_prefix_tokens: 950, previous_prompt_tokens: 1000 }, true, false],
    [{ common_prefix_tokens: 0, previous_prompt_tokens: 1000 }, true, false],
    [{ common_prefix_tokens: null, previous_prompt_tokens: 1000 }, false, false],
    [{ common_prefix_tokens: 0, previous_prompt_tokens: 0 }, false, false],
    [{ usage_missing: true }, false, true],
  ])("distinguishes provider cache hits, prompt reuse and missing usage", async (translation, prefix, missing) => {
    row = capturedRequest(1, { translation: translation as LlmRequest["translation"] });
    await show();
    await click("Model requests · 2");
    const request = button("recorded-model");
    expect(request.textContent).toContain("hit 40%");
    expect(request.textContent?.includes("prefix reuse")).toBe(prefix);
    if (prefix) expect(request.textContent).toContain(`prefix reuse ${row.translation?.common_prefix_tokens ? "95%" : "0%"}`);
    expect(request.textContent?.includes("no usage")).toBe(missing);
    if (missing) expect([...request.querySelectorAll("span")].find((span) => span.textContent === "no usage")?.className)
      .toContain("text-destructive");
  });

  it.each([0, null])("omits request hits for empty or incomplete usage", async (input_tokens) => {
    row = capturedRequest(1, { input_tokens, cache_read_tokens: 0, cache_write_tokens: 0 });
    await show();
    await click("Model requests · 2");
    expect(button("recorded-model").textContent).not.toContain("hit ");
  });

  it("orders whole seconds and microsecond timestamps chronologically, breaking equal times by id", async () => {
    const requests = [
      capturedRequest(4, { started_at: "2026-11-01T10:00:00.1Z", model: "tenth-second" }),
      capturedRequest(3, { started_at: "2026-11-01T10:00:00.000002Z", model: "same-microsecond-later-id" }),
      capturedRequest(9, { started_at: "2026-11-01T10:00:00Z", model: "whole-second" }),
      capturedRequest(8, { started_at: "2026-11-01T10:00:00.000001Z", model: "first-microsecond" }),
      capturedRequest(1, { started_at: "2026-11-01T10:00:00.000002Z", model: "same-microsecond-first-id" }),
    ];
    const ordinaryFetch = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((input, init) => String(input).endsWith("llm_requests/list")
      ? Promise.resolve(ok({ requests: JSON.parse(String(init?.body)).between_turns ? [] : requests }))
      : ordinaryFetch(input, init));
    await show();
    await click("Model requests · 5");
    const models = [...host.querySelectorAll('[aria-label="Model requests"] button span.break-all')]
      .map((item) => item.textContent);
    expect(models).toEqual(["whole-second", "first-microsecond", "same-microsecond-first-id",
      "same-microsecond-later-id", "tenth-second"]);
  });

  it("opens the full viewer with the new-message divider and visibly redacted headers", async () => {
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    const viewer = host.querySelector('[aria-label="Model request 1"]')!;
    expect(viewer).toBeTruthy();
    for (const text of ["Stored system instructions", "Tools · 1", "read_file", "Stored reply", "end_turn"])
      expect(viewer.textContent).toContain(text);
    const divider = [...viewer.querySelectorAll("p")].find((item) => item.textContent === "New in this request")!;
    expect(divider.parentElement?.textContent).toContain("New reasoning");
    expect(divider.parentElement?.textContent).not.toContain("Earlier message");
    await click("Headers");
    const redacted = [...viewer.querySelectorAll("dd")].find((item) => item.textContent === "<redacted>")!;
    expect(redacted.classList.contains("italic")).toBe(true);
    expect(redacted.classList.contains("text-muted-foreground")).toBe(true);
  });

  it.each([1, 2])("shows no new-message divider for %i unchanged messages", async (length) => {
    const body = row.request_body as { messages: unknown[] };
    row = capturedRequest(1, { request_body: { ...body, messages: body.messages.slice(0, length) }, new_from_index: null });
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    const viewer = host.querySelector('[aria-label="Model request 1"]')!;
    expect(viewer.textContent).toContain(`Messages · ${length}`);
    expect(viewer.textContent).toContain("Earlier message");
    expect(viewer.textContent).not.toContain("New in this request");
  });

  it.each([
    [399, "completed", false], [400, "completed", true], [429, "completed", true],
    [500, "completed", true], [200, "upstream_error", true], [null, "upstream_error", true],
  ] as const)("styles HTTP %s / %s as a failure: %s", async (status, outcome, failure) => {
    row = capturedRequest(1, { status, outcome });
    await show();
    await click("Model requests · 2");
    const badge = [...button("recorded-model").querySelectorAll("span")]
      .find((item) => item.textContent === `${status ?? "—"} · ${outcome}`)!;
    expect(badge.classList.contains("text-destructive")).toBe(failure);
    expect(badge.classList.contains("text-success")).toBe(!failure);
  });

  it("shows unassembled raw text directly in the Response section", async () => {
    row = capturedRequest(1, { response_body: null, response_raw: "data: incomplete synthetic response", record_gap: "unparsable_stream" });
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    const viewer = host.querySelector('[aria-label="Model request 1"]')!;
    const response = [...viewer.querySelectorAll("h4")].find((item) => item.textContent === "Response")!.nextElementSibling!;
    expect(response.textContent).toContain(row.response_raw);
    expect(response.textContent).not.toContain("null");
    expect(button("Raw response").parentElement?.querySelector("pre")).toBeNull();
  });

  it.each([
    ["an unsplit array", [{ unexpected_body: "retained array entry" }]],
    ["unknown fields and message attributes", { custom_parameter: { retained: "unknown field" },
      messages: [{ role: "tool", content: "retained content", name: "tool-name", tool_call_id: "call-id",
        custom_attribute: "retained attribute" }] }],
  ])("keeps %s available as complete stored request JSON", async (_label, body) => {
    row = capturedRequest(1, { request_body: body });
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    await click("Stored request JSON");
    const viewer = host.querySelector('[aria-label="Model request 1"]')!;
    const stored = [...viewer.querySelectorAll("pre")].find((item) => {
      try { return JSON.stringify(JSON.parse(item.textContent!)) === JSON.stringify(body); }
      catch { return false; }
    });
    expect(stored, "the complete original body, including unknown fields, remains readable").toBeTruthy();
  });

  it("shows an upstream error body without content and preserves complete response JSON", async () => {
    const response = { type: "error", error: { type: "overloaded_error", message: "Synthetic upstream unavailable" },
      request_id: "synthetic-request-id", custom_field: ["retained response field"] };
    row = capturedRequest(1, { response_body: response, outcome: "upstream_error", status: 503 });
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    const viewer = host.querySelector('[aria-label="Model request 1"]')!;
    expect(viewer.textContent).toContain("Synthetic upstream unavailable");
    await click("Stored response JSON");
    const jsonBlocks = [...viewer.querySelectorAll("pre")].flatMap((item) => {
      try { return [JSON.parse(item.textContent!)]; } catch { return []; }
    });
    expect(jsonBlocks).toContainEqual(response);
  });

  it.each([
    ["request_too_large", "The request body exceeded the recorder's size limit (16 MiB, or 64 KiB for other endpoints), so only its hash and size were kept."],
    ["response_too_large", "The response body exceeded 4 MiB; only usage, stop reason, stop sequence and status fields were kept when present."],
    ["body_encoding_unparsed", "The body was compressed in a way the recorder could not decode; the raw response text is kept when present."],
    ["undecodable_encoding", "The body was compressed in a way the recorder could not decode; the raw response text is kept when present."],
    ["unparsable_request", "The request body could not be parsed, so only its hash and size were kept."],
    ["unparsable_stream", "The response could not be assembled, so only raw text (up to 1,048,576 characters) was kept for its body."],
    ["rejected_by_database", "The database rejected the body; only the recording metadata was kept."],
  ])("explains the %s capture gap", async (gap, explanation) => {
    row = capturedRequest(1, { record_gap: gap });
    await show();
    await click("Model requests · 2");
    await click("recorded-model");
    expect(host.querySelector('[aria-label="Model request 1"]')?.textContent).toContain(explanation);
  });

  it("reloads a completed run's requests when reopened to include later between-turn requests", async () => {
    let arrived = false;
    const ordinaryFetch = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((input, init) => {
      const body = JSON.parse(String(init?.body ?? "{}"));
      return String(input).endsWith("llm_requests/list") && body.between_turns && !arrived
        ? Promise.resolve(ok({ requests: [] })) : ordinaryFetch(input, init);
    });
    await show();
    await click("Model requests · 1");
    expect(host.textContent).not.toContain("After the turn ended");
    await click("Model requests · 1");
    arrived = true;
    await click("Model requests · 1");
    expect(host.textContent).toContain("After the turn ended");
    expect(host.textContent).toContain("after-turn-model");
  });

  it("stops polling when the run finishes", async () => {
    vi.useFakeTimers();
    latest = record({ llmrec: { state: "recording" } }, "running");
    await show(latest);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(listCalls().length).toBeGreaterThan(2);
    latest = { ...latest, status: "completed" };
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    const callsAfterEnd = listCalls().length;
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(listCalls()).toHaveLength(callsAfterEnd);
  });

  it("exports two pages as a header followed by complete request lines", async () => {
    const requests = [row, capturedRequest(2, { record_gap: "unparsable_stream", response_raw: "retained raw" })];
    fetcher.mockImplementation(async (_url, init) => {
      const body = JSON.parse(String(init?.body));
      return ok({ requests: [requests[body.after_id ? 1 : 0]], next_after_id: body.after_id ? null : 1 });
    });
    const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:requests");
    const anchor = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const progress = vi.fn();
    expect(await exportLlmRequests({ record_id: 7 }, { onProgress: progress })).toBe(2);
    const lines = (await (create.mock.calls[0][0] as Blob).text()).trim().split("\n").map((line) => JSON.parse(line));
    expect(lines[0]).toEqual({ type: "llmrec_export", format: 1, exported_at: expect.any(String), filter: { record_id: 7 },
      redaction: "header values outside the allowlist are never stored; bodies are complete unless record_gap says otherwise" });
    expect(lines.slice(1)).toEqual(requests);
    expect(progress.mock.calls).toEqual([[1], [2]]);
    expect((anchor.mock.instances[0] as HTMLAnchorElement).download).toBe("llm-requests-record-7.jsonl");
  });

  it("shows export progress and cancels without downloading a partial file", async () => {
    let resolvePage!: (value: Response) => void;
    const ordinaryFetch = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((input, init) => {
      if (!String(input).endsWith("llm_requests/export")) return ordinaryFetch(input, init);
      const body = JSON.parse(String(init?.body));
      return body.after_id ? new Promise<Response>((resolve) => { resolvePage = resolve; })
        : Promise.resolve(ok({ requests: [row], next_after_id: 1 }));
    });
    const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:requests");
    const anchor = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    await show();
    await click("Export JSONL");
    expect(host.textContent).toContain("Exporting · 1 requests");
    await click("Cancel");
    await act(async () => resolvePage(ok({ requests: [capturedRequest(2)], next_after_id: null })));
    expect(host.textContent).not.toContain("Exporting");
    expect(create).not.toHaveBeenCalled();
    expect(anchor).not.toHaveBeenCalled();
    expect(button("Export JSONL").disabled).toBe(false);
  });
});

describe("run failure class", () => {
  it("shows the class, the cause and the reset of a used-up window", () => {
    const html = render(undefined, { failure: { signal: "typed", resets_at: "2027-01-15T08:00:00Z" } },
      { status: "failed", error: "the turn did not succeed", failure_class: "quota", failure_cause: "usage_limit" });
    expect(html).toContain("quota · usage limit");
    expect(html).toContain("Failure: quota · usage limit (its account&#x27;s limit was reached)");
    expect(html).toContain("the limit resets");
    expect(html).not.toContain("read from the runtime");
  });

  it("says when the runtime's error text told it", () => {
    const html = render(undefined, { failure: { signal: "text" } },
      { status: "failed", failure_class: "transient", failure_cause: "connection_failed" });
    expect(html).toContain("Failure: transient · connection failed (a passing fault)");
    expect(html).toContain("read from the runtime&#x27;s error text");
  });

  it("shows nothing for a run without a class", () => {
    expect(render(undefined, {}, { status: "failed", error: "boom" })).not.toContain("Failure:");
    expect(render(undefined, {}, { status: "failed", failure_class: null, failure_cause: null })).not.toContain("Failure:");
  });
});

describe("session source", () => {
  it("labels a run whose profile was chosen for the session", () => {
    expect(sourceName({ code: "session", label: null })).toContain("chosen for this session");
  });
});

describe("AgentHistoryPage i18n", () => {
  afterEach(() => {
    window.localStorage.removeItem(LOCALE_STORAGE_KEY);
    vi.unstubAllGlobals();
  });

  it("renders Chinese UI in zh locale and switches reactively to English", async () => {
    const host = document.createElement("div");
    document.body.append(host);
    const root = createRoot(host);
    const summary = {
      id: 30,
      agent_id: "worker-1",
      task_id: "task-1",
      status: "completed",
      created_at: "2026-11-01T10:00:00Z",
      duration_ms: 15_000,
      input_tokens: 100,
      cache_read_tokens: 50,
      cache_creation_tokens: 50,
      output_tokens: 20,
      context_tokens: 200,
      cost_usd: 0.0123,
      input_summary: "Prompt",
      output_summary: "Output",
      metadata: null,
    } as LlmRecordSummary;
    const full = {
      ...summary,
      input_text: "Prompt",
      output_text: "Output",
      metadata: {
        presentation: {
          system_prompt: { text: "System prompt body", mode: "append", sha256: "abcdef1234567890" },
          library: { items: [], sha256: "1234567890abcdef", error: null, project_error: null },
        },
        llmrec: { state: "recording" },
      },
    } as unknown as LlmRecord;
    const fetcher = vi.fn<typeof fetch>(async (url) =>
      Response.json({
        status: "ok",
        result: String(url).endsWith("runs/list")
          ? { records: [summary] }
          : String(url).endsWith("runs/get")
            ? { record: full }
            : String(url).endsWith("llm_requests/list")
              ? { requests: [] }
              : { events: [] },
      }),
    );
    vi.stubGlobal("fetch", fetcher);
    try {
      window.localStorage.setItem(LOCALE_STORAGE_KEY, "zh");
      await act(async () => {
        root.render(<AgentHistoryPage sub="" query="role=worker" />);
      });
      expect(host.textContent).toContain("执行者运行记录");
      expect(host.textContent).toContain("运行记录");
      expect(host.textContent).toContain("已完成");
      expect(host.textContent).toContain("缓存命中 25%");
      expect(host.textContent).toContain("上下文 200");
      expect(host.textContent).toContain("系统提示");
      expect(host.textContent).toContain("模型请求");
      expect(host.textContent).toContain("导出 JSONL");
      expect(host.textContent).toContain("任务 task-1");
      expect(sourceName({ code: "session", label: null })).toContain("本次会话指定");

      await act(async () => {
        applyLocale("en");
      });
      expect(host.textContent).toContain("Worker runs");
      expect(host.textContent).toContain("Runs");
      expect(host.textContent).toContain("completed");
      expect(host.textContent).toContain("cache hit 25%");
      expect(host.textContent).toContain("ctx 200");
      expect(host.textContent).toContain("System prompt");
      expect(host.textContent).toContain("Model requests");
      expect(host.textContent).toContain("Export JSONL");
      expect(host.textContent).toContain("task task-1");
      expect(host.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});
