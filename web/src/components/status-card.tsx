import { useEffect, useState } from "react";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import { txStatic, useLocale, type Locale } from "@/lib/i18n";
import { startRealtimeTopic } from "@/lib/polling";
import { fetchStatusCard, isStatusCardOff, type StatusManager, type StatusSection, type StatusSession,
  type StatusSnapshot } from "@/lib/status-card";
import { cn } from "@/lib/utils";

const REFRESH_MS = 15_000;
const linkClass = "underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring rounded-sm";
const WAITING: Record<string, [string, string]> = {
  gates: ["门禁", "gates"],
  confirmations: ["待确认操作", "confirmations"],
  client_requests: ["客户端请求", "client requests"],
  schedules: ["失败定时任务", "failed schedules"],
  logins: ["登录授权", "logins"],
  intents: ["意图", "intents"],
  ledger: ["待办事项", "to-dos"],
  deliveries: ["可能未送达消息", "possibly undelivered"],
  reminders: ["未确认送达的提醒", "reminders not confirmed delivered"],
};
const BACKGROUND: Record<string, [string, string]> = {
  completion: ["任务收尾", "wrapping up a task"],
  own: ["自主回合", "its own turn"],
};

function waitingLabel(kind: string, locale: Locale): string {
  const pair = WAITING[kind];
  return pair ? txStatic(pair[0], pair[1], locale) : kind;
}

const time = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
/** A due time in the zone the snapshot names (what `/status` shows), the browser's when it names none or an unknown one. */
const when = (iso: string, timeZone?: string | null) => {
  const d = new Date(iso);
  const fmt = (o: Intl.DateTimeFormatOptions) => {
    try { return d.toLocaleString([], { ...o, timeZone: timeZone || undefined }); }
    catch { return d.toLocaleString([], o); }
  };
  const day = fmt({ year: "numeric", month: "numeric", day: "numeric" });
  const today = new Date().toLocaleString([], { year: "numeric", month: "numeric", day: "numeric", timeZone: timeZone || undefined });
  const clock = fmt({ hour: "2-digit", minute: "2-digit" });
  return day === today ? clock : `${fmt({ month: "short", day: "numeric" })} ${clock}`;
};
function elapsed(seconds: number | null | undefined, locale: Locale): string {
  if (seconds == null || seconds < 60) return txStatic("不足 1 分钟", "under a minute", locale);
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return txStatic(`${minutes} 分钟`, `${minutes} min`, locale);
  const rest = minutes % 60;
  return txStatic(
    `${Math.floor(minutes / 60)} 小时${rest ? ` ${rest} 分钟` : ""}`,
    `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`,
    locale,
  );
}
function where(s: StatusSession, locale: Locale): string {
  if (s.channel === "web") return s.client_id ? txStatic("API 客户端", "an API client", locale) : txStatic("控制台", "the console", locale);
  if (s.channel === "telegram") return s.group ? txStatic("Telegram 群聊", "a Telegram group", locale) : "Telegram";
  if (s.channel === "lark" || s.channel === "lark_bot") return s.group ? txStatic("飞书群聊", "a Lark group", locale) : txStatic("飞书", "Lark", locale);
  return txStatic("对话", "a chat", locale);
}
function sessionText(s: StatusSession, locale: Locale): string {
  if (s.state === "background") {
    const pair = BACKGROUND[s.origin ?? ""] ?? BACKGROUND.own;
    const origin = txStatic(pair[0], pair[1], locale);
    const dur = elapsed(s.elapsed_seconds, locale);
    return txStatic(`正在后台运行（${origin}，${dur}）`, `running a background turn (${origin}, ${dur})`, locale);
  }
  const dur = elapsed(s.elapsed_seconds, locale);
  const target = where(s, locale);
  return txStatic(`正在${target}回复你（${dur}）`, `answering you in ${target} (${dur})`, locale);
}

function Row({ label, section, children }: { label: string; section: StatusSection; children: React.ReactNode }) {
  const { tx } = useLocale();
  const failed = section.state === "error";
  return (
    <div role={failed ? "alert" : undefined} className="flex flex-col gap-x-4 gap-y-0.5 py-2 text-sm sm:flex-row">
      <span className="w-28 shrink-0 text-xs text-muted-foreground sm:pt-0.5">{label}</span>
      <div className="min-w-0 flex-1">
        {failed ? <span className="text-destructive">{section.error || tx("无法读取此项", "Cannot read this part")}</span>
          : section.state === "unknown" ? <span className="text-muted-foreground">{tx("此处暂不可用", "Not available here")}</span> : children}
      </div>
    </div>
  );
}

function ManagerLines({ managers }: { managers: StatusManager[] }) {
  const { locale, tx } = useLocale();
  return (
    <ul className="space-y-1">
      {managers.map((m) => {
        const busy = m.sessions.filter((s) => s.state !== "idle");
        return (
          <li key={m.manager_id} className="break-words">
            {managers.length > 1 && (
              <span className="font-medium">
                {formatEmployeeDisplayName({ id: m.manager_id, name: m.name || m.manager_id }, locale)}:{" "}
              </span>
            )}
            {busy.length ? busy.map((s) => sessionText(s, locale)).join(tx("；", "; ")) : tx("空闲", "Idle")}
            <span className="text-muted-foreground">{tx(` · ${m.queued} 条排队`, ` · ${m.queued} queued`)}</span>
          </li>
        );
      })}
    </ul>
  );
}

