import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { LeadsTab } from "@/components/leads-tab";
import { MessageCollectionStatus } from "@/components/message-collection-status";
import { TabStrip } from "@/components/tab-strip";
import { LABEL, SELECT } from "@/components/registry-ui";
import { leadsSettingsGet } from "@/lib/api-leads";
import {
  configureMessageStream, fetchMessageStream, fetchMessageStreamRuns, fetchMessageStreamChats,
  setMessageStreamChat, previewMessageStreamDeletion, deleteMessageStream, triageWhy,
  type MessageStreamRun, type MessageStreamSource, type MessageStreamChat,
  type MessageStreamDeletion, type MessageStreamDeletionPreview, type TriageWhy,
} from "@/lib/api";
import { sinceText } from "@/lib/gates";
import { useLocale, type Locale } from "@/lib/i18n";
import { cn, formatBytes } from "@/lib/utils";
import { startRealtimeTopic } from "@/lib/polling";
import { errorText } from "@/lib/use-action";

const REFRESH_MS = 10_000;

const HEALTH: Record<
  MessageStreamSource["health"],
  { label: { zh: string; en: string }; variant: "success" | "warning" | "outline" | "destructive"; note: { zh: string; en: string } }
> = {
  healthy: {
    label: { zh: "健康", en: "Healthy" },
    variant: "success",
    note: { zh: "上一轮采集已完成，消息流已是最新。", en: "The last pass finished and the stream is current." },
  },
  degraded: {
    label: { zh: "降级", en: "Degraded" },
    variant: "warning",
    note: { zh: "上一轮未能读完所有文件；错误详情见运行记录。", en: "The last pass did not finish every file; its error is in the run list." },
  },
  stale: {
    label: { zh: "陈旧", en: "Stale" },
    variant: "destructive",
    note: { zh: "已超过一小时没有完成的采集轮次。", en: "No pass has finished for over an hour." },
  },
  off: {
    label: { zh: "已关闭", en: "Off" },
    variant: "outline",
    note: { zh: "当前未在读取。已存储的消息会保留。", en: "Nothing is being read. What was stored stays." },
  },
};

const RUN_STATUS: Record<string, "success" | "warning" | "destructive" | "outline"> = {
  ok: "success", running: "outline", partial: "warning", interrupted: "warning",
};
const RUN_STATUS_ZH: Record<string, string> = {
  ok: "成功", running: "运行中", partial: "部分完成", interrupted: "已中断", failed: "失败",
};
const CHAT_STATE_ZH: Record<string, string> = {
  active: "正常", failing: "失败", idle: "空闲",
};
const CHAT_KIND_ZH: Record<string, string> = {
  group: "群聊", p2p: "私聊", topic: "话题群",
};

const when = (iso: string | null, locale: Locale) => {
  if (!iso) return locale === "zh" ? "从未" : "never";
  return locale === "zh"
    ? `${sinceText(iso, "zh-CN") || "0 秒"}前`
    : `${sinceText(iso) || "0 s"} ago`;
};

const duration = (run: MessageStreamRun, locale: Locale) => {
  if (!run.finished_at) return "";
  const seconds = Math.max(0, Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000));
  if (locale === "zh") {
    return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
  }
  return seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
};

