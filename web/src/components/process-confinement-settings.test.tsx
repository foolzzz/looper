// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { ProcessConfinementSettings } from "@/components/process-confinement-settings";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => vi.unstubAllGlobals());

const view = {
  mode: "off", source: "default",
  host: { platform: "darwin", mechanism: "macos-seatbelt", self_check: "skipped", detail: "the switch is off" },
  policy: { applied_to_launches: true },
  exempt_projects: [{ project_id: "p1", name: "Demo", reason: "local debugging" }],
};

it("confirms before storing the mode", async () => {
  const requests: { path: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    requests.push({ path, body: JSON.parse(String(init.body)) });
    if (String(path).endsWith("/update")) {
      return Response.json({ status: "needs_confirmation", confirmation_id: "mode-confirmation",
        expires_in_seconds: 300, impact: "Store process confinement mode enforced?" }, { status: 202 });
    }
    if (String(path).endsWith("/confirm")) {
      return Response.json({ status: "ok", result: { ...view, mode: "enforced", source: "stored" } });
    }
    return Response.json({ status: "ok", result: view });
  }));
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ProcessConfinementSettings />));
    expect(requests.map((item) => item.path)).toEqual(["/api/v1/process_confinement/get"]);
    expect(host.textContent).toContain("Demo");
    expect(host.textContent).toContain("local debugging");
    await act(async () => host.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
    const save = [...host.querySelectorAll("button")].find((button) => button.textContent === "Save process confinement")!;
    await act(async () => save.click());
    expect(requests).toHaveLength(1);
    expect(host.querySelector('[role="dialog"]')?.textContent).toContain("new Worker and Reviewer subprocesses");
    const confirm = [...host.querySelectorAll("button")].find((button) => button.textContent === "Save"
      && button.closest('[role="dialog"]'))!;
    await act(async () => confirm.click());
    expect(requests[1]).toMatchObject({ path: "/api/v1/process_confinement/update", body: { mode: "enforced" } });
    const again = [...host.querySelectorAll("button")].find((button) => button.textContent === "Save"
      && button.closest('[role="dialog"]'))!;
    await act(async () => again.click());
    expect(requests[2].path).toBe("/api/v1/confirm");
    expect(host.textContent).toContain("Saved");
  } finally {
    act(() => root.unmount());
  }
});
