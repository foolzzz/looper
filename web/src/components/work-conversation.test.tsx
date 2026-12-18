// @vitest-environment happy-dom
import { createWorkConversationStore, workConversationKey } from "@/lib/use-work-conversation-state";
import { act, useState, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  appendThinkingDelta,
  clearWorkComposerMemory,
  MAX_THINKING_CHARS,
  PlannerWorkConversation,
  settleLiveTools,
  taskConversationAddress,
  taskConversationHint,
  WorkConversation,
  type WorkConversationProps,
} from "@/components/work-conversation";
import { WorkPage } from "@/pages/work";

type Handler = (event: { kind: string; payload: Record<string, unknown> }) => void;

const api = vi.hoisted(() => ({
  fetchChatMessages: vi.fn(),
  fetchChatTargets: vi.fn(),
  sendChat: vi.fn(),
  streamChatReply: vi.fn(),
  stopChatReply: vi.fn(),
  fetchChatTurn: vi.fn(),
  fetchChatSettings: vi.fn(),
  watchChat: vi.fn(),
}));
const bridge = vi.hoisted(() => ({ real: null as typeof import("@/lib/api") | null }));
vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  bridge.real = real;
  return {
    ...real,
    fetchChatMessages: api.fetchChatMessages,
    fetchChatTargets: api.fetchChatTargets,
    sendChat: api.sendChat,
    streamChatReply: api.streamChatReply,
    stopChatReply: api.stopChatReply,
    fetchChatTurn: api.fetchChatTurn,
    fetchChatSettings: api.fetchChatSettings,
    watchChat: api.watchChat,
  };
});
vi.mock("@/lib/use-projects", () => ({
  useProjects: () => ({ projects: [{ project_id: "p", name: "Beta" }] }),
}));

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const planner = (taskId: string, canSend = true) => ({
  kind: "planner" as const,
  id: `planner-${taskId}`,
  can_send: canSend,
  task_id: taskId,
  name: taskId,
  status: "running",
});

function TaskPane({ taskId }: { taskId: string }) {
  return (
    <PlannerWorkConversation
      taskId={taskId}
      detail={{ title: "Task", status: "running", project_name: "Beta", group: "in_progress" }}
    />
  );
}

/** Same remount the page does with `key={taskId}`: the pane unmounts, the owner must not. */
function KeyedPane({ taskId }: { taskId: string }) {
  return (
    <PlannerWorkConversation
      key={taskId}
      taskId={taskId}
      detail={{ title: "Task", status: "running", project_name: "Beta", group: "in_progress" }}
    />
  );
}