function Fact({ label, value, hint }: { label: string; value: React.ReactNode; hint?: string }) {
  return (
    <div className="min-w-0">
      <dt className={LABEL}>{label}</dt>
      <dd className="mt-0.5 text-lg font-semibold tabular-nums">{value}</dd>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}

function SetupForm({ source, busy, onStart }: {
  source: MessageStreamSource | null; busy: boolean;
  onStart: (fields: { bridge_dir: string; start_from: "end" | "beginning"; user_open_id: string | null }) => void;
}) {
  const { tx } = useLocale();
  const id = useId();
  const [dir, setDir] = useState(source?.bridge_dir ?? "");
  const [openId, setOpenId] = useState(source?.user_open_id ?? "");
  const [startFrom, setStartFrom] = useState<"end" | "beginning">(source?.start_from ?? "end");
  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        if (dir.trim()) onStart({ bridge_dir: dir.trim(), start_from: startFrom, user_open_id: openId.trim() || null });
      }}
    >
      <p className="text-sm text-muted-foreground">
        {tx(
          "Looper 可以读取本机已在运行的采集器生成的按会话文件，并将消息保存到自己的数据库中。它只读取这些文件，不会调用飞书接口。",
          "Looper can read the per-chat files of a collector that already runs on this machine, and keep the messages in its own database. It only reads those files; it does not call Lark.",
        )}
      </p>
      <div className="space-y-1.5">
        <label htmlFor={`${id}-dir`} className={LABEL}>
          {tx("采集器目录（包含 chats/ 的目录）", "Collector directory (the one that holds chats/)")}
        </label>
        <Input id={`${id}-dir`} className="font-mono" placeholder="/path/to/collector" value={dir}
          onChange={(e) => setDir(e.target.value)} disabled={busy} />
      </div>
      <div className="space-y-1.5">
        <label htmlFor={`${id}-from`} className={LABEL}>{tx("起始位置", "Start from")}</label>
        <select id={`${id}-from`} value={startFrom} disabled={busy} onChange={(e) => setStartFrom(e.target.value as "end" | "beginning")}
          className={SELECT}>
          <option value="end">{tx("从现在开始：仅采集此后到达的新消息", "Now: only messages that arrive from here on")}</option>
          <option value="beginning">{tx("从头开始：导入文件中保存的全部历史消息", "The beginning: import everything the files hold")}</option>
        </select>
        <p className="text-xs text-muted-foreground">
          {tx(
            "导入大量历史消息会花费一些时间，并将原始消息保存在数据库中（机器人消息 30 天后仅保留文本）。",
            "Importing a large history takes a while and keeps raw messages in the database (a bot's after 30 days as text only).",
          )}
        </p>
      </div>
      <div className="space-y-1.5">
        <label htmlFor={`${id}-open`} className={LABEL}>{tx("你的飞书 open id（可选）", "Your Lark open id (optional)")}</label>
        <Input id={`${id}-open`} className="font-mono" placeholder="ou_…" value={openId}
          onChange={(e) => setOpenId(e.target.value)} disabled={busy} />
        <p className="text-xs text-muted-foreground">{tx("用于让 Looper 标记哪些消息提到了你。", "Lets Looper mark which messages mention you.")}</p>
      </div>
      <Button type="submit" disabled={busy || !dir.trim()} className="min-h-11">
        {busy && <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
        {tx("开始读取", "Start reading")}
      </Button>
    </form>
  );
}

function StatusCard({ source, busy, onSwitch }: { source: MessageStreamSource; busy: boolean; onSwitch: (on: boolean) => void }) {
  const { locale, tx } = useLocale();
  const health = HEALTH[source.health];
  const on = source.ingest_mode !== "off";
  return (
    <Card>
      <CardHeader className="flex-row flex-wrap items-center gap-3">
        <CardTitle className="text-base text-foreground">{source.name}</CardTitle>
        <Badge variant={health.variant}>{health.label[locale]}</Badge>
        <span className="flex-1" />
        <label className="flex min-h-11 cursor-pointer items-center gap-2 text-sm">
          <Switch checked={on} disabled={busy} onChange={onSwitch} label={tx(`读取 ${source.name}`, `Read ${source.name}`)} />
          <span>{on ? tx("读取中", "Reading") : tx("未读取", "Not reading")}</span>
        </label>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm text-muted-foreground">
          {source.ingest_mode === "collect" ? (
            tx(
              "进程内用户消息采集已启用；登录、运行时间规则和完整性见采集与对账面板。",
              "In-process user message collection is enabled; see the collection and reconciliation panel for sign-in, schedule rules, and completeness.",
            )
          ) : locale === "zh" ? (
            <>{health.note.zh} 模式：{source.ingest_mode}，按 <span className="font-mono">{source.cron}</span>（{source.timezone}）定期执行。</>
          ) : (
            <>{health.note.en} Mode: {source.ingest_mode}, every pass on <span className="font-mono">{source.cron}</span> ({source.timezone}).</>
          )}
        </p>
        <dl className="grid grid-cols-2 gap-x-6 gap-y-4 sm:grid-cols-4">
          <Fact
            label={tx("已存储消息", "Messages stored")}
            value={source.events.toLocaleString()}
            hint={tx(`最近 1 小时新增 ${source.events_last_hour.toLocaleString()} 条`, `${source.events_last_hour.toLocaleString()} in the last hour`)}
          />
          <Fact label={tx("最新消息", "Newest message")} value={when(source.newest_sent_at, locale)} />
          <Fact label={tx("上次成功采集", "Last good pass")} value={when(source.last_ok_at, locale)} />
          <Fact
            label={tx("会话", "Chats")}
            value={source.chats.toLocaleString()}
            hint={tx(`${source.chats_excluded} 个已排除 · ${source.chats_failing} 个失败`, `${source.chats_excluded} excluded · ${source.chats_failing} failing`)}
          />
        </dl>
        {source.ingest_mode !== "collect" && <p className="break-all font-mono text-xs text-muted-foreground">{source.bridge_dir}</p>}
        <dl className="grid grid-cols-2 gap-x-6 gap-y-4 sm:grid-cols-4">
          <Fact
            label={tx("原始存储", "Raw storage")}
            value={formatBytes(source.body_bytes)}
            hint={tx(`24 小时内新增 ${formatBytes(source.body_bytes_last_day)}`, `${formatBytes(source.body_bytes_last_day)} added in 24 h`)}
          />
          <Fact
            label={tx("24 小时消息数", "Daily events")}
            value={source.events_last_day.toLocaleString()}
            hint={tx("过去 24 小时内入库", "Ingested in the last 24 h")}
          />
          <Fact
            label={tx("已过期原始体", "Bodies expired")}
            value={source.bodies_dropped.toLocaleString()}
            hint={tx("消息文本已保留", "Message text is kept")}
          />
          <Fact label={tx("上次保留清理", "Retention last ran")} value={when(source.retention_last_at, locale)} />
        </dl>
        <p className="text-xs text-muted-foreground">
          {locale === "zh" ? (
            <>
              保留策略：人工原始消息{source.body_retention_days == null ? "永久保留" : `保留 ${source.body_retention_days} 天`}；
              机器人原始消息{source.app_body_retention_days == null ? "永久保留" : `保留 ${source.app_body_retention_days} 天`}。
              过期的原始消息体每天清理一次，消息文本会保留。本页面不会展示消息正文。
            </>
          ) : (
            <>
              Retention: human raw messages {source.body_retention_days == null ? "kept indefinitely" : `kept for ${source.body_retention_days} days`};
              {" "}bot raw messages {source.app_body_retention_days == null ? "kept indefinitely" : `kept for ${source.app_body_retention_days} days`}.
              {" "}Expired raw bodies are cleared daily. Text is kept. This page never shows message text.
            </>
          )}
        </p>
      </CardContent>
    </Card>
  );
}

