// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

import { ModelModes } from "@/components/model-modes";
import { callV1 } from "@/lib/v1";

vi.mock("@/lib/v1", async (original) => ({ ...await original<typeof import("@/lib/v1")>(), callV1: vi.fn() }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mode = {
  key: "claude", name: "claude", builtin: true, usable: true,
  deviations: [{ use_id: "worker", current_profile_name: "custom/worker", assigned_profile_name: "claude-code/opus" }],
  items: [{ use_id: "consult", profile_id: "opus", profile_name: "claude-code/opus", follows: "seat", reasons: [] as string[] }],
};

const container = document.createElement("div");
document.body.append(container);
let root: ReturnType<typeof createRoot>;
const call = vi.mocked(callV1);

afterEach(async () => {
  await act(async () => root.unmount());
  vi.resetAllMocks();
});

async function render(operator: boolean, selectedMode = mode, records: unknown[] = []) {
  root = createRoot(container);
  call.mockResolvedValueOnce({
    modes: [selectedMode], current_key: "claude", assignments: {}, matching_keys: [], operator,
  });
  if (operator) call.mockResolvedValueOnce({ records });
  await act(async () => root.render(<ModelModes uses={[]} revision={0} locked={false} onApplied={() => {}} />));
}

function button(text: string) {
  return [...container.querySelectorAll("button")].find((element) => element.textContent === text)!;
}

it("shows deviations and derived assignments while locking non-operator controls", async () => {
  await render(false);
  expect(container.textContent).toContain("当前模式 claude");
  expect(container.textContent).toContain("worker · 当前 custom/worker · 模式 claude-code/opus");
  expect(container.textContent).toContain("consult · claude-code/opus · 派生于 seat");
  expect(button("切换").disabled).toBe(true);
  expect(button("复制").disabled).toBe(true);
});

it("submits one acknowledgement containing each side effect", async () => {
  await render(true);
  call.mockResolvedValueOnce({
    status: "needs_acknowledgement", mode, affected_subscriptions: 2,
    running_steps: { worker: 1, reviewer: 3 }, unchanged_overrides: { total: 4 },
  });
  await act(async () => button("切换").click());
  expect(container.querySelector("dialog")?.open).toBe(true);
  expect(container.textContent).toContain("需重新确认的订阅 2");
  expect(container.textContent).toContain("Worker 1，Reviewer 3");
  expect(container.textContent).toContain("保留的覆盖 4");
  call.mockResolvedValueOnce({ status: "applied", mode });
  call.mockResolvedValueOnce({ modes: [mode], current_key: "claude", matching_keys: [], assignments: {}, operator: true });
  await act(async () => button("确认使用").click());
  expect(call).toHaveBeenCalledWith("/api/v1/model_modes/switch", { key: "claude", acknowledge: true }, { signal: undefined });
  expect(container.querySelector("dialog")?.open).toBe(false);
});

it("shows an unusable mode's reasons with its assignments collapsed", async () => {
  await render(true, {
    ...mode, usable: false,
    items: [{ ...mode.items[0], reasons: ["profile_missing"] }],
  });

  const details = container.querySelector("details")!;
  expect(details.open).toBe(false);
  expect(details.textContent).toContain("派生于 seat");
  const reason = [...container.querySelectorAll("li")].find((item) => item.textContent === "consult · profile_missing");
  expect(reason).toBeDefined();
  expect(reason?.closest("details")).toBeNull();
  expect(button("切换").disabled).toBe(true);
});


it("lists recent outside runs with choice source and writes the strict switch through update", async () => {
  await render(true, mode, [{
    id: 42, mode_selection: { outside_mode: true, mode_id: "claude", use_id: "worker", source: "operator" },
  }]);
  expect(container.textContent).toContain("Outside the mode · Operator");
  expect(call).toHaveBeenCalledWith("/api/v1/runs/list", { outside_mode: true, limit: 5 });
  const strict = { ...mode, strict: true };
  call.mockResolvedValueOnce(strict);
  call.mockResolvedValueOnce({ modes: [strict], current_key: "claude", assignments: {}, matching_keys: [], operator: true });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => button("严格限制代理选择：关").click());
  expect(call).toHaveBeenCalledWith("/api/v1/model_modes/update", { key: "claude", strict: true }, { signal: undefined });
  expect(button("严格限制代理选择：开").getAttribute("aria-pressed")).toBe("true");
});
