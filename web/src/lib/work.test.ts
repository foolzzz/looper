// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from "vitest";
import {
  fitWorkColumns,
  isArchivableTaskStatus,
  WORK_LEFT_COLUMN,
  workAttention,
  workProjectSub,
  workSelection,
  workStorage,
  workSubFromHash,
  workViewSub,
  type WorkTask,
} from "@/lib/work";

afterEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
});

describe("fitWorkColumns left column protection", () => {
  it("never squishes the left column below WORK_LEFT_COLUMN.min when rightOpen is false", () => {
    // Tight viewport with a reserved right attention column.
    expect(
      fitWorkColumns({
        viewportPx: 900,
        rootPx: 16,
        leftRem: 20,
        rightRem: 18,
        leftOpen: true,
        rightOpen: false,
        reservedPx: 320,
      }),
    ).toEqual({ leftRem: WORK_LEFT_COLUMN.min, rightRem: 0 });

    // Very narrow viewport without right column still respects WORK_LEFT_COLUMN.min.
    expect(
      fitWorkColumns({
        viewportPx: 640,
        rootPx: 16,
        leftRem: 20,
        rightRem: 18,
        leftOpen: true,
        rightOpen: false,
      }),
    ).toEqual({ leftRem: WORK_LEFT_COLUMN.min, rightRem: 0 });
  });

  it("still returns 0 for leftRem when leftOpen is false", () => {
    expect(
      fitWorkColumns({
        viewportPx: 1200,
        rootPx: 16,
        leftRem: 20,
        rightRem: 18,
        leftOpen: false,
        rightOpen: true,
      }),
    ).toEqual({ leftRem: 0, rightRem: 18 });
  });
});

describe("work route helpers and expandedProjects storage", () => {
  it("builds and parses project and embedded view sub-routes", () => {
    expect(workProjectSub("p-1")).toBe("project/p-1");
    expect(workProjectSub("p-1", "knowledge/d-2")).toBe("project/p-1/knowledge/d-2");
    expect(workViewSub("tasks", "", "project=p-1")).toBe("view/tasks?project=p-1");
    expect(workViewSub("dashboard")).toBe("view/dashboard");

    expect(workSelection("project/p-1/skills")).toEqual({
      kind: "project",
      projectId: "p-1",
      projectSub: "p-1/skills",
    });
    expect(workSelection("view/dashboard")).toEqual({
      kind: "view",
      page: "dashboard",
      sub: "",
      query: "",
    });
    expect(workSelection("view/tasks/t-1?tab=pipeline&step=w1")).toEqual({
      kind: "view",
      page: "tasks",
      sub: "t-1",
      query: "tab=pipeline&step=w1",
    });
  });

  it("maps internal hashes into Work sub-paths", () => {
    expect(workSubFromHash("#projects/p-1")).toBe("project/p-1");
    expect(workSubFromHash("#tasks/t-1")).toBe("task/t-1");
    expect(workSubFromHash("#tasks?project=p-1")).toBe("view/tasks?project=p-1");
    expect(workSubFromHash("#tasks/t-1?tab=pipeline&step=w1")).toBe("view/tasks/t-1?tab=pipeline&step=w1");
    expect(workSubFromHash("#schedules/s-1")).toBe("view/schedules/s-1");
    expect(workSubFromHash("#ledger?status=done")).toBe("view/ledger?status=done");
    expect(workSubFromHash("#gates?state=open")).toBe("view/gates?state=open");
    expect(workSubFromHash("#history/worker-1?task=t-1")).toBe("view/history/worker-1?task=t-1");
    expect(workSubFromHash("#settings/roles")).toBeNull();
    expect(workSubFromHash("#employee")).toBeNull();
    expect(workSubFromHash("#employee/governance")).toBeNull();
    expect(workSubFromHash("#work/manager")).toBe("manager");
    expect(workSubFromHash("https://example.test")).toBeNull();
  });

  it("persists and deduplicates expandedProjects in localStorage", () => {
    expect(workStorage.expandedProjects()).toEqual([]);
    workStorage.setExpandedProjects(["p-1", "p-2", "p-1", ""]);
    expect(workStorage.expandedProjects()).toEqual(["p-1", "p-2"]);
  });

  it("classifies draft and init tasks as unstarted instead of active", () => {
    const base: WorkTask = {
      task_id: "t-1",
      title: "Draft task",
      project_id: "p-1",
      project_name: "P1",
      status: "draft",
      group: "ready",
      last_activity_at: null,
      last_seq: null,
      waiting_gates: 0,
      needs_you: false,
      unseen: false,
    };
    expect(workAttention(base)).toBe("unstarted");
    expect(workAttention({ ...base, status: "init" })).toBe("unstarted");
    expect(workAttention({ ...base, status: "draft", waiting_gates: 1 })).toBe("needs_you");
    expect(workAttention({ ...base, status: "running" })).toBe("active");
    expect(workAttention({ ...base, status: "waiting" })).toBe("waiting");
    expect(workAttention({ ...base, status: "pending" })).toBe("waiting");
  });

  it("maps messages, memory, and intents hashes into embedded Work views while keeping top-level L1 pages out of Work", () => {
    expect(workSubFromHash("#messages?collection=all")).toBe("view/messages?collection=all");
    expect(workSubFromHash("#memory/cand-1")).toBe("view/memory/cand-1");
    expect(workSubFromHash("#intents")).toBe("view/intents");
    expect(workSubFromHash("#employee")).toBeNull();
    expect(workSubFromHash("#settings/providers")).toBeNull();
    expect(workSelection("view/messages?collection=all")).toEqual({
      kind: "view",
      page: "messages",
      sub: "",
      query: "collection=all",
    });
    expect(workSelection("view/memory/cand-1")).toEqual({
      kind: "view",
      page: "memory",
      sub: "cand-1",
      query: "",
    });
    expect(workSelection("view/intents")).toEqual({
      kind: "view",
      page: "intents",
      sub: "",
      query: "",
    });
  });

  it("allows archiving completed and non-active tasks while refusing active statuses", () => {
    for (const status of ["draft", "init", "stopped", "failed", "cancelled", "completed"]) {
      expect(isArchivableTaskStatus(status)).toBe(true);
    }
    for (const status of ["running", "waiting", "waiting_user", "pending", "assigned", undefined]) {
      expect(isArchivableTaskStatus(status)).toBe(false);
    }
  });
});
