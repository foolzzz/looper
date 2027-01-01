// @vitest-environment happy-dom
import { beforeEach, describe, expect, it } from "vitest";
import {
  clearWorkDraft,
  listWorkDraftScopes,
  readWorkDraft,
  WORK_DRAFT_MAX_BYTES,
  WORK_DRAFT_MAX_ENTRIES,
  writeWorkDraft,
} from "@/lib/work-draft-store";

describe("work-draft-store", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("persists, reads, and clears per-session drafts in localStorage", () => {
    writeWorkDraft("chat:sess_1", "Hello draft");
    expect(readWorkDraft("chat:sess_1")).toBe("Hello draft");
    expect(listWorkDraftScopes()).toEqual(["chat:sess_1"]);

    clearWorkDraft("chat:sess_1");
    expect(readWorkDraft("chat:sess_1")).toBe("");
    expect(listWorkDraftScopes()).toEqual([]);
  });

  it("enforces 32KB per-draft cap and 50-entry LRU eviction", () => {
    const oversized = "x".repeat(WORK_DRAFT_MAX_BYTES + 500);
    writeWorkDraft("big", oversized);
    expect(readWorkDraft("big").length).toBe(WORK_DRAFT_MAX_BYTES);

    window.localStorage.clear();
    for (let i = 0; i < WORK_DRAFT_MAX_ENTRIES + 5; i += 1) {
      writeWorkDraft(`scope_${i}`, `draft ${i}`, window.localStorage, 1000 + i);
    }
    const scopes = listWorkDraftScopes();
    expect(scopes).toHaveLength(WORK_DRAFT_MAX_ENTRIES);
    // Oldest 5 entries evicted
    expect(readWorkDraft("scope_0")).toBe("");
    expect(readWorkDraft("scope_4")).toBe("");
    expect(readWorkDraft(`scope_${WORK_DRAFT_MAX_ENTRIES + 4}`)).toBe(`draft ${WORK_DRAFT_MAX_ENTRIES + 4}`);
  });
});
