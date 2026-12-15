// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProactiveGovernanceCard } from "@/components/proactive-governance-card";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe("ProactiveGovernanceCard", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("renders the 1-click preset button, supports dry-run preview and applies atomically", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = JSON.parse(String(init?.body ?? "{}"));
      calls.push({ url, body });
      if (url === "/api/v1/proactive_delivery/apply_preset") {
        return Response.json({
          status: "ok",
          result: {
            applied: !body.dry_run,
            dry_run: Boolean(body.dry_run),
            preset: body.preset,
            changes: [
              { key: "delivery.enabled", before: null, after: "true", changed: true },
              { key: "morning_brief.enabled", before: "false", after: "true", changed: true },
              { key: "subscriptions.triage.enabled", before: null, after: "true", changed: true },
            ],
          },
        });
      }
      throw new Error(`Unexpected request: ${url}`);
    }));

    await act(async () => root.render(<ProactiveGovernanceCard />));

    const findBtn = (label: string) =>
      [...container.querySelectorAll("button")].find((b) => b.textContent?.includes(label)) as HTMLButtonElement;

    const primary = findBtn("启用数字员工主动治理预设（22:00–08:00 免打扰 · 每日 ≤5 条 · 工作日晨报）");
    expect(primary).toBeDefined();

    // Dry-run preview first
    const previewBtn = findBtn("预览变更（Dry-Run）");
    await act(async () => previewBtn.click());
    expect(calls).toEqual([{
      url: "/api/v1/proactive_delivery/apply_preset",
      body: {
        preset: "digital_employee_balanced",
        quiet_start_hour: 22,
        quiet_end_hour: 8,
        daily_dm_cap: 5,
        morning_brief_enabled: true,
        dry_run: true,
      },
    }]);
    expect(container.textContent).toContain("Dry-Run");
    expect(container.textContent).toContain("delivery.enabled");

    // Apply preset
    await act(async () => primary.click());
    expect(calls[1].body.dry_run).toBe(false);
    expect(container.textContent).toContain("已生效");
  });

  it("validates equal quiet hours client-side without issuing a request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => root.render(<ProactiveGovernanceCard />));

    const endInput = container.querySelector('input[id$="-quiet-end"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(endInput, "22");
      endInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const previewBtn = [...container.querySelectorAll("button")].find((b) => b.textContent?.includes("预览变更"))!;
    await act(async () => previewBtn.click());
    expect(fetchMock).not.toHaveBeenCalled();
    expect(container.querySelector("[role=alert]")?.textContent).toContain("不能相同");
  });

  it("previews and executes stale attention bulk-ack cleanly", async () => {
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = JSON.parse(String(init?.body ?? "{}"));
      calls.push({ url, body });
      if (url === "/api/v1/attention/acknowledge_stale") {
        return Response.json({
          status: "ok",
          result: {
            applied: !body.dry_run,
            dry_run: Boolean(body.dry_run),
            older_than_hours: body.older_than_hours,
            cutoff: "2026-12-12T00:00:00+00:00",
            batch_id: body.dry_run ? null : "batch12345678",
            count: 4,
            by_kind: { intents: 3, deliveries: 1 },
            acknowledged: [],
            skipped_sections: [],
          },
        });
      }
      throw new Error(`Unexpected request: ${url}`);
    }));

    await act(async () => root.render(<ProactiveGovernanceCard />));
    const archiveBtn = [...container.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("归档 72 小时前陈旧待办"),
    ) as HTMLButtonElement;
    expect(archiveBtn).toBeDefined();

    await act(async () => archiveBtn.click());
    expect(calls).toEqual([{
      url: "/api/v1/attention/acknowledge_stale",
      body: { older_than_hours: 72, dry_run: false },
    }]);
    expect(container.textContent).toContain("已归档 4 条超过 72 小时的陈旧待办");
    expect(container.textContent).toContain("batch123");
    expect(container.textContent).toContain("intents: 3");
  });
});
