// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { ProjectSandboxExemption } from "@/components/project-sandbox-exemption";
import type { Project } from "@/lib/api";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => vi.unstubAllGlobals());

const project = { project_id: "project-example", name: "Example" } as Project;

it("saves an exemption once and does not fetch on mount", async () => {
  const requests: { path: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit) => {
    requests.push({ path, body: JSON.parse(String(init.body)) });
    return Response.json({ status: "ok", result: {
      project_id: "project-example", exemption: "exempt", reason: "legacy runner" } });
  }));
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<ProjectSandboxExemption project={project} />));
    expect(requests).toEqual([]);
    const select = host.querySelector("select")!;
    await act(async () => {
      select.value = "exempt";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const reason = host.querySelector("input")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(reason, "legacy runner");
      reason.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const save = [...host.querySelectorAll("button")].find((button) => button.textContent === "Save sandbox exemption")!;
    await act(async () => save.click());
    expect(requests).toEqual([{ path: "/api/v1/project_sandbox/update", body: {
      project_id: "project-example", exemption: "exempt", reason: "legacy runner" } }]);
    expect(host.textContent).toContain("Sandbox exemption saved");
  } finally {
    act(() => root.unmount());
  }
});
