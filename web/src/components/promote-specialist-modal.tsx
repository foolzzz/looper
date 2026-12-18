import { useEffect, useState } from "react";
import { Loader2, Sparkles, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import type { LiveWorkerSummary } from "@/lib/api-live-workers";
import {
  promoteFromDispatch,
  type SpecialistMemoryDistillMode,
  type SpecialistScope,
  type WorkerSpecialist,
} from "@/lib/specialists-api";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function defaultSlug(worker: LiveWorkerSummary): string {
  const raw = (worker.role_key || worker.seat_key || "specialist")
    .toLowerCase()
    .replace(/@.*$/, "")
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^[^a-z0-9]+/, "")
    .slice(0, 64);
  return raw || "specialist";
}

export interface PromoteSpecialistModalProps {
  worker: LiveWorkerSummary;
  projectId?: string | null;
  onClose: () => void;
  onPromoted?: (specialist: WorkerSpecialist) => void;
}

/**
 * 1-click modal to promote a temporary task Live Worker dispatch into a Resident Specialist
 * (Global or Project scope) with owned_paths and bounded module memory distillation mode.
 */
export function PromoteSpecialistModal({
  worker,
  projectId,
  onClose,
  onPromoted,
}: PromoteSpecialistModalProps) {
  const { tx } = useWorkLocale();
  const effectiveProjectId = projectId ?? worker.project_id ?? null;
  const [scope, setScope] = useState<SpecialistScope>(effectiveProjectId ? "project" : "global");
  const [slug, setSlug] = useState(() => defaultSlug(worker));
  const [displayName, setDisplayName] = useState(() => worker.title?.trim() || worker.seat_key);
  const [ownedPathsText, setOwnedPathsText] = useState(() => (worker.owned_paths ?? []).join("\n"));
  const [memoryMode, setMemoryMode] = useState<SpecialistMemoryDistillMode>("auto");
  const [charter, setCharter] = useState(() => worker.role_charter || "");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape" && !submitting) {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [submitting, onClose]);

  const normalizedSlug = slug.trim().toLowerCase();
  const slugValid = /^[a-z0-9][a-z0-9._-]{0,63}$/.test(normalizedSlug);
  const canSubmit =
    !submitting
    && slugValid
    && Boolean(displayName.trim())
    && (scope === "global" || Boolean(effectiveProjectId));

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    const ownedPaths = ownedPathsText
      .split(/[\n,]/)
      .map((line) => line.trim())
      .filter(Boolean);
    try {
      const created = await promoteFromDispatch({
        dispatch_id: worker.dispatch_id,
        scope,
        ...(scope === "project" && effectiveProjectId ? { project_id: effectiveProjectId } : {}),
        slug: normalizedSlug,
        display_name: displayName.trim(),
        owned_paths: ownedPaths,
        charter: charter.trim(),
        memory_distill_mode: memoryMode,
        worktree_mode: worker.worktree_mode,
      });
      onPromoted?.(created);
      onClose();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[1px]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="promote-specialist-title"
        data-promote-specialist-modal=""
        className="max-h-[90dvh] w-full max-w-lg overflow-y-auto rounded-xl border border-border bg-card text-foreground shadow-xl"
      >
        <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 id="promote-specialist-title" className="text-sm font-semibold">
              {tx("沉淀为常驻专岗", "Promote to Resident Specialist")}
            </h2>
          </div>
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            aria-label={tx("关闭弹窗", "Close dialog")}
            className={cn(
              "flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground hover:bg-accent hover:text-foreground pointer-coarse:h-11 pointer-coarse:w-11",
              FOCUS,
            )}
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="space-y-3.5 p-4 text-xs">
          <p className="text-muted-foreground">
            {tx(
              `将当前临时席位 ${worker.seat_key} 沉淀为可复用常驻专岗，持久化职责契约与 4 段有界模块记忆，后续任务与工作台直聊均可直接调用。`,
              `Promote seat ${worker.seat_key} into a reusable Resident Specialist with persistent charter and 4-section bounded module memory for future tasks and direct chat.`,
            )}
          </p>

          <div className="space-y-1.5">
            <span className="block font-medium text-foreground">{tx("作用域", "Scope")}</span>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <button
                type="button"
                data-promote-scope="project"
                disabled={!effectiveProjectId}
                aria-pressed={scope === "project"}
                onClick={() => setScope("project")}
                className={cn(
                  "rounded-lg border px-3 py-2 text-left transition-colors disabled:cursor-not-allowed disabled:opacity-50 pointer-coarse:min-h-11",
                  FOCUS,
                  scope === "project"
                    ? "border-primary bg-primary/10 text-foreground"
                    : "border-border bg-background text-muted-foreground hover:bg-accent/50",
                )}
              >
                <div className="font-medium">{tx("项目常驻专岗", "Project Specialist")}</div>
                <div className="mt-0.5 text-[11px] opacity-80">
                  {effectiveProjectId
                    ? tx("绑定当前项目目录与模块记忆", "Scoped to this project & module memory")
                    : tx("当前无归属项目", "No project bound")}
                </div>
              </button>
              <button
                type="button"
                data-promote-scope="global"
                aria-pressed={scope === "global"}
                onClick={() => setScope("global")}
                className={cn(
                  "rounded-lg border px-3 py-2 text-left transition-colors pointer-coarse:min-h-11",
                  FOCUS,
                  scope === "global"
                    ? "border-primary bg-primary/10 text-foreground"
                    : "border-border bg-background text-muted-foreground hover:bg-accent/50",
                )}
              >
                <div className="font-medium">{tx("全局通用专岗", "Global Specialist")}</div>
                <div className="mt-0.5 text-[11px] opacity-80">
                  {tx("跨项目共享的通用专家模板", "Shared across all projects")}
                </div>
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="space-y-1">
              <span className="block font-medium text-foreground">{tx("标识 Slug", "Slug")}</span>
              <Input
                value={slug}
                onChange={(e) => setSlug(e.target.value)}
                placeholder="backend-api"
                spellCheck={false}
                className="font-mono text-xs pointer-coarse:text-base"
              />
              {!slugValid && (
                <span className="block text-[11px] text-destructive">
                  {tx("仅支持小写字母、数字及 . _ -", "Lowercase letters, numbers, and . _ - only")}
                </span>
              )}
            </label>
            <label className="space-y-1">
              <span className="block font-medium text-foreground">{tx("显示名称", "Display name")}</span>
              <Input
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder={tx("后端接口专岗", "Backend API Specialist")}
                className="text-xs pointer-coarse:text-base"
              />
            </label>
          </div>

          <label className="block space-y-1">
            <span className="block font-medium text-foreground">
              {tx("负责路径（每行一个）", "Owned paths (one per line)")}
            </span>
            <textarea
              rows={2}
              value={ownedPathsText}
              onChange={(e) => setOwnedPathsText(e.target.value)}
              placeholder={"looper/agents/\nweb/src/components/"}
              spellCheck={false}
              className={cn(
                "w-full rounded-md border border-input bg-background px-2.5 py-1.5 font-mono text-xs text-foreground pointer-coarse:text-base",
                FOCUS,
              )}
            />
          </label>

          <label className="block space-y-1">
            <span className="block font-medium text-foreground">
              {tx("模块记忆蒸馏策略", "Module memory distillation mode")}
            </span>
            <select
              aria-label={tx("模块记忆蒸馏策略", "Module memory distillation mode")}
              value={memoryMode}
              onChange={(e) => setMemoryMode(e.target.value as SpecialistMemoryDistillMode)}
              className={cn(
                "h-9 w-full rounded-md border border-input bg-background px-2.5 text-xs text-foreground pointer-coarse:h-11 pointer-coarse:text-base",
                FOCUS,
              )}
            >
              <option value="auto">{tx("自动蒸馏并应用", "Auto distill & apply")}</option>
              <option value="draft">{tx("生成草稿待人工审批", "Save draft for approval")}</option>
              <option value="off">{tx("关闭自动蒸馏", "Off (manual only)")}</option>
            </select>
          </label>

          <label className="block space-y-1">
            <span className="block font-medium text-foreground">{tx("职责契约", "Role charter")}</span>
            <textarea
              rows={2}
              value={charter}
              onChange={(e) => setCharter(e.target.value)}
              placeholder={tx("简述该专岗的核心职责与技术边界…", "Describe this specialist's responsibilities and boundaries…")}
              className={cn(
                "w-full rounded-md border border-input bg-background px-2.5 py-1.5 text-xs text-foreground pointer-coarse:text-base",
                FOCUS,
              )}
            />
          </label>

          {error && (
            <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-destructive">
              {error}
            </p>
          )}

          <div className="flex justify-end gap-2 border-t border-border pt-3">
            <Button type="button" variant="outline" size="sm" disabled={submitting} onClick={onClose}>
              {tx("取消", "Cancel")}
            </Button>
            <Button type="submit" size="sm" disabled={!canSubmit} data-promote-submit="">
              {submitting && <Loader2 className="mr-1.5 h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />}
              {tx("确认沉淀", "Promote")}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
