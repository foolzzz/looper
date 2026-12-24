import { useEffect, useState } from "react";
import { ArrowRight, Bot, GitBranch, Loader2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { formatEmployeeDisplayName } from "@/components/digital-employee-roster-pane";
import type { Project } from "@/lib/api";
import {
  botSessionHref,
  fetchProjectWorkSummary,
  type BotSessionItem,
  type ProjectWorkSummary,
} from "@/lib/api-sessions";
import { useLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function runtimeLabel(session: BotSessionItem, tx: (zh: string, en: string) => string): string {
  if (session.lifecycle_state === "archived") return tx("已归档", "Archived");
  switch (session.runtime_state) {
    case "needs_you":
      return tx("待你确认", "Needs you");
    case "working":
      return tx("工作中", "Working");
    default:
      return tx("空闲", "Idle");
  }
}

function runtimeDotClass(session: BotSessionItem): string {
  if (session.lifecycle_state === "archived") return "bg-muted-foreground/45";
  switch (session.runtime_state) {
    case "needs_you":
      return "bg-warning";
    case "working":
      return "bg-primary";
    default:
      return "bg-muted-foreground/60";
  }
}

/**
 * Cross-Bot Sessions & Work Summary overview card on ProjectPage.
 * Surfaces every Bot session linked to this Project (either via mutable `session.project_id`
 * or via a cross-repo child Worker Session).
 */
export function ProjectBotSessionsCard({ project }: { project: Project }) {
  const { locale, tx } = useLocale();
  const [summary, setSummary] = useState<ProjectWorkSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [unsupported, setUnsupported] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setLoading(true);
    setUnsupported(false);
    setError(null);
    fetchProjectWorkSummary(project.project_id, 25, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        if (!res) {
          setUnsupported(true);
          setSummary(null);
        } else {
          setSummary(res);
        }
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setUnsupported(false);
        setError(errorText(err));
      })
      .finally(() => {
        if (live && !ctrl.signal.aborted) setLoading(false);
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [project.project_id, reloadToken]);

  if (unsupported) return null;

  const visibleSessions = summary?.sessions.slice(0, 8) ?? [];

  return (
    <section
      aria-label={tx("跨 Bot 会话与工作汇总", "Cross-Bot Sessions & Work Summary")}
      data-project-bot-sessions=""
      className="flex flex-col rounded-lg border border-border bg-card px-5 py-4 lg:col-span-2"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="flex items-center gap-2">
          <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
          <h2 className="text-sm font-semibold">
            {tx("跨 Bot 会话与工作汇总", "Cross-Bot Sessions")}
          </h2>
        </div>
        {summary && (
          <div className="flex flex-wrap items-center gap-2 text-xs tabular-nums text-muted-foreground">
            <span>{tx(`进行中 ${summary.counts.working}`, `${summary.counts.working} working`)}</span>
            {summary.counts.needs_you > 0 && (
              <span className="font-medium text-warning">
                {tx(`待确认 ${summary.counts.needs_you}`, `${summary.counts.needs_you} needs you`)}
              </span>
            )}
            <span>{tx(`活跃 ${summary.counts.active}`, `${summary.counts.active} active`)}</span>
            {summary.counts.archived > 0 && (
              <span>{tx(`已归档 ${summary.counts.archived}`, `${summary.counts.archived} archived`)}</span>
            )}
          </div>
        )}
      </div>

      {loading ? (
        <div className="mt-3 flex items-center gap-2 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
          <span>{tx("加载跨 Bot 会话…", "Loading cross-Bot sessions…")}</span>
        </div>
      ) : error ? (
        <div
          role="alert"
          data-project-bot-sessions-error=""
          className="mt-3 flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs text-destructive"
        >
          <span className="min-w-0 [overflow-wrap:anywhere]">{error}</span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              onClick={() => setReloadToken((n) => n + 1)}
              className={cn(
                "inline-flex items-center rounded px-1.5 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2",
                FOCUS,
              )}
            >
              {tx("重试", "Retry")}
            </button>
            <button
              type="button"
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={() => setError(null)}
              className={cn(
                "inline-flex items-center justify-center rounded p-1 hover:bg-destructive/10 pointer-coarse:min-h-11 pointer-coarse:min-w-11",
                FOCUS,
              )}
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      ) : !summary ? null : (
        <div className="mt-3 space-y-3">
          {summary.bots_breakdown.length > 0 && (
            <div data-project-bots-breakdown="" className="flex flex-wrap items-center gap-1.5">
              {summary.bots_breakdown.map((b) => {
                const label = formatEmployeeDisplayName({ id: b.bot_id, name: b.bot_name }, locale);
                return (
                  <Badge
                    key={b.bot_id}
                    variant="secondary"
                    className="gap-1.5 text-[11px] font-normal"
                  >
                    <Bot className="h-3 w-3 opacity-75" aria-hidden="true" />
                    <span className="font-medium text-foreground">{label}</span>
                    <span className="tabular-nums text-muted-foreground">
                      {b.active_sessions} {tx("活跃", "active")}
                      {b.active_workers > 0 ? ` · ${b.active_workers} Worker` : ""}
                    </span>
                  </Badge>
                );
              })}
            </div>
          )}

          {visibleSessions.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              {tx(
                "暂无关联到此项目的活跃 Bot 会话。在工作台任意会话顶部绑定本项目后即可自动归集。",
                "No active Bot sessions linked to this project yet. Bind this project in any Session header to track work here.",
              )}
            </p>
          ) : (
            <ul className="divide-y divide-border/60 rounded-md border border-border/70">
              {visibleSessions.map((sess) => {
                const botLabel = formatEmployeeDisplayName(
                  { id: sess.bot_id, name: sess.bot_name },
                  locale,
                );
                return (
                  <li key={`${sess.bot_id}:${sess.session_key}`}>
                    <a
                      href={botSessionHref(sess)}
                      className={cn(
                        "flex items-center gap-2.5 px-3 py-2 text-xs transition-colors hover:bg-accent/50 pointer-coarse:min-h-11",
                        FOCUS,
                      )}
                    >
                      {sess.lifecycle_state !== "archived" && sess.runtime_state === "working" ? (
                        <Loader2
                          className="h-3 w-3 shrink-0 motion-safe:animate-spin text-primary"
                          data-session-working-spinner=""
                          aria-hidden="true"
                        />
                      ) : (
                        <span
                          className={cn("h-2 w-2 shrink-0 rounded-full", runtimeDotClass(sess))}
                          aria-hidden="true"
                        />
                      )}
                      <span className="min-w-0 flex-1 truncate font-medium text-foreground">
                        {sess.title}
                      </span>
                      <Badge variant="outline" className="h-5 shrink-0 px-1.5 text-[10px] font-normal">
                        {botLabel}
                      </Badge>
                      {sess.match_kind === "worker" && (
                        <Badge variant="secondary" className="h-5 shrink-0 px-1.5 text-[10px]">
                          {tx("跨仓子会话", "Cross-repo")}
                        </Badge>
                      )}
                      {sess.total_worker_count > 0 && (
                        <span className="shrink-0 tabular-nums text-[11px] text-muted-foreground">
                          {sess.active_worker_count}/{sess.total_worker_count} W
                        </span>
                      )}
                      <span className="shrink-0 text-[11px] text-muted-foreground">
                        {runtimeLabel(sess, tx)}
                      </span>
                      <ArrowRight className="h-3 w-3 shrink-0 text-muted-foreground/70" aria-hidden="true" />
                    </a>
                  </li>
                );
              })}
            </ul>
          )}

          {summary.active_worktrees.length > 0 && (
            <details data-project-active-worktrees="" className="rounded-md border border-border/60 bg-muted/20 px-2.5 py-1.5">
              <summary
                className={cn(
                  "flex cursor-pointer select-none items-center gap-1.5 rounded text-[11px] font-medium text-muted-foreground transition-colors hover:text-foreground pointer-coarse:min-h-11",
                  FOCUS,
                )}
              >
                <GitBranch className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span>{tx(`活跃隔离 Worktree (${summary.active_worktrees.length})`, `Active Worktrees (${summary.active_worktrees.length})`)}</span>
              </summary>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {summary.active_worktrees.map((wt) => (
                  <span
                    key={wt.dispatch_id}
                    className="inline-flex max-w-full items-center gap-1.5 truncate rounded border border-border/70 bg-muted/35 px-2 py-0.5 font-mono text-[11px] text-muted-foreground"
                    title={wt.work_dir}
                  >
                    <span className="font-medium text-foreground">{wt.seat_key}</span>
                    <span className="truncate opacity-80">{wt.work_dir}</span>
                  </span>
                ))}
              </div>
            </details>
          )}
        </div>
      )}
    </section>
  );
}
