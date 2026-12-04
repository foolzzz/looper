// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from "vitest";
import { fetchModelUses, type ModelUsesListResult } from "@/lib/api-model-uses";
import { installSessionGuard, resetSessionGuard, SessionEndedError } from "@/lib/session";

const sampleResult: ModelUsesListResult = {
  uses: [{
    id: "worker",
    role: "worker",
    group: "task_execution",
    purpose: "Runs one step of a task.",
    layers: ["system", "role", "project", "role_project", "task"],
    requires: [],
    follows: null,
    side_effects: ["RUNNING_STEPS_KEEP_OLD"],
    no_default: false,
    profile: {
      profile_id: "prof-dsh",
      name: "dsh/worker-off",
      runtime: "dsh",
      model: "synthetic-dsh-model",
      effort: "off",
      engine_options: {
        dsh_plugins: [{
          id: "lint-plugin",
          name: "@example/lint",
          version: "1.2.3",
          fingerprint: "aaaaaaaaaaaa",
          config_sha256: "bbbbbbbbbbbb",
        }],
      },
    },
    layer: "role",
    problem: null,
    notes: [],
    compatible_profiles: [{
      profile_id: "prof-dsh",
      name: "dsh/worker-off",
      compatible: true,
      reasons: [],
    }],
    overrides: { project: 1, task: 2, schedule: 0, manager: 0, conversation: 0 },
  }],
};

afterEach(() => {
  resetSessionGuard();
  vi.unstubAllGlobals();
});

it("reads model_uses.list through POST /api/v1/model_uses/list with an empty body", async () => {
  const fetcher = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: sampleResult }));
  vi.stubGlobal("fetch", fetcher);
  expect(await fetchModelUses()).toEqual(sampleResult);
  expect(fetcher).toHaveBeenCalledTimes(1);
  const [path, init] = fetcher.mock.calls[0];
  expect(path).toBe("/api/v1/model_uses/list");
  expect(init?.method).toBe("POST");
  expect(JSON.parse(String(init?.body))).toEqual({});
});

it("refuses a pending confirmation as a completed read", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    status: "needs_confirmation",
    confirmation_id: "pending",
    expires_in_seconds: 60,
    impact: "Read model uses",
  }, { status: 202 })));
  await expect(fetchModelUses()).rejects.toMatchObject({ status: 202 });
});

it("preserves typed V1 errors and abort cancellation", async () => {
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json({
    status: "error",
    error: { code: "unavailable", message: "Registry unavailable" },
  }, { status: 503 }));
  vi.stubGlobal("fetch", fetcher);
  await expect(fetchModelUses()).rejects.toMatchObject({
    status: 503,
    code: "unavailable",
    message: "Registry unavailable",
  });
  const cancelled = new DOMException("Aborted", "AbortError");
  fetcher.mockRejectedValueOnce(cancelled);
  await expect(fetchModelUses()).rejects.toBe(cancelled);
});

it("refuses requests after the operator session ends", async () => {
  const fetcher = vi.fn(async () => new Response(null, { status: 401 }));
  vi.stubGlobal("fetch", fetcher);
  installSessionGuard();
  await expect(fetchModelUses()).rejects.toBeInstanceOf(SessionEndedError);
  await expect(fetchModelUses()).rejects.toBeInstanceOf(SessionEndedError);
  expect(fetcher).toHaveBeenCalledTimes(1);
});