function Rows({ sections }: { sections: StatusSection[] }) {
  const { locale, tx } = useLocale();
  const get = (name: string) => sections.find((s) => s.name === name);
  const manager = get("manager") as Extract<StatusSection, { name: "manager" }> | undefined;
  const waiting = get("waiting") as Extract<StatusSection, { name: "waiting" }> | undefined;
  const reminders = get("reminders") as Extract<StatusSection, { name: "reminders" }> | undefined;
  const tasks = get("tasks") as Extract<StatusSection, { name: "tasks" }> | undefined;
  const schedules = get("schedules") as Extract<StatusSection, { name: "schedules" }> | undefined;
  const kinds = (waiting?.kinds ?? []).filter((k) => k.count > 0 || k.state !== "ok");
  const nextFire = schedules?.next?.find((n) => n.next_fire_at);
  return (
    <div className="divide-y divide-border">
      {manager && <Row label={tx("Bots", "Bots")} section={manager}><ManagerLines managers={manager.managers ?? []} /></Row>}
      {waiting && (
        <Row label={tx("待你处理", "Waiting for you")} section={waiting}>
          {kinds.length === 0 ? <span className="text-muted-foreground">{tx("无", "Nothing")}</span> : (
            <ul className="flex flex-wrap gap-x-4 gap-y-1">
              {kinds.map((k) => {
                const label = waitingLabel(k.kind, locale);
                return (
                  <li key={k.kind} role={k.state === "error" ? "alert" : undefined}>
                    {k.state === "error"
                      ? <span className="text-destructive">{tx(`${label}：${k.error || "无法读取"}`, `${label}: ${k.error || "cannot read"}`)}</span>
                      : k.state === "unknown"
                        ? <span className="text-muted-foreground">{tx(`${label}：此处暂不可用`, `${label}: Not available here`)}</span>
                        : <a href="#work/manager" className={cn("text-warning", linkClass)}>{tx(`${k.count} 项${label}`, `${k.count} ${label}`)}</a>}
                  </li>
                );
              })}
            </ul>
          )}
        </Row>
      )}
      {reminders && (
        <Row label={tx("下次提醒", "Next reminder")} section={reminders}>
          {reminders.next ? (
            <span className="break-words">{reminders.next.due_at && <span className="text-muted-foreground">{when(reminders.next.due_at, reminders.next.timezone)} · </span>}{reminders.next.text}</span>
          ) : <span className="text-muted-foreground">{tx("无", "None")}</span>}
        </Row>
      )}
      {tasks && <Row label={tx("任务", "Tasks")} section={tasks}><a href="#tasks" className={linkClass}>{tx(`${tasks.count ?? 0} 个运行中`, `${tasks.count ?? 0} running`)}</a></Row>}
      {schedules && (
        <Row label={tx("定时任务", "Schedules")} section={schedules}>
          <a href="#schedules" className={linkClass}>{tx(`${schedules.running?.length ?? 0} 个运行中`, `${schedules.running?.length ?? 0} running`)}</a>
          <span className="text-muted-foreground">{nextFire ? tx(` · 下次 ${when(nextFire.next_fire_at!, nextFire.timezone)}`, ` · next ${when(nextFire.next_fire_at!, nextFire.timezone)}`) : ""}</span>
        </Row>
      )}
    </div>
  );
}

/** What the Manager and the queues are doing now (`status_card.get`, the snapshot `/status` sends). Off (HTTP 409):
 * renders nothing and stops asking. A failed read keeps the last snapshot and says so. */
export function StatusCard() {
  const { tx } = useLocale();
  const [snapshot, setSnapshot] = useState<StatusSnapshot | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    return startRealtimeTopic(["system.changed", "task.changed", "gate.changed", "schedule.changed"], async (signal) => {
      try {
        const next = await fetchStatusCard(signal);
        if (signal.aborted) return;
        setSnapshot(next);
        setError("");
      } catch (e) {
        if (signal.aborted) return;
        if (isStatusCardOff(e)) { setSnapshot(null); setError(""); return true; }
        setError(e instanceof Error ? e.message : String(e));
      }
    }, { fallbackPollMs: REFRESH_MS });
  }, []);

  if (!snapshot && !error) return null;
  const heading = tx("实时状态", "Status");
  return (
    <section aria-label={heading} className="rounded-lg border border-border bg-card px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="text-sm font-semibold">{heading}</h2>
        {snapshot && <span className="text-xs text-muted-foreground">{tx(`更新于 ${time(snapshot.read_at)}`, `As of ${time(snapshot.read_at)}`)}</span>}
      </div>
      {error && (
        <p role="alert" className={cn("mt-2 text-xs text-destructive", snapshot && "mb-1")}>
          {tx(
            `无法加载状态（${error}）${snapshot ? "；以下为上次读取的快照。" : "。"}`,
            `Cannot load the status (${error})${snapshot ? "; this is the last snapshot read." : "."}`,
          )}
        </p>
      )}
      {snapshot && <div className="mt-2"><Rows sections={snapshot.sections} /></div>}
    </section>
  );
}
