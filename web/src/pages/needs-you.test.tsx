// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NeedsYouPage } from "@/pages/needs-you";
import { attentionSettingsGet, fetchAttention, type AttentionItem, type AttentionSection, type AttentionSummary } from "@/lib/api-attention";
import { endGateDiscussion, fetchTaskDetail, postGateMessage, sendChat, startTask, stopTask, type TaskDetail } from "@/lib/api";
import { callV1, confirmV1, V1Error } from "@/lib/v1";

vi.mock("@/lib/api-attention", async (original) => ({
  ...await original<typeof import("@/lib/api-attention")>(), attentionSettingsGet: vi.fn(), fetchAttention: vi.fn(),
}));
vi.mock("@/lib/api", async (original) => ({
  ...await original<typeof import("@/lib/api")>(),
  endGateDiscussion: vi.fn(), fetchTaskDetail: vi.fn(), postGateMessage: vi.fn(), sendChat: vi.fn(), startTask: vi.fn(), stopTask: vi.fn(),
}));
vi.mock("@/lib/v1", async (original) => ({
  ...await original<typeof import("@/lib/v1")>(), callV1: vi.fn(), confirmV1: vi.fn(),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const summary: AttentionSummary = {
  read_at: "2026-11-20T08:00:00Z", total: 4, sections: [
    { kind: "gates", state: "ok", count: 2, error: null, items: [
      { key: "gate:t1:s2", title: "Pick a database", context: "Login rewrite", since: "2026-11-20T05:00:00Z",
        href: "#tasks/t1?gate=s2", ref: null, facts: { step: "s2", questions: 1 } }] },
    { kind: "confirmations", state: "unknown", count: 0, error: null, items: [] },
    { kind: "schedules", state: "ok", count: 0, error: null, items: [] },
    { kind: "deliveries", state: "error", count: 0, error: "ConnectionError: down", items: [] },
    { kind: "ledger", state: "ok", count: 1, error: null, items: [
      { key: "ledger:3", title: "Write the report", context: "", since: null, href: null, ref: "L-0003",
        facts: { kind: "work_item", overdue: true, due_at: null } }] },
    { kind: "logins", state: "ok", count: 1, error: null, items: [
      { key: "login:claude_login", title: "Claude login", context: "", since: null, href: "#settings/runtimes",
        ref: null, facts: { detail: "not logged in", fix: "claude auth login" } }] },
  ],
};

let root: Root;
let host: HTMLElement;

async function render() {
  await act(async () => { root.render(<NeedsYouPage />); });
}

beforeEach(() => {
  vi.mocked(attentionSettingsGet).mockResolvedValue({ enabled: true });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.clearAllMocks();
});

describe("Needs you page", () => {
  it("shows failure holds, terminal reminders and vault commits once in the server's section order", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 3, sections: [
      { kind: "failure_holds", state: "ok", count: 1, error: null, items: [
        { key: "failure:1", title: "Resume work", context: "demo", since: null, href: "#tasks/held-task",
          ref: null, facts: { kind: "environment", streak: 3 } }] },
      { kind: "reminders", state: "ok", count: 1, error: null, items: [
        { key: "reminder:1", title: "Check the application", context: "", since: null, href: "#chat",
          ref: "#1", facts: { state: "uncertain", due_at: "2026-11-19T08:00:00Z", timezone: "UTC" } }] },
      { kind: "vault_commits", state: "ok", count: 1, error: null, items: [
        { key: "vault:synthetic", title: "Preserved vault commit", context: "vault", since: null, href: null,
          ref: null, facts: { branch: "looper/vault/synthetic", worktree: "synthetic-worktree",
            reason: "merge_blocked" } }] },
    ] });
    await render();
    expect(Array.from(host.querySelectorAll("section"), (section) => section.getAttribute("aria-label")))
      .toEqual(["运行失败等你处理", "未确认送达的提醒", "知识库提交受阻"]);
    expect(host.textContent?.match(/Resume work/g)).toHaveLength(1);
    expect(host.textContent?.match(/Check the application/g)).toHaveLength(1);
    expect(host.textContent?.match(/Preserved vault commit/g)).toHaveLength(1);
    expect(host.querySelector('a[href="#tasks/held-task"]')).not.toBeNull();
    expect(host.querySelector('a[href="#chat"]')).not.toBeNull();
  });

  it("shows a long ref name in full and drops control characters from it", async () => {
    const long = "refs/heads/codex/tm-sandbox-refs-needs-you";
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "task_manager_refs", state: "ok", count: 1, error: null, items: [
        { key: "tm_refs:3", title: "任务管家改了别的分支或标签", context: "Login rewrite", since: null,
          href: "#tasks/t1", ref: null, facts: { refs: [long, "refs/tags/v\u202e9", "refs/heads/ma\u200bin"], count: 3 } }] },
    ] });
    await render();
    const section = host.querySelector('section[aria-label="任务管家改了别的分支或标签"]')!;
    expect(section.textContent).toContain(long);
    expect(section.textContent).not.toContain("[redacted]");
    expect(section.textContent).toContain("refs/tags/v\\u202e9");  // shown, not applied
    expect(section.textContent).toContain("refs/heads/ma\\u200bin");  // distinct from refs/heads/main
    expect(section.textContent).not.toContain("\u202e");
    expect(section.textContent).not.toContain("\u200b");
  });

  it("lists a changed-refs report with its task and refs, and marks it handled", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "task_manager_refs", state: "ok", count: 1, error: null, items: [
        { key: "tm_refs:12", title: "任务管家改了别的分支或标签", context: "Login rewrite", since: "2026-11-20T05:00:00Z",
          href: "#tasks/t1", ref: null, facts: { refs: ["refs/heads/other", "refs/tags/v9"], count: 2 } }] },
    ] });
    vi.mocked(callV1).mockResolvedValue({ report_id: 12, resolved_at: "2026-11-20T08:01:00Z" });
    await render();
    const section = host.querySelector('section[aria-label="任务管家改了别的分支或标签"]')!;
    expect(section.textContent).toContain("Login rewrite");
    expect(section.textContent).toContain("2 个分支或标签被改");
    expect(section.textContent).toContain("refs/heads/other、refs/tags/v9");
    expect(section.textContent).toContain("Looper 不会自动恢复");
    expect(section.querySelector('a[href="#tasks/t1"]')).not.toBeNull();
    const button = Array.from(section.querySelectorAll("button")).find((node) => node.textContent === "标为已处理")!;
    await act(async () => { button.click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/tasks/task_manager_ref_report_resolve", { report_id: 12 });
    expect(fetchAttention).toHaveBeenCalledTimes(2);
  });

  it("shows a terminal reminder with its due time, uncertain state and cancellation action", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-24T12:00:00Z", total: 1, sections: [
      { kind: "reminders", state: "ok", count: 1, error: null, items: [
        { key: "reminder:42", title: "核对申请", context: "原定 2026-11-24 10:00 UTC；uncertain：可能未送达",
          since: null, href: "#chat", ref: "#42", facts: { state: "uncertain" } },
      ] },
    ] });
    await render();
    expect(host.textContent).toContain("核对申请");
    expect(host.textContent).toContain("2026-11-24 10:00 UTC");
    expect(host.textContent).toContain("uncertain：可能未送达");
    expect(host.textContent).toContain("取消提醒");
    expect(host.querySelector('a[href="#chat"]')).not.toBeNull();
  });
  it("shows blocked vault commits with their preserved branch and recovery location", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "vault_commits", state: "ok", count: 1, error: null, items: [
        { key: "vault:synthetic", title: "知识库提交受阻", context: "vault", since: null,
          href: null, ref: null, facts: { branch: "looper/vault/synthetic", worktree: "synthetic-worktree",
            reason: "merge_blocked" } }] },
    ] });
    await render();
    const section = host.querySelector('section[aria-label="知识库提交受阻"]')!;
    expect(section.textContent).toContain("looper/vault/synthetic");
    expect(section.textContent).toContain("synthetic-worktree");
    expect(section.textContent).toContain("merge_blocked");
    expect(section.textContent).toContain("保留");
  });

  it("keeps catchup items alongside message-stream alerts", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-22T12:00:00Z", total: 2, sections: [
      { kind: "deliveries", state: "ok", count: 2, error: null, items: [
        { key: "lark_catchup:synthetic", title: "Synthetic dropped window", context: "Lark", since: null,
          href: "#settings/channels", ref: null, facts: { source: "catchup", channel: "lark", fix: "Check catch-up" } },
        { key: "message-stream:1", title: "登录需处理", context: "synthetic-source", since: null,
          href: "#messages?collection=synthetic-source", ref: null,
          facts: { source: "message_stream", kind: "auth", fix: "核对绑定身份和登录" } },
      ] },
    ] });
    await render();
    expect(host.textContent).toContain("Lark catch-up dropped");
    expect(host.textContent).toContain("Check catch-up");
    expect(host.textContent).toContain("消息流采集/对账需处理");
    expect(host.textContent).toContain("核对绑定身份和登录");
    expect(host.textContent).toContain("投递结果未知的通知不会自动重发");
    expect(host.querySelector('a[href="#messages?collection=synthetic-source"]')).not.toBeNull();
  });
  it("lists spend holds with their cap and a direct link to continue or stop", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "cost", state: "ok", count: 1, error: null, items: [
        { key: "cost:1", title: "任务花费等你决定", context: "demo", since: null,
          href: "#settings/cost", ref: "C-1", facts: { currency: "provider_priced_usd", spent_usd: 2, limit_usd: 2 } }] },
    ] });
    await render();
    const section = host.querySelector('section[aria-label="花费等你决定"]')!;
    expect(section.textContent).toContain("C-1");
    expect(section.textContent).toContain("$2.00");
    expect(section.querySelector("a")?.getAttribute("href")).toBe("#settings/cost");
  });

  it("lists what waits, says what could not be read, and folds the empty sections into one line", async () => {
    vi.mocked(fetchAttention).mockResolvedValue(summary);
    await render();
    const gates = host.querySelector('section[aria-label="Gates waiting for your answer"]')!;
    expect(gates.querySelector("a")?.getAttribute("href")).toBe("#tasks/t1?gate=s2");
    expect(gates.textContent).toContain("Login rewrite · s2 · 1 open question");
    expect(gates.textContent).toContain("and 1 more");
    const failed = host.querySelector('section[aria-label="Messages that may not have arrived"] [role="alert"]');
    expect(failed?.textContent).toContain("ConnectionError: down");
    const ledger = host.querySelector('section[aria-label="Ledger items waiting for you"]')!;
    expect(ledger.textContent).toContain("L-0003");
    expect(ledger.textContent).toContain("overdue");
    expect(host.querySelector('section[aria-label="Failing schedules"]')).toBeNull();
    expect(host.textContent).toContain("Nothing in: Failing schedules.");
    expect(host.textContent).toContain("Not known on this server: Operations to confirm.");
    // Failing logins are the banner's: no section here, and not counted.
    expect(host.textContent).not.toContain("Logins that fail");
    expect(host.textContent).toContain("3 things wait for you");
  });

  it("keeps a logins section that could not be read, and never says nothing waits while a source is unread",
    async () => {
      vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 0, sections: [
        { kind: "gates", state: "ok", count: 0, error: null, items: [] },
        { kind: "logins", state: "error", count: 0, error: "TimeoutError: checks", items: [] },
        { kind: "confirmations", state: "unknown", count: 0, error: null, items: [] },
      ] });
      await render();
      expect(host.querySelector('section[aria-label="Logins that fail"] [role="alert"]')?.textContent)
        .toContain("TimeoutError: checks");
      expect(host.textContent).not.toContain("Nothing waits for you");
      expect(host.textContent).toContain("2 sources could not be read");
      expect(host.textContent).toContain("Not known on this server: Operations to confirm.");
    });

  it("says nothing waits only when every source was read and is empty", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 0, sections: [
      { kind: "gates", state: "ok", count: 0, error: null, items: [] },
      { kind: "logins", state: "ok", count: 0, error: null, items: [] },
    ] });
    await render();
    expect(host.textContent).toContain("Nothing waits for you");
  });

  it("shows stopped Lark catch-up with the affected window and recovery action", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "deliveries", state: "ok", count: 1, error: null, items: [
        { key: "catchup:synthetic", title: "chat-synthetic: 08:00–08:02; retry_exhausted", context: "channel-lark",
          since: null, href: "#settings/channels", ref: null,
          facts: { source: "catchup", channel: "lark", state: "dropped",
            fix: "Check the chat and forward missed messages to Looper." } }] },
    ] });
    await render();
    expect(host.textContent).toContain("Lark catch-up dropped");
    expect(host.textContent).toContain("Looper never sends these again: check the chat, and resend by hand if it is missing.");
    expect(host.textContent).toContain("from Lark");
    expect(host.textContent).toContain("chat-synthetic: 08:00–08:02");
    expect(host.textContent).toContain("Check the chat and forward missed messages to Looper.");
    expect(host.querySelector('a[href="#settings/channels"]')).not.toBeNull();
  });

  it("resumes an automatically paused schedule after confirmation", async () => {
    vi.mocked(fetchAttention).mockResolvedValue({ read_at: "2026-11-20T08:00:00Z", total: 1, sections: [
      { kind: "schedules", state: "ok", count: 1, error: null, items: [
        { key: "schedule:sched-paused", title: "Morning brief", context: "Demo", since: "2026-11-20T05:00:00Z",
          href: "#schedules/sched-paused", ref: null, facts: { alerts: ["unanswered"], failures: 0,
            last_status: null, last_ok_at: null } }] },
    ] });
    vi.mocked(callV1).mockResolvedValue({ status: "needs_confirmation", confirmation_id: "confirm-resume",
      expires_in_seconds: 60, impact: "Enable the schedule.", session: "resume-session" });
    vi.mocked(confirmV1).mockResolvedValue({ id: "sched-paused" });
    await render();
    const section = host.querySelector('section[aria-label="Failing schedules"]')!;
    expect(section.textContent).toContain("nobody replied, paused automatically");
    expect(section.textContent).toContain("恢复");
    // An auto-paused schedule waits to be resumed; turning it off would mean nothing, so 停用 is not offered.
    expect(Array.from(section.querySelectorAll("button"), (node) => node.textContent)).not.toContain("停用");
    const resume = Array.from(section.querySelectorAll("button")).find((node) => node.textContent === "恢复")!;
    await act(async () => { resume.click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/schedule_admin/update", {
      schedule_id: "sched-paused", fields: { enabled: true },
    });
    expect(confirmV1).toHaveBeenCalledWith("confirm-resume", "resume-session");
    expect(fetchAttention).toHaveBeenCalledTimes(2);
  });

  it("says when the summary is off", async () => {
    vi.mocked(fetchAttention).mockRejectedValue(new V1Error(409, "conflict", "not enabled"));
    await render();
    expect(host.querySelector('[role="status"]')?.textContent).toContain("attention.enabled");
    expect(host.querySelector("section")).toBeNull();
  });

  it.each(["settings", "summary"])("shows a failed %s read with a retry", async (source) => {
    vi.mocked(fetchAttention).mockResolvedValue(summary);
    if (source === "settings") vi.mocked(attentionSettingsGet).mockRejectedValueOnce(new Error("network down"));
    else vi.mocked(fetchAttention).mockRejectedValueOnce(new Error("network down"));
    await render();
    const alert = host.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain("network down");
    if (source === "settings") expect(fetchAttention).not.toHaveBeenCalled();
    await act(async () => { (alert.querySelector("button") as HTMLButtonElement).click(); });
    expect(host.querySelector('section[aria-label="Gates waiting for your answer"]')).not.toBeNull();
  });
});

