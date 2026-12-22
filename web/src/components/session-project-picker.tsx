import { useEffect, useState } from "react";
import { Folder, Loader2, X } from "lucide-react";
import type { Project } from "@/lib/api";
import { getBotSession, updateBotSession, type BotSessionItem } from "@/lib/api-sessions";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** Derive the canonical ``manager_sessions.session_key`` for a workspace/operator/task session. */
export function resolveSessionKeyForPicker(
  sessionId?: string | null,
  legacyTaskId?: string | null,
): string | null {
  if (legacyTaskId) return `task:web:${legacyTaskId}`;
  const raw = (sessionId || "").trim();
  if (!raw) return null;
  if (raw.includes(":")) return raw;
  if (raw.startsWith("ws-")) return `workspace:web:${raw}`;
  if (raw.startsWith("op-")) return `operator:web:${raw}`;
  return null;
}

/**
 * Compact inline attribute picker in the Session header allowing operators to bind,
 * rebind, or clear ``session.project_id`` at any point during a Bot Session.
 */
export function SessionProjectPicker({
  botId,
  sessionKey,
  initialProjectId = null,
  projects,
  onUpdated,
  className,
}: {
  botId: string;
  sessionKey: string | null;
  initialProjectId?: string | null;
  projects: Project[] | null;
  onUpdated?: (updated: BotSessionItem) => void;
  className?: string;
}) {
  const { tx } = useWorkLocale();
  const [projectId, setProjectId] = useState<string>(initialProjectId ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    setProjectId(initialProjectId ?? "");
  }, [initialProjectId, botId, sessionKey]);

  useEffect(() => {
    if (!sessionKey) return;
    const ctrl = new AbortController();
    let live = true;
    setLoadFailed(false);
    getBotSession({ bot_id: botId, session_key: sessionKey }, ctrl.signal)
      .then((item) => {
        if (!live || ctrl.signal.aborted) return;
        if (item) {
          setProjectId(item.project_id ?? "");
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setLoadFailed(true);
        setError(errorText(err));
      });
    return () => {
      live = false;
      ctrl.abort();
    };
  }, [botId, sessionKey, reloadToken]);

  if (!sessionKey || !projects || projects.length === 0) return null;

  const handleChange = async (nextVal: string) => {
    const prev = projectId;
    setProjectId(nextVal);
    setSaving(true);
    setError(null);
    setLoadFailed(false);
    try {
      const updated = await updateBotSession({
        bot_id: botId,
        session_key: sessionKey,
        project_id: nextVal ? nextVal : null,
      });
      setProjectId(updated.project_id ?? "");
      onUpdated?.(updated);
    } catch (err) {
      setProjectId(prev);
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className={cn("inline-flex min-w-0 items-center gap-1", className)}>
      <label className="inline-flex min-w-0 items-center gap-1 rounded-md border border-border/70 bg-muted/40 px-1.5 py-0.5 text-xs text-muted-foreground transition-colors hover:border-border hover:text-foreground pointer-coarse:min-h-11">
        {saving ? (
          <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
        ) : (
          <Folder className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
        )}
        <select
          data-session-project-picker=""
          aria-label={tx("归属项目", "Session project")}
          disabled={saving}
          value={projectId}
          onChange={(e) => void handleChange(e.target.value)}
          className={cn(
            "h-5 max-w-[9.5rem] cursor-pointer truncate bg-transparent pr-1 text-[11px] font-medium text-foreground disabled:opacity-55 pointer-coarse:min-h-11",
            FOCUS,
          )}
        >
          <option value="" className="bg-popover text-popover-foreground">
            {tx("未绑定项目", "No project")}
          </option>
          {projects.map((p) => (
            <option key={p.project_id} value={p.project_id} className="bg-popover text-popover-foreground">
              {p.name}
            </option>
          ))}
        </select>
      </label>
      {error && (
        <span role="alert" className="inline-flex items-center gap-1 text-[11px] text-destructive">
          <span className="max-w-[10rem] truncate" title={error}>{error}</span>
          {loadFailed && (
            <button
              type="button"
              onClick={() => setReloadToken((n) => n + 1)}
              className={cn("inline-flex items-center rounded px-1 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2", FOCUS)}
            >
              {tx("重试", "Retry")}
            </button>
          )}
          <button
            type="button"
            onClick={() => {
              setError(null);
              setLoadFailed(false);
            }}
            aria-label={tx("关闭错误", "Dismiss error")}
            className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
          >
            <X className="h-2.5 w-2.5" aria-hidden="true" />
          </button>
        </span>
      )}
    </div>
  );
}
