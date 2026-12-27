import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import {
  fetchContractGatesSummary,
  getContractGatePolicy,
  listContractGateDecisions,
  listMergePreapprovals,
} from "./contract-gates";

interface MockRequest {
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
      const entry: MockRequest = { url: req.url || "", body: parsed };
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

describe("contract-gates read-only client", () => {
  it("fetches policy, preapprovals, decisions, and aggregated summary", async () => {
    const { baseUrl } = await startMockServer((req) => {
      if (req.url === "/api/v1/contract_gates/policy_get") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              policy: {
                repo: "foolzzz/looper",
                policy: "preapproved_envelope",
                require_ci_green: true,
                require_review_clean: true,
                protected_paths: ["looper/db/migrations/*"],
                updated_by: "operator",
                updated_at: "2026-12-27T00:00:00Z",
                is_default: false,
              },
            },
          },
        };
      }
      if (req.url === "/api/v1/contract_gates/preapproval_list") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              preapprovals: [
                {
                  preapproval_id: "pa_1",
                  repo: "foolzzz/looper",
                  work_item_id: "wi_1",
                  branch_pattern: "codex/*",
                  allowed_paths: ["desktop/**"],
                  acceptance_criteria: "Tests green",
                  max_files_changed: 30,
                  status: "active",
                  approved_by: "operator",
                  expires_at: "2026-12-30T00:00:00Z",
                  consumed_by_pkg_id: null,
                  created_at: "2026-12-27T00:00:00Z",
                  updated_at: "2026-12-27T00:00:00Z",
                },
              ],
            },
          },
        };
      }
      if (req.url === "/api/v1/contract_gates/decisions_list") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              decisions: [
                {
                  decision_id: "dec_1",
                  manager_id: "manager",
                  session_key: null,
                  work_item_id: "wi_1",
                  action_class: "pr_merge",
                  requested_level: "L2_act_notify",
                  level_applied: "L1_confirm",
                  basis_kind: "none",
                  basis_ref: "",
                  demoted: true,
                  demote_reason: "no_basis",
                  outcome: "blocked",
                  payload_summary: { repo: "foolzzz/looper" },
                  created_at: "2026-12-27T00:05:00Z",
                },
              ],
            },
          },
        };
      }
      return { status: 404, body: { detail: "Not Found" } };
    });

    const policyRes = await getContractGatePolicy({ baseUrl, repo: "foolzzz/looper" });
    expect(policyRes.supported).toBe(true);
    expect(policyRes.policy?.policy).toBe("preapproved_envelope");

    const preRes = await listMergePreapprovals({ baseUrl, repo: "foolzzz/looper", status: "active" });
    expect(preRes.preapprovals[0].allowedPaths).toEqual(["desktop/**"]);

    const decRes = await listContractGateDecisions({ baseUrl, demotedOnly: true });
    expect(decRes.decisions[0].demoted).toBe(true);

    const summary = await fetchContractGatesSummary({ baseUrl, repo: "foolzzz/looper" });
    expect(summary.supported).toBe(true);
    expect(summary.policy?.repo).toBe("foolzzz/looper");
    expect(summary.activePreapprovals).toHaveLength(1);
    expect(summary.blockedDecisionsCount).toBe(1);
    expect(summary.demotedDecisionsCount).toBe(1);
  });

  it("gracefully degrades with supported: false on 403/404", async () => {
    const { baseUrl: url404 } = await startMockServer(() => ({
      status: 404,
      body: { detail: "Not Found" },
    }));
    const { baseUrl: url403 } = await startMockServer(() => ({
      status: 403,
      body: { status: "error", error: { code: "forbidden", message: "operator only" } },
    }));

    for (const baseUrl of [url404, url403]) {
      expect(await fetchContractGatesSummary({ baseUrl, repo: "foolzzz/looper" })).toEqual({
        supported: false,
        policy: null,
        activePreapprovals: [],
        recentDecisions: [],
        blockedDecisionsCount: 0,
        demotedDecisionsCount: 0,
      });
    }
  });
});