const ACK_COPY = "「知道了」只停止提醒，这一项本身不变，可以撤销。";
const REJECT_COPY = "「拒绝」把意图标成已驳回：同一诉求 30 天内不再提出。";
const ACK_INTENT_COPY = "只点「知道了」的意图仍是待处理，24 小时后过期。";
const CLOSE_COPY = "「完成」会关闭这条账本事项。";
const DISABLE_COPY = "「停用」会关掉这条日程，它离开这个列表。";
const CHECKED_COPY = "单条投递的「已核对」同样只停止提醒，投递本身不变，可以撤销。";

function attentionItem(over: Partial<AttentionItem> & Pick<AttentionItem, "key" | "title">): AttentionItem {
  return { context: "", since: null, href: null, ref: null, facts: {}, ...over };
}

function okSection(kind: AttentionSection["kind"], items: AttentionItem[], extra: Partial<AttentionSection> = {}): AttentionSection {
  return { kind, state: "ok", count: extra.count ?? items.length, error: null, items,
    acknowledged_count: 0, acknowledged: [], ...extra };
}

async function showSections(sections: AttentionSection[]) {
  vi.mocked(fetchAttention).mockResolvedValue({
    read_at: "2026-11-20T08:00:00Z",
    total: sections.reduce((sum, section) => sum + (section.state === "ok" ? section.count : 0), 0),
    sections,
  });
  await render();
}