describe("work conversation", () => {
  let container: HTMLDivElement;
  let root: Root;
  let emit: Handler;
  let done: (() => void) | undefined;

  const flush = () =>
    act(async () => {
      if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(1);
      else await new Promise((resolve) => setTimeout(resolve, 0));
    });
  const input = () => container.querySelector("textarea") as HTMLTextAreaElement;
  const type = (text: string) =>
    act(() => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
      setter.call(input(), text);
      input().dispatchEvent(new Event("input", { bubbles: true }));
    });
  const key = (name: string) =>
    act(() => {
      input().dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }));
    });
  const say = async (text: string) => {
    type(text);
    key("Enter");
    await flush();
  };
  const fire = async (kind: string, payload: Record<string, unknown> = {}) => {
    act(() => emit({ kind, payload }));
    await flush();
  };
  async function show(node: ReactNode) {
    await act(async () => { root.render(node); });
    await flush();
  }
  async function remount(node: ReactNode) {
    act(() => root.unmount());
    root = createRoot(container);
    await show(node);
  }

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    clearWorkComposerMemory();
    for (const fn of Object.values(api)) fn.mockReset();
    api.sendChat.mockResolvedValue({ correlation_id: "reply-correlation" });
    api.streamChatReply.mockImplementation((_url: string, onEvent: Handler, onDone?: () => void) => {
      emit = onEvent;
      done = onDone;
      return () => {};
    });
    api.fetchChatMessages.mockResolvedValue([]);
    api.fetchChatTargets.mockResolvedValue([planner("t1"), planner("t2")]);
    api.stopChatReply.mockResolvedValue({ state: "stopping", method: "interrupt" });
    api.fetchChatTurn.mockResolvedValue(null);
    api.fetchChatSettings.mockResolvedValue({ stop_enabled: false });
    api.watchChat.mockReturnValue(() => {});
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("uses Chinese interface text for Work conversation and queued composer", async () => {
    const props: WorkConversationProps = {
      identity: { kind: "manager" }, canSend: true, messages: [], history: "empty",
      draft: "下一条", onDraft: vi.fn(), staged: ["待发"], onStaged: vi.fn(),
      onSend: vi.fn(), replying: true,
    };
    await show(<WorkConversation {...props} />);
    expect(container.querySelector('section')?.getAttribute('aria-label')).toBe("对话");
    expect(input().placeholder).toBe("正在回复… 按 Enter 加入队列");
    expect(input().getAttribute('aria-label')).toBe("消息");
    expect(container.textContent).toContain("已排队 · 回复结束后发送");
    expect(container.querySelector('button[aria-label="加入队列"]')).not.toBeNull();
    expect(container.textContent).not.toMatch(/Queued|Queue|Edit/);
  });

  it("accepts external Planner and Manager adapters", async () => {
    const onSend = vi.fn();
    function Box() {
      const [draft, setDraft] = useState("");
      const [staged, setStaged] = useState<string[]>([]);
      const props: WorkConversationProps = {
        identity: { kind: "planner", taskId: "ext" },
        canSend: true,
        detail: { status: "running" },
        messages: [{ id: "m", role: "user", content: "kept" }],
        events: [
          { kind: "answer.delta", payload: { text: "streamed" } },
          { kind: "agent.tool", payload: { name: "shell", text: "hidden" } },
        ],
        history: "ready",
        draft,
        onDraft: setDraft,
        staged,
        onStaged: setStaged,
        onSend,
      };
      return <WorkConversation {...props} />;
    }
    await show(<Box />);
    expect(container.textContent).toContain("kept");
    expect(container.textContent).toContain("streamed");
    expect(container.textContent).not.toContain("hidden");
    await say("outside");
    expect(onSend).toHaveBeenCalledWith("outside");
    expect(api.sendChat).not.toHaveBeenCalled();

    await show(
      <WorkConversation
        identity={{ kind: "manager" }}
        canSend
        messages={[{ id: "m", role: "assistant", content: "nope" }]}
        history="ready"
        draft=""
        onDraft={() => {}}
        staged={[]}
        onStaged={() => {}}
        onSend={() => {}}
      />,
    );
    expect(container.querySelector("textarea")).not.toBeNull();
    expect(container.querySelector('[aria-label="任务管家模型"]')).toBeNull();
    expect(container.textContent).toContain("nope");
  });

  it("mounts the default Manager conversation on the manager selection", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      let result: unknown = {};
      if (path.includes("work_list")) result = { items: [], schedules: [], next_cursor: null };
      if (path.includes("task_conversations")) result = { enabled: true };
      const status = init?.method === "GET" ? 405 : 200;
      return new Response(JSON.stringify({ status: "ok", result }), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }));
    await show(<WorkPage sub="manager" onNavigate={() => {}} />);
    expect(container.querySelector('a[href="#chat"]')).toBeNull();
    expect(container.querySelector("textarea")).not.toBeNull();
    expect(api.watchChat).toHaveBeenCalledWith(localStorage.getItem("looper-chat-session-id"), expect.any(Function), "manager");
    expect(container.querySelector('[aria-label="任务管家模型"]')).toBeNull();
    expect(container.textContent).not.toContain("已接通");
    expect(container.textContent).toContain("还没有对话");
    expect(container.textContent).not.toContain(taskConversationHint("zh"));
    expect(container.textContent).not.toContain(taskConversationHint("en"));
    for (const state of ["unavailable", "ended", "handing_back", "before_start"] as const) {
      expect(container.textContent).not.toContain(taskConversationHint("zh", state));
      expect(container.textContent).not.toContain(taskConversationHint("en", state));
    }
  });

  it("names the Planner who answers a task, in Chinese and English, and sends there", async () => {
    expect(taskConversationHint("zh")).toBe("发给这个任务正在运行的规划者。它处理完手头这一轮才会看，没有固定回复时间。");
    expect(taskConversationHint("en")).toBe("This goes to the Planner running this task. It looks at the message after it finishes its current turn, and there is no fixed reply time.");
    expect(taskConversationAddress("t1")).toEqual({
      target: { kind: "planner", task_id: "t1" },
      threadId: "planner-t1",
    });
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain(taskConversationHint("zh"));
    expect(container.textContent).not.toContain("任务管家");
    await say("ask");
    const address = taskConversationAddress("t1");
    expect(api.sendChat).toHaveBeenCalledWith(
      "ask",
      address.threadId,
      expect.any(String),
      address.target,
      expect.anything(),
    );
  });

  it.each([
    ["unavailable", "规划者现在没在运行。消息发不出去，也不会把它唤醒。", "The Planner is not running. The message cannot be sent, and it will not wake the Planner."],
    ["ended", "任务已结束，这个任务的规划者不再接收消息。", "This task has ended, so its Planner no longer takes messages."],
    ["handing_back", "任务正在交还，这个任务的规划者暂时不接收消息。", "This task is being handed back, so its Planner is not taking messages for now."],
    ["before_start", "继续发送会追加到需求。点击「开始」后，这个任务的规划者才会启动。", "Further messages append to the requirement. This task's Planner starts only after you click Start."],
  ] as const)("derives the %s hint from the same task answerer in both languages", (state, zh, en) => {
    expect(taskConversationHint("zh", state)).toBe(zh);
    expect(taskConversationHint("en", state)).toBe(en);
    expect(zh).toContain("规划者");
    expect(zh).not.toContain("Planner");
    expect(zh).not.toContain("任务管家");
    expect(en).toContain("Planner");
    expect(en).not.toContain("任务管家");
  });

  it("tells a waiting task the truth about its planner", async () => {
    api.fetchChatTargets.mockResolvedValueOnce([planner("t1", true)]);
    await show(<PlannerWorkConversation taskId="t1" detail={{ group: "needs_you", status: "waiting" }} />);
    expect(input().disabled).toBe(false);
    expect(container.textContent).toContain(taskConversationHint("zh", "ready"));
    expect(container.textContent).not.toContain(taskConversationHint("zh", "unavailable"));

    api.fetchChatTargets.mockResolvedValueOnce([planner("wait-off", false)]);
    await remount(<PlannerWorkConversation taskId="wait-off" detail={{ group: "needs_you", status: "waiting" }} />);
    expect(input().disabled).toBe(true);
    expect(container.textContent).toContain(taskConversationHint("zh", "unavailable"));
    expect(container.textContent).not.toContain(taskConversationHint("zh", "ready"));
    expect(api.sendChat).not.toHaveBeenCalled();
  });

  it("sends the original text to the planner thread with the original message id", async () => {
    vi.spyOn(crypto, "randomUUID").mockReturnValue("11111111-1111-4111-8111-111111111111");
    await show(<TaskPane taskId="t1" />);
    await say("keep  this");
    expect(api.sendChat).toHaveBeenCalledWith(
      "keep  this",
      "planner-t1",
      "11111111-1111-4111-8111-111111111111",
      { kind: "planner", task_id: "t1" },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(api.fetchChatMessages).toHaveBeenCalledWith("planner-t1", expect.any(AbortSignal));
    expect(container.querySelector('[data-message-id="11111111-1111-4111-8111-111111111111"]')?.getAttribute("data-role")).toBe("user");
    expect(container.querySelector('[data-message-id="11111111-1111-4111-8111-111111111111:reply"]')?.getAttribute("data-role")).toBe("assistant");
    expect(container.querySelector("[data-identity]")?.getAttribute("data-identity")).toBe("planner:t1");
  });

  it("shows loading, empty, a failed read, and a retry that only reads again", async () => {
    let release!: (rows: unknown) => void;
    api.fetchChatMessages.mockReturnValue(new Promise((resolve) => { release = resolve; }));
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("正在加载对话…");
    await act(async () => { release([]); });
    await flush();
    expect(container.textContent).toContain("还没有对话");
    expect(container.textContent).toContain("仅显示最近的对话");

    api.fetchChatMessages.mockRejectedValueOnce(new Error("disk offline"));
    await show(<TaskPane taskId="t2" />);
    expect(container.textContent).toContain("对话读取失败");
    expect(container.textContent).toContain("disk offline");
    api.fetchChatMessages.mockResolvedValueOnce([]);
    const retry = [...container.querySelectorAll("button")].find((button) => button.textContent === "重试");
    expect(retry).toBeTruthy();
    await act(async () => { retry!.click(); });
    await flush();
    expect(api.sendChat).not.toHaveBeenCalled();
    expect(container.textContent).toContain("还没有对话");
    expect(api.fetchChatMessages.mock.calls.filter((call) => call[0] === "planner-t2").length).toBeGreaterThanOrEqual(2);
  });

  it("reports an invalid history payload and a missing task without reading", async () => {
    api.fetchChatMessages.mockResolvedValueOnce(undefined);
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("对话读取失败");
    expect(container.textContent).toContain("服务器返回了无效的对话消息。");

    api.fetchChatMessages.mockClear();
    api.fetchChatTargets.mockClear();
    await show(<PlannerWorkConversation taskId="gone" missing />);
    expect(container.textContent).toContain("任务不存在");
    expect(container.querySelector("textarea")).toBeNull();
    expect(api.fetchChatMessages).not.toHaveBeenCalled();
    expect(api.fetchChatTargets).not.toHaveBeenCalled();
  });

  it("disables sending until this task's planner can send", async () => {
    let release!: (targets: unknown) => void;
    api.fetchChatTargets.mockReturnValue(new Promise((resolve) => { release = resolve; }));
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("正在检查对话可用性");
    expect(input().disabled).toBe(true);
    await act(async () => { release([planner("t1")]); });
    await flush();
    expect(input().disabled).toBe(false);
    expect(container.textContent).not.toContain("正在检查对话可用性");

    api.fetchChatTargets.mockRejectedValueOnce(new Error("catalog offline"));
    await remount(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("catalog offline");
    expect(input().disabled).toBe(true);

    api.fetchChatTargets.mockRejectedValueOnce(new Error("  "));
    await remount(<TaskPane taskId="t2" />);
    expect(container.textContent).toContain("无法检查对话可用性");
    expect(input().disabled).toBe(true);

    api.fetchChatTargets.mockResolvedValueOnce([planner("other")]);
    await remount(<PlannerWorkConversation taskId="t1" detail={{ group: "in_progress", status: "running" }} />);
    expect(container.textContent).toContain(taskConversationHint("zh", "unavailable"));
    expect(container.textContent).toContain("规划者现在没在运行。消息发不出去，也不会把它唤醒。");
    expect(container.textContent).not.toContain("任务管家");
    expect(input().disabled).toBe(true);
    expect(container.querySelector('a[href="#chat"]')).toBeNull();

    api.fetchChatTargets.mockResolvedValueOnce([planner("t1", false)]);
    await remount(<PlannerWorkConversation taskId="t1" detail={{ group: "in_progress", status: "running" }} />);
    expect(container.textContent).toContain("规划者现在没在运行。消息发不出去，也不会把它唤醒。");
    expect(container.textContent).not.toContain("任务已结束");
    expect(container.textContent).not.toContain("任务管家");
    expect(input().disabled).toBe(true);

    api.fetchChatTargets.mockResolvedValueOnce([planner("t1", true)]);
    await remount(<PlannerWorkConversation taskId="t1" detail={{ group: "completed", status: "completed" }} />);
    expect(input().disabled).toBe(false);
    expect(container.querySelector("[data-task-status]")?.getAttribute("data-task-status")).toBe("completed");
    expect(container.querySelector("[data-identity]")?.getAttribute("data-identity")).toBe("planner:t1");
  });

  it.each([
    ["ended", "completed"],
    ["ended", "failed"],
    ["ended", "cancelled"],
    ["ended", "stopped"],
    ["handing_back", "handing_back"],
  ] as const)("shows the Chinese %s hint when %s cannot send", async (state, status) => {
    api.fetchChatTargets.mockResolvedValueOnce([{ ...planner("t1", false), status }]);
    await show(<PlannerWorkConversation taskId="t1" detail={{ group: "attention", status }} />);
    expect(input().disabled).toBe(true);
    expect(container.textContent).toContain(taskConversationHint("zh", state));
    expect(container.textContent).not.toContain("任务管家");
    expect(container.textContent).not.toContain(taskConversationHint("en", state));
    expect(container.textContent).not.toContain("Planner");
  });

  it("rechecks sending after background start and stop without dropping unsent input", async () => {
    api.fetchChatTargets.mockResolvedValueOnce([planner("t1", false)]);
    await show(<PlannerWorkConversation taskId="t1" detail={{ group: "ready", status: "init" }} />);
    expect(input().disabled).toBe(true);
    await show(<PlannerWorkConversation taskId="t1" detail={{ group: "in_progress", status: "running" }} />);
    expect(input().disabled).toBe(false);
    type("keep this draft");
    api.fetchChatTargets.mockResolvedValueOnce([planner("t1", false)]);
    await show(<PlannerWorkConversation taskId="t1" detail={{ group: "attention", status: "stopped" }} />);
    expect(input().disabled).toBe(true);
    expect(input().value).toBe("keep this draft");
    expect(api.fetchChatTargets).toHaveBeenCalledTimes(3);
    expect(api.sendChat).not.toHaveBeenCalled();
  });

  it("checks planner availability once and does not poll a turn", async () => {
    vi.useFakeTimers();
    await show(<TaskPane taskId="t1" />);
    expect(api.fetchChatTargets).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(api.fetchChatTargets).toHaveBeenCalledTimes(1);
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("applies a delta, a phase and an empty final, and sends the queue once when answered", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("ask");
    await fire("answer.delta", { text: "partial" });
    await fire("agent.phase", { label: "Thinking" });
    expect(container.querySelector("[data-phase]")?.textContent).toBe("Thinking");
    await fire("answer.final", { text: "", outcome: "answered" });
    expect(container.textContent).toContain("partial");
    expect(container.textContent).not.toContain("已完成。");
    expect(container.querySelector("[data-phase]")).toBeNull();

    await say("first");
    await say("a");
    await say("b");
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    await fire("answer.final", { text: "ok", outcome: "answered" });
    expect(api.sendChat).toHaveBeenCalledTimes(3);
    expect(api.sendChat.mock.calls[2][0]).toBe("a\n\nb");
    expect(api.sendChat.mock.calls[2][1]).toBe("planner-t1");
    expect(api.sendChat.mock.calls[2][3]).toEqual({ kind: "planner", task_id: "t1" });
    await fire("answer.final", { text: "again", outcome: "answered" });
    expect(api.sendChat).toHaveBeenCalledTimes(3);
  });

  it("uses Done when a final arrives with no streamed text", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("ask");
    await fire("answer.final", { text: "" });
    expect(container.textContent).toContain("已完成。");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
  });

  it.each(["failed", "stopped", "confirm"] as const)("returns the queue and does not resend when the outcome is %s", async (outcome) => {
    await show(<TaskPane taskId="t1" />);
    await say("first");
    await say("queued");
    await fire("answer.final", { text: "end", outcome });
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(input().value).toBe("queued");
    if (outcome === "stopped") expect(container.textContent).toContain("已停止");
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
  });

  it("returns the queue when the stream ends without a final", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("first");
    await say("queued");
    await act(async () => { done?.(); });
    await flush();
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(input().value).toBe("queued");
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("shows that the reply stream disconnected when it ends without a final", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("first");
    await fire("answer.delta", { text: "half answer" });
    await say("queued");
    await act(async () => { done?.(); });
    await flush();
    expect(container.textContent).toContain("回复流已断开，服务端可能仍在运行");
    expect(container.textContent).toContain("half answer");
    expect(container.textContent).toContain("first");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(input().value).toBe("queued");
    expect(container.querySelector('button[aria-label^="Stop"]')).toBeNull();
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();

    await say("next");
    await fire("answer.final", { text: "done", outcome: "answered" });
    await act(async () => { done?.(); });
    await flush();
    expect(container.textContent).toContain("done");
    expect(container.textContent).not.toContain("回复流已断开，服务端可能仍在运行");
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    expect(api.stopChatReply).not.toHaveBeenCalled();
  });

  it("puts a rejected send back into the draft and does not retry it", async () => {
    api.sendChat.mockRejectedValueOnce(new Error("planner stopped"));
    await show(<TaskPane taskId="t1" />);
    await say("hello");
    expect(container.textContent).toContain("planner stopped");
    expect(input().value).toBe("hello");
    expect(container.querySelector('[data-role="user"]')).toBeNull();
    expect(api.sendChat).toHaveBeenCalledTimes(1);

    api.sendChat.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await say("again");
    expect(container.textContent).toContain("连接失败，请检查服务器是否运行。");
    expect(input().value).toBe("again");
    expect(api.sendChat).toHaveBeenCalledTimes(2);
  });

  it("does not stop or follow a planner turn", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("ask");
    expect(container.querySelector('button[aria-label^="Stop"]')).toBeNull();
    expect(input().getAttribute("placeholder")).not.toContain("Esc stops");
    key("Escape");
    type("/stop");
    key("Enter");
    await flush();
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
    expect(api.sendChat).toHaveBeenCalledTimes(1);
  });

  it("cancels only the client when the task changes and ignores the old turn", async () => {
    let resolve!: (value: { correlation_id: string }) => void;
    api.sendChat.mockReturnValueOnce(new Promise((settle) => { resolve = settle; }));
    await show(<TaskPane taskId="t1" />);
    await say("from A");
    const signal = api.sendChat.mock.calls[0][4].signal as AbortSignal;
    await show(<TaskPane taskId="t2" />);
    expect(signal.aborted).toBe(true);
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(input().value).toBe("");
    expect(container.textContent).not.toContain("from A");
    expect(container.querySelector("[data-identity]")?.getAttribute("data-identity")).toBe("planner:t2");
    await act(async () => { resolve({ correlation_id: "late" }); });
    await flush();
    expect(api.streamChatReply).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
  });

  it("ignores a late failure and a late stream event from the previous task", async () => {
    let reject!: (error: Error) => void;
    api.sendChat.mockReturnValueOnce(new Promise((_resolve, fail) => { reject = fail; }));
    await show(<TaskPane taskId="t1" />);
    await say("from A");
    await show(<TaskPane taskId="t2" />);
    await act(async () => { reject(new Error("old failure")); });
    await flush();
    expect(container.textContent).not.toContain("old failure");
    expect(input().value).toBe("");

    await say("from B");
    const late = emit;
    const lateDone = done;
    await show(<TaskPane taskId="t1" />);
    act(() => late({ kind: "answer.delta", payload: { text: "LEAK" } }));
    act(() => late({ kind: "answer.final", payload: { text: "LEAKED", outcome: "failed" } }));
    act(() => lateDone?.());
    await flush();
    expect(container.textContent).not.toContain("LEAK");
    expect(container.textContent).not.toContain("from B");
    expect(api.stopChatReply).not.toHaveBeenCalled();
    expect(api.fetchChatTurn).not.toHaveBeenCalled();
  });

  it("does not execute message html or treat an unknown role or event as a person", async () => {
    window.alert = vi.fn();
    api.fetchChatMessages.mockResolvedValueOnce([
      { message_id: "u", role: "user", content: '<img src="x" onerror="alert(1)">', created_at: "2026-11-25T00:00:00Z" },
      { message_id: "a", role: "assistant", content: "<script>alert(1)</script>", created_at: "2026-11-25T00:00:01Z" },
      { message_id: "t", role: "tool", content: "tool body", created_at: "2026-11-25T00:00:02Z" },
      { message_id: "e", role: "event", content: "event body", created_at: "2026-11-25T00:00:03Z" },
    ]);
    await show(<TaskPane taskId="t1" />);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(window.alert).not.toHaveBeenCalled();
    expect(container.querySelector('[data-role="user"]')?.textContent).toContain("<img");
    expect(container.querySelector('[data-role="tool"]')?.getAttribute("data-role")).toBe("tool");
    expect(container.querySelector('[data-role="event"]')?.getAttribute("data-role")).toBe("event");
    expect(container.querySelector('[data-message-id="t"]')?.getAttribute("data-role")).not.toBe("user");
    expect(container.querySelector('[data-message-id="t"]')?.getAttribute("data-role")).not.toBe("assistant");

    await say("hi");
    await fire("agent.tool", { name: "shell", text: "rm -rf payload" });
    await fire("weird.kind", { text: "forced user" });
    const roles = [...container.querySelectorAll("[data-role]")].map((node) => node.getAttribute("data-role"));
    expect(roles.filter((role) => role === "user" || role === "assistant")).toEqual(["user", "assistant", "user", "assistant"]);
    expect(container.textContent).not.toContain("rm -rf payload");
    expect(container.textContent).not.toContain("forced user");
  });

  it("restores a draft per task and still sends when storage throws", async () => {
    await show(<TaskPane taskId="t1" />);
    type("draft one");
    await flush();
    act(() => root.unmount());
    root = createRoot(container);
    await show(<TaskPane taskId="t1" />);
    expect(input().value).toBe("draft one");
    await show(<TaskPane taskId="t2" />);
    expect(input().value).toBe("");
    await show(<TaskPane taskId="t1" />);
    expect(input().value).toBe("draft one");

    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("blocked"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("full"); });
    await show(<TaskPane taskId="t2" />);
    await say("still sends");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(api.sendChat.mock.calls[0][0]).toBe("still sends");
    expect(api.sendChat.mock.calls[0][3]).toEqual({ kind: "planner", task_id: "t2" });
  });

  // happy-dom binds Storage methods onto the instance, so a prototype spy never runs.
  function blockStorage(mode: "disabled" | "full"): () => void {
    const backing = new Map<string, string>();
    if (mode === "full") {
      const seed = createWorkConversationStore();
      const key = workConversationKey({ kind: "planner", taskId: "t1" });
      backing.set(key, JSON.stringify({ ...seed.read(key), draft: "stale draft", staged: ["stale queued"] }));
    }
    const fail = () => {
      throw new DOMException(mode === "full" ? "quota" : "disabled", mode === "full" ? "QuotaExceededError" : "SecurityError");
    };
    const storage = window.sessionStorage;
    const previous = { getItem: storage.getItem, setItem: storage.setItem, removeItem: storage.removeItem };
    const define = (name: keyof typeof previous, value: unknown) => {
      Object.defineProperty(storage, name, { value, writable: true, configurable: true });
    };
    define("getItem", (key: string) => {
      if (mode === "disabled") fail();
      return backing.get(String(key)) ?? null;
    });
    define("setItem", (key: string, value: string) => {
      if (mode === "disabled" || mode === "full") fail();
      backing.set(String(key), String(value));
    });
    define("removeItem", (key: string) => {
      if (mode === "disabled") fail();
      backing.delete(String(key));
    });
    return () => {
      define("getItem", previous.getItem);
      define("setItem", previous.setItem);
      define("removeItem", previous.removeItem);
    };
  }

  it.each(["disabled", "full"] as const)("keeps A's draft when storage is %s across a switch to B and back", async (mode) => {
    const restore = blockStorage(mode);
    try {
      await show(<KeyedPane taskId="t1" />);
      if (mode === "full") expect(input().value).toBe("stale draft");
      type("fresh draft");
      await show(<KeyedPane taskId="t2" />);
      expect(input().value).not.toBe("fresh draft");
      type("beta draft");
      await show(<KeyedPane taskId="t1" />);
      expect(input().value).toBe("fresh draft");
      await show(<KeyedPane taskId="t2" />);
      expect(input().value).toBe("beta draft");
    } finally {
      restore();
    }
  });

  it.each(["disabled", "full"] as const)("keeps A's queued message when storage is %s across a switch to B and back", async (mode) => {
    const restore = blockStorage(mode);
    try {
      await show(<KeyedPane taskId="t1" />);
      await say("ask");
      await say("fresh queued");
      expect(container.textContent).toContain("fresh queued");
      expect(container.textContent).toContain("已排队");
      await show(<KeyedPane taskId="t2" />);
      expect(container.textContent).not.toContain("fresh queued");
      await show(<KeyedPane taskId="t1" />);
      expect(container.textContent).toContain("fresh queued");
      expect(container.textContent).not.toContain("stale queued");
      expect(api.sendChat).toHaveBeenCalledTimes(1);
      expect(api.stopChatReply).not.toHaveBeenCalled();
    } finally {
      restore();
    }
  });

  it("shows the turn when a send succeeds after history failed", async () => {
    api.fetchChatMessages.mockRejectedValueOnce(new Error("disk offline"));
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("对话读取失败");
    expect(container.textContent).toContain("disk offline");
    await say("visible ask");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-role="user"]')?.textContent).toContain("visible ask");
    await fire("answer.delta", { text: "visible answer" });
    expect(container.textContent).toContain("visible answer");
    expect(container.querySelector('[data-role="assistant"]')?.textContent).toContain("visible answer");
    expect(container.textContent).toContain("对话读取失败");
  });

  it("keeps the turn visible when history fails after the send", async () => {
    let rejectHistory!: (error: Error) => void;
    api.fetchChatMessages.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectHistory = reject; }));
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("正在加载对话…");
    await say("sent during load");
    expect(container.querySelector('[data-role="user"]')?.textContent).toContain("sent during load");
    await act(async () => { rejectHistory(new Error("late disk")); });
    await flush();
    expect(container.textContent).toContain("对话读取失败");
    expect(container.textContent).toContain("late disk");
    expect(container.querySelector('[data-role="user"]')?.textContent).toContain("sent during load");
    await fire("answer.delta", { text: "still streaming" });
    expect(container.textContent).toContain("still streaming");
    expect(api.sendChat).toHaveBeenCalledTimes(1);
  });

  it("uses neutral message and send controls beside the Work accent", async () => {
    api.fetchChatMessages.mockResolvedValueOnce([
      { message_id: "u1", role: "user", content: "earlier", created_at: "2026-11-25T00:00:00Z" },
    ]);
    await show(<TaskPane taskId="t1" />);
    const earlier = container.querySelector('[data-role="user"] > div');
    expect(earlier?.className ?? "").not.toContain("bg-primary");
    expect(earlier?.className).toContain("bg-muted/70");
    type("ready");
    const send = container.querySelector('button[aria-label="发送"]');
    expect(send?.className ?? "").not.toContain("bg-primary");
    expect(send?.className).toContain("rounded-full");
    await say("go");
    const sent = container.querySelector('[data-message-id][data-role="user"] > div');
    expect(sent?.className ?? "").not.toContain("bg-primary");
    type("later");
    const queue = container.querySelector('button[aria-label="加入队列"]');
    expect(queue?.textContent).toBe("加入队列");
    expect(queue?.className ?? "").not.toContain("bg-primary");
    expect(queue?.className).toContain("border-border");
  });

  it("sends a planner turn over HTTP and reads that turn back", async () => {
    const posts: { url: string; body: Record<string, unknown> }[] = [];
    let sent = false;
    const saved = [
      { message_id: "user-1", role: "user", content: "ship it", created_at: "2026-11-25T00:00:00Z" },
      { message_id: "user-1:reply", role: "assistant", content: "shipped", created_at: "2026-11-25T00:00:01Z" },
    ];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      posts.push({ url: String(url), body });
      const path = String(url);
      if (path.endsWith("/targets")) return json({ targets: [planner("t1")] });
      if (path.endsWith("/messages")) return json({ messages: sent ? saved : [] });
      if (path.endsWith("/send")) {
        sent = true;
        return json({ correlation_id: "corr-1" });
      }
      if (path.endsWith("/reply_events")) {
        const stream = new ReadableStream({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(
              'event: answer.delta\ndata: {"text":"ship"}\n\nevent: answer.final\ndata: {"text":"shipped","outcome":"answered"}\n\n',
            ));
            controller.close();
          },
        });
        return new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      return json({});
    }));
    const real = bridge.real!;
    api.fetchChatMessages.mockImplementation((sessionId: string, signal?: AbortSignal, managerId?: string) =>
      real.fetchChatMessages(sessionId, signal, managerId));
    api.fetchChatTargets.mockImplementation((signal?: AbortSignal) => real.fetchChatTargets(signal));
    api.sendChat.mockImplementation((...args: Parameters<typeof real.sendChat>) => real.sendChat(...args));
    api.streamChatReply.mockImplementation((...args: Parameters<typeof real.streamChatReply>) => real.streamChatReply(...args));
    api.stopChatReply.mockImplementation((...args: Parameters<typeof real.stopChatReply>) => real.stopChatReply(...args));
    api.fetchChatTurn.mockImplementation((...args: Parameters<typeof real.fetchChatTurn>) => real.fetchChatTurn(...args));

    await show(<TaskPane taskId="t1" />);
    const firstRead = posts.find((post) => post.url.endsWith("/messages"));
    expect(firstRead?.body).toEqual({ session_id: "planner-t1" });
    expect(firstRead?.body).not.toHaveProperty("before");
    expect(firstRead?.body).not.toHaveProperty("cursor");
    expect(firstRead?.body).not.toHaveProperty("manager");

    await say("ship it");
    for (let i = 0; i < 8; i += 1) await flush();
    expect(container.textContent).toContain("shipped");
    const send = posts.find((post) => post.url.endsWith("/send"));
    expect(send?.body).toMatchObject({
      text: "ship it",
      session_id: "planner-t1",
      target: { kind: "planner", task_id: "t1" },
    });
    expect(typeof send?.body.message_id).toBe("string");
    expect(send?.body).not.toHaveProperty("before");
    expect(posts.some((post) => post.url.includes("/stop") || post.url.endsWith("/turn"))).toBe(false);

    posts.length = 0;
    act(() => root.unmount());
    root = createRoot(container);
    await show(<TaskPane taskId="t1" />);
    expect(container.textContent).toContain("shipped");
    expect(posts.find((post) => post.url.endsWith("/messages"))?.body).toEqual({ session_id: "planner-t1" });
  });

  it("enables steer and priority-front queue fallback on Planner and task conversations", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("turn 1");

    // First queue a normal message via Enter.
    await say("normal queued");
    expect(container.textContent).toContain("normal queued");

    // While canSteer is false, Ctrl+Enter prioritizes the new draft at index 0 ahead of queued messages with notice.
    type("urgent planner note");
    const ev = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true });
    act(() => { input().dispatchEvent(ev); });
    await flush();
    expect(ev.defaultPrevented).toBe(true);
    expect(api.sendChat).toHaveBeenCalledTimes(1);
    expect(input().value).toBe("");
    const queuedItems = [...container.querySelectorAll("ul li span")].map((el) => el.textContent);
    expect(queuedItems).toEqual(["urgent planner note", "normal queued"]);
    expect(container.textContent).toContain("当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送");

    // When backend announces can_steer=true via turn.started, Planner supports live delivery=steer.
    await fire("turn.started", { can_stop: false, can_steer: true });
    const mergeBtn = [...container.querySelectorAll("button")].find((b) => b.textContent === "立即并入") as HTMLButtonElement;
    expect(mergeBtn).toBeTruthy();
    type("live planner steer");
    act(() => mergeBtn.click());
    await flush();
    expect(api.sendChat).toHaveBeenCalledTimes(2);
    expect(api.sendChat.mock.calls[1][3]).toEqual({ kind: "planner", task_id: "t1" });
    expect(api.sendChat.mock.calls[1][4]).toMatchObject({ delivery: "steer" });

    // TaskWorkConversation / task identity also passes canSteer & onSteer through to ChatComposer.
    const onSteer = vi.fn();
    await remount(
      <WorkConversation
        identity={{ kind: "task", taskId: "t1" }}
        canSend
        messages={[]}
        history="empty"
        replying
        canSteer
        onSteer={onSteer}
        draft="task steer draft"
        onDraft={() => {}}
        staged={[]}
        onStaged={() => {}}
        onSend={() => {}}
      />,
    );
    expect(input().placeholder).toMatch(/Enter 排队，(Ctrl|⌘)\+Enter 立即并入/);
    expect([...container.querySelectorAll("button")].find((b) => b.textContent === "立即并入")).toBeTruthy();
    const taskEv = new KeyboardEvent("keydown", { key: "Enter", ctrlKey: true, bubbles: true, cancelable: true });
    act(() => { input().dispatchEvent(taskEv); });
    expect(taskEv.defaultPrevented).toBe(true);
    expect(onSteer).toHaveBeenCalledWith("task steer draft", { staged: [], draft: "task steer draft" });

    // English locale switches composer copy and fallback notice cleanly.
    window.localStorage.setItem("looper.locale", "en");
    await remount(
      <WorkConversation
        identity={{ kind: "task", taskId: "t1" }}
        canSend
        messages={[]}
        history="empty"
        replying
        canSteer={false}
        onSteer={vi.fn()}
        draft="urgent en"
        onDraft={() => {}}
        staged={["later en"]}
        onStaged={() => {}}
        onSend={() => {}}
      />,
    );
    expect(input().placeholder).toBe("Replying… Enter queues");
    expect(container.querySelector("[data-steer-fallback-button]")?.textContent).toBe("Prioritize next");
  });

  it("uploads, previews, references, and deletes task multimodal attachments from task conversation", async () => {
    let attachments = [
      {
        attachment_id: "att_conv1",
        filename: "error.png",
        stored_name: "att_conv1-error.png",
        relative_path: ".looper-attachments/att_conv1-error.png",
        mime_type: "image/png",
        size_bytes: 1024,
        sha256: "a".repeat(64),
        created_at: "2026-10-16T00:00:00Z",
      },
    ];
    const uploads: Record<string, unknown>[] = [];
    const deletes: string[] = [];

    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (String(url) === "/api/v1/tasks/attachments_list") {
        return json({
          task_id: "t-att-conv",
          kind: "ok",
          directory: ".looper-attachments",
          attachments,
          reason: null,
        });
      }
      if (String(url) === "/api/v1/tasks/attachment_upload") {
        uploads.push(body);
        const created = {
          attachment_id: "att_conv2",
          filename: String(body.filename),
          stored_name: `att_conv2-${String(body.filename)}`,
          relative_path: `.looper-attachments/att_conv2-${String(body.filename)}`,
          mime_type: String(body.mime_type || "image/png"),
          size_bytes: 512,
          sha256: "b".repeat(64),
          created_at: "2026-10-16T00:02:00Z",
        };
        attachments = [...attachments, created];
        return json({ task_id: "t-att-conv", attachment: created });
      }
      if (String(url) === "/api/v1/tasks/attachment_delete") {
        deletes.push(String(body.attachment_id));
        attachments = attachments.filter((a) => a.attachment_id !== body.attachment_id);
        return json({ task_id: "t-att-conv", attachment_id: String(body.attachment_id), deleted: true });
      }
      if (String(url) === "/api/v1/tasks/file_read") {
        return json({
          task_id: "t-att-conv",
          kind: "ok",
          path: String(body.path),
          encoding: "base64",
          mime_type: "image/png",
          content: "data:image/png;base64,iVBORw0KGgo=",
          size: 1024,
          truncated: false,
          binary: false,
          sha256: "a".repeat(64),
          reason: null,
        });
      }
      return json({});
    }));

    const onDraft = vi.fn();
    await show(
      <WorkConversation
        identity={{ kind: "task", taskId: "t-att-conv" }}
        canSend
        messages={[]}
        history="empty"
        draft="请看截图"
        onDraft={onDraft}
        staged={[]}
        onStaged={vi.fn()}
        onSend={vi.fn()}
      />,
    );
    await flush();

    const strip = container.querySelector("[data-work-task-attachments]")!;
    expect(strip).not.toBeNull();
    expect(strip.textContent).toContain("error.png");
    expect(strip.textContent).toContain("PNG");
    expect(strip.querySelector("img")?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");

    // Reference inserts @.looper-attachments/... into draft.
    const refBtn = container.querySelector<HTMLButtonElement>('[data-reference-task-attachment="att_conv1"]')!;
    await act(async () => { refBtn.click(); });
    expect(onDraft).toHaveBeenCalledWith("请看截图 @.looper-attachments/att_conv1-error.png");

    // Preview opens inline attachment preview card.
    const previewBtn = container.querySelector<HTMLButtonElement>('[data-preview-task-attachment="att_conv1"]')!;
    await act(async () => { previewBtn.click(); });
    await flush();
    expect(container.querySelector("[data-task-attachment-preview] img")?.getAttribute("src")).toBe("data:image/png;base64,iVBORw0KGgo=");

    // Clipboard image paste uploads to task workspace attachments API.
    const pastedFile = new File(["img-bytes"], "pasted.png", { type: "image/png" });
    const pasteEvent = new Event("paste", { bubbles: true, cancelable: true }) as unknown as ClipboardEvent;
    Object.defineProperty(pasteEvent, "clipboardData", {
      value: { items: [{ kind: "file", getAsFile: () => pastedFile }] },
    });
    await act(async () => { input().dispatchEvent(pasteEvent); });
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    await flush();

    expect(uploads).toHaveLength(1);
    expect(uploads[0].filename).toBe("pasted.png");
    expect(container.querySelector('[data-work-task-attachment="att_conv2"]')).not.toBeNull();

    // Delete removes attachment.
    const delBtn = container.querySelector<HTMLButtonElement>('[data-delete-task-attachment="att_conv1"]')!;
    await act(async () => { delBtn.click(); });
    await flush();
    expect(deletes).toEqual(["att_conv1"]);
    expect(container.querySelector('[data-work-task-attachment="att_conv1"]')).toBeNull();
  });

  it("mounts CliSessionRelayBar only for active Manager sessions and renders optimistic stage pill before first streaming chunk", async () => {
    const linkCalls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
      if (url.endsWith("/api/v1/session_import/get_session_link")) {
        linkCalls.push(String(body.session_id ?? ""));
        return json({
          linked: true,
          session_id: body.session_id,
          provider: "agy",
          provider_label: "Agy",
          external_id: "66666666-7777-8888-9999-000000000000",
          cwd: "/work/demo",
          cwd_exists: true,
          imported_count: 2,
          upstream_total_count: 2,
          has_upstream_updates: false,
          resume_command: "agy --conversation=66666666-7777-8888-9999-000000000000",
        });
      }
      return new Response("{}", { status: 404 });
    }));

    // Active Manager session mounts the relay bar + shows "连接中…" while replying with no assistant chunk yet.
    await show(
      <WorkConversation
        identity={{ kind: "manager", managerId: "manager", sessionId: "op-mgr-relay-1" }}
        canSend
        replying
        messages={[{ id: "u1", role: "user", content: "hi" }]}
        history="ready"
        draft=""
        onDraft={vi.fn()}
        staged={[]}
        onStaged={vi.fn()}
        onSend={vi.fn()}
      />,
    );
    await flush();
    expect(linkCalls).toEqual(["op-mgr-relay-1"]);
    expect(container.querySelector("[data-cli-session-relay-bar]")).not.toBeNull();
    expect(container.querySelector('[data-cli-origin-badge="agy"]')?.textContent).toContain("Agy");
    expect(container.querySelector("[data-optimistic-stage]")?.textContent).toContain("连接中…");

    // Once streaming assistant placeholder exists with empty content, stage pill transitions to "思考中…".
    await show(
      <WorkConversation
        identity={{ kind: "manager", managerId: "manager", sessionId: "op-mgr-relay-1" }}
        canSend
        replying
        messages={[
          { id: "u1", role: "user", content: "hi" },
          { id: "a1", role: "assistant", content: "", streaming: true },
        ]}
        history="ready"
        draft=""
        onDraft={vi.fn()}
        staged={[]}
        onStaged={vi.fn()}
        onSend={vi.fn()}
      />,
    );
    expect(container.querySelector("[data-optimistic-stage]")?.textContent).toContain("思考中…");

    // Once first streaming chunk arrives, the optimistic stage pill disappears.
    await show(
      <WorkConversation
        identity={{ kind: "manager", managerId: "manager", sessionId: "op-mgr-relay-1" }}
        canSend
        replying
        messages={[
          { id: "u1", role: "user", content: "hi" },
          { id: "a1", role: "assistant", content: "Hello!", streaming: true },
        ]}
        history="ready"
        draft=""
        onDraft={vi.fn()}
        staged={[]}
        onStaged={vi.fn()}
        onSend={vi.fn()}
      />,
    );
    expect(container.querySelector("[data-optimistic-stage]")).toBeNull();

    // Non-manager task conversation does NOT mount CliSessionRelayBar.
    await show(
      <WorkConversation
        identity={{ kind: "task", taskId: "t-no-relay" }}
        canSend
        messages={[]}
        history="empty"
        draft=""
        onDraft={vi.fn()}
        staged={[]}
        onStaged={vi.fn()}
        onSend={vi.fn()}
      />,
    );
    expect(container.querySelector("[data-cli-session-relay-bar]")).toBeNull();
  });

  it("renders streaming answer.thinking as a collapsed single-line strip, expands on click, and auto-collapses on finish", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("explain");

    await fire("answer.thinking", { delta: "First line of reasoning\n" });
    await fire("answer.thinking", { delta: "Second line inspecting SSE hub" });

    // Collapsed by default with single-line tail preview
    const strip = container.querySelector("[data-thinking-strip]");
    expect(strip).not.toBeNull();
    const toggle = container.querySelector<HTMLButtonElement>("[data-thinking-toggle]");
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector("[data-thinking-preview]")?.textContent).toBe("Second line inspecting SSE hub");
    expect(container.querySelector("[data-thinking-content]")).toBeNull();

    // Click expands full reasoning stream
    await act(async () => {
      toggle?.click();
    });
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelector("[data-thinking-content]")?.textContent).toContain("First line of reasoning");
    expect(container.querySelector("[data-thinking-content]")?.textContent).toContain("Second line inspecting SSE hub");

    // When answer finishes, thinking strip auto-collapses cleanly
    await fire("answer.final", { text: "Done!", outcome: "answered" });
    expect(container.querySelector("[data-thinking-toggle]")?.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector("[data-thinking-content]")).toBeNull();
  });

  it("renders agent.tool.start as a live running pill and merges in-place when agent.tool arrives with matching tool_use_id", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("run tests");

    await fire("agent.tool.start", { tool_use_id: "tu-1", name: "Bash", label: "Running unit tests" });
    expect(container.querySelectorAll('[data-live-tool="tu-1"]')).toHaveLength(1);
    const runningPill = container.querySelector<HTMLButtonElement>('[data-live-tool="tu-1"]');
    expect(runningPill?.getAttribute("data-live-tool-status")).toBe("running");
    expect(runningPill?.textContent).toContain("Running unit tests");

    // Matching agent.tool upgrades in-place without duplicating
    await fire("agent.tool", {
      tool_use_id: "tu-1",
      name: "Bash",
      args: '{"command":"npm test"}',
      result: "All tests passed",
      is_error: false,
    });
    expect(container.querySelectorAll('[data-live-tool="tu-1"]')).toHaveLength(1);
    const donePill = container.querySelector<HTMLButtonElement>('[data-live-tool="tu-1"]');
    expect(donePill?.getAttribute("data-live-tool-status")).toBe("completed");
    expect(donePill?.textContent).toContain("Running unit tests");

    // Clicking completed pill reveals bounded details drawer
    await act(async () => {
      donePill?.click();
    });
    expect(container.querySelector('[data-live-tool-detail="tu-1"]')?.textContent).toContain("All tests passed");

    // Error tool upgrades in-place to error status
    await fire("agent.tool.start", { tool_use_id: "tu-2", name: "Read", label: "Reading config" });
    await fire("agent.tool", {
      tool_use_id: "tu-2",
      name: "Read",
      args: '{"path":"missing.json"}',
      result: "ENOENT",
      is_error: true,
    });
    expect(container.querySelectorAll('[data-live-tool="tu-2"]')).toHaveLength(1);
    expect(container.querySelector('[data-live-tool="tu-2"]')?.getAttribute("data-live-tool-status")).toBe("error");
    expect(container.querySelector('[data-live-tool="tu-2"]')?.className).toContain("pointer-coarse:min-h-11");
  });

  it("settles zero-output running tools on turn end and bounds thinking stream length while ignoring empty deltas", async () => {
    await show(<TaskPane taskId="t1" />);
    await say("run silent cmd");

    // Empty thinking delta does not render a blank strip
    await fire("answer.thinking", { delta: "" });
    expect(container.querySelector("[data-thinking-strip]")).toBeNull();

    // Zero-output tool stays running until turn finishes, then settles to completed on answer.final
    await fire("agent.tool.start", { tool_use_id: "tu-silent", name: "Bash", label: "touch file" });
    await fire("agent.tool", { tool_use_id: "tu-silent", name: "Bash", args: "{}", result: "", is_error: false });
    expect(container.querySelector('[data-live-tool="tu-silent"]')?.getAttribute("data-live-tool-status")).toBe("running");

    await fire("answer.final", { text: "All set.", outcome: "answered" });
    expect(container.querySelector('[data-live-tool="tu-silent"]')?.getAttribute("data-live-tool-status")).toBe("completed");

    // Helper unit invariants: settleLiveTools keeps error untouched and appendThinkingDelta caps to MAX_THINKING_CHARS
    const settled = settleLiveTools([
      { tool_use_id: "a", name: "Bash", label: "a", status: "running" },
      { tool_use_id: "b", name: "Read", label: "b", status: "error" },
    ]);
    expect(settled.map((t) => t.status)).toEqual(["completed", "error"]);

    const huge = appendThinkingDelta("x".repeat(MAX_THINKING_CHARS), "TAIL_MARKER");
    expect(huge.length).toBe(MAX_THINKING_CHARS);
    expect(huge.startsWith("…\n")).toBe(true);
    expect(huge.endsWith("TAIL_MARKER")).toBe(true);
    expect(appendThinkingDelta("abc", "")).toBe("abc");
  });
});

function json(result: unknown): Response {
  return new Response(JSON.stringify({ status: "ok", result }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}
