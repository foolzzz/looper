import { useEffect, useRef, useState } from "react";
import { Bot, Folder, Loader2, X } from "lucide-react";
import { fetchManagerRoster, type ManagerRosterItem } from "@/components/work-agent-sessions";
import type { Project } from "@/lib/api";
import { getBotSession, updateBotSession, type BotSessionItem } from "@/lib/api-sessions";
import {
  isUnsupportedRoutingError,
  reassignSessionBot,
  routeTargetHref,
  type ReassignBotResult,
} from "@/lib/api-session-routing";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const ROSTER_CACHE_TTL_MS = 60_000;

let cachedRoster: { items: ManagerRosterItem[]; at: number } | null = null;
let inflightRoster: Promise<ManagerRosterItem[]> | null = null;

/** Test helper to clear the module-level Bot roster cache between unit test cases. */
export function resetBotOwnerRosterCache(): void {
  cachedRoster = null;
  inflightRoster = null;
}

async function loadCachedBotRoster(): Promise<ManagerRosterItem[]> {
  if (cachedRoster && Date.now() - cachedRoster.at < ROSTER_CACHE_TTL_MS) {
    return cachedRoster.items;
  }
  if (!inflightRoster) {
    inflightRoster = fetchManagerRoster()
      .then((items) => {
        const enabled = items.filter((item) => item.enabled !== false);
        cachedRoster = { items: enabled, at: Date.now() };
        return enabled;
      })
      .finally(() => {
        inflightRoster = null;
      });
  }
  return inflightRoster;
}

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
 * Compact inline Bot ownership transfer picker mounted beside ``SessionProjectPicker`` in the
 * Session header. Preserves visible chat history while handing the session off cleanly across
 * different Bot runtimes/profiles. Gracefully hidden when only 1 Bot exists or unsupported.
 */
