// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from "vitest";
import {
  clearModelUse,
  fetchModelUses,
  setModelUse,
  type ModelUseItem,
  type ModelUsesListResult,
  type ModelUseWriteResult,
} from "@/lib/api-model-uses";
import { V1Error } from "@/lib/v1";
import { installSessionGuard, resetSessionGuard, SessionEndedError } from "@/lib/session";

const sampleResult: ModelUsesListResult = {
  operator: true,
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

it("passes the operator flag through so a non-operator view can lock on load", async () => {
  const fetcher = vi.fn(async () => Response.json({
    status: "ok",
    result: { uses: sampleResult.uses, operator: false },
  }));
  vi.stubGlobal("fetch", fetcher);
  const result = await fetchModelUses();
  expect(result.operator).toBe(false);
  expect(result.uses).toEqual(sampleResult.uses);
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

const writeUse: ModelUseItem = sampleResult.uses[0];
const applied: ModelUseWriteResult = {
  use_id: "worker",
  status: "applied",
  affected_subscriptions: 0,
  use: writeUse,
};

it("posts model_uses.set with use_id and profile_id and no acknowledgement flag by default", async () => {
  const fetcher = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: applied }));
  vi.stubGlobal("fetch", fetcher);
  expect(await setModelUse("worker", "prof-dsh")).toEqual(applied);
  const [path, init] = fetcher.mock.calls[0];
  expect(path).toBe("/api/v1/model_uses/set");
  expect(init?.method).toBe("POST");
  expect(JSON.parse(String(init?.body))).toEqual({ use_id: "worker", profile_id: "prof-dsh" });
});

it("sends acknowledge_invalidation only when the caller acknowledges the set", async () => {
  const fetcher = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: applied }));
  vi.stubGlobal("fetch", fetcher);
  await setModelUse("processor.subscription", "prof-x", true);
  expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual({
    use_id: "processor.subscription",
    profile_id: "prof-x",
    acknowledge_invalidation: true,
  });
});

it("posts model_uses.clear with use_id, adding the acknowledgement flag only when asked", async () => {
  const cleared: ModelUseWriteResult = {
    ...applied,
    status: "applied",
    use: { ...writeUse, layer: "builtin" as const },
  };
  const fetcher = vi.fn(async (_path: RequestInfo | URL, _init?: RequestInit) => Response.json({ status: "ok", result: cleared }));
  vi.stubGlobal("fetch", fetcher);
  expect(await clearModelUse("worker")).toEqual(cleared);
  expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual({ use_id: "worker" });
  await clearModelUse("processor.subscription", true);
  expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body))).toEqual({
    use_id: "processor.subscription",
    acknowledge_invalidation: true,
  });
});

it("passes a needs_acknowledgement answer through as a value the component can confirm", async () => {
  const waiting: ModelUseWriteResult = {
    use_id: "processor.subscription",
    status: "needs_acknowledgement",
    affected_subscriptions: 2,
    use: writeUse,
  };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "ok", result: waiting })));
  const answer = await setModelUse("processor.subscription", "prof-x");
  expect(answer.status).toBe("needs_acknowledgement");
  expect(answer.affected_subscriptions).toBe(2);
});

it("preserves the typed 403 operator_only refusal on a write", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    status: "error",
    error: {
      code: "forbidden",
      message: "outbound_check settings require operator identity",
      details: { reason: "operator_only" },
    },
  }, { status: 403 })));
  await expect(setModelUse("outbound_check", "prof-x")).rejects.toMatchObject({
    status: 403,
    code: "forbidden",
    details: { reason: "operator_only" },
  } satisfies Partial<V1Error>);
});

it("rejects a pending confirmation returned by a write instead of treating it as saved", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    status: "needs_confirmation",
    confirmation_id: "pending",
    expires_in_seconds: 60,
    impact: "Write model use",
  }, { status: 202 })));
  await expect(clearModelUse("worker")).rejects.toMatchObject({ status: 202 });
});
