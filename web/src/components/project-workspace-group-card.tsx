import { useCallback, useEffect, useId, useState } from "react";
import { CheckCircle2, Layers, Loader2, Plus, Trash2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  getWorkspaceGroup,
  setWorkspaceGroup,
  type CompanionRepo,
  type WorkspaceGroup,
} from "@/lib/api-multirepo";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";

const MAX_COMPANIONS = 8;
const ALIAS_PATTERN = /^[a-z0-9][a-z0-9_-]{0,31}$/;

interface DraftRepo {
  id: string;
  alias: string;
  path: string;
  default_branch: string;
  role: string;
}

function toDrafts(repos: CompanionRepo[]): DraftRepo[] {
  return repos.map((repo, idx) => ({
    id: `${repo.alias}-${idx}`,
    alias: repo.alias,
    path: repo.path,
    default_branch: repo.default_branch,
    role: repo.role,
  }));
}

function serializeDraft(repos: DraftRepo[], worktreeBase: string): string {
  return JSON.stringify({
    worktree_base: worktreeBase.trim(),
    repos: repos.map((r) => ({
      alias: r.alias.trim(),
      path: r.path.trim(),
      default_branch: r.default_branch.trim(),
      role: r.role.trim() || "companion",
    })),
  });
}

export function ProjectWorkspaceGroupCard({
  projectId,
  primaryWorkDir,
}: {
  projectId: string;
  primaryWorkDir?: string | null;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const [saved, setSaved] = useState<WorkspaceGroup | null>(null);
  const [rows, setRows] = useState<DraftRepo[]>([]);
  const [worktreeBase, setWorktreeBase] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [savedNotice, setSavedNotice] = useState("");

  const loadGroup = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      const grp = await getWorkspaceGroup({ project_id: projectId });
      const companions = Array.isArray(grp?.companion_repos) ? grp.companion_repos : [];
      const normalized: WorkspaceGroup = {
        project_id: grp?.project_id ?? projectId,
        primary_work_dir: grp?.primary_work_dir ?? null,
        companion_repos: companions,
        worktree_base: grp?.worktree_base ?? null,
      };
      setSaved(normalized);
      setRows(toDrafts(companions));
      setWorktreeBase(normalized.worktree_base ?? "");
    } catch (err) {
      setLoadError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    void loadGroup();
  }, [loadGroup]);

  const savedFingerprint = saved
    ? serializeDraft(toDrafts(saved.companion_repos), saved.worktree_base ?? "")
    : "";
  const currentFingerprint = serializeDraft(rows, worktreeBase);
  const dirty = saved !== null && currentFingerprint !== savedFingerprint;

  const addRow = () => {
    if (rows.length >= MAX_COMPANIONS) return;
    setRows((prev) => [
      ...prev,
      {
        id: `new-${Date.now()}-${prev.length}`,
        alias: "",
        path: "",
        default_branch: "main",
        role: "companion",
      },
    ]);
    setSavedNotice("");
    setSaveError("");
  };

  const updateRow = (rowId: string, field: keyof Omit<DraftRepo, "id">, value: string) => {
    setRows((prev) => prev.map((r) => (r.id === rowId ? { ...r, [field]: value } : r)));
    setSavedNotice("");
    setSaveError("");
  };

  const removeRow = (rowId: string) => {
    setRows((prev) => prev.filter((r) => r.id !== rowId));
    setSavedNotice("");
    setSaveError("");
  };

  const handleSave = async () => {
    if (saving) return;
    setSaveError("");
    setSavedNotice("");

    const seenAliases = new Set<string>();
    for (const row of rows) {
      const alias = row.alias.trim();
      const path = row.path.trim();
      if (!ALIAS_PATTERN.test(alias) || alias === "primary") {
        setSaveError(
          tx(
            `别名 "${alias || "(空)"}" 不合法：仅支持小写字母/数字/下划线/连字符，且不能为 primary。`,
            `Invalid alias "${alias || "(empty)"}": must match ^[a-z0-9][a-z0-9_-]{0,31}$ and cannot be "primary".`,
          ),
        );
        return;
      }
      if (seenAliases.has(alias)) {
        setSaveError(tx(`存在重复的仓库别名：${alias}`, `Duplicate repository alias: ${alias}`));
        return;
      }
      seenAliases.add(alias);
      if (!path) {
        setSaveError(tx(`请为仓库 "${alias}" 填写本机绝对路径。`, `Absolute repository path is required for "${alias}".`));
        return;
      }
    }

    setSaving(true);
    try {
      const updated = await setWorkspaceGroup({
        project_id: projectId,
        companion_repos: rows.map((r) => ({
          alias: r.alias.trim(),
          path: r.path.trim(),
          default_branch: r.default_branch.trim() || undefined,
          role: r.role.trim() || "companion",
        })),
        worktree_base: worktreeBase.trim() || null,
      });
      setSaved(updated);
      setRows(toDrafts(updated.companion_repos));
      setWorktreeBase(updated.worktree_base ?? "");
      setSavedNotice(
        tx(
          `已保存多仓工作区配置（共 ${updated.companion_repos.length} 个伴随仓库）。`,
          `Saved workspace group (${updated.companion_repos.length} companion repo(s)).`,
        ),
      );
    } catch (err) {
      setSaveError(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section
      aria-labelledby={`${id}-title`}
      data-workspace-group-card=""
      className="space-y-4 rounded-lg border border-border bg-card px-5 py-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Layers className="h-4 w-4 text-primary" aria-hidden="true" />
          <h2 id={`${id}-title`} className="text-sm font-semibold text-foreground">
            {tx("伴随仓库 / 多仓联动工作区", "Companion Repositories / Workspace Group")}
          </h2>
        </div>
        <Badge variant="outline" className="text-xs tabular-nums">
          {tx(`${rows.length} / ${MAX_COMPANIONS} 个伴随仓`, `${rows.length} / ${MAX_COMPANIONS} companions`)}
        </Badge>
      </div>

      <p className="text-xs text-muted-foreground">
        {tx(
          "为主项目关联最多 8 个本机 Git 伴随仓库，支持在任务 Git & PR 面板一键原子创建对齐 Worktree、跨仓查看脏状态与安全清理。",
          "Link up to 8 local Git companion repositories to this project for atomic aligned worktree provisioning, cross-repo status inspection, and dirty-safe cleanup.",
        )}
      </p>

      {primaryWorkDir && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border border-border bg-muted/30 px-3 py-2 text-xs">
          <Badge variant="outline" className="font-mono text-[11px]">
            {tx("主仓", "primary")}
          </Badge>
          <span className="min-w-0 flex-1 break-all font-mono text-foreground">{primaryWorkDir}</span>
        </div>
      )}

      {loading ? (
        <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-label={tx("加载中", "Loading")} />
          <span>{tx("加载伴随仓库配置…", "Loading companion repositories…")}</span>
        </div>
      ) : saved === null ? (
        <div className="space-y-2.5">
          {loadError && (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/15 px-3 py-2 text-xs text-destructive"
            >
              <span className="min-w-0 flex-1 break-words">{loadError}</span>
              <div className="flex shrink-0 items-center gap-1">
                <Button type="button" size="sm" variant="outline" onClick={() => void loadGroup()} className="h-7 text-xs">
                  {tx("重试", "Retry")}
                </Button>
                <button
                  type="button"
                  aria-label={tx("关闭错误", "Dismiss error")}
                  onClick={() => setLoadError("")}
                  className="rounded p-1 hover:bg-destructive/15"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>
          )}
          <div
            data-workspace-group-unloaded=""
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-dashed border-border bg-muted/20 px-3 py-2.5 text-xs text-muted-foreground"
          >
            <span>
              {tx("暂未加载多仓配置，请重试。", "Workspace group configuration not loaded. Retry to continue.")}
            </span>
            <Button type="button" size="sm" variant="outline" onClick={() => void loadGroup()} className="h-7 text-xs">
              {tx("重试", "Retry")}
            </Button>
          </div>
        </div>
      ) : (
        <div className="space-y-3">
          <div className="space-y-1">
            <label htmlFor={`${id}-wt-base`} className="text-xs font-medium text-muted-foreground">
              {tx("Worktree 根目录（可选，留空使用运行时默认目录）", "Worktree base directory (optional)")}
            </label>
            <Input
              id={`${id}-wt-base`}
              value={worktreeBase}
              disabled={saving}
              placeholder={tx("例如 /path/to/worktrees", "e.g. /path/to/worktrees")}
              onChange={(e) => {
                setWorktreeBase(e.target.value);
                setSavedNotice("");
                setSaveError("");
              }}
              className="font-mono text-xs"
            />
          </div>

          {rows.length === 0 ? (
            <p className="rounded-md border border-dashed border-border px-3 py-2.5 text-xs text-muted-foreground">
              {tx("暂未配置伴随仓库。点击下方按钮添加关联仓库。", "No companion repositories configured yet.")}
            </p>
          ) : (
            <div className="space-y-2">
              {rows.map((row, idx) => (
                <div
                  key={row.id}
                  className="grid gap-2 rounded-md border border-border bg-muted/20 p-3 lg:grid-cols-[130px_minmax(0,1fr)_120px_110px_auto]"
                >
                  <div className="space-y-1">
                    <label htmlFor={`${id}-alias-${idx}`} className="text-[11px] text-muted-foreground">
                      {tx("别名 (alias)", "Alias")}
                    </label>
                    <Input
                      id={`${id}-alias-${idx}`}
                      value={row.alias}
                      disabled={saving}
                      placeholder="api"
                      onChange={(e) => updateRow(row.id, "alias", e.target.value)}
                      className="h-8 font-mono text-xs"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor={`${id}-path-${idx}`} className="text-[11px] text-muted-foreground">
                      {tx("本机仓库路径 (path)", "Local git repo path")}
                    </label>
                    <Input
                      id={`${id}-path-${idx}`}
                      value={row.path}
                      disabled={saving}
                      placeholder="/path/to/companion-repo"
                      onChange={(e) => updateRow(row.id, "path", e.target.value)}
                      className="h-8 font-mono text-xs"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor={`${id}-branch-${idx}`} className="text-[11px] text-muted-foreground">
                      {tx("默认分支", "Default branch")}
                    </label>
                    <Input
                      id={`${id}-branch-${idx}`}
                      value={row.default_branch}
                      disabled={saving}
                      placeholder="main"
                      onChange={(e) => updateRow(row.id, "default_branch", e.target.value)}
                      className="h-8 font-mono text-xs"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor={`${id}-role-${idx}`} className="text-[11px] text-muted-foreground">
                      {tx("角色 (role)", "Role")}
                    </label>
                    <Input
                      id={`${id}-role-${idx}`}
                      value={row.role}
                      disabled={saving}
                      placeholder="backend"
                      onChange={(e) => updateRow(row.id, "role", e.target.value)}
                      className="h-8 font-mono text-xs"
                    />
                  </div>
                  <div className="flex items-end">
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={saving}
                      aria-label={tx(`删除伴随仓库 ${row.alias || idx + 1}`, `Remove companion repo ${row.alias || idx + 1}`)}
                      title={tx(`删除伴随仓库 ${row.alias || idx + 1}`, `Remove companion repo ${row.alias || idx + 1}`)}
                      onClick={() => removeRow(row.id)}
                      className="h-8 px-2 text-muted-foreground hover:text-destructive"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {saveError && (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/15 px-3 py-2 text-xs text-destructive"
            >
              <span className="min-w-0 flex-1 break-words">{saveError}</span>
              <button
                type="button"
                aria-label={tx("关闭错误", "Dismiss error")}
                onClick={() => setSaveError("")}
                className="rounded p-0.5 hover:bg-destructive/15"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}

          {savedNotice && !dirty && (
            <div
              role="status"
              className="flex items-center justify-between gap-2 rounded-md border border-success/30 bg-success/15 px-3 py-2 text-xs text-success"
            >
              <span className="flex items-center gap-1.5">
                <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                {savedNotice}
              </span>
              <button
                type="button"
                aria-label={tx("关闭提示", "Dismiss notice")}
                onClick={() => setSavedNotice("")}
                className="rounded p-0.5 hover:bg-success/15"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={saving || rows.length >= MAX_COMPANIONS}
              onClick={addRow}
              className="gap-1 text-xs"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              {tx("添加伴随仓库", "Add Companion Repo")}
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={saving || !dirty}
              onClick={() => void handleSave()}
              className="gap-1.5 text-xs"
            >
              {saving && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
              {tx("保存多仓配置", "Save Workspace Group")}
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}
