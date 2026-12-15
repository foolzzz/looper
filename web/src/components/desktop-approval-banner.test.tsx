// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { DesktopApprovalBanner } from "@/components/desktop-approval-banner";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => vi.unstubAllGlobals());

it("renders nothing when desktop pending list is empty or endpoint is disabled (404)", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({ status: "error", error: { code: "not_found", message: "disabled" } }, { status: 404 }),
    ),
  );
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<DesktopApprovalBanner pollIntervalMs={60_000} />));
    expect(host.innerHTML).toBe("");
  } finally {
    act(() => root.unmount());
  }
});

it("renders pending grants and confirmations inline and submits approve/reject decisions", async () => {
  const calls: { url: string; body?: Record<string, unknown> }[] = [];
  let grants = [
    {
      grant_request_id: "g-101",
      bundle_id: "com.apple.Notes",
      scope: "control",
      owner_key: "manager:default",
      expires_at: 999999,
    },
  ];
  let confirmations = [
    {
      confirmation_id: "c-202",
      binding_hash: "bind-xyz",
      effect: "submit",
      bundle_id: "com.apple.Notes",
      ref: "e5",
      role: "AXButton",
      is_secure: true,
      requires_foreground: true,
      model_stated_purpose: "Submit form",
      bound_arguments: {},
      owner_key: "manager:default",
      expires_at: 999999,
    },
  ];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
      calls.push({ url: String(url), body });
      if (String(url) === "/api/v1/browser/desktop_pending_list") {
        return Response.json({ status: "ok", result: { grants, confirmations } });
      }
      if (String(url) === "/api/v1/browser/desktop_grant_decide") {
        grants = [];
        return Response.json({ status: "ok", result: { status: "ok" } });
      }
      if (String(url) === "/api/v1/browser/desktop_confirm") {
        confirmations = [];
        return Response.json({ status: "ok", result: { status: "ok" } });
      }
      return Response.json({ status: "error", error: { code: "not_found", message: "unexpected" } }, { status: 404 });
    }),
  );

  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(<DesktopApprovalBanner pollIntervalMs={60_000} />));
    expect(host.textContent).toContain("桌面控制待审批 (2)");
    expect(host.textContent).toContain("com.apple.Notes");
    expect(host.textContent).toContain("敏感输入");
    expect(host.textContent).toContain("Submit form");

    const approveGrant = [...host.querySelectorAll("button")].find((b) => b.textContent === "批准")!;
    await act(async () => approveGrant.click());
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_grant_decide" &&
          c.body?.grant_request_id === "g-101" &&
          c.body?.decision === "approve",
      ),
    ).toBe(true);

    const rejectConfirm = [...host.querySelectorAll("button")].find((b) => b.textContent === "拒绝")!;
    await act(async () => rejectConfirm.click());
    expect(
      calls.some(
        (c) =>
          c.url === "/api/v1/browser/desktop_confirm" &&
          c.body?.confirmation_id === "c-202" &&
          c.body?.decision === "reject" &&
          c.body?.expected_binding_hash === "bind-xyz",
      ),
    ).toBe(true);
    expect(host.innerHTML).toBe("");
  } finally {
    act(() => root.unmount());
  }
});
