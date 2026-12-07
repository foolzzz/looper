import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  archiveOperatorSession,
  createOperatorSession,
  isOperatorRow,
  isOperatorThread,
  listManagerSessions,
  renameOperatorSession,
  restoreOperatorSession,
  type OperatorSessionRow,
} from "@/lib/operator-sessions";
import { callV1 } from "@/lib/v1";

vi.mock("@/lib/v1", () => ({ callV1: vi.fn() }));

const ROW: OperatorSessionRow = {
  key: "operator:web:op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d", kind: "operator", name: "发布排查", resident: true,
  last_active_at: "2026-12-08T16:55:40+00:00", context_tokens: null, cost_usd: 0.31, scope: null, retired: false,
  session_id: "op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d", state: "active", profile_id: null,
  created_at: "2026-12-08T15:10:00+00:00", name_updated_at: null, archived_at: null,
};

describe("operator session client", () => {
  beforeEach(() => vi.mocked(callV1).mockReset());

  it("recognizes only op-<32 hex> thread ids", () => {
    expect(isOperatorThread("op-3f2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d")).toBe(true);
    expect(isOperatorThread("session-abcd1234")).toBe(false);
    expect(isOperatorThread("op-zz2a9c0d4b1e4f6a8c7d2e1f0a9b8c7d")).toBe(false);
    expect(isOperatorThread("op-3f2a9c0d")).toBe(false);
  });

  it("distinguishes operator rows from the other session kinds", () => {
    expect(isOperatorRow(ROW)).toBe(true);
    expect(isOperatorRow({ ...ROW, kind: "main" })).toBe(false);
  });

  it("posts the contract's list request", async () => {
    vi.mocked(callV1).mockResolvedValue({ routing_enabled: false, sessions: [] });
    await listManagerSessions();
    expect(vi.mocked(callV1)).toHaveBeenCalledWith("/api/v1/manager_sessions/list", {}, undefined);
  });

  it("creates with a name and an explicit or null profile", async () => {
    vi.mocked(callV1).mockResolvedValue(ROW);
    await createOperatorSession("发布排查", "p-sonnet");
    expect(vi.mocked(callV1)).toHaveBeenLastCalledWith(
      "/api/v1/manager_sessions/create", { name: "发布排查", profile_id: "p-sonnet" }, undefined);
    await createOperatorSession("Weekly notes");
    expect(vi.mocked(callV1)).toHaveBeenLastCalledWith(
      "/api/v1/manager_sessions/create", { name: "Weekly notes", profile_id: null }, undefined);
  });

  it("renames with the session id and the new name", async () => {
    vi.mocked(callV1).mockResolvedValue({ ...ROW, previous_name: "old" });
    await renameOperatorSession(ROW.session_id, "new");
    expect(vi.mocked(callV1)).toHaveBeenCalledWith(
      "/api/v1/manager_sessions/rename", { session_id: ROW.session_id, name: "new" }, undefined);
  });

  it("archives and restores by session id", async () => {
    vi.mocked(callV1).mockResolvedValue(ROW);
    await archiveOperatorSession(ROW.session_id);
    expect(vi.mocked(callV1)).toHaveBeenLastCalledWith(
      "/api/v1/manager_sessions/archive", { session_id: ROW.session_id }, undefined);
    await restoreOperatorSession(ROW.session_id);
    expect(vi.mocked(callV1)).toHaveBeenLastCalledWith(
      "/api/v1/manager_sessions/restore", { session_id: ROW.session_id }, undefined);
  });

  it("forwards the abort signal on every operation", async () => {
    vi.mocked(callV1).mockResolvedValue(ROW);
    const controller = new AbortController();
    await listManagerSessions(controller.signal);
    expect(vi.mocked(callV1)).toHaveBeenLastCalledWith(
      "/api/v1/manager_sessions/list", {}, { signal: controller.signal });
  });
});
