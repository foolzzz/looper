// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it } from "vitest";
import { SandboxExemptBadge } from "@/components/sandbox-exempt-badge";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it("shows the exemption and its reason only when the project is exempt", () => {
  const host = document.createElement("div");
  const root = createRoot(host);
  act(() => root.render(<SandboxExemptBadge project={{ sandbox_exemption: "exempt", sandbox_exemption_reason: "legacy runner" }} />));
  const badge = host.querySelector("span");
  expect(badge?.textContent).toBe("Sandbox exempt");
  expect(badge?.getAttribute("title")).toBe("legacy runner");
  act(() => root.render(<SandboxExemptBadge project={{}} />));
  expect(host.textContent).toBe("");
  act(() => root.unmount());
});