function RunList({ runs }: { runs: MessageStreamRun[] }) {
  const { locale, tx } = useLocale();
  if (runs.length === 0) return <p className="text-sm text-muted-foreground">{tx("尚未执行过采集轮次。", "No pass has run yet.")}</p>;
  return (
    <ul className="divide-y divide-border rounded-lg border border-border bg-card">
      {runs.map((run) => {
        const dur = duration(run, locale);
        return (
          <li key={run.run_id} className="space-y-1 px-4 py-3 text-sm">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <Badge variant={RUN_STATUS[run.status] ?? "destructive"}>
                {locale === "zh" ? (RUN_STATUS_ZH[run.status] ?? run.status) : run.status}
              </Badge>
              <span className="tabular-nums" title={run.started_at}>{when(run.started_at, locale)}</span>
              <span className="text-muted-foreground">
                {run.mode}
                {run.trigger === "manual" ? tx(" · 手动", " · manual") : ""}
                {dur && ` · ${dur}`}
              </span>
              <span className="flex-1" />
              <span className="tabular-nums">
                {locale === "zh"
                  ? `${run.events_new} 条新增 · ${run.events_seen} 条已存储 · ${run.events_skipped} 条跳过 · ${run.skipped_by_deletion} 条因删除跳过${run.files_rescanned ? ` · 重读 ${run.files_rescanned} 个文件` : ""}`
                  : `${run.events_new} new · ${run.events_seen} already stored · ${run.events_skipped} skipped · ${run.skipped_by_deletion} skipped by deletion${run.files_rescanned ? ` · ${run.files_rescanned} file${run.files_rescanned === 1 ? "" : "s"} read again` : ""}`}
              </span>
            </div>
            {run.error && <p className="text-xs text-destructive [overflow-wrap:anywhere]">{run.error}</p>}
          </li>
        );
      })}
    </ul>
  );
}

