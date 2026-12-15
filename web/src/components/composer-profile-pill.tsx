import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, Cpu } from "lucide-react";
import {
  fetchManagerSession,
  setManagerSessionProfile,
  type ManagerSessionEffect,
  type ManagerSessionView,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const EFFECT_LABEL: Record<ManagerSessionEffect, string> = {
  current: "当前生效",
  resumes: "续用上下文",
  new_session: "下轮开新上下文",
  starts: "下轮启动",
};

/**
 * Compact inline Model / Agent Profile selector pill placed inside the Manager composer bar.
 * Gracefully hides itself when the server has no selectable choices or session metadata is unavailable.
 */
export function ComposerProfilePill({
  managerId = "manager",
  sessionId,
  disabled = false,
}: {
  managerId?: string;
  sessionId?: string;
  disabled?: boolean;
}) {
  const [view, setView] = useState<ManagerSessionView | null>(null);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);

  const effectiveSessionId = sessionId && sessionId.startsWith("op-") ? sessionId : undefined;

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setView(null);
    setNotice("");
    Promise.resolve(fetchManagerSession(managerId, ctrl.signal, effectiveSessionId))
      .then((res) => {
        if (live && !ctrl.signal.aborted && res && Array.isArray(res.choices)) {
          setView(res);
        }
      })
      .catch(() => {
        // Silent fallback when endpoint is unmocked or unavailable.
      });
    return () => { live = false; ctrl.abort(); };
  }, [managerId, effectiveSessionId]);

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  if (!view || view.choices.length === 0) return null;

  const currentProfile = view.effective.profile;
  const label = currentProfile
    ? `${currentProfile.name}${currentProfile.model ? ` · ${currentProfile.model}` : ""}`
    : "跟随全局设置";

  const choose = async (profileId: string | null) => {
    if (saving) return;
    setSaving(true);
    setNotice("");
    try {
      const next = await setManagerSessionProfile(profileId, managerId, effectiveSessionId);
      setView(next);
      setOpen(false);
    } catch (err) {
      setNotice(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div ref={rootRef} className="relative inline-flex items-center gap-2">
      <button
        type="button"
        disabled={disabled || saving}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label="切换当前会话模型配置"
        onClick={() => setOpen((prev) => !prev)}
        className="inline-flex h-7 max-w-[18rem] items-center gap-1.5 rounded-full border border-border/80 bg-muted/45 px-2.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
      >
        <Cpu className="h-3 w-3 shrink-0 text-primary/80" aria-hidden="true" />
        <span className="truncate">{label}</span>
        <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
      </button>
      {notice && <span role="alert" className="text-[11px] text-destructive">{notice}</span>}

      {open && (
        <div
          role="listbox"
          aria-label="选择会话模型配置"
          className="absolute bottom-full left-0 z-30 mb-1.5 w-80 max-w-[85vw] overflow-hidden rounded-xl border border-border bg-card p-1 shadow-xl"
        >
          <div className="px-2.5 py-1.5 text-[11px] font-medium text-muted-foreground">
            会话模型配置（Agent Profile）
          </div>
          <div className="max-h-64 space-y-0.5 overflow-y-auto">
            {view.follow_settings && (
              <button
                type="button"
                role="option"
                aria-selected={view.selected === null}
                disabled={saving}
                onClick={() => void choose(null)}
                className={cn(
                  "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors",
                  view.selected === null ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                )}
              >
                <span className="min-w-0 flex-1">
                  <span className="block font-medium">跟随全局设置（{view.follow_settings.name}）</span>
                  <span className="block text-[11px] text-muted-foreground">
                    {EFFECT_LABEL[view.follow_settings.effect]}
                  </span>
                </span>
                {view.selected === null && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
              </button>
            )}
            {view.choices.map((choice) => {
              const selected = view.selected?.profile_id === choice.profile_id;
              return (
                <button
                  key={choice.profile_id}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  disabled={saving || Boolean(choice.problem)}
                  onClick={() => void choose(choice.profile_id)}
                  className={cn(
                    "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors disabled:opacity-50",
                    selected ? "bg-primary/10 text-primary" : "text-foreground hover:bg-accent",
                  )}
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium">{choice.name}</span>
                    <span className="block truncate text-[11px] text-muted-foreground">
                      {choice.runtime} · {choice.model} · {choice.problem || EFFECT_LABEL[choice.effect]}
                    </span>
                  </span>
                  {selected && <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
