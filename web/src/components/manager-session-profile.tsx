import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { SELECT } from "@/components/registry-ui";
import {
  fetchManagerSession,
  sessionProfileLabel,
  setManagerSessionProfile,
  type ManagerProfileChoice,
  type ManagerSessionView as SessionView,
} from "@/lib/api";

export function sourceText(view: Pick<SessionView, "effective">): string {
  return view.effective.source === "session" ? "this session" : "Settings";
}

export function confirmText(choice: Pick<ManagerProfileChoice, "effect" | "name">): string | null {
  if (choice.effect !== "new_session") return null;
  return `The next message first has the current session write a handoff, then starts a new session on ${choice.name}. The conversation itself does not carry over; the handoff and recent messages do.`;
}

export function ManagerSessionProfileView({
  view,
  busy,
  error,
  onSelect,
}: {
  view: SessionView;
  busy: boolean;
  error: string | null;
  onSelect: (profileId: string | null) => void;
}) {
  const profile = view.effective.profile;
  const name = profile ? sessionProfileLabel(profile) : "none";
  return (
    <div className="flex min-w-0 max-w-full flex-col gap-1 text-xs sm:max-w-xs">
      <div className="flex min-w-0 items-center gap-1.5 text-muted-foreground">
        <span className="shrink-0">Agent:</span>
        <span title={name} className="hidden min-w-0 truncate text-foreground sm:inline">{name}</span>
        <span className="shrink-0">({sourceText(view)})</span>
      </div>
      <label className="sr-only" htmlFor="manager-session-profile">Agent Profile for this session</label>
      <select
        id="manager-session-profile"
        value={view.selected?.profile_id ?? ""}
        disabled={busy}
        onChange={(e) => onSelect(e.target.value || null)}
        className={`${SELECT} h-7 text-xs`}
        title="Agent Profile for this session"
      >
        <option value="">Follow Settings</option>
        {view.choices.map((c) => (
          <option key={c.profile_id} value={c.profile_id} disabled={c.problem != null}>
            {c.number}. {c.name}
            {c.problem ? ` (${c.problem})` : ""}
          </option>
        ))}
      </select>
      {view.problem && (
        <p className="flex items-start gap-1 text-warning">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          {view.problem}
        </p>
      )}
      {error && (
        <p className="flex items-start gap-1 text-destructive">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          {error}
        </p>
      )}
    </div>
  );
}

export function ManagerSessionProfile({ refreshKey = 0, managerId = "manager", active = true, sessionId }: {
  refreshKey?: number;
  managerId?: string;
  active?: boolean;
  /** An operator session's thread id; absent reads and writes the main session. */
  sessionId?: string;
}) {
  const [view, setView] = useState<SessionView | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // The Manager and session the view was asked for; a late answer for another one is dropped.
  const managerRef = useRef(managerId);
  managerRef.current = managerId;
  const sessionRef = useRef(sessionId);
  sessionRef.current = sessionId;

  const pending = useRef(new Map<string, number>());
  const lastRead = useRef(new Map<string, number>());
  const load = useCallback(async () => {
    const requested = managerId;
    const requestedSession = sessionId;
    pending.current.set(requested, (pending.current.get(requested) ?? 0) + 1);
    lastRead.current.set(requested, Date.now());
    try {
      const next = await fetchManagerSession(requested, undefined, requestedSession);
      if (managerRef.current !== requested || sessionRef.current !== requestedSession) return;
      setView(next);
      setError(null);
    } catch (e) {
      if (managerRef.current !== requested || sessionRef.current !== requestedSession) return;
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      pending.current.set(requested, (pending.current.get(requested) ?? 1) - 1);
    }
  }, [managerId, sessionId]);

  useEffect(() => {
    setView(null);
    setError(null);
  }, [managerId, sessionId]);

  useEffect(() => {
    if (active && document.visibilityState !== "hidden") void load();
  }, [load, refreshKey, active]);

  // A switch from another channel (Lark, Telegram, the API) shows when the window is looked at again.
  useEffect(() => {
    if (!active) return;
    const onFocus = () => {
      if (document.visibilityState === "hidden" || pending.current.get(managerId) || Date.now() - (lastRead.current.get(managerId) ?? -Infinity) < 30_000) return;
      void load();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onFocus);
    };
  }, [load, active, managerId]);

  const select = async (profileId: string | null) => {
    const choice = profileId === null ? view?.follow_settings : view?.choices.find((c) => c.profile_id === profileId);
    const text = choice ? confirmText(choice) : null;
    if (text !== null && !confirm(text)) return;
    setBusy(true);
    try {
      await setManagerSessionProfile(profileId, managerId, sessionId);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!view) {
    return error ? (
      <span className="flex items-center gap-1 text-xs text-destructive">
        <AlertTriangle className="h-3.5 w-3.5" />
        {error}
      </span>
    ) : null;
  }
  return <ManagerSessionProfileView view={view} busy={busy} error={error} onSelect={select} />;
}