function Chats({ sourceId, refresh }: { sourceId: string; refresh: number }) {
  const { locale, tx } = useLocale();
  const [chats, setChats] = useState<MessageStreamChat[]>([]);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => startRealtimeTopic(["system.changed", "intent.changed", "attention.changed"], async (signal) => {
    try {
      const result = await fetchMessageStreamChats(sourceId, query, signal);
      if (!signal.aborted) { setChats(result.chats); setError(""); setLoading(false); }
    } catch (err) {
      if (!signal.aborted) { setError(errorText(err)); setLoading(false); }
    }
  }, { fallbackPollMs: REFRESH_MS }), [sourceId, query, attempt, refresh]);
  const include = async (chat: MessageStreamChat, included: boolean) => {
    setBusy(true);
    try {
      await setMessageStreamChat(sourceId, chat.chat_id, included);
      setAttempt((n) => n + 1);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  };
  return (
    <Card>
      <CardHeader><CardTitle className="text-base text-foreground">{tx("会话", "Chats")}</CardTitle></CardHeader>
      <CardContent className="space-y-3">
        <form aria-label={tx("搜索会话", "Search chats")} className="flex gap-2" onSubmit={(event) => { event.preventDefault(); setQuery(search.trim()); }}>
          <Input aria-label={tx("搜索会话", "Search chats")} placeholder={tx("搜索会话名称或 ID", "Search chat name or ID")} value={search} onChange={(event) => setSearch(event.target.value)} />
          <Button type="submit" variant="outline">{tx("搜索", "Search")}</Button>
        </form>
        <p className="text-xs text-muted-foreground">
          {tx(
            "排除会话后会停止采集并将其移出所有订阅窗口，已存储的消息在删除前仍会保留。最多显示 200 个匹配会话，可通过搜索缩小范围。",
            "Excluding a chat stops collection and removes it from every subscription window. Stored messages remain until deleted. Up to 200 matching chats are shown; search to narrow the list.",
          )}
        </p>
        {error && (
          <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">
            {tx(`无法更新会话（${error}）`, `Cannot update chats (${error})`)}{" "}
            <Button variant="outline" size="sm" onClick={() => setAttempt((n) => n + 1)}>{tx("重试会话", "Retry chats")}</Button>
          </p>
        )}
        {loading ? <p role="status" className="text-sm text-muted-foreground">{tx("正在加载会话…", "Loading chats…")}</p> : error && chats.length === 0 ? null : chats.length === 0 ?
          <p className="text-sm text-muted-foreground">{tx("未找到会话。", "No chats found.")}</p> : (
            <div role="region" aria-label={tx("会话列表", "Chat table")} tabIndex={0} className="overflow-x-auto focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring">
              <table className="w-full min-w-xl text-left text-sm">
                <thead className="text-xs text-muted-foreground"><tr>
                  <th scope="col" className="px-2 py-2 font-medium">{tx("会话", "Chat")}</th>
                  <th scope="col" className="px-2 py-2 font-medium">{tx("状态", "State")}</th>
                  <th scope="col" className="px-2 py-2 text-right font-medium">{tx("7 天消息数", "7-day events")}</th>
                  <th scope="col" className="px-2 py-2 font-medium">{tx("纳入采集", "Included")}</th>
                </tr></thead>
                <tbody className="divide-y divide-border">{chats.map((chat) => (
                  <tr key={chat.chat_id}>
                    <td className="min-w-40 max-w-48 px-2 py-3 [overflow-wrap:anywhere]">
                      <span className="font-medium">{chat.name || (chat.purged_at ? tx("已删除会话", "Deleted chat") : tx("未命名会话", "Unnamed chat"))}</span>
                      <span className="block font-mono text-xs text-muted-foreground">{chat.chat_id}</span>
                      <span className="text-xs text-muted-foreground">{locale === "zh" ? (CHAT_KIND_ZH[chat.kind] ?? chat.kind) : chat.kind}</span>
                    </td>
                    <td className="px-2 py-3">
                      <Badge variant={chat.state === "failing" ? "warning" : "outline"}>
                        {locale === "zh" ? (CHAT_STATE_ZH[chat.state] ?? chat.state) : chat.state}
                      </Badge>
                    </td>
                    <td className="px-2 py-3 text-right tabular-nums">{chat.events_7d.toLocaleString()}</td>
                    <td className="px-2 py-3">
                      <label className="flex min-h-11 items-center gap-2 text-xs">
                        <Switch checked={chat.inclusion === "included"} disabled={busy || !!chat.purged_at}
                          label={tx(`纳入 ${chat.name || chat.chat_id}`, `Include ${chat.name || chat.chat_id}`)}
                          onChange={(included) => void include(chat, included)} />
                        {chat.purged_at ? tx("已删除", "Deleted") : chat.inclusion === "included" ? tx("已纳入", "Included") : tx("已排除", "Excluded")}
                      </label>
                    </td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          )}
      </CardContent>
    </Card>
  );
}

function Deletion({ sourceId, onDeleted }: { sourceId: string; onDeleted: () => void }) {
  const { locale, tx } = useLocale();
  const id = useId();
  const [scope, setScope] = useState<MessageStreamDeletion["scope"]>("message");
  const [messageId, setMessageId] = useState("");
  const [chatId, setChatId] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [review, setReview] = useState<{ target: MessageStreamDeletion; preview: MessageStreamDeletionPreview } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState("");
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const reviewButton = useRef<HTMLButtonElement>(null);
  const hadReview = useRef(false);
  useEffect(() => {
    if (review) reviewHeading.current?.focus();
    else if (hadReview.current) reviewButton.current?.focus();
    hadReview.current = !!review;
  }, [review]);
  const now = new Date();
  const maxDate = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  const valid = scope === "message" ? !!messageId.trim() : scope === "chat" ? !!chatId.trim() :
    !!start && !!end && Date.parse(start) < Date.parse(end) && Date.parse(end) <= now.getTime();
  const preview = async () => {
    setBusy(true); setError(""); setResult("");
    try {
      const target: MessageStreamDeletion = { source_id: sourceId, scope,
        ...(scope === "message" ? { message_id: messageId.trim() } : scope === "chat" ? { chat_id: chatId.trim() } :
          { start: new Date(start).toISOString(), end: new Date(end).toISOString(), ...(chatId.trim() ? { chat_id: chatId.trim() } : {}) }) };
      setReview({ target, preview: await previewMessageStreamDeletion(target) });
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  };
  const remove = async () => {
    if (!review) return;
    setBusy(true); setError("");
    try {
      const response = await deleteMessageStream({ ...review.target, confirmation_token: review.preview.confirmation_token }, review.preview.session);
      setResult(tx(
        `已删除 ${response.deleted} 条消息。已写入删除墓碑以防止重新导入。`,
        `Deleted ${response.deleted} events. A deletion tombstone prevents re-import.`,
      ));
      setReview(null); onDeleted();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  };
  return (
    <Card>
      <CardHeader><CardTitle className="text-base text-foreground">{tx("删除已存储消息", "Delete stored messages")}</CardTitle></CardHeader>
      <CardContent className="space-y-3">
        {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{tx(`删除失败（${error}）`, `Deletion failed (${error})`)}</p>}
        {result && <p role="status" className="text-sm">{result}</p>}
        {!review ? (
          <form className="space-y-3" onSubmit={(event) => { event.preventDefault(); if (valid) void preview(); }}>
            <div className="space-y-1.5">
              <label className={LABEL} htmlFor={`${id}-scope`}>{tx("1. 选择删除范围", "1. Choose what to delete")}</label>
              <select id={`${id}-scope`} className={SELECT} disabled={busy} value={scope} onChange={(event) => setScope(event.target.value as MessageStreamDeletion["scope"])}>
                <option value="message">{tx("单条消息", "One message")}</option>
                <option value="range">{tx("时间范围", "Time range")}</option>
                <option value="chat">{tx("整个会话", "Whole chat")}</option>
              </select>
            </div>
            {scope === "message" ? (
              <div className="space-y-1.5"><label className={LABEL} htmlFor={`${id}-message`}>{tx("消息 ID", "Message ID")}</label>
                <Input id={`${id}-message`} aria-label={tx("消息 ID", "Message ID")} required value={messageId} disabled={busy} onChange={(event) => setMessageId(event.target.value)} /></div>
            ) : (
              <div className="space-y-1.5">
                <label className={LABEL} htmlFor={`${id}-chat`}>
                  {tx("会话 ID", "Chat ID")}{scope === "range" ? tx("（可选；留空表示所有会话）", " (optional; blank means all chats)") : ""}
                </label>
                <Input id={`${id}-chat`} aria-label={tx("会话 ID", "Chat ID")} required={scope === "chat"} value={chatId} disabled={busy} onChange={(event) => setChatId(event.target.value)} />
              </div>
            )}
            {scope === "range" && <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1.5"><label className={LABEL} htmlFor={`${id}-start`}>{tx("起始时间（含，本地时间）", "From (inclusive, local time)")}</label>
                <Input id={`${id}-start`} type="datetime-local" max={maxDate} required value={start} disabled={busy} onChange={(event) => setStart(event.target.value)} /></div>
              <div className="space-y-1.5"><label className={LABEL} htmlFor={`${id}-end`}>{tx("截止时间（不含，本地时间）", "Until (exclusive, local time)")}</label>
                <Input id={`${id}-end`} type="datetime-local" max={maxDate} required value={end} disabled={busy} onChange={(event) => setEnd(event.target.value)} /></div>
            </div>}
            <p className="text-xs text-muted-foreground">
              {tx(
                "删除整个会话还会清除其名称并将其排除。删除不可撤销，且会阻止匹配的消息在后续被重新导入。",
                "Whole-chat deletion also erases its name and excludes it. Deletions cannot be undone and block matching messages from future imports.",
              )}
            </p>
            <Button ref={reviewButton} type="submit" variant="outline" disabled={busy || !valid}>{tx("预览删除影响", "Review deletion")}</Button>
          </form>
        ) : (
          <div className="space-y-3" aria-labelledby={`${id}-review`}>
            <h3 ref={reviewHeading} tabIndex={-1} id={`${id}-review`} className="text-sm font-medium focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring">
              {tx(`2. 确认删除 ${review.preview.events.toLocaleString()} 条消息`, `2. Confirm deletion of ${review.preview.events.toLocaleString()} events`)}
            </h3>
            <p className="break-all text-sm">
              {review.target.scope === "message"
                ? tx(`消息：${review.target.message_id}`, `Message: ${review.target.message_id}`)
                : review.target.scope === "chat"
                  ? tx(`整个会话：${review.target.chat_id}`, `Whole chat: ${review.target.chat_id}`)
                  : locale === "zh"
                    ? `${review.target.start} 至 ${review.target.end}（不含截止），${review.target.chat_id || "所有会话"}`
                    : `${review.target.start} to ${review.target.end} (end excluded), ${review.target.chat_id || "all chats"}`}
            </p>
            <p className="text-sm font-medium">{tx("此删除无法影响以下范围：", "This deletion cannot reach:")}</p>
            <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
              <li>{tx("已推送到目标会话的输出内容。", "Already pushed outputs in destination chats.")}</li>
              <li>{tx("运行历史中保存的处理器运行输出。", "Processor run outputs stored in run history.")}</li>
              <li>
                {locale === "zh"
                  ? `${review.preview.backups.count} 份升级备份；最早时间：${review.preview.backups.earliest_at || "无"}。较早备份在轮转清理前仍保留原内容；结构变更备份现已排除消息行。`
                  : `${review.preview.backups.count} upgrade backups; earliest: ${review.preview.backups.earliest_at || "none"}. Older backups retain their contents until rotated away; schema-change backups now exclude message rows.`}
              </li>
              <li>
                {tx(
                  "启用每日消息备份时仅保留最新 7 份，较早副本会随轮转过期清理；未启用时不会新建消息备份。",
                  "When enabled, daily message backups keep the newest 7 copies; older copies age out through rotation. When disabled, no new message backup is created.",
                )}
              </li>
              <li>{tx("外部 lark-chat 归档及其他采集器文件。", "The external lark-chat archive and other collector files.")}</li>
            </ul>
            <div className="flex flex-wrap gap-2">
              <Button variant="destructive" disabled={busy} onClick={() => void remove()}>{tx("确认删除", "Confirm deletion")}</Button>
              <Button variant="outline" disabled={busy} onClick={() => { setReview(null); setError(""); }}>{tx("返回", "Back")}</Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

const WHY_CASE: Record<TriageWhy["case"], { zh: string; en: string }> = {
  triage_off: { zh: "分流没开", en: "Triage is off" },
  out_of_scope: { zh: "不在分流范围", en: "Out of triage scope" },
  not_yet: { zh: "还没轮到这条消息", en: "Not processed yet" },
  skipped: { zh: "这一段被跳过", en: "Window was skipped" },
  event: { zh: "有事件引用", en: "Cited by an event" },
  uncited: { zh: "忽略（未引用）", en: "Ignored (uncited)" },
  unknown: { zh: "无法判断", en: "Unable to determine" },
};
const WHY_RULE: Record<NonNullable<TriageWhy["rule"]>, { zh: string; en: string }> = {
  chat_excluded: { zh: "会话被排除", en: "Chat excluded" },
  sender_kind: { zh: "发送人类型不符", en: "Sender type excluded" },
  imported_history: { zh: "导入的历史", en: "Imported history" },
  own_app: { zh: "Looper 自己的应用", en: "Looper's own app" },
};
const WHY_CATEGORY: Record<NonNullable<TriageWhy["category"]>, { zh: string; en: string }> = {
  important: { zh: "重要", en: "important" },
  digest: { zh: "进摘要", en: "digest" },
  ignore: { zh: "忽略", en: "ignore" },
};
const WHY_KIND: Record<NonNullable<TriageWhy["reason_kind"]>, { zh: string; en: string }> = {
  model: { zh: "模型给出", en: "From model" },
  raised: { zh: "代码调高", en: "Raised by code" },
  uncited: { zh: "未引用", en: "Uncited" },
};

function whyNext(answer: TriageWhy, locale: Locale): string {
  if (locale === "zh") {
    if (answer.case === "triage_off") return answer.cause === "no_subscription" ? "先建一条分流订阅。" : "分流开关是关的。";
    if (answer.case === "out_of_scope") return `范围规则：${answer.rule ? WHY_RULE[answer.rule].zh : "没有对上的规则"}`;
    if (answer.case === "not_yet") return answer.next_run_at ? `下次运行：${answer.next_run_at}` : "没有下次运行。";
    if (answer.case === "skipped") return `跳过原因：${answer.skip_reason ?? ""}`;
    if (answer.case === "event") return answer.handling ?? "这条消息已有事件。";
    if (answer.case === "uncited") return "处理器没有提到这条消息。";
    return `已核对：${(answer.checked ?? []).join("、")}`;
  }
  if (answer.case === "triage_off") return answer.cause === "no_subscription" ? "Create a triage subscription first." : "Triage is switched off.";
  if (answer.case === "out_of_scope") return `Scope rule: ${answer.rule ? WHY_RULE[answer.rule].en : "no matching rule"}`;
  if (answer.case === "not_yet") return answer.next_run_at ? `Next run: ${answer.next_run_at}` : "No next run scheduled.";
  if (answer.case === "skipped") return `Skip reason: ${answer.skip_reason ?? ""}`;
  if (answer.case === "event") return answer.handling ?? "This message already has an event.";
  if (answer.case === "uncited") return "The processor did not cite this message.";
  return `Checked: ${(answer.checked ?? []).join(", ")}`;
}

/** Look up one message. The stream has no per-message list yet, so this is a paste box rather than a label on each row. */
function WhyLookup() {
  const { locale, tx } = useLocale();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [answer, setAnswer] = useState<TriageWhy | null>(null);
  const ask = async (event: FormEvent) => {
    event.preventDefault();
    const ref = message.trim();
    if (!ref) return;
    setBusy(true);
    setError("");
    try {
      setAnswer(await triageWhy(ref));
    } catch (err) {
      setAnswer(null);
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };
  const conclusion = answer == null ? "" : answer.case === "event" && answer.category
    ? locale === "zh"
      ? `${WHY_CASE.event.zh}（${WHY_CATEGORY[answer.category].zh}）`
      : `${WHY_CASE.event.en} (${WHY_CATEGORY[answer.category].en})`
    : WHY_CASE[answer.case][locale];
  const whyTitle = tx("为什么没告诉我", "Why wasn't I notified?");
  return (
    <section aria-labelledby="why-title">
      <Card>
        <CardHeader><CardTitle id="why-title" className="text-base text-foreground">{whyTitle}</CardTitle></CardHeader>
        <CardContent className="space-y-3">
          <form aria-label={whyTitle} className="space-y-3" onSubmit={(event) => void ask(event)}>
            <div className="space-y-1.5">
              <label htmlFor="why-message" className={LABEL}>{tx("消息编号或链接", "Message ID or link")}</label>
              <Input id="why-message" aria-label={tx("消息编号或链接", "Message ID or link")} className="font-mono" value={message} disabled={busy}
                onChange={(event) => setMessage(event.target.value)} />
            </div>
            <Button type="submit" disabled={busy || !message.trim()} className="min-h-11">
              {busy && <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" />}
              {tx("查询", "Look up")}
            </Button>
          </form>
          {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
          <div aria-live="polite">
            {answer && (
              <dl className="space-y-2 text-sm">
                <div>
                  <dt className={LABEL}>{tx("结论", "Conclusion")}</dt>
                  <dd>{conclusion}</dd>
                </div>
                {answer.event_id && (
                  <div>
                    <dt className={LABEL}>{tx("事件", "Event")}</dt>
                    <dd className="font-mono">{answer.event_id}</dd>
                  </div>
                )}
                {answer.reason && (
                  <div>
                    <dt className={LABEL}>{tx("理由", "Reason")}</dt>
                    <dd className="[overflow-wrap:anywhere]">{answer.reason}</dd>
                  </div>
                )}
                {answer.reason_kind && (
                  <div>
                    <dt className={LABEL}>{tx("理由来源", "Reason source")}</dt>
                    <dd>{WHY_KIND[answer.reason_kind][locale]}</dd>
                  </div>
                )}
                <div>
                  <dt className={LABEL}>{tx("下一步", "Next step")}</dt>
                  <dd className="[overflow-wrap:anywhere]">{whyNext(answer, locale)}</dd>
                </div>
              </dl>
            )}
          </div>
        </CardContent>
      </Card>
    </section>
  );
}

/** The message stream: one source, whether it is being read, how current it is, and its recent passes. */
export function MessageStreamPage({ query = "" }: { query?: string }) {
  const { tx } = useLocale();
  const [sources, setSources] = useState<MessageStreamSource[] | null>(null);
  const [runs, setRuns] = useState<MessageStreamRun[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [leadsOn, setLeadsOn] = useState(false);
  const [tab, setTab] = useState<"stream" | "leads">("stream");
  useEffect(() => {
    let live = true;
    leadsSettingsGet().then(
      (settings) => { if (live) setLeadsOn(settings.enabled === true); },
      () => { if (live) setLeadsOn(false); },
    );
    return () => { live = false; };
  }, []);

  useEffect(() => {
    return startRealtimeTopic(["system.changed", "intent.changed", "attention.changed"], async (signal) => {
      try {
        const { sources: found } = await fetchMessageStream(signal);
        const first = found[0];
        const read = first ? (await fetchMessageStreamRuns(first.source_id, signal)).runs : [];
        setSources(found);
        setRuns(read);
        setError("");
      } catch (err) {
        if (!signal.aborted) setError(errorText(err));
      }
    }, { fallbackPollMs: REFRESH_MS });
  }, [attempt]);

  const apply = useCallback(async (fields: Parameters<typeof configureMessageStream>[0]) => {
    setBusy(true);
    setError("");
    try {
      await configureMessageStream(fields);
      setAttempt((n) => n + 1);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }, []);

  const source = sources?.[0] ?? null;
  const collection = new URLSearchParams(query).get("collection") || (source?.ingest_mode === "collect" ? source.source_id : null);
  return (
    <div className="mx-auto max-w-4xl space-y-5">
      <div className="space-y-1">
        <h1 className="text-xl font-semibold">{tx("消息流", "Message stream")}</h1>
        <p className="text-sm text-muted-foreground">
          {tx("Looper 已读入自有数据库、供订阅使用的消息。", "Messages Looper has read into its own database, for subscriptions to use.")}
        </p>
      </div>
      {leadsOn && (
        <TabStrip label={tx("消息流", "Message stream")} selected={tab} className="gap-1 border-b border-border [--gutter:--spacing(6)]">
          {([["stream", tx("消息", "Messages")], ["leads", tx("线索", "Leads")]] as const).map(([id, text]) => (
            <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
              className={cn("-mb-px border-b-2 px-3 py-2 text-sm font-medium pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                tab === id ? "border-primary text-foreground" : "border-transparent text-muted-foreground")}>{text}</button>
          ))}
        </TabStrip>
      )}
      {leadsOn && tab === "leads" ? <LeadsTab /> : null}
      {collection && <MessageCollectionStatus sourceId={collection} />}
      {(!leadsOn || tab === "stream") && error && (
        <div role="alert" className="flex flex-wrap items-center gap-3 text-sm text-destructive [overflow-wrap:anywhere]">
          <span>
            {sources
              ? tx(`上次操作失败（${error}）`, `The last action failed (${error})`)
              : tx(`无法加载消息流（${error}）`, `Cannot load the message stream (${error})`)}
          </span>
          <Button type="button" variant="outline" size="sm" className="min-h-11" onClick={() => setAttempt((n) => n + 1)}>{tx("重试", "Retry")}</Button>
        </div>
      )}
      {(!leadsOn || tab === "stream") && !sources && !error && (
        <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin motion-reduce:animate-none" aria-hidden="true" /> {tx("加载中…", "Loading…")}
        </p>
      )}
      {(!leadsOn || tab === "stream") && sources && !source && (
        <Card><CardHeader><CardTitle className="text-base text-foreground">{tx("配置采集源", "Set up a source")}</CardTitle></CardHeader>
          <CardContent><SetupForm source={null} busy={busy} onStart={(f) => void apply({ ingest_mode: "bridge", ...f })} /></CardContent></Card>
      )}
      {(!leadsOn || tab === "stream") && source && (
        <>
          <StatusCard source={source} busy={busy}
            onSwitch={(on) => void apply({ source_id: source.source_id, ingest_mode: on ? "bridge" : "off" })} />
          {source.ingest_mode === "off" && !source.bridge_dir && (
            <Card><CardContent className="pt-5"><SetupForm source={source} busy={busy}
              onStart={(f) => void apply({ source_id: source.source_id, ingest_mode: "bridge", ...f })} /></CardContent></Card>
          )}
          <Chats sourceId={source.source_id} refresh={attempt} />
          <Deletion key={source.source_id} sourceId={source.source_id} onDeleted={() => setAttempt((n) => n + 1)} />
          <section aria-labelledby="runs-title" className="space-y-2">
            <h2 id="runs-title" className="text-sm font-medium text-muted-foreground">{tx("最近采集轮次", "Recent passes")}</h2>
            <RunList runs={runs} />
          </section>
        </>
      )}
      {(!leadsOn || tab === "stream") && <WhyLookup />}
    </div>
  );
}
