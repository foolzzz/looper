import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import {
  getAutomation,
  listAutomationRuns,
  listAutomations,
  registerWatchPrAutomation,
  triggerAutomation,
} from "./automations";

interface MockRequest {
  method: string;
  url: string;
  body: Record<string, unknown>;
}

const servers: http.Server[] = [];

async function startMockServer(
  handler: (req: MockRequest) => { status: number; body: Record<string, unknown> },
): Promise<{ baseUrl: string; requests: MockRequest[] }> {
  const requests: MockRequest[] = [];
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
      const entry: MockRequest = { method: req.method || "", url: req.url || "", body: parsed };
      requests.push(entry);
      const out = handler(entry);
      res.writeHead(out.status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(out.body));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  servers.push(server);
  const addr = server.address() as AddressInfo;
  return { baseUrl: `http://127.0.0.1:${addr.port}`, requests };
}

afterEach(async () => {
  while (servers.length > 0) {
    const srv = servers.pop()!;
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }
});

const SAMPLE_AUTO = {
  automation_id: "aut_1234567890ab",
  name: "Watch PR #2661",
  kind: "watch_pr",
  enabled: true,
  manager_id: "manager",
  project_id: "proj-1",
  cron: null,
  timezone: "UTC",
  event_source: "entity_watch",
  event_filter: {},
  precheck_command: "git diff --quiet",
  precheck_timeout_sec: 30,
  precheck_work_dir: "",
  subject_key_template: "pr:{repo}#{number}",
  once: false,
  deadline_at: null,
  fired_once_at: null,
  target_session_key: "workspace:manager:s1",
  origin_dispatch_id: "disp-9",
  work_item_id: "wi_a1b2c3d4e5f6",
  prompt_template: "",
  entity_ref: "foolzzz/looper#2661",
  max_fix_attempts: 2,
  fix_attempts_used: 0,
  who_can_ask: ["foolzzz"],
  owner_gate: true,
  next_fire_at: null,
  last_fired_at: null,
  metadata: {},
  created_at: "2026-12-27T00:00:00Z",
  updated_at: "2026-12-27T00:00:00Z",
};

const SAMPLE_RUN = {
  run_id: "run_abcdef123456",
  automation_id: "aut_1234567890ab",
  subject_key: "pr:foolzzz/looper#2661",
  status: "skipped_precheck",
  trigger_reason: "event",
  folded_count: 1,
  folded_events: [],
  precheck_exit_code: 1,
  precheck_stdout_tail: "",
  precheck_stderr_tail: "nothing changed",
  llm_tokens_used: 0,
  target_ref: "",
  error: "",
  started_at: "2026-12-27T00:01:00Z",
  finished_at: "2026-12-27T00:01:01Z",
};

describe("automations client", () => {
  it("invokes list/get/runs_list/trigger/watch_pr against exact v1 routes", async () => {
    const { baseUrl, requests } = await startMockServer((req) => {
      if (req.url === "/api/v1/automations/list") {
        return { status: 200, body: { status: "ok", result: { automations: [SAMPLE_AUTO] } } };
      }
      if (req.url === "/api/v1/automations/get") {
        return {
          status: 200,
          body: { status: "ok", result: { automation: SAMPLE_AUTO, runs: [SAMPLE_RUN] } },
        };
      }
      if (req.url === "/api/v1/automations/runs_list") {
        return { status: 200, body: { status: "ok", result: { runs: [SAMPLE_RUN] } } };
      }
      if (req.url === "/api/v1/automations/trigger") {
        return {
          status: 200,
          body: { status: "ok", result: { run: SAMPLE_RUN, folded: false, skipped: true } },
        };
      }
      if (req.url === "/api/v1/automations/watch_pr") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              automation: SAMPLE_AUTO,
              watch: {
                watch_id: "w_1",
                manager_id: "manager",
                entity_kind: "github_pr",
                entity_ref: "foolzzz/looper#2661",
                state: "active",
                max_attempts: 2,
              },
              created: true,
            },
          },
        };
      }
      return { status: 404, body: { detail: "Not Found" } };
    });

    const list = await listAutomations({ baseUrl, kind: "watch_pr", enabled: true });
    expect(list.supported).toBe(true);
    expect(list.automations[0].entityRef).toBe("foolzzz/looper#2661");

    const detail = await getAutomation({ baseUrl, automationId: "aut_1234567890ab" });
    expect(detail.automation?.maxFixAttempts).toBe(2);
    expect(detail.runs[0].status).toBe("skipped_precheck");

    const runs = await listAutomationRuns({ baseUrl, automationId: "aut_1234567890ab" });
    expect(runs.runs).toHaveLength(1);

    const triggered = await triggerAutomation({
      baseUrl,
      automationId: "aut_1234567890ab",
      skipPrecheck: false,
    });
    expect(triggered.skipped).toBe(true);
    expect(triggered.run?.llmTokensUsed).toBe(0);

    const watch = await registerWatchPrAutomation({
      baseUrl,
      entityRef: "foolzzz/looper#2661",
      originDispatchId: "disp-9",
      maxFixAttempts: 2,
      ownerGate: true,
    });
    expect(watch.supported).toBe(true);
    expect(watch.created).toBe(true);
    expect(watch.watch?.watchId).toBe("w_1");

    expect(requests.map((r) => r.url)).toEqual([
      "/api/v1/automations/list",
      "/api/v1/automations/get",
      "/api/v1/automations/runs_list",
      "/api/v1/automations/trigger",
      "/api/v1/automations/watch_pr",
    ]);
  });

  it("gracefully degrades on 403 and 404", async () => {
    const { baseUrl: url404 } = await startMockServer(() => ({
      status: 404,
      body: { detail: "Not Found" },
    }));
    const { baseUrl: url403 } = await startMockServer(() => ({
      status: 403,
      body: { status: "error", error: { code: "forbidden", message: "disabled" } },
    }));

    for (const baseUrl of [url404, url403]) {
      expect(await listAutomations({ baseUrl })).toEqual({ supported: false, automations: [] });
      expect(await getAutomation({ baseUrl, automationId: "aut_1" })).toEqual({
        supported: false,
        automation: null,
        runs: [],
      });
      expect(await listAutomationRuns({ baseUrl })).toEqual({ supported: false, runs: [] });
      expect(await triggerAutomation({ baseUrl, automationId: "aut_1" })).toEqual({
        supported: false,
        run: null,
        folded: false,
        skipped: false,
      });
      expect(await registerWatchPrAutomation({ baseUrl, entityRef: "o/r#1" })).toEqual({
        supported: false,
        automation: null,
        watch: null,
        created: false,
      });
    }
  });
});
