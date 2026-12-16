// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IncidentsPage } from "@/pages/incidents";
import { applyLocale } from "@/lib/i18n";
import { INCIDENTS_CHANGED_EVENT, type IncidentSummary, type SystemIncident } from "@/lib/api-incidents";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

function makeIncident(overrides: Partial<SystemIncident> = {}): SystemIncident {
  return {
    incident_id: "inc-1001",
    dedup_key: "status_checks:channel-lark:channel_down",
    source: "status_checks",
    component: "channel-lark",
    severity: "error",
    state: "open",
    summary: "Channel channel-lark: Down for 15 minutes",
    detail_json: JSON.stringify({ check_id: "channel_down:channel-lark", status: "fail", detail: "Down for 15 minutes" }),
    remediation: "Inspect channel credentials and restart looper serve.",
    occurrences: 4,
    first_seen_at: "2026-12-16T01:00:00Z",
    last_seen_at: "2026-12-16T02:30:00Z",
    acknowledged_at: null,
    acknowledged_by: null,
    resolved_at: null,
    resolution_note: null,
    ...overrides,
  };
}

function makeSummary(incidents: SystemIncident[]): IncidentSummary {
  const open = incidents.filter((i) => i.state === "open").length;
  const acknowledged = incidents.filter((i) => i.state === "acknowledged").length;
  const resolved = incidents.filter((i) => i.state === "resolved").length;
  return {
    open,
    acknowledged,
    resolved,
    active: open + acknowledged,
    latest_active: incidents.find((i) => i.state !== "resolved") ?? null,
  };
}

beforeEach(() => {
  window.localStorage.clear();
  applyLocale("zh");
});

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

it("renders incidents with filters, expandable details/remediation, and acknowledge/resolve actions", async () => {
  let rows: SystemIncident[] = [
    makeIncident(),
    makeIncident({
      incident_id: "inc-1002",
      dedup_key: "status_checks:gateway:warn",
      component: "gateway",
      severity: "warn",
      state: "acknowledged",
      summary: "Local gateway: auth_failures=2",
      remediation: "Check client credentials",
      occurrences: 2,
      acknowledged_at: "2026-12-16T02:00:00Z",
      acknowledged_by: "operator",
    }),
    makeIncident({
      incident_id: "inc-1003",
      dedup_key: "status_checks:process_confinement:fail",
      component: "process_confinement",
      severity: "critical",
      state: "resolved",
      summary: "Process confinement: restored",
      occurrences: 1,
      resolved_at: "2026-12-16T02:15:00Z",
      resolution_note: "Health check returned healthy",
    }),
  ];

  const changedListener = vi.fn();
  window.addEventListener(INCIDENTS_CHANGED_EVENT, changedListener);

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
    if (url.endsWith("/api/v1/incidents/list")) {
      const state = body.state as string | undefined;
      const filtered = state ? rows.filter((r) => r.state === state) : rows;
      return Response.json({ status: "ok", result: { incidents: filtered, summary: makeSummary(rows) } });
    }
    if (url.endsWith("/api/v1/incidents/acknowledge")) {
      const id = String(body.incident_id);
      rows = rows.map((r) =>
        r.incident_id === id
          ? { ...r, state: "acknowledged", acknowledged_at: "2026-12-16T03:00:00Z", acknowledged_by: "operator" }
          : r,
      );
      return Response.json({ status: "ok", result: { incident: rows.find((r) => r.incident_id === id) } });
    }
    if (url.endsWith("/api/v1/incidents/resolve")) {
      const id = String(body.incident_id);
      rows = rows.map((r) =>
        r.incident_id === id
          ? { ...r, state: "resolved", resolved_at: "2026-12-16T03:05:00Z", resolution_note: String(body.note ?? "") }
          : r,
      );
      return Response.json({ status: "ok", result: { incident: rows.find((r) => r.incident_id === id) } });
    }
    return Response.json({ status: "error", error: { code: "not_found", message: "unknown" } }, { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<IncidentsPage />));

    expect(host.textContent).toContain("故障与告警台账");
    expect(host.textContent).toContain("2 项活跃");
    expect(host.textContent).toContain("Channel channel-lark: Down for 15 minutes");
    expect(host.textContent).toContain("×4 次");

    // Expand raw details & remediation hint on first row.
    const detailBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find(
      (btn) => btn.textContent?.includes("详情"),
    )!;
    await act(async () => detailBtn.click());
    expect(host.textContent).toContain("修复建议");
    expect(host.textContent).toContain("Inspect channel credentials and restart looper serve.");
    expect(host.textContent).toContain('"check_id": "channel_down:channel-lark"');

    // Acknowledge first open incident.
    const ackBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find(
      (btn) => btn.textContent?.trim() === "确认",
    )!;
    await act(async () => ackBtn.click());
    expect(changedListener).toHaveBeenCalledTimes(1);

    // Filter to 已确认 and resolve one incident.
    const ackTab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(
      (tab) => tab.textContent?.includes("已确认"),
    )!;
    await act(async () => ackTab.click());
    expect(host.querySelectorAll("li")).toHaveLength(2);

    const resolveBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find(
      (btn) => btn.textContent?.trim() === "标记恢复",
    )!;
    await act(async () => resolveBtn.click());
    expect(changedListener).toHaveBeenCalledTimes(2);
    expect(host.querySelectorAll("li")).toHaveLength(1);
  } finally {
    window.removeEventListener(INCIDENTS_CHANGED_EVENT, changedListener);
    act(() => root.unmount());
  }
});

it("renders empty state and switches copy cleanly to English", async () => {
  applyLocale("en");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({
      status: "ok",
      result: { incidents: [], summary: { open: 0, acknowledged: 0, resolved: 0, active: 0, latest_active: null } },
    })),
  );
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<IncidentsPage />));
    expect(host.textContent).toContain("Incidents Ledger");
    expect(host.textContent).toContain("No system incidents recorded");
    const tabs = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].map((t) => t.textContent?.replace(/\d+$/, "").trim());
    expect(tabs).toEqual(["All", "Open", "Acknowledged", "Resolved"]);
  } finally {
    act(() => root.unmount());
  }
});

it("shows error state with retry button when API fails", async () => {
  let attempt = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      attempt += 1;
      if (attempt === 1) {
        return Response.json(
          { status: "error", error: { code: "unavailable", message: "incident ledger database is unavailable" } },
          { status: 503 },
        );
      }
      return Response.json({
        status: "ok",
        result: { incidents: [makeIncident()], summary: makeSummary([makeIncident()]) },
      });
    }),
  );
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<IncidentsPage />));
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("incident ledger database is unavailable");
    const retryBtn = [...host.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "重试")!;
    await act(async () => retryBtn.click());
    expect(host.textContent).toContain("Channel channel-lark: Down for 15 minutes");
  } finally {
    act(() => root.unmount());
  }
});