export function SessionBotOwnerPicker({
  botId,
  sessionKey,
  onReassigned,
  className,
}: {
  botId: string;
  sessionKey: string | null;
  onReassigned?: (result: ReassignBotResult) => void;
  className?: string;
}) {
  const { tx } = useWorkLocale();
  const [roster, setRoster] = useState<ManagerRosterItem[]>(() => cachedRoster?.items ?? []);
  const [currentBot, setCurrentBot] = useState<string>(botId);
  const [saving, setSaving] = useState(false);
  const [unsupported, setUnsupported] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pendingTarget, setPendingTarget] = useState<string | null>(null);
  const reqGenRef = useRef(0);

  useEffect(() => {
    reqGenRef.current += 1;
    setCurrentBot(botId);
    setSaving(false);
    setError(null);
    setPendingTarget(null);
    return () => {
      reqGenRef.current += 1;
    };
  }, [botId, sessionKey]);

  useEffect(() => {
    if (!sessionKey || unsupported) return;
    let live = true;
    loadCachedBotRoster()
      .then((items) => {
        if (!live) return;
        setRoster(items);
      })
      .catch(() => {
        // Hide gracefully when roster cannot be fetched.
      });
    return () => {
      live = false;
    };
  }, [sessionKey, unsupported]);

  if (!sessionKey || unsupported || roster.length <= 1) return null;

  const hasCurrentInRoster = roster.some((b) => b.id === currentBot);

  const performReassign = async (targetBotId: string) => {
    if (!targetBotId || targetBotId === currentBot || saving) return;
    const prev = currentBot;
    const gen = ++reqGenRef.current;
    setCurrentBot(targetBotId);
    setSaving(true);
    setError(null);
    setPendingTarget(targetBotId);
    try {
      const res = await reassignSessionBot({
        from_bot_id: prev,
        session_key: sessionKey,
        to_bot_id: targetBotId,
      });
      if (reqGenRef.current !== gen) return;
      setCurrentBot(res.session.bot_id);
      setPendingTarget(null);
      onReassigned?.(res);
    } catch (err) {
      if (reqGenRef.current !== gen) return;
      setCurrentBot(prev);
      if (isUnsupportedRoutingError(err)) {
        setUnsupported(true);
        setError(null);
        setPendingTarget(null);
      } else {
        setError(errorText(err));
      }
    } finally {
      if (reqGenRef.current === gen) {
        setSaving(false);
      }
    }
  };

  return (
    <div className={cn("inline-flex min-w-0 items-center gap-1", className)}>
      <label className="inline-flex min-w-0 items-center gap-1 rounded-md border border-border/70 bg-muted/40 px-1.5 py-0.5 text-xs text-muted-foreground transition-colors hover:border-border hover:text-foreground pointer-coarse:min-h-11">
        {saving ? (
          <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin" aria-hidden="true" />
        ) : (
          <Bot className="h-3 w-3 shrink-0 opacity-75" aria-hidden="true" />
        )}
        <select
          data-session-bot-picker=""
          aria-label={tx("归属 Bot（过户会话）", "Session owner Bot")}
          disabled={saving}
          value={currentBot}
          onChange={(e) => void performReassign(e.target.value)}
          className={cn(
            "h-5 max-w-[9rem] cursor-pointer truncate bg-transparent pr-1 text-[11px] font-medium text-foreground disabled:opacity-55 pointer-coarse:min-h-11",
            FOCUS,
          )}
        >
          {!hasCurrentInRoster && currentBot && (
            <option value={currentBot} disabled className="bg-popover text-popover-foreground">
              {currentBot} ({tx("已停用", "Disabled")})
            </option>
          )}
          {roster.map((bot) => (
            <option key={bot.id} value={bot.id} className="bg-popover text-popover-foreground">
              {bot.name}
            </option>
          ))}
        </select>
      </label>
      {error && (
        <span role="alert" data-session-bot-picker-error="" className="inline-flex items-center gap-1 text-[11px] text-destructive">
          <span className="max-w-[10rem] truncate" title={error}>{error}</span>
          {pendingTarget && (
            <button
              type="button"
              data-session-bot-picker-retry=""
              onClick={() => void performReassign(pendingTarget)}
              className={cn("inline-flex items-center rounded px-1 py-0.5 font-medium underline-offset-2 hover:underline pointer-coarse:min-h-11 pointer-coarse:px-2", FOCUS)}
            >
              {tx("重试", "Retry")}
            </button>
          )}
          <button
            type="button"
            aria-label={tx("关闭错误", "Dismiss error")}
            onClick={() => {
              setError(null);
              setPendingTarget(null);
            }}
            className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
          >
            <X className="h-2.5 w-2.5" aria-hidden="true" />
          </button>
        </span>
      )}
    </div>
  );
}

/**
 * Compact inline attribute pickers in the Session header allowing operators to bind,
 * rebind, or clear ``session.project_id`` and transfer Session ownership across Bots.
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

  const hasProjects = Boolean(projects && projects.length > 0);

  useEffect(() => {
    if (!sessionKey || !hasProjects) return;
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
  }, [botId, sessionKey, hasProjects, reloadToken]);

  if (!sessionKey) return null;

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

  const botOwnerPicker = (
    <SessionBotOwnerPicker
      botId={botId}
      sessionKey={sessionKey}
      className={!hasProjects ? className : undefined}
      onReassigned={(res) => {
        onUpdated?.(res.session);
        if (typeof window !== "undefined") {
          const nextHash = routeTargetHref(
            res.session.bot_id,
            res.session.session_key,
            res.chat_session_id,
            res.session.legacy_task_id,
          );
          if (window.location.hash !== nextHash) {
            window.location.hash = nextHash;
          }
        }
      }}
    />
  );

  if (!hasProjects || !projects) {
    return botOwnerPicker;
  }

  return (
    <div className={cn("inline-flex min-w-0 flex-wrap items-center gap-1.5", className)}>
      <div className="inline-flex min-w-0 items-center gap-1">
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
              aria-label={tx("关闭错误", "Dismiss error")}
              onClick={() => {
                setError(null);
                setLoadFailed(false);
              }}
              className={cn("inline-flex items-center justify-center rounded p-0.5 hover:bg-accent pointer-coarse:min-h-11 pointer-coarse:min-w-11", FOCUS)}
            >
              <X className="h-2.5 w-2.5" aria-hidden="true" />
            </button>
          </span>
        )}
      </div>
      {botOwnerPicker}
    </div>
  );
}
