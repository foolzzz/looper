import { useEffect, useState } from "react";
import { Bot, Send, Wrench } from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Button } from "@/components/ui/button";
import {
  fetchLlmRecordEvents,
  fetchLlmRecords,
  sendChat,
  type ChatTargetInfo,
  type LlmRecordEvent,
  type LlmRecordSummary,
} from "@/lib/api";
import { sendBotSessionMessage } from "@/lib/api-sessions";
import { randomId } from "@/lib/ids";
import { useWorkLocale, type Locale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";

function agentKindLabel(target: ChatTargetInfo, locale: Locale = "zh"): string {
  const en = locale === "en";
  if (target.task_role) {
    const roleTag = target.task_role.kind === "review" ? (en ? "Review" : "评审") : (en ? "Work" : "执行");
    return en ? `${target.task_role.id} (${roleTag})` : `${target.task_role.id}（${roleTag}）`;
  }
  const shortId = target.id.replace(/^(worker|reviewer)-/, "").slice(0, 8);
  const suffix = shortId ? ` ${shortId}` : "";
  if (target.kind === "reviewer") return `${en ? "Reviewer" : "评审者"}${suffix}`;
  if (target.kind === "worker") return `${en ? "Worker" : "执行者"}${suffix}`;
  return en ? "Planner" : "规划者";
}

export function taskAgentShortLabel(target: ChatTargetInfo, locale: Locale = "zh"): string {
  const step = typeof target.step_index === "number"
    ? (locale === "en" ? `Step ${target.step_index + 1} · ` : `步骤 ${target.step_index + 1} · `)
    : "";
  return `${step}${agentKindLabel(target, locale)}`;
}

interface ParsedTranscriptBlock {
  key: string;
  kind: "assistant" | "user" | "tool";
  title?: string;
  text: string;
}

function parseEventBlocks(
  ev: LlmRecordEvent,
  tx: (zh: string, en: string) => string,
): ParsedTranscriptBlock[] {
  const raw = ev.event ?? {};
  const type = typeof raw.type === "string" ? raw.type : "";
  const blocks: ParsedTranscriptBlock[] = [];

  if (type === "assistant" && raw.message && typeof raw.message === "object") {
    const content = (raw.message as { content?: unknown }).content;
    if (Array.isArray(content)) {
      content.forEach((item, idx) => {
        if (!item || typeof item !== "object") return;
        const b = item as Record<string, unknown>;
        if (b.type === "text" && typeof b.text === "string" && b.text.trim()) {
          blocks.push({ key: `${ev.seq}:t:${idx}`, kind: "assistant", text: b.text });
        } else if (b.type === "tool_use") {
          const name = typeof b.name === "string" ? b.name : tx("工具调用", "Tool call");
          blocks.push({
            key: `${ev.seq}:tu:${idx}`,
            kind: "tool",
            title: name,
            text: JSON.stringify(b.input ?? {}, null, 2),
          });
        }
      });
    } else if (typeof content === "string" && content.trim()) {
      blocks.push({ key: `${ev.seq}:a`, kind: "assistant", text: content });
    }
    return blocks;
  }

  if (type === "user" && raw.message && typeof raw.message === "object") {
    const content = (raw.message as { content?: unknown }).content;
    if (Array.isArray(content)) {
      content.forEach((item, idx) => {
        if (!item || typeof item !== "object") return;
        const b = item as Record<string, unknown>;
        if (b.type === "tool_result") {
          const text = typeof b.content === "string" ? b.content : JSON.stringify(b.content ?? "", null, 2);
          blocks.push({ key: `${ev.seq}:tr:${idx}`, kind: "tool", title: tx("工具返回", "Tool result"), text });
        } else if (b.type === "text" && typeof b.text === "string" && b.text.trim()) {
          blocks.push({ key: `${ev.seq}:ut:${idx}`, kind: "user", text: b.text });
        }
      });
    } else if (typeof content === "string" && content.trim()) {
      blocks.push({ key: `${ev.seq}:u`, kind: "user", text: content });
    }
    return blocks;
  }

  if (type === "result" && typeof raw.result === "string" && raw.result.trim()) {
    blocks.push({ key: `${ev.seq}:res`, kind: "assistant", text: raw.result });
    return blocks;
  }

  if (typeof raw.text === "string" && raw.text.trim()) {
    blocks.push({ key: `${ev.seq}:txt`, kind: type === "user" ? "user" : "assistant", text: raw.text });
  }
  return blocks;
}

/**
 * Displays a step Worker/Reviewer's recorded session transcript in the center pane,
 * with a quick follow-up composer that routes instructions to the task's Planner/Task thread.
 */
export function WorkAgentTranscript({
  taskId,
  botId = "manager",
  agent,
  canSendToPlanner,
  onSentToPlanner,
}: {
  taskId: string;
  botId?: string;
  agent: ChatTargetInfo;
  canSendToPlanner: boolean;
  onSentToPlanner: () => void;
}) {
  const { locale, tx } = useWorkLocale();
  const [records, setRecords] = useState<LlmRecordSummary[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null);
  const [events, setEvents] = useState<LlmRecordEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [sendNotice, setSendNotice] = useState("");

  useEffect(() => {
    let live = true;
    setLoading(true);
    setError("");
    setRecords([]);
    setSelectedRunId(null);
    setEvents([]);
    fetchLlmRecords({ task_id: taskId, agent_id: agent.id, limit: 20 })
      .then((rows) => {
        if (!live) return;
        const list = Array.isArray(rows) ? rows : [];
        setRecords(list);
        if (list.length > 0) setSelectedRunId(list[0].id);
        else setLoading(false);
      })
      .catch((err) => {
        if (!live) return;
        setError(errorText(err));
        setLoading(false);
      });
    return () => { live = false; };
  }, [taskId, agent.id]);

  useEffect(() => {
    if (selectedRunId === null) return;
    let live = true;
    setLoading(true);
    setError("");
    fetchLlmRecordEvents(selectedRunId, 0)
      .then((rows) => {
        if (!live) return;
        setEvents(Array.isArray(rows) ? rows : []);
        setLoading(false);
      })
      .catch((err) => {
        if (!live) return;
        setError(errorText(err));
        setLoading(false);
      });
    return () => { live = false; };
  }, [selectedRunId]);

  const handleSend = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed || sending) return;
    setSending(true);
    setSendNotice("");
    try {
      const agentLabel = taskAgentShortLabel(agent, locale);
      const prefix = tx(`[针对 ${agentLabel}] `, `[For ${agentLabel}] `);
      if (canSendToPlanner) {
        await sendChat(
          `${prefix}${trimmed}`,
          `planner-${taskId}`,
          randomId(),
          { kind: "planner", task_id: taskId },
        );
      } else {
        await sendBotSessionMessage({
          bot_id: botId || "manager",
          session_key: `task:web:${taskId}`,
          text: `${prefix}${trimmed}`,
          message_id: randomId(),
        });
      }
      setDraft("");
      onSentToPlanner();
    } catch (err) {
      setSendNotice(errorText(err));
    } finally {
      setSending(false);
    }
  };

  const blocks = events.flatMap((ev) => parseEventBlocks(ev, tx));
  const agentLabel = taskAgentShortLabel(agent, locale);

  return (
    <section aria-label={tx("子智能体会话记录", "Sub-agent transcript")} className="flex h-full min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-4 py-2 text-xs">
        <div className="flex min-w-0 items-center gap-2">
          <Bot className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span className="font-medium text-foreground">{agentLabel}</span>
          <span className="truncate font-mono text-[11px] text-muted-foreground">{agent.id}</span>
        </div>
        {records.length > 1 && selectedRunId !== null && (
          <select
            aria-label={tx("选择执行记录", "Select run")}
            value={String(selectedRunId)}
            onChange={(e) => setSelectedRunId(Number(e.target.value))}
            className="h-7 rounded-md border border-input bg-background px-2 text-xs text-foreground pointer-coarse:min-h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {records.map((rec, idx) => (
              <option key={rec.id} value={String(rec.id)}>
                {tx(`第 ${records.length - idx} 次运行 · ${rec.status}`, `Run #${records.length - idx} · ${rec.status}`)}
              </option>
            ))}
          </select>
        )}
      </div>

      <div aria-label={tx("对话历史", "Conversation history")} className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
        {agent.instruction && (
          <div className="rounded-lg border border-border/70 bg-card/70 p-3 text-xs">
            <div className="mb-1 font-medium text-muted-foreground">{tx("步骤指令", "Step instruction")}</div>
            <p className="whitespace-pre-wrap text-foreground/90">{agent.instruction}</p>
          </div>
        )}
        {loading && <p role="status" className="text-sm text-muted-foreground">{tx("正在加载子智能体记录…", "Loading sub-agent transcript…")}</p>}
        {error && <p role="alert" className="text-sm text-destructive">{tx(`读取记录失败：${error}`, `Failed to load transcript: ${error}`)}</p>}
        {!loading && !error && blocks.length === 0 && (
          <p role="status" className="text-sm text-muted-foreground">{tx("暂无会话输出记录", "No transcript output yet")}</p>
        )}
        {blocks.map((block) => {
          if (block.kind === "tool") {
            return (
              <details key={block.key} className="rounded-lg border border-border/70 bg-muted/25 px-3 py-2 text-xs">
                <summary className="flex cursor-pointer items-center gap-1.5 font-mono text-muted-foreground">
                  <Wrench className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span className="truncate">{block.title || tx("工具调用", "Tool call")}</span>
                </summary>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all font-mono text-[11px] text-muted-foreground">
                  {block.text}
                </pre>
              </details>
            );
          }
          return (
            <div
              key={block.key}
              className={block.kind === "user" ? "ml-auto max-w-[85%] rounded-xl border border-border bg-card px-3.5 py-2.5 text-sm" : "max-w-[92%] text-sm"}
            >
              <Markdown>{block.text}</Markdown>
            </div>
          );
        })}
      </div>

      <form onSubmit={(e) => void handleSend(e)} className="shrink-0 space-y-1.5 border-t border-border p-4">
        <div className="flex items-center gap-2">
          <input
            type="text"
            value={draft}
            disabled={sending}
            onChange={(e) => setDraft(e.target.value)}
            placeholder={
              canSendToPlanner
                ? tx(`针对「${agentLabel}」发送补充指令…`, `Send a follow-up for ${agentLabel}…`)
                : tx("继续补充指令（将自动由所属 Bot 接手续聊）…", "Continue chatting (the owning Bot will resume automatically)…")
            }
            aria-label={tx("发送补充指令", "Send follow-up message")}
            className="h-10 min-w-0 flex-1 rounded-xl border border-input bg-card/75 px-3.5 text-sm text-foreground placeholder:text-muted-foreground outline-none focus:border-ring/50 focus:ring-2 focus:ring-ring/25 disabled:opacity-60"
          />
          <Button type="submit" variant="outline" className="h-10 px-3" disabled={sending || !draft.trim()}>
            <Send className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
            {canSendToPlanner ? tx("发给规划者", "Send to Planner") : tx("继续对话", "Continue")}
          </Button>
        </div>
        {sendNotice && <p role="alert" className="text-xs text-destructive">{sendNotice}</p>}
      </form>
    </section>
  );
}
