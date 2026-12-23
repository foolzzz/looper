import http from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, describe, expect, it } from "vitest";
import {
  BotMemoryConflictError,
  convergeBotMemories,
  getBotMemory,
  listBotMemories,
  runBotMemoryTidy,
  undoBotMemory,
  updateBotMemory,
} from "./bot-memories";

interface MockRequest {
  method: string;
  url: string;
  headers: http.IncomingHttpHeaders;
  body: Record<string, unknown>;
}

const servers: http.Server[] = [];

async function startMockServer(
  handler: (req: MockRequest) => { status: number; body: Record<string, unknown> | string },
): Promise<{ baseUrl: string; requests: MockRequest[] }> {
  const requests: MockRequest[] = [];
  const server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
      const entry: MockRequest = {
        method: req.method || "",
        url: req.url || "",
        headers: req.headers,
        body: parsed,
      };
      requests.push(entry);
      const out = handler(entry);
      if (typeof out.body === "string") {
        res.writeHead(out.status, { "Content-Type": "text/plain" });
        res.end(out.body);
      } else {
        res.writeHead(out.status, { "Content-Type": "application/json" });
        res.end(JSON.stringify(out.body));
      }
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

describe("bot-memories", () => {
  it("invokes all 6 /api/v1/bots/memories/* endpoints with exact closed schemas and auth headers", async () => {
    const sampleDoc = {
      bot_id: "devbot",
      doc_key: "MEMORY.md",
      tier: "tier2_hot_memory",
      content: "# Operational Memory\n- Prefer pnpm\n",
      sha256: "sha-v2",
      version: 2,
      chars: 36,
      line_count: 2,
      writers: { operator: { count: 2 } },
      tombstones: [{ key: "old-rule" }],
      last_write_at: "2026-12-23T10:00:00Z",
      updated_at: "2026-12-23T10:00:00Z",
    };

    const { baseUrl, requests } = await startMockServer((req) => {
      if (req.url === "/api/v1/bots/memories/list") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              bot_id: "devbot",
              mirror_dir: "~/.looper/bot-memories/devbot",
              documents: [
                {
                  bot_id: "devbot",
                  doc_key: "MEMORY.md",
                  tier: "tier2_hot_memory",
                  sha256: "sha-v2",
                  version: 2,
                  chars: 36,
                  line_count: 2,
                  updated_at: "2026-12-23T10:00:00Z",
                },
                {
                  bot_id: "devbot",
                  doc_key: "memory/release.md",
                  tier: "tier3_topic",
                  sha256: "sha-rel",
                  version: 1,
                  chars: 120,
                  line_count: 5,
                  updated_at: null,
                },
              ],
            },
          },
        };
      }
      if (req.url === "/api/v1/bots/memories/get") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              exists: true,
              document: sampleDoc,
              history: [
                {
                  bot_id: "devbot",
                  doc_key: "MEMORY.md",
                  version: 2,
                  batch_id: "batch-1",
                  prev_sha256: "sha-v1",
                  new_sha256: "sha-v2",
                  actor: "operator",
                  source_session: "op-123",
                  reason: "update preference",
                  guardrail_events: [{ kind: "secret_scan", status: "ok" }],
                  undone_at: null,
                  created_at: "2026-12-23T10:00:00Z",
                },
              ],
            },
          },
        };
      }
      if (req.url === "/api/v1/bots/memories/update") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              document: { ...sampleDoc, version: 3, sha256: "sha-v3", content: String(req.body.content) },
              guardrail_events: [{ kind: "length_check", ok: true }],
            },
          },
        };
      }
      if (req.url === "/api/v1/bots/memories/undo") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              restored_documents: [sampleDoc],
              undone_batch_id: req.body.batch_id ?? null,
            },
          },
        };
      }
      if (req.url === "/api/v1/bots/memories/tidy") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              bot_id: "devbot",
              dry_run: Boolean(req.body.dry_run),
              applied: !req.body.dry_run,
              batch_id: req.body.dry_run ? null : "tidy-batch-7",
              actions: [{ op: "archive_line", line_hash: "h1" }],
              skipped_actions: [{ op: "keep", reason: "active" }],
              removed_lines: 3,
              total_lines_before: 42,
              reason: "compacted stale bullets",
            },
          },
        };
      }
      if (req.url === "/api/v1/bots/memories/converge") {
        return {
          status: 200,
          body: {
            status: "ok",
            result: {
              migrated_specialists: 2,
              migrated_lessons: 4,
              migrated_scratchpads: 1,
              bots_updated: ["manager", "devbot"],
            },
          },
        };
      }
      return { status: 404, body: { status: "error", error: { code: "not_found", message: "missing" } } };
    });

    const listRes = await listBotMemories({
      baseUrl,
      bearerToken: "op-secret-token",
      botId: "devbot",
      reconcileMirror: false,
    });
    expect(listRes).toEqual({
      supported: true,
      botId: "devbot",
      mirrorDir: "~/.looper/bot-memories/devbot",
      documents: [
        {
          botId: "devbot",
          docKey: "MEMORY.md",
          tier: "tier2_hot_memory",
          sha256: "sha-v2",
          version: 2,
          chars: 36,
          lineCount: 2,
          updatedAt: "2026-12-23T10:00:00Z",
        },
        {
          botId: "devbot",
          docKey: "memory/release.md",
          tier: "tier3_topic",
          sha256: "sha-rel",
          version: 1,
          chars: 120,
          lineCount: 5,
          updatedAt: null,
        },
      ],
    });
    expect(requests[0].headers.authorization).toBe("Bearer op-secret-token");
    expect(requests[0].body).toEqual({ bot_id: "devbot", reconcile_mirror: false });

    const getRes = await getBotMemory({
      baseUrl,
      botId: "devbot",
      docKey: "MEMORY.md",
      historyLimit: 500, // clamped to 200
      reconcileMirror: true,
    });
    expect(getRes.supported).toBe(true);
    expect(getRes.exists).toBe(true);
    expect(getRes.document).toMatchObject({
      botId: "devbot",
      docKey: "MEMORY.md",
      tier: "tier2_hot_memory",
      version: 2,
      lineCount: 2,
      tombstones: [{ key: "old-rule" }],
    });
    expect(getRes.history).toHaveLength(1);
    expect(getRes.history[0]).toMatchObject({
      version: 2,
      batchId: "batch-1",
      prevSha256: "sha-v1",
      newSha256: "sha-v2",
      actor: "operator",
      sourceSession: "op-123",
    });
    expect(requests[1].body).toEqual({
      bot_id: "devbot",
      doc_key: "MEMORY.md",
      history_limit: 200,
      reconcile_mirror: true,
    });

    const updateRes = await updateBotMemory({
      baseUrl,
      botId: "devbot",
      docKey: "MEMORY.md",
      content: "# Updated\n",
      expectedVersion: 2,
      expectedSha256: "sha-v2",
      reason: "manual edit",
    });
    expect(updateRes.supported).toBe(true);
    expect(updateRes.document?.version).toBe(3);
    expect(updateRes.document?.sha256).toBe("sha-v3");
    expect(updateRes.guardrailEvents).toEqual([{ kind: "length_check", ok: true }]);
    expect(requests[2].body).toEqual({
      bot_id: "devbot",
      doc_key: "MEMORY.md",
      content: "# Updated\n",
      expected_version: 2,
      expected_sha256: "sha-v2",
      reason: "manual edit",
    });

    const undoRes = await undoBotMemory({
      baseUrl,
      botId: "devbot",
      docKey: "MEMORY.md",
      targetVersion: 2,
      batchId: "batch-1",
      reason: "revert edit",
    });
    expect(undoRes.supported).toBe(true);
    expect(undoRes.undoneBatchId).toBe("batch-1");
    expect(undoRes.restoredDocuments).toHaveLength(1);
    expect(undoRes.restoredDocuments[0].version).toBe(2);
    expect(requests[3].body).toEqual({
      bot_id: "devbot",
      doc_key: "MEMORY.md",
      target_version: 2,
      batch_id: "batch-1",
      reason: "revert edit",
    });

    const tidyRes = await runBotMemoryTidy({
      baseUrl,
      botId: "devbot",
      dryRun: false,
      force: true,
    });
    expect(tidyRes).toEqual({
      supported: true,
      botId: "devbot",
      dryRun: false,
      applied: true,
      batchId: "tidy-batch-7",
      actions: [{ op: "archive_line", line_hash: "h1" }],
      skippedActions: [{ op: "keep", reason: "active" }],
      removedLines: 3,
      totalLinesBefore: 42,
      reason: "compacted stale bullets",
    });
    expect(requests[4].body).toEqual({
      bot_id: "devbot",
      dry_run: false,
      force: true,
    });

    const convergeRes = await convergeBotMemories({ baseUrl, botId: "devbot" });
    expect(convergeRes).toEqual({
      supported: true,
      migratedSpecialists: 2,
      migratedLessons: 4,
      migratedScratchpads: 1,
      botsUpdated: ["manager", "devbot"],
    });
    expect(requests[5].body).toEqual({ bot_id: "devbot" });

    // Omitting botId sends an empty closed object {}
    await convergeBotMemories({ baseUrl });
    expect(requests[6].body).toEqual({});
  });

  it("extracts structured BotMemoryConflictError details on HTTP 409 conflict", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 409,
      body: {
        status: "error",
        error: {
          code: "conflict",
          message: "expected version 2, current version is 4",
          details: {
            reason: "version_mismatch",
            current_version: 4,
            current_sha256: "sha-v4",
            last_writer: "tidy_up",
          },
        },
      },
    }));

    let caught: unknown = null;
    try {
      await updateBotMemory({
        baseUrl,
        botId: "devbot",
        docKey: "MEMORY.md",
        content: "# Stale edit",
        expectedVersion: 2,
      });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(BotMemoryConflictError);
    const conflict = caught as BotMemoryConflictError;
    expect(conflict.statusCode).toBe(409);
    expect(conflict.code).toBe("conflict");
    expect(conflict.message).toContain("expected version 2");
    expect(conflict.reason).toBe("version_mismatch");
    expect(conflict.currentVersion).toBe(4);
    expect(conflict.currentSha256).toBe("sha-v4");
    expect(conflict.lastWriter).toBe("tidy_up");
  });

  it("degrades gracefully with supported=false on HTTP 404 or not_found for older servers", async () => {
    const { baseUrl } = await startMockServer((req) => {
      if (req.url === "/api/v1/bots/memories/converge") {
        // Also cover plain-text 404 responses from proxies/older servers
        return { status: 404, body: "Not Found" };
      }
      return {
        status: 404,
        body: {
          status: "error",
          error: { code: "not_found", message: `no POST ${req.url}` },
        },
      };
    });

    expect(await listBotMemories({ baseUrl, botId: "manager" })).toEqual({
      supported: false,
      botId: "manager",
      mirrorDir: "",
      documents: [],
    });
    expect(await getBotMemory({ baseUrl, botId: "manager", docKey: "MEMORY.md" })).toEqual({
      supported: false,
      exists: false,
      document: null,
      history: [],
    });
    expect(
      await updateBotMemory({
        baseUrl,
        botId: "manager",
        docKey: "MEMORY.md",
        content: "hello",
      }),
    ).toEqual({
      supported: false,
      document: null,
      guardrailEvents: [],
    });
    expect(await undoBotMemory({ baseUrl, botId: "manager", docKey: "MEMORY.md" })).toEqual({
      supported: false,
      restoredDocuments: [],
      undoneBatchId: null,
    });
    expect(await runBotMemoryTidy({ baseUrl, botId: "manager" })).toEqual({
      supported: false,
      botId: "manager",
      dryRun: true,
      applied: false,
      batchId: null,
      actions: [],
      skippedActions: [],
      removedLines: 0,
      totalLinesBefore: 0,
      reason: "",
    });
    expect(await convergeBotMemories({ baseUrl })).toEqual({
      supported: false,
      migratedSpecialists: 0,
      migratedLessons: 0,
      migratedScratchpads: 0,
      botsUpdated: [],
    });
  });

  it("handles non-existent document shell (exists=false, version=0) and validates inputs", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 200,
      body: {
        status: "ok",
        result: {
          exists: false,
          document: {
            bot_id: "manager",
            doc_key: "memory/notes.md",
            tier: "tier3_topic",
            content: "",
            sha256: "",
            version: 0,
            chars: 0,
            line_count: 0,
            writers: {},
            tombstones: [],
            last_write_at: null,
            updated_at: null,
          },
          history: [],
        },
      },
    }));

    const res = await getBotMemory({ baseUrl, botId: "manager", docKey: "memory/notes.md" });
    expect(res.supported).toBe(true);
    expect(res.exists).toBe(false);
    expect(res.document).toMatchObject({
      botId: "manager",
      docKey: "memory/notes.md",
      version: 0,
      sha256: "",
      content: "",
    });

    await expect(listBotMemories({ baseUrl, botId: "  " })).rejects.toThrow(/botId is required/);
    await expect(
      undoBotMemory({ baseUrl, botId: "manager", targetVersion: 0 }),
    ).rejects.toThrow(/targetVersion must be an integer >= 1/);
  });

  it("surfaces server 4xx/5xx validation errors with detail message", async () => {
    const { baseUrl } = await startMockServer(() => ({
      status: 400,
      body: {
        status: "error",
        error: {
          code: "invalid",
          message: "SOUL.md is read-only through operational memory update",
        },
      },
    }));

    await expect(
      updateBotMemory({
        baseUrl,
        botId: "manager",
        docKey: "SOUL.md",
        content: "tamper",
      }),
    ).rejects.toThrow(/SOUL\.md is read-only/);
  });
});
