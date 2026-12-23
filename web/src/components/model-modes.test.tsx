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

async function render(operator: boolean, selectedMode = mode, records: unknown[] = [], onApplied = () => {}) {
  root = createRoot(container);
  call.mockResolvedValueOnce({
    modes: [selectedMode], current_key: selectedMode.key, assignments: {}, matching_keys: [], operator,
  });
  if (operator) call.mockResolvedValueOnce({ records });
  await act(async () => root.render(<ModelModes uses={[]} revision={0} locked={false} onApplied={onApplied} />));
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

it("acknowledges side effects when editing an active custom mode and refreshes uses", async () => {
  const custom = { ...mode, key: "mode-1", name: "Custom", builtin: false, deviations: [] };
  const onApplied = vi.fn();
  await render(true, custom, [], onApplied);
  await act(async () => button("编辑").click());
  call.mockResolvedValueOnce({
    status: "needs_acknowledgement", mode: custom, affected_subscriptions: 1,
    running_steps: { worker: 0, reviewer: 0 }, unchanged_overrides: { total: 0 },
  });
  await act(async () => button("保存").click());
  expect(container.querySelector("dialog")?.open).toBe(true);
  expect(container.textContent).toContain("需重新确认的订阅 1");
  call.mockResolvedValueOnce(custom);
  call.mockResolvedValueOnce({ modes: [custom], current_key: custom.key, assignments: {}, matching_keys: [], operator: true });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => button("确认使用").click());
  expect(call).toHaveBeenCalledWith("/api/v1/model_modes/update",
    { name: "Custom", key: "mode-1", assignments: {}, acknowledge: true }, { signal: undefined });
  expect(onApplied).toHaveBeenCalledTimes(1);
});

it("renders built-in gemini mode alongside claude and deepseek as read-only and switchable", async () => {
  const deepseek = {
    key: "deepseek", name: "deepseek", builtin: true, usable: false, deviations: [],
    items: [{ use_id: "manager", profile_id: null, profile_name: "dsh/deepseek-flash", follows: null, reasons: ["profile_missing"] }],
  };
  const gemini = {
    key: "gemini", name: "gemini", builtin: true, usable: true, deviations: [],
    items: [
      { use_id: "manager", profile_id: "agent-neon", profile_name: "agy/gemini-4-neon-high", follows: null, reasons: [] },
      { use_id: "explorer", profile_id: "agent-carbon", profile_name: "agy/gemini-4-carbon-high", follows: null, reasons: [] },
      { use_id: "chat_router", profile_id: "agent-hydrogen", profile_name: "agy/gemini-4-hydrogen-medium", follows: null, reasons: [] },
    ],
  };
  const onApplied = vi.fn();
  root = createRoot(container);
  call.mockResolvedValueOnce({
    modes: [mode, deepseek, gemini], current_key: "claude", assignments: {}, matching_keys: [], operator: true,
  });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => root.render(<ModelModes uses={[]} revision={0} locked={false} onApplied={onApplied} />));

  expect(container.textContent).toContain("gemini");
  expect(container.textContent).toContain("Gemini 4 三档分层");
  expect(container.textContent).toContain("agy/gemini-4-neon-high");
  expect(container.textContent).toContain("agy/gemini-4-carbon-high");
  expect(container.textContent).toContain("agy/gemini-4-hydrogen-medium");
  // Built-in modes cannot be edited or deleted.
  expect([...container.querySelectorAll("button")].filter((el) => el.textContent === "编辑" || el.textContent === "删除")).toHaveLength(0);

  const geminiRow = [...container.querySelectorAll("li")].find((li) => li.querySelector("h3")?.textContent === "gemini")!;
  const switchBtn = [...geminiRow.querySelectorAll("button")].find((el) => el.textContent === "切换")!;
  expect(switchBtn.disabled).toBe(false);

  call.mockResolvedValueOnce({ status: "applied", mode: gemini });
  call.mockResolvedValueOnce({
    modes: [mode, deepseek, gemini], current_key: "gemini", active_key: "gemini", assignments: {}, matching_keys: [], operator: true,
  });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => switchBtn.click());

  expect(call).toHaveBeenCalledWith("/api/v1/model_modes/switch", { key: "gemini" }, { signal: undefined });
  expect(container.textContent).toContain("当前模式 gemini");
  expect(onApplied).toHaveBeenCalledTimes(1);
});

it("renders built-in deepseek-ark mode hint and switches cleanly", async () => {
  const deepseekArk = {
    key: "deepseek-ark", name: "deepseek-ark", builtin: true, usable: true, deviations: [],
    items: [
      { use_id: "manager", profile_id: "agent-ark", profile_name: "dsh/deepseek-ark", follows: null, reasons: [] },
    ],
  };
  const onApplied = vi.fn();
  root = createRoot(container);
  call.mockResolvedValueOnce({
    modes: [mode, deepseekArk], current_key: "claude", assignments: {}, matching_keys: [], operator: true,
  });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => root.render(<ModelModes uses={[]} revision={0} locked={false} onApplied={onApplied} />));

  expect(container.textContent).toContain("deepseek-ark");
  expect(container.textContent).toContain("DSH · Ark DeepSeek（OpenAI 协议）");
  const arkRow = [...container.querySelectorAll("li")].find((li) => li.querySelector("h3")?.textContent === "deepseek-ark")!;
  const switchBtn = [...arkRow.querySelectorAll("button")].find((el) => el.textContent === "切换")!;
  expect(switchBtn.disabled).toBe(false);

  call.mockResolvedValueOnce({ status: "applied", mode: deepseekArk });
  call.mockResolvedValueOnce({
    modes: [mode, deepseekArk], current_key: "deepseek-ark", active_key: "deepseek-ark", assignments: {}, matching_keys: [], operator: true,
  });
  call.mockResolvedValueOnce({ records: [] });
  await act(async () => switchBtn.click());

  expect(call).toHaveBeenCalledWith("/api/v1/model_modes/switch", { key: "deepseek-ark" }, { signal: undefined });
  expect(container.textContent).toContain("当前模式 deepseek-ark");
  expect(onApplied).toHaveBeenCalledTimes(1);
});
