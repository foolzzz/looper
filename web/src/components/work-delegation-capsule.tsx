import { useState } from "react";
import { ChevronDown, ChevronRight, Cpu, ExternalLink, Loader2, Sparkles, X, Zap } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { liveWorkerStateDotClass, liveWorkerStateLabel } from "@/components/live-worker-panel";
import {
  listCollabRequests,
  type EmployeeCollabRequestRecord,
} from "@/lib/api-digital-employees";
import { listLiveWorkers, type LiveWorkerSummary } from "@/lib/api-live-workers";
import { useWorkLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export interface DelegationReceiptCapsule {
  kind: "delegation";
  targetName: string;
  managerId: string;
  subject: string;
  collabId: string;
  taskId?: string | null;
  raw: string;
}

export interface TaskReceiptCapsule {
  kind: "task";
  started: boolean;
  title: string;
  taskId: string | null;
  project: string | null;
  details: Array<{ label: string; value: string }>;
  startQuestion: string | null;
  raw: string;
}

export type WorkReceiptCapsule = DelegationReceiptCapsule | TaskReceiptCapsule;

export interface ExtractedAssistantReceipts {
  prose: string;
  capsules: WorkReceiptCapsule[];
}

const DELEGATION_LINE_RE =
  /^⚡\s*已转交\s+(.+?)（([a-z0-9-]+)）跟进：(.+?)（协作单\s*#([A-Za-z0-9_-]+)(?:\s*[·•]\s*任务\s*#([A-Za-z0-9_-]+))?）\s*$/;

const TASK_HEADER_RE = /^(任务已创建并启动|任务已创建，还没有开始)[：:]\s*$/;
const TASK_ID_RE = /(?:^|\s|（|\()(task-[a-z0-9-]+|t-[a-z0-9-]+|[0-9a-f]{8,})(?:$|\s|）|\))/i;
const START_QUESTION_RE = /^现在开始执行吗/;

function parseTaskBlock(block: string): TaskReceiptCapsule | null {
  const lines = block
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  if (lines.length < 2) return null;
  const headerMatch = lines[0].match(TASK_HEADER_RE);
  if (!headerMatch) return null;
  const started = headerMatch[1] === "任务已创建并启动";
  const details: Array<{ label: string; value: string }> = [];
  let title = "";
  let taskId: string | null = null;
  let project: string | null = null;
  let startQuestion: string | null = null;

  for (const line of lines.slice(1)) {
    if (START_QUESTION_RE.test(line)) {
      startQuestion = line;
      continue;
    }
    const bullet = line.match(/^-\s*([^：:]+)[：:]\s*(.+)$/);
    if (!bullet) {
      details.push({ label: "", value: line });
      continue;
    }
    const label = bullet[1].trim();
    const value = bullet[2].trim();
    details.push({ label, value });
    if (label === "任务" || label === "标题") {
      const idMatch = value.match(TASK_ID_RE);
      if (idMatch) {
        taskId = idMatch[1];
        title = value.replace(idMatch[0], "").replace(/[（）()]\s*$/, "").trim() || value;
      } else {
        title = value;
      }
    } else if (label === "任务 ID" || label === "ID") {
      taskId = value.replace(/`/g, "").trim();
    } else if (label === "项目") {
      project = value;
    }
  }

  return {
    kind: "task",
    started,
    title: title || details[0]?.value || "",
    taskId,
    project,
    details,
    startQuestion,
    raw: block.trim(),
  };
}

/**
 * Separates trailing machine-generated delegation receipts and multi-line task
 * creation configuration blocks from natural-language assistant prose.
 */
export function extractDelegationCapsules(content: string): ExtractedAssistantReceipts {
  const normalized = content.replace(/\r\n/g, "\n");
  const blocks = normalized.split(/\n{2,}/);
  const trailing: WorkReceiptCapsule[] = [];
  let end = blocks.length;

  while (end > 0) {
    const raw = blocks[end - 1].trim();
    if (!raw) {
      end -= 1;
      continue;
    }

    // Handle trailing start-question separated by blank line right after a task block.
    if (START_QUESTION_RE.test(raw) && end >= 2) {
      const merged = `${blocks[end - 2].trim()}\n\n${raw}`;
      const taskCapsule = parseTaskBlock(merged);
      if (taskCapsule) {
        trailing.unshift(taskCapsule);
        end -= 2;
        continue;
      }
    }

    const lines = raw.split("\n").map((l) => l.trim()).filter(Boolean);
    if (lines.length > 0 && lines.every((l) => DELEGATION_LINE_RE.test(l))) {
      for (let idx = lines.length - 1; idx >= 0; idx -= 1) {
        const m = lines[idx].match(DELEGATION_LINE_RE);
        if (m) {
          trailing.unshift({
            kind: "delegation",
            targetName: m[1].trim(),
            managerId: m[2].trim(),
            subject: m[3].trim(),
            collabId: m[4].trim(),
            taskId: m[5] ? m[5].trim() : null,
            raw: lines[idx],
          });
        }
      }
      end -= 1;
      continue;
    }

    const taskCapsule = parseTaskBlock(raw);
    if (taskCapsule) {
      trailing.unshift(taskCapsule);
      end -= 1;
      continue;
    }

    break;
  }

  if (trailing.length === 0) {
    return { prose: content, capsules: [] };
  }

  return {
    prose: blocks.slice(0, end).join("\n\n").trim(),
    capsules: trailing,
  };
}

function DelegationCapsuleCard({ capsule }: { capsule: DelegationReceiptCapsule }) {
  const { locale, tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [record, setRecord] = useState<EmployeeCollabRequestRecord | null>(null);
  const [loadError, setLoadError] = useState("");
  const [workersLoading, setWorkersLoading] = useState(false);
  const [workersLoadedForTask, setWorkersLoadedForTask] = useState<string | null>(null);
  const [liveWorkers, setLiveWorkers] = useState<LiveWorkerSummary[]>([]);
  const [workersError, setWorkersError] = useState("");

  const loadWorkersLazily = async (tid: string, force = false) => {
    if (!tid || workersLoading || (!force && workersLoadedForTask === tid)) return;
    setWorkersLoading(true);
    setWorkersError("");
    try {
      const res = await listLiveWorkers(tid);
      setLiveWorkers(res.workers);
      setWorkersLoadedForTask(tid);
    } catch {
      setWorkersError(tx("暂无法读取活 Worker 状态。", "Unable to load live worker status."));
    } finally {
      setWorkersLoading(false);
    }
  };

  const loadCollabRecord = async (force = false): Promise<string | null> => {
    let resolvedTaskId = capsule.taskId ?? null;
    if ((record === null || force) && !loading) {
      setLoading(true);
      setLoadError("");
      try {
        const list = await listCollabRequests(capsule.managerId, undefined, {
          collab_kind: "handoff",
          limit: 20,
        });
        const matched = list.find((item) => item.collab_id === capsule.collabId) ?? null;
        setRecord(matched);
        if (!resolvedTaskId && Array.isArray(matched?.payload?.task_ids)) {
          const first = (matched.payload.task_ids as unknown[]).find(
            (v): v is string => typeof v === "string" && v.length > 0,
          );
          if (first) resolvedTaskId = first;
        }
      } catch {
        setLoadError(tx("暂无法获取实时协作单详情。", "Unable to load live handoff status."));
      } finally {
        setLoading(false);
      }
    } else if (!resolvedTaskId && Array.isArray(record?.payload?.task_ids)) {
      const first = (record.payload.task_ids as unknown[]).find(
        (v): v is string => typeof v === "string" && v.length > 0,
      );
      if (first) resolvedTaskId = first;
    }
    return resolvedTaskId;
  };

  const handleToggle = async (focusWorkers = false) => {
    const next = focusWorkers ? true : !expanded;
    setExpanded(next);
    if (!next) return;

    const resolvedTaskId = await loadCollabRecord(false);
    if (resolvedTaskId) {
      await loadWorkersLazily(resolvedTaskId, false);
    }
  };

  const recordTaskIds = Array.isArray(record?.payload?.task_ids)
    ? (record.payload.task_ids as unknown[]).filter((v): v is string => typeof v === "string" && v.length > 0)
    : [];
  const primaryTaskId = capsule.taskId || recordTaskIds[0] || null;
  const allTaskIds = Array.from(
    new Set([
      ...(capsule.taskId ? [capsule.taskId] : []),
      ...recordTaskIds,
    ]),
  );
  const activeWorkerCount = liveWorkers.filter(
    (w) => w.state === "starting" || w.state === "working" || w.state === "idle",
  ).length;

  return (
    <div
      data-work-delegation-capsule="delegation"
      data-collab-id={capsule.collabId}
      data-task-id={primaryTaskId ?? undefined}
      className="rounded-lg border border-border/70 bg-muted/35 text-xs text-foreground"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <Zap className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden="true" />
          <span className="shrink-0 font-medium text-muted-foreground">
            {tx("已转交", "Delegated")}
          </span>
          <a
            href={`#employee?manager=${encodeURIComponent(capsule.managerId)}`}
            className="shrink-0 font-medium text-primary underline-offset-2 hover:underline"
          >
            {capsule.targetName}
          </a>
          <span aria-hidden="true" className="text-muted-foreground">·</span>
          <span className="truncate text-foreground">{capsule.subject}</span>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <Badge variant="outline" className="h-4 px-1.5 font-mono text-[10px]">
            #{capsule.collabId}
          </Badge>
          {primaryTaskId && (
            <>
              <a
                href={`#work/task/${encodeURIComponent(primaryTaskId)}`}
                data-delegation-open-task={primaryTaskId}
                className="inline-flex items-center gap-1 rounded border border-border bg-background px-1.5 py-0.5 text-[11px] font-medium text-primary transition-colors hover:bg-accent"
              >
                <span>{tx("打开任务会话", "Open Task Session")}</span>
                <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
              </a>
              <button
                type="button"
                data-delegation-live-workers={primaryTaskId}
                onClick={() => void handleToggle(true)}
                className="inline-flex items-center gap-1 rounded border border-border/70 bg-background/80 px-1.5 py-0.5 text-[11px] text-foreground/85 transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                <Cpu className="h-3 w-3 text-primary" aria-hidden="true" />
                <span>{tx("查看活 Worker", "Live Workers")}</span>
              </button>
            </>
          )}
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => void handleToggle(false)}
            className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <span>{tx("详情", "Details")}</span>
            {expanded ? (
              <ChevronDown className="h-3 w-3" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-3 w-3" aria-hidden="true" />
            )}
          </button>
        </div>
      </div>

      {expanded && (
        <div className="space-y-2 border-t border-border/60 px-3 py-2 text-[11px] text-muted-foreground">
          {loading ? (
            <div className="flex items-center gap-1.5">
              <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
              <span>{tx("加载协作单状态…", "Loading handoff status…")}</span>
            </div>
          ) : record ? (
            <>
              <div className="flex flex-wrap items-center gap-1.5">
                <span>{tx("接单状态：", "Status:")}</span>
                <Badge variant={record.state === "accepted" ? "success" : "outline"} className="h-4 px-1.5 text-[10px]">
                  {record.state === "accepted"
                    ? tx("已接单跟进", "Accepted")
                    : record.state === "open"
                      ? tx("接单拆解中", "In intake")
                      : record.state}
                </Badge>
                <span className="font-mono text-[10px]">{capsule.managerId}</span>
              </div>
              {allTaskIds.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span>{tx("关联任务：", "Tasks:")}</span>
                  {allTaskIds.map((tid) => (
                    <a
                      key={tid}
                      href={`#work/task/${encodeURIComponent(tid)}`}
                      className="inline-flex items-center gap-1 rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-accent"
                    >
                      <span>{tid}</span>
                      <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
                    </a>
                  ))}
                </div>
              )}
              {record.response_text && (
                <p className="whitespace-pre-wrap text-foreground/85">{record.response_text}</p>
              )}
            </>
          ) : loadError ? (
            <div role="alert" data-delegation-error="" className="flex items-center justify-between gap-2 text-destructive">
              <span>{loadError}</span>
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  data-delegation-retry=""
                  onClick={() => void loadCollabRecord(true)}
                  className="rounded px-1.5 py-0.5 text-[11px] font-medium underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {tx("重试", "Retry")}
                </button>
                <button
                  type="button"
                  aria-label={tx("关闭错误", "Dismiss error")}
                  onClick={() => setLoadError("")}
                  className="rounded p-0.5 hover:bg-destructive/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
            </div>
          ) : (
            <p>{capsule.raw}</p>
          )}

          {primaryTaskId && (
            <div
              data-delegation-workers-section={primaryTaskId}
              className="space-y-1.5 border-t border-border/50 pt-1.5"
            >
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <span className="inline-flex items-center gap-1 font-medium text-foreground/85">
                  <Cpu className="h-3 w-3 text-primary" aria-hidden="true" />
                  <span>{tx("活 Worker 进展", "Live Workers")}</span>
                  {workersLoadedForTask === primaryTaskId && (
                    <span className="text-[10px] font-normal tabular-nums text-muted-foreground">
                      ({tx(`${activeWorkerCount} 活 / 共 ${liveWorkers.length}`, `${activeWorkerCount} active / ${liveWorkers.length} total`)})
                    </span>
                  )}
                </span>
                <a
                  href={`#work/task/${encodeURIComponent(primaryTaskId)}`}
                  className="inline-flex items-center gap-1 text-[11px] font-medium text-primary underline-offset-2 hover:underline"
                >
                  <span>{tx("打开任务会话", "Open Task Session")}</span>
                  <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
                </a>
              </div>

              {workersLoading ? (
                <div className="flex items-center gap-1.5">
                  <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                  <span>{tx("加载活 Worker 席位…", "Loading live workers…")}</span>
                </div>
              ) : workersError ? (
                <div role="alert" data-delegation-workers-error="" className="flex items-center justify-between gap-2 text-destructive">
                  <span>{workersError}</span>
                  <div className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      data-delegation-workers-retry=""
                      onClick={() => void loadWorkersLazily(primaryTaskId, true)}
                      className="rounded px-1.5 py-0.5 text-[11px] font-medium underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      {tx("重试", "Retry")}
                    </button>
                    <button
                      type="button"
                      aria-label={tx("关闭活 Worker 错误", "Dismiss worker error")}
                      onClick={() => setWorkersError("")}
                      className="rounded p-0.5 hover:bg-destructive/10 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      <X className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </div>
                </div>
              ) : liveWorkers.length > 0 ? (
                <div className="flex flex-wrap gap-1.5">
                  {liveWorkers.map((w) => (
                    <a
                      key={w.dispatch_id}
                      href={`#work/task/${encodeURIComponent(primaryTaskId)}`}
                      data-delegation-worker-seat={w.seat_key}
                      className="inline-flex items-center gap-1.5 rounded-md border border-border/70 bg-background px-2 py-0.5 text-[11px] text-foreground transition-colors hover:bg-accent"
                    >
                      <span
                        aria-hidden="true"
                        className={cn("h-1.5 w-1.5 shrink-0 rounded-full", liveWorkerStateDotClass(w.state))}
                      />
                      <span className="font-mono">{w.seat_key}</span>
                      <span className="text-[10px] text-muted-foreground">
                        {w.role_kind === "review" && w.review_mode === "async"
                          ? tx("异步跟审", "Async Shadow")
                          : liveWorkerStateLabel(w.state, locale)}
                      </span>
                    </a>
                  ))}
                </div>
              ) : workersLoadedForTask === primaryTaskId ? (
                <p className="text-[11px] text-muted-foreground">
                  {tx("当前暂无活跃 Worker 席位。", "No active live workers yet.")}
                </p>
              ) : null}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function TaskCapsuleCard({ capsule }: { capsule: TaskReceiptCapsule }) {
  const { tx } = useWorkLocale();
  const [expanded, setExpanded] = useState(false);

  return (
    <div
      data-work-delegation-capsule="task"
      data-task-id={capsule.taskId ?? undefined}
      className="rounded-lg border border-border/70 bg-muted/35 text-xs text-foreground"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <span
            aria-hidden="true"
            className={cn(
              "h-2 w-2 shrink-0 rounded-full",
              capsule.started ? "bg-success" : "bg-primary",
            )}
          />
          <Sparkles className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span className="shrink-0 font-medium text-muted-foreground">
            {capsule.started ? tx("后台任务已启动", "Task started") : tx("任务已就绪", "Task ready")}
          </span>
          <span aria-hidden="true" className="text-muted-foreground">·</span>
          <span className="truncate font-medium text-foreground">
            {capsule.title || (capsule.started ? tx("后台任务已启动", "Background task started") : tx("后台任务已就绪", "Background task ready"))}
          </span>
          {capsule.project && (
            <Badge variant="outline" className="hidden h-4 px-1.5 text-[10px] sm:inline-flex">
              {capsule.project}
            </Badge>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {capsule.taskId && (
            <a
              href={`#work/task/${encodeURIComponent(capsule.taskId)}`}
              className="inline-flex items-center gap-1 rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[10px] text-primary transition-colors hover:bg-accent"
            >
              <span>{capsule.taskId}</span>
              <ExternalLink className="h-2.5 w-2.5" aria-hidden="true" />
            </a>
          )}
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => setExpanded((v) => !v)}
            className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <span>{tx("配置", "Config")}</span>
            {expanded ? (
              <ChevronDown className="h-3 w-3" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-3 w-3" aria-hidden="true" />
            )}
          </button>
        </div>
      </div>

      {capsule.startQuestion && !expanded && (
        <div className="border-t border-border/50 px-3 py-1 text-[11px] text-muted-foreground">
          {capsule.startQuestion}
        </div>
      )}

      {expanded && (
        <div className="space-y-1 border-t border-border/60 px-3 py-2 text-[11px] text-muted-foreground">
          {capsule.details.map((item, idx) => (
            <div key={`${item.label}-${idx}`} className="flex flex-wrap gap-1">
              {item.label && <span className="font-medium text-foreground/80">{item.label}{tx("：", ": ")}</span>}
              <span className="break-all">{item.value}</span>
            </div>
          ))}
          {capsule.startQuestion && <p className="pt-1 text-foreground/85">{capsule.startQuestion}</p>}
        </div>
      )}
    </div>
  );
}

export function WorkDelegationCapsules({ capsules }: { capsules: WorkReceiptCapsule[] }) {
  if (capsules.length === 0) return null;
  return (
    <div className="mt-2 space-y-1.5">
      {capsules.map((capsule, index) =>
        capsule.kind === "delegation" ? (
          <DelegationCapsuleCard key={`del-${capsule.collabId}-${index}`} capsule={capsule} />
        ) : (
          <TaskCapsuleCard key={`task-${capsule.taskId ?? index}-${index}`} capsule={capsule} />
        ),
      )}
    </div>
  );
}