function buttonNamed(root: ParentNode, name: string): HTMLButtonElement {
  const found = Array.from(root.querySelectorAll("button")).find((node) => node.textContent === name);
  if (!found) throw new Error(`no button ${name}`);
  return found as HTMLButtonElement;
}

describe("Needs you actions", () => {
  it("acknowledges one item, builds or rejects an intent, and says what each action does", async () => {
    await showSections([okSection("intents", [
      attentionItem({ key: "intent:42", title: "Write the parser", ref: "I-0042", facts: { priority: "normal" } }),
    ])]);
    const section = host.querySelector('section[aria-label="Intents 意图"]')!;
    expect(section.textContent).toContain(ACK_COPY);
    expect(section.textContent).toContain(ACK_INTENT_COPY);
    expect(section.textContent).toContain(REJECT_COPY);
    expect(section.textContent).not.toContain("「确认」");
    vi.mocked(callV1).mockResolvedValue({ intent: {}, task_id: "task-1" });
    await act(async () => { buttonNamed(section, "建任务").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/intents/build", { intent_id: "I-0042" });
    await act(async () => { buttonNamed(section, "拒绝").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/intents/reject", { intent_id: "I-0042" });
    await act(async () => { buttonNamed(section, "知道了").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/attention/ack", { keys: ["intent:42"] });
  });

  it("closes a ledger item and disables a schedule through their own operations", async () => {
    await showSections([
      okSection("ledger", [attentionItem({ key: "ledger:3", title: "Write the report", ref: "L-0003",
        facts: { kind: "work_item", overdue: false } })]),
      okSection("schedules", [attentionItem({ key: "schedule:sched-1", title: "Nightly", href: "#schedules/sched-1",
        facts: { alerts: ["failures"], failures: 2 } })]),
    ]);
    const ledger = host.querySelector('section[aria-label="Ledger items waiting for you"]')!;
    expect(ledger.textContent).toContain(CLOSE_COPY);
    expect(ledger.textContent).toContain(ACK_COPY);
    vi.mocked(callV1).mockResolvedValue({ item: { id: "L-0003" } });
    await act(async () => { buttonNamed(ledger, "完成").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/ledger/action", { item: "L-0003", action: "close" });
    const schedules = host.querySelector('section[aria-label="Failing schedules"]')!;
    expect(schedules.textContent).toContain(DISABLE_COPY);
    vi.mocked(callV1).mockResolvedValueOnce({ status: "needs_confirmation", confirmation_id: "confirm-off",
      expires_in_seconds: 60, impact: "Disable the schedule.", session: "disable-session" });
    vi.mocked(confirmV1).mockResolvedValue({ id: "sched-1" });
    await act(async () => { buttonNamed(schedules, "停用").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/schedule_admin/update", {
      schedule_id: "sched-1", fields: { enabled: false },
    });
    expect(confirmV1).toHaveBeenCalledWith("confirm-off", "disable-session");
  });

  it("labels a single delivery 已核对 and a catch-up or message-stream item 知道了", async () => {
    await showSections([okSection("deliveries", [
      attentionItem({ key: "delivery:subscription:1", title: "Push may be missing",
        facts: { source: "subscription", channel: "lark" } }),
      attentionItem({ key: "message-stream:1", title: "采集要处理",
        facts: { source: "message_stream", kind: "auth" } }),
    ])]);
    const section = host.querySelector('section[aria-label="Messages that may not have arrived"]')!;
    expect(section.textContent).toContain(CHECKED_COPY);
    const rows = section.querySelectorAll(":scope > ul > li, ul > li");
    const push = Array.from(rows).find((row) => row.textContent?.includes("Push may be missing"))!;
    const stream = Array.from(rows).find((row) => row.textContent?.includes("采集要处理"))!;
    expect(buttonNamed(push, "已核对")).toBeTruthy();
    expect(Array.from(push.querySelectorAll("button"), (node) => node.textContent)).not.toContain("知道了");
    expect(buttonNamed(stream, "知道了")).toBeTruthy();
    vi.mocked(callV1).mockResolvedValue({ count: 1, acknowledged: [], not_ackable: [], not_found: [] });
    await act(async () => { buttonNamed(push, "已核对").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/attention/ack", { keys: ["delivery:subscription:1"] });
  });

  it("lists titles in the bulk dialog, sends the frozen count, and keeps the snapshot open on a count conflict", async () => {
    await showSections([okSection("reminders", [
      attentionItem({ key: "reminder:1", title: "First reminder" }),
      attentionItem({ key: "reminder:2", title: "Second reminder" }),
    ], { count: 4 })]);
    const section = host.querySelector('section[aria-label="未确认送达的提醒"]')!;
    await act(async () => { buttonNamed(section, "全部知道了（4）").click(); });
    const dialog = host.querySelector("[role=dialog]")!;
    expect(dialog.textContent).toContain("First reminder");
    expect(dialog.textContent).toContain("Second reminder");
    expect(dialog.textContent).toContain("另有 2 项");
    expect(dialog.textContent).toContain(ACK_COPY);
    expect(Array.from(dialog.querySelectorAll("button"), (node) => node.textContent)).toEqual(["取消", "知道了"]);
    vi.mocked(callV1).mockResolvedValue({ count: 4, acknowledged: [], not_ackable: [], not_found: [] });
    await act(async () => { buttonNamed(dialog, "知道了").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/attention/ack", {
      filter: { kinds: ["reminders"] }, expect_count: 4,
    });
    expect(host.querySelector("[role=dialog]")).toBeNull();
    expect(fetchAttention).toHaveBeenCalledTimes(2);

    await act(async () => { buttonNamed(section, "全部知道了（4）").click(); });
    const again = host.querySelector("[role=dialog]")!;
    vi.mocked(callV1).mockRejectedValueOnce(new V1Error(409, "conflict", "3 items match now, not 4: read the list again"));
    await act(async () => { buttonNamed(again, "知道了").click(); });
    // The dialog stays open on its unchanged snapshot; the list behind it has been re-read.
    const kept = host.querySelector("[role=dialog]")!;
    expect(kept.getAttribute("aria-label")).toBe("全部知道了（4）");
    expect(kept.textContent).toContain("列表已经变了，请取消后重新核对。");
    expect(kept.textContent).toContain("First reminder");
    expect(fetchAttention).toHaveBeenCalledTimes(3);
    await act(async () => { buttonNamed(kept, "取消").click(); });
    expect(host.querySelector("[role=dialog]")).toBeNull();
  });

  it("freezes the count and titles a 15-second poll changes while the bulk dialog is open", async () => {
    vi.useFakeTimers();
    try {
      const two = [
        attentionItem({ key: "reminder:1", title: "First reminder" }),
        attentionItem({ key: "reminder:2", title: "Second reminder" }),
      ];
      await showSections([okSection("reminders", two, { count: 2 })]);
      const section = host.querySelector('section[aria-label="未确认送达的提醒"]')!;
      await act(async () => { buttonNamed(section, "全部知道了（2）").click(); });
      expect(host.querySelector("[role=dialog]")!.getAttribute("aria-label")).toBe("全部知道了（2）");

      // A poll lands a third item while the operator is still reading the dialog.
      vi.mocked(fetchAttention).mockResolvedValue({
        read_at: "2026-11-20T08:00:15Z", total: 3, sections: [
          okSection("reminders", [...two, attentionItem({ key: "reminder:3", title: "Third reminder" })], { count: 3 }),
        ],
      });
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(buttonNamed(section, "全部知道了（3）")).toBeTruthy();
      const dialog = host.querySelector("[role=dialog]")!;
      expect(dialog.getAttribute("aria-label")).toBe("全部知道了（2）");
      expect(dialog.textContent).toContain("First reminder");
      expect(dialog.textContent).toContain("Second reminder");
      expect(dialog.textContent).not.toContain("Third reminder");

      vi.mocked(callV1).mockRejectedValueOnce(
        new V1Error(409, "conflict", "3 items match now, not 2: read the list again"));
      await act(async () => { buttonNamed(dialog, "知道了").click(); });
      expect(callV1).toHaveBeenCalledWith("/api/v1/attention/ack", {
        filter: { kinds: ["reminders"] }, expect_count: 2,
      });
      const kept = host.querySelector("[role=dialog]")!;
      expect(kept).not.toBeNull();
      expect(kept.getAttribute("aria-label")).toBe("全部知道了（2）");
      expect(kept.textContent).toContain("列表已经变了，请取消后重新核对。");
      // Mount read, the 15-second poll and the re-read after the conflict each fetched the summary.
      expect(fetchAttention).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the server's reason for a 409 that is not a count mismatch", async () => {
    await showSections([okSection("reminders", [attentionItem({ key: "reminder:1", title: "Ping" })])]);
    await act(async () => { buttonNamed(host, "全部知道了（1）").click(); });
    vi.mocked(callV1).mockRejectedValueOnce(new V1Error(409, "conflict", "cannot read: reminders"));
    await act(async () => { buttonNamed(host.querySelector("[role=dialog]")!, "知道了").click(); });
    const dialog = host.querySelector("[role=dialog]")!;
    expect(dialog.textContent).toContain("cannot read: reminders");
    expect(dialog.textContent).not.toContain("列表已经变了");
  });

  it("rejects every pending intent from the same kind of dialog", async () => {
    await showSections([okSection("intents", [
      attentionItem({ key: "intent:7", title: "Ship the note", ref: "I-0007" }),
    ])]);
    await act(async () => { buttonNamed(host, "全部拒绝（1）").click(); });
    const dialog = host.querySelector("[role=dialog]")!;
    expect(dialog.textContent).toContain("Ship the note");
    expect(dialog.textContent).toContain(REJECT_COPY);
    expect(dialog.textContent).toContain(ACK_INTENT_COPY);
    vi.mocked(callV1).mockResolvedValue({ count: 1, rejected: [], skipped: [] });
    await act(async () => { buttonNamed(dialog, "拒绝").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/attention/intents_reject", {
      filter: { kinds: ["intents"] }, expect_count: 1,
    });
  });

  it("keeps acknowledged items collapsed and undoes one by its key", async () => {
    await showSections([okSection("vault_commits", [], {
      count: 0,
      acknowledged_count: 2,
      acknowledged: [{ ...attentionItem({ key: "vault:1", title: "Kept commit" }),
        acknowledged_at: "2026-11-20T07:00:00Z", via: "web" }],
    })]);
    const details = host.querySelector("details")!;
    expect(details.open).toBe(false);
    expect(details.textContent).toContain("已确认（2）");
    expect(details.textContent).toContain("另有 1 项已确认");
    expect(details.textContent).toContain("超出的项没有逐条撤销入口");
    expect(host.textContent).toContain("Nothing waits for you");
    vi.mocked(callV1).mockResolvedValue({ count: 1, undone: [] });
    await act(async () => { buttonNamed(details, "撤销").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/attention/undo", { keys: ["vault:1"] });
    expect(fetchAttention).toHaveBeenCalledTimes(2);
  });

  it("does not offer 知道了 on gates, confirmations, spend holds or failure holds", async () => {
    await showSections([
      okSection("gates", [attentionItem({ key: "gate:1", title: "Pick one", href: "#tasks/t" })]),
      okSection("confirmations", [attentionItem({ key: "confirmation:1", title: "Send it" })]),
      okSection("cost", [attentionItem({ key: "cost:1", title: "Spend" })]),
      okSection("failure_holds", [attentionItem({ key: "failure:1", title: "Held", href: "#tasks/held" })]),
      okSection("task_manager_refs", [attentionItem({ key: "tm_refs:4", title: "别的分支",
        facts: { refs: ["refs/heads/other"], count: 1 } })]),
    ]);
    const labels = Array.from(host.querySelectorAll("button"), (node) => node.textContent);
    expect(labels).not.toContain("知道了");
    expect(labels).not.toContain("已核对");
    expect(labels.some((label) => label?.startsWith("全部知道了"))).toBe(false);
    expect(labels).toContain("标为已处理");
    expect(host.textContent).not.toContain(ACK_COPY);
  });

  it("closes the bulk dialog with Escape before anything is sent", async () => {
    await showSections([okSection("reminders", [attentionItem({ key: "reminder:9", title: "Ping" })])]);
    await act(async () => { buttonNamed(host, "全部知道了（1）").click(); });
    expect(host.querySelector("[role=dialog]")).not.toBeNull();
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })); });
    expect(host.querySelector("[role=dialog]")).toBeNull();
    expect(callV1).not.toHaveBeenCalled();
  });

  it("answers a user gate inline while keeping the jump link and locking while pending", async () => {
    let finishGate!: () => void;
    vi.mocked(postGateMessage).mockImplementationOnce(() => new Promise((resolve) => {
      finishGate = () => resolve({} as never);
    }));
    await showSections([okSection("gates", [attentionItem({
      key: "gate:task-9:step-2", title: "Pick a database", href: "#tasks/task-9?gate=step-2",
      facts: { step: "step-2", questions: 1 },
    })])]);
    expect(host.querySelector('a[href="#tasks/task-9?gate=step-2"]')).not.toBeNull();
    await act(async () => { buttonNamed(host, "回答关卡").click(); });
    const input = host.querySelector<HTMLInputElement>('input[aria-label*="回复关卡"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Use PostgreSQL");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const sendBtn = buttonNamed(host, "发送回复");
    await act(async () => { sendBtn.click(); });
    expect(postGateMessage).toHaveBeenCalledWith("task-9", "step-2", { text: "Use PostgreSQL" });
    expect(sendBtn.disabled).toBe(true);
    await act(async () => { finishGate(); });
    expect(fetchAttention).toHaveBeenCalledTimes(2);
  });

  it("resolves web confirmations, cost holds, and failure holds inline and reports errors", async () => {
    vi.mocked(sendChat).mockResolvedValueOnce({} as never);
    vi.mocked(callV1)
      .mockResolvedValueOnce({ status: "needs_confirmation", confirmation_id: "c-cost", session: "s-cost", expires_in_seconds: 60, impact: "raise cap" } as never)
      .mockResolvedValueOnce({} as never)
      .mockRejectedValueOnce(new Error("hold release failed"));
    vi.mocked(confirmV1).mockResolvedValueOnce({} as never);

    await showSections([
      okSection("confirmations", [attentionItem({
        key: "confirm:1", title: "Deploy prod", href: "#chat?session=web-1",
        facts: { channel: "web", manager_id: "manager" },
      })]),
      okSection("cost", [attentionItem({
        key: "cost:42", title: "Daily spend cap", href: "#tasks/task-cost",
        facts: { reason: "daily_limit", spent_usd: 10, limit_usd: 10 },
      })]),
      okSection("failure_holds", [attentionItem({
        key: "failure:77", title: "Worker failed 3 times", href: "#tasks/task-fail",
        facts: { failure_id: "77", step_id: "step-a", kind: "environment", streak: 3 },
      })]),
    ]);

    // 1. Web confirmation inline approve
    await act(async () => { buttonNamed(host, "确认").click(); });
    expect(sendChat).toHaveBeenCalledWith("确认", "web-1", undefined, { kind: "manager", id: "manager" });

    // 2. Cost hold inline extend + confirmV1
    await act(async () => { buttonNamed(host, "提高上限并继续").click(); });
    const limitInput = host.querySelector<HTMLInputElement>('input[aria-label^="新花费上限（美元）"]')!;
    expect(Number(limitInput.value)).toBeGreaterThan(10);
    await act(async () => { buttonNamed(host, "确认提高并继续").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/cost_holds/decide", {
      hold_id: 42, decision: "continue", new_limit_usd: Number(limitInput.value), via: "api",
    });
    expect(confirmV1).toHaveBeenCalledWith("c-cost", "s-cost");

    // 3. Failure hold inline retry then error feedback on stop
    await act(async () => { buttonNamed(host, "重试").click(); });
    expect(callV1).toHaveBeenCalledWith("/api/v1/tasks/hold_release", {
      task_id: "task-fail", step_id: "step-a", failure_id: 77, action: "retry",
    });

    const stopButtons = [...host.querySelectorAll<HTMLButtonElement>("button")].filter((b) => b.textContent === "停止");
    await act(async () => { stopButtons[stopButtons.length - 1].click(); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("hold release failed");
  });

  it("ends a user gate inline, continues a spend hold at current cap, and restarts a network-pause hold via stop -> wait -> restart", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(endGateDiscussion).mockResolvedValueOnce({} as never);
      vi.mocked(callV1).mockResolvedValueOnce({} as never);
      vi.mocked(stopTask).mockResolvedValueOnce(undefined);
      vi.mocked(fetchTaskDetail)
        .mockResolvedValueOnce({ task_id: "task-net", status: "running", group: "in_progress" } as unknown as TaskDetail)
        .mockResolvedValueOnce({ task_id: "task-net", status: "stopped", group: "attention" } as unknown as TaskDetail);
      vi.mocked(startTask).mockResolvedValueOnce(undefined);

      await showSections([
        okSection("gates", [attentionItem({
          key: "gate:task-10:step-1", title: "Confirm API shape", href: "#tasks/task-10?gate=step-1",
          facts: { step: "step-1", questions: 1 },
        })]),
        okSection("cost", [attentionItem({
          key: "cost:55", title: "Task spend cap", href: "#settings/cost", ref: "C-55",
          facts: { currency: "provider_priced_usd", spent_usd: 3, limit_usd: 5 },
        })]),
        okSection("failure_holds", [attentionItem({
          key: "network_pause:task-net", title: "网络恢复等待已到上限", context: "task-net", href: "#tasks/task-net",
          facts: { kind: "network", reason: "DNS lookup timed out" },
        })]),
      ]);

      // Network pause details show reason and badge instead of "连续失败 0 次"
      const failureSection = host.querySelector('section[aria-label="运行失败等你处理"]')!;
      expect(failureSection.textContent).toContain("DNS lookup timed out");
      expect(failureSection.textContent).toContain("网络暂停");
      expect(failureSection.textContent).not.toContain("连续失败 0 次");

      // 1. End gate discussion inline (with typed draft text)
      await act(async () => { buttonNamed(host, "回答关卡").click(); });
      const gateInput = host.querySelector<HTMLInputElement>('input[aria-label*="回复关卡"]')!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(gateInput, "Proceed with v1");
        gateInput.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(async () => { buttonNamed(host, "结束讨论").click(); });
      expect(endGateDiscussion).toHaveBeenCalledWith("task-10", "step-1", "Proceed with v1");

      // 2. Cost hold continue at existing cap
      await act(async () => { buttonNamed(host, "提高上限并继续").click(); });
      await act(async () => { buttonNamed(host, "按原上限继续").click(); });
      expect(callV1).toHaveBeenCalledWith("/api/v1/cost_holds/decide", {
        hold_id: 55, decision: "continue", via: "api",
      });

      // 3. Network pause hold inline Restart stops first, polls until inactive, then restarts
      await act(async () => { buttonNamed(failureSection, "重启").click(); });
      expect(stopTask).toHaveBeenCalledWith("task-net");
      expect(fetchTaskDetail).toHaveBeenCalledTimes(1);
      expect(startTask).not.toHaveBeenCalled();

      await act(async () => { await vi.advanceTimersByTimeAsync(200); });
      expect(fetchTaskDetail).toHaveBeenCalledTimes(2);
      expect(startTask).toHaveBeenCalledWith("task-net");
    } finally {
      vi.useRealTimers();
    }
  });

  it("reports stop errors and polling timeouts on network-pause holds without calling startTask, and tolerates malformed hrefs", async () => {
    vi.useFakeTimers();
    try {
      await showSections([
        okSection("failure_holds", [
          attentionItem({
            key: "network_pause:task-err", title: "网络恢复等待已到上限", context: "task-err", href: "#tasks/task-err",
            facts: { kind: "network", reason: "Gateway timeout" },
          }),
          attentionItem({
            key: "other-network-item", title: "Malformed href hold", context: "task-fallback", href: "#tasks/%E0%A4%A",
            facts: { kind: "network", reason: "TLS handshake failed" },
          }),
        ]),
      ]);

      const failureSection = host.querySelector('section[aria-label="运行失败等你处理"]')!;
      const rows = failureSection.querySelectorAll("li");
      expect(rows).toHaveLength(2);
      // Malformed percent-encoding falls back to item.context without throwing during render.
      expect(rows[1].textContent).toContain("task-fallback");

      // 1. Stop failure surfaces alert and never polls or restarts.
      vi.mocked(stopTask).mockRejectedValueOnce(new Error("stop refused"));
      await act(async () => { buttonNamed(rows[0], "重启").click(); });
      expect(stopTask).toHaveBeenCalledWith("task-err");
      expect(fetchTaskDetail).not.toHaveBeenCalled();
      expect(startTask).not.toHaveBeenCalled();
      expect(rows[0].querySelector('[role="alert"]')?.textContent).toContain("stop refused");

      // 2. Polling timeout surfaces error and never calls startTask.
      vi.mocked(stopTask).mockResolvedValueOnce(undefined);
      vi.mocked(fetchTaskDetail).mockResolvedValue({ task_id: "task-err", status: "running", group: "in_progress" } as unknown as TaskDetail);
      await act(async () => { buttonNamed(rows[0], "重启").click(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
      expect(startTask).not.toHaveBeenCalled();
      expect(rows[0].querySelector('[role="alert"]')?.textContent).toContain("任务仍在停止中");

      // 3. Unmounting mid-poll aborts cleanly without calling startTask or refetching attention.
      vi.mocked(stopTask).mockResolvedValueOnce(undefined);
      const readsBefore = vi.mocked(fetchAttention).mock.calls.length;
      await act(async () => { buttonNamed(rows[1], "重启").click(); });
      expect(stopTask).toHaveBeenLastCalledWith("task-fallback");
      act(() => { root.unmount(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(startTask).not.toHaveBeenCalled();
      expect(vi.mocked(fetchAttention).mock.calls.length).toBe(readsBefore);
      // Re-create root so afterEach unmount succeeds cleanly.
      root = createRoot(host);
    } finally {
      vi.useRealTimers();
    }
  });

  it("disables continuing at current cap with a hint when spent_usd >= limit_usd", async () => {
    await showSections([
      okSection("cost", [
        attentionItem({
          key: "cost:80", title: "At cap hold", href: "#settings/cost", ref: "C-80",
          facts: { currency: "provider_priced_usd", spent_usd: 5, limit_usd: 5 },
        }),
        attentionItem({
          key: "cost:81", title: "Over cap hold", href: "#settings/cost", ref: "C-81",
          facts: { currency: "provider_priced_usd", spent_usd: 6.25, limit_usd: 5 },
        }),
      ]),
    ]);

    const rows = host.querySelectorAll('section[aria-label="花费等你决定"] li');
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      await act(async () => { buttonNamed(row, "提高上限并继续").click(); });
      const continueCurrent = buttonNamed(row, "按原上限继续");
      expect(continueCurrent.disabled).toBe(true);
      expect(row.textContent).toContain("已达当前上限，需提高上限才能继续");
      await act(async () => { continueCurrent.click(); });
    }
    expect(callV1).not.toHaveBeenCalled();
  });

  it("completes network-pause restart even when a 15-second poll unmounts the paused card mid-wait", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(stopTask).mockResolvedValueOnce(undefined);
      let resolveSecondDetail!: (value: TaskDetail) => void;
      vi.mocked(fetchTaskDetail)
        .mockResolvedValueOnce({ task_id: "task-poll-race", status: "running", group: "in_progress" } as unknown as TaskDetail)
        .mockImplementationOnce(() => new Promise((resolve) => { resolveSecondDetail = resolve; }));
      vi.mocked(startTask).mockResolvedValueOnce(undefined);

      await showSections([
        okSection("failure_holds", [attentionItem({
          key: "network_pause:task-poll-race", title: "网络恢复等待已到上限", context: "task-poll-race",
          href: "#tasks/task-poll-race", facts: { kind: "network", reason: "Upstream timeout" },
        })]),
      ]);

      // Subsequent poll no longer returns the network-pause hold (cleared by stopTask).
      vi.mocked(fetchAttention).mockResolvedValue({
        read_at: "2026-11-20T08:00:15Z", total: 0, sections: [okSection("failure_holds", [])],
      });

      const failureSection = host.querySelector('section[aria-label="运行失败等你处理"]')!;
      await act(async () => { buttonNamed(failureSection, "重启").click(); });
      expect(stopTask).toHaveBeenCalledWith("task-poll-race");
      expect(fetchTaskDetail).toHaveBeenCalledTimes(1);
      expect(startTask).not.toHaveBeenCalled();

      // Advance 200ms so the second fetchTaskDetail is in flight, then trigger the 15s poll that unmounts the card.
      await act(async () => { await vi.advanceTimersByTimeAsync(200); });
      expect(fetchTaskDetail).toHaveBeenCalledTimes(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(host.querySelector('section[aria-label="运行失败等你处理"]')).toBeNull();

      // Resolving the task-inactive check still restarts the task despite the card having unmounted.
      await act(async () => {
        resolveSecondDetail({ task_id: "task-poll-race", status: "stopped", group: "attention" } as unknown as TaskDetail);
      });
      expect(startTask).toHaveBeenCalledWith("task-poll-race");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows and dismisses a page-level alert when restart fails after a 15-second poll unmounts the paused card", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(stopTask).mockResolvedValueOnce(undefined);
      let resolveDetail!: (value: TaskDetail) => void;
      vi.mocked(fetchTaskDetail).mockImplementationOnce(() => new Promise((resolve) => { resolveDetail = resolve; }));
      vi.mocked(startTask).mockRejectedValueOnce(new Error("restart refused"));

      await showSections([
        okSection("failure_holds", [attentionItem({
          key: "network_pause:task-unmount-err", title: "网络恢复等待已到上限", context: "task-unmount-err",
          href: "#tasks/task-unmount-err", facts: { kind: "network", reason: "DNS error" },
        })]),
      ]);
      vi.mocked(fetchAttention).mockResolvedValue({
        read_at: "2026-11-20T08:00:15Z", total: 0, sections: [okSection("failure_holds", [])],
      });

      const failureSection = host.querySelector('section[aria-label="运行失败等你处理"]')!;
      await act(async () => { buttonNamed(failureSection, "重启").click(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(host.querySelector('section[aria-label="运行失败等你处理"]')).toBeNull();

      await act(async () => {
        resolveDetail({ task_id: "task-unmount-err", status: "stopped", group: "attention" } as unknown as TaskDetail);
      });
      const alert = host.querySelector('[role="alert"]')!;
      expect(alert.textContent).toContain("restart refused");
      await act(async () => { buttonNamed(alert, "关闭").click(); });
      expect(host.querySelector('[role="alert"]')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
