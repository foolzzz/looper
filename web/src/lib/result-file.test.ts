// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  downloadResultMarkdown,
  fileDeliveryDegradationText,
  fullResultMarkdown,
  resultFilename,
} from "@/lib/result-file";
import type { TaskDetail } from "@/lib/api";

afterEach(() => {
  vi.restoreAllMocks();
});

function sampleTask(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    task_id: "task-abc12345",
    goal_id: "goal-1",
    project_id: "proj-1",
    project_name: "Demo",
    name: "Quarterly Review",
    title: "Quarterly Review",
    requirement: "Analyze metrics",
    status: "completed",
    phase: "completed",
    work_dir: "/tmp/demo",
    config: {},
    origin_channel_id: "channel-lark_bot",
    result_summary: "# Final Report\n\nComplete analysis.",
    error: null,
    fail_kind: null,
    task_budget_usd: null,
    own_budget_usd: null,
    created_at: "2026-12-12T00:00:00Z",
    updated_at: "2026-12-12T00:05:00Z",
    completed_at: "2026-12-12T00:05:00Z",
    attempt_ended_at: "2026-12-12T00:05:00Z",
    steps: [],
    ...overrides,
  } as TaskDetail;
}

describe("result-file helpers", () => {
  it("sanitizes filenames safely and falls back to -result.md", () => {
    expect(resultFilename("task-abc12345", "Q4 / ../Report: Final?")).toBe("task-abc12345-Q4-Report-Final.md");
    expect(resultFilename("task-abc12345", "")).toBe("task-abc12345-result.md");
    expect(resultFilename("task-abc12345", "///...")).toBe("task-abc12345-result.md");
  });

  it("selects verbatim full markdown only for completed tasks", () => {
    const longStep = "# Long Step\n" + "x".repeat(2000);
    expect(fullResultMarkdown(sampleTask({ status: "running", result_summary: longStep }))).toBeNull();
    expect(fullResultMarkdown(sampleTask({ result_summary: "# Short\nok" }))).toBe("# Short\nok");
    expect(
      fullResultMarkdown(
        sampleTask({
          result_summary: "Brief summary",
          steps: [
            { step_index: 0, status: "verified", result: { summary: longStep } } as unknown as TaskDetail["steps"][number],
          ],
        }),
      ),
    ).toBe(longStep);
  });

  it("downloads a UTF-8 .md blob and revokes the object URL", () => {
    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:result-md");
    const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    const ok = downloadResultMarkdown(sampleTask({ title: "Risk Audit" }));
    expect(ok).toBe(true);
    expect(createUrl).toHaveBeenCalledTimes(1);
    const blob = createUrl.mock.calls[0][0] as Blob;
    expect(blob.type).toContain("text/markdown");
    expect(click).toHaveBeenCalledTimes(1);
    expect(revokeUrl).toHaveBeenCalledWith("blob:result-md");
  });

  it("surfaces degradation text for permission_missing, failed, and skipped_too_large only", () => {
    expect(fileDeliveryDegradationText(null)).toBeNull();
    expect(
      fileDeliveryDegradationText({
        state: "not_applicable",
        parts_sent: 0,
        parts_total: 0,
        chars_sent: 0,
        chars_total: 2000,
        in_progress: false,
        budget_seconds: null,
        wind_down_seconds: null,
        remaining_seconds: null,
        budget_exhausted: false,
        failed_message: null,
        file_delivery_status: "sent",
      }),
    ).toBeNull();
    expect(
      fileDeliveryDegradationText({
        state: "not_applicable",
        parts_sent: 0,
        parts_total: 0,
        chars_sent: 0,
        chars_total: 2000,
        in_progress: false,
        budget_seconds: null,
        wind_down_seconds: null,
        remaining_seconds: null,
        budget_exhausted: false,
        failed_message: null,
        file_delivery_status: "permission_missing",
      }),
    ).toContain("im:resource");
  });
});
