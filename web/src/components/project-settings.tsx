import { useEffect, useId, useRef, useState } from "react";
import { CheckCircle2, Loader2, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  deleteProject, fetchManagers, moveProjectDirectory, previewProjectDelete, previewProjectMove, updateProject,
  type ManagerInfo, type Project, type ProjectMovePreview, type ProjectMoveResult, type ProjectUpdate,
} from "@/lib/api";
import { SELECT } from "@/components/registry-ui";
import { SkillProposalsSetting } from "@/components/skill-proposals";
import { ProjectBackgroundField, backgroundTooLong } from "@/components/project-background-field";
import { useLocale } from "@/lib/i18n";
import type { V1PendingConfirmation } from "@/lib/v1";
import {
  ProjectExecutionFields,
  executionChanges,
  executionDraft,
  type ExecutionDraft,
} from "@/components/project-execution";

import { ProjectAcceptanceChecks } from "@/components/project-acceptance-checks";
import { ProjectSandboxExemption } from "@/components/project-sandbox-exemption";
import { ProjectMemoryCloseout } from "@/components/project-memory-closeout";

interface Draft {
  name: string;
  workDir: string;
  knowledgeDir: string;
  defaultManagerId: string;
  description: string;
  background: string;
  execution: ExecutionDraft;
}

function normalizedDefaultManager(managerId?: string | null): string {
  return !managerId || managerId === "manager" ? "" : managerId;
}

function draftOf(project: Project): Draft {
  return {
    name: project.name,
    workDir: project.work_dir,
    knowledgeDir: project.knowledge_dir ?? "",
    defaultManagerId: normalizedDefaultManager(project.default_manager_id),
    description: project.description,
    background: project.background,
    execution: executionDraft(project),
  };
}

/** What the draft changes, as the API takes it; an empty directory or background clears it. */
function changesOf(draft: Draft, project: Project): ProjectUpdate {
  const fields: ProjectUpdate = executionChanges(draft.execution, project);
  if (draft.name.trim() !== project.name) fields.name = draft.name.trim();
  if (draft.description.trim() !== project.description) fields.description = draft.description.trim();
  if (draft.workDir.trim() !== project.work_dir) fields.work_dir = draft.workDir.trim();
  if ((draft.knowledgeDir.trim() || null) !== (project.knowledge_dir ?? null)) fields.knowledge_dir = draft.knowledgeDir.trim() || null;
  if ((draft.defaultManagerId || null) !== (normalizedDefaultManager(project.default_manager_id) || null)) {
    fields.default_manager_id = draft.defaultManagerId || null;
  }
  if (draft.background !== project.background) fields.background = draft.background;
  return fields;
}

function ProjectDirectoryMove({ project, projectsRoot, disabled, unsaved, onBusy, onMoved }: {
  project: Project; projectsRoot: string; disabled: boolean; unsaved: boolean;
  onBusy: (busy: boolean) => void; onMoved: (project: Project) => void;
}) {
  const id = useId();
  const { tx, isZh } = useLocale();
  const [to, setTo] = useState("");
  const [linkOld, setLinkOld] = useState(true);
  const [preview, setPreview] = useState<ProjectMovePreview | null>(null);
  const [result, setResult] = useState<ProjectMoveResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const placeholder = projectsRoot
    ? isZh ? `留空将在 ${projectsRoot} 下新建目录` : `Leave empty for a new directory under ${projectsRoot}`
    : "/absolute/path";
  const fields = { ...(to.trim() ? { to: to.trim() } : {}), link_old: linkOld };
  const run = async (confirmed: boolean) => {
    if (to.trim() && !to.trim().startsWith("/")) {
      return setError(tx("目标路径必须是绝对路径。", "The target must be an absolute path."));
    }
    setBusy(true);
    onBusy(true);
    setError("");
    setResult(null);
    try {
      if (confirmed && preview) {
        const moved = await moveProjectDirectory(project.project_id, fields, preview.move_version);
        setResult(moved);
        setPreview(null);
        onMoved(moved.project);
      } else {
        setPreview(await previewProjectMove(project.project_id, fields));
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setPreview(null);
    } finally {
      setBusy(false);
      onBusy(false);
    }
  };
  return (
    <section aria-labelledby={`${id}-move`} className="space-y-3 rounded-lg border border-border bg-card px-5 py-4">
      <h2 id={`${id}-move`} className="text-sm font-semibold">{tx("迁移目录", "Move directory")}</h2>
      <p className="text-xs text-muted-foreground">
        {tx(
          "将项目目录及其全部文件一并移动，并同步更新引用它的定时任务。项目中若有进行中的任务步骤、定时运行或审批门禁，会阻止迁移；预览中会列出阻塞项。",
          "Moves the directory with all its files and updates the schedules that use it. Anything in progress in the project (a task step, a schedule run or a gate) blocks the move; the preview says what.",
        )}
      </p>
      <div className="space-y-1">
        <label htmlFor={`${id}-to`} className="text-xs font-medium text-muted-foreground">
          {tx("目标目录（绝对路径）", "Target directory (absolute path)")}
        </label>
        <Input id={`${id}-to`} value={to} disabled={disabled || busy} className="font-mono"
          placeholder={placeholder}
          onChange={(event) => { setTo(event.target.value); setPreview(null); setResult(null); }} />
      </div>
      <label className="flex items-center gap-2 text-xs">
        <Switch checked={linkOld} label={tx("在原路径保留符号链接", "Keep a link at the old path")} disabled={disabled || busy}
          onChange={(value) => { setLinkOld(value); setPreview(null); setResult(null); }} />
        {tx("在原路径保留符号链接", "Keep a link at the old path")}
      </label>
      {!project.work_dir && (
        <p className="text-xs text-muted-foreground">{tx("请先设置项目默认目录。", "Set the project's directory first.")}</p>
      )}
      {unsaved && (
        <p className="text-xs text-muted-foreground">
          {tx("迁移目录前请先保存或放弃当前设置更改。", "Save or discard your changes to the settings before moving the directory.")}
        </p>
      )}
      {preview && <div className="space-y-2 border-t border-border pt-3">
        <p className="whitespace-pre-wrap break-words text-xs">{preview.impact}</p>
      </div>}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {result && <div role="status" className="space-y-2 text-xs">
        <p className="break-all">{isZh ? `已迁移至 ${result.new_dir}。` : `Moved to ${result.new_dir}.`}</p>
        <p className="break-words">
          {result.notes.moved
            ? tx("笔记已迁移", "Notes moved")
            : isZh ? `笔记未迁移：${result.notes.reason}` : `Notes not moved: ${result.notes.reason}`}
        </p>
        {result.repairs.filter((repair) => !repair.ok).map((repair) => (
          <p key={repair.repository} role="alert" className="whitespace-pre-wrap break-words text-destructive">
            {tx("Git worktree 修复失败：", "Git worktree repair failed: ")}{repair.repository}{"\n"}{repair.output}
          </p>
        ))}
      </div>}
      <div className="flex flex-wrap justify-end gap-2">
        {preview && <Button type="button" variant="ghost" size="sm" disabled={busy}
          onClick={() => setPreview(null)}>{tx("取消", "Cancel")}</Button>}
        <Button type="button" variant="outline" size="sm" disabled={disabled || busy || !project.work_dir || (!projectsRoot && !to.trim())}
          onClick={() => run(!!preview)}>
          {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
          {busy ? tx("处理中…", "Working…") : preview ? tx("确认迁移目录", "Move directory") : tx("预览迁移", "Preview move")}
        </Button>
      </div>
    </section>
  );
}

/** A project's fields and execution settings, saved together, and deleting it with its tasks and schedules.
 * Its agent settings are on its Agent Profiles tab. */
export function ProjectSettingsForm({ project, projectsRoot = "", onDeleted }: { project: Project; projectsRoot?: string; onDeleted: () => void }) {
  const id = useId();
  const { tx, isZh } = useLocale();
  const [draft, setDraft] = useState<Draft>(() => draftOf(project));
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const [deleteError, setDeleteError] = useState("");
  const [saved, setSaved] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<{ impact: string } | V1PendingConfirmation | null>(null);
  const [managers, setManagers] = useState<ManagerInfo[] | null>(null);
  const cancelDeleteRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    let alive = true;
    fetchManagers().then((rows) => { if (alive) setManagers(rows); }, () => {});
    return () => { alive = false; };
  }, []);

  const enabledBots = (managers ?? []).filter((m) => m.id !== "manager" && m.enabled);
  const savedManager = managers?.find((m) => m.id === draft.defaultManagerId) ?? null;
  const savedMissingManager = Boolean(
    draft.defaultManagerId && draft.defaultManagerId !== "manager"
    && !enabledBots.some((m) => m.id === draft.defaultManagerId),
  );
  const savedUnavailableNotice = managers !== null && savedMissingManager;

  useEffect(() => {
    if (confirmDelete && !busy) cancelDeleteRef.current?.focus();
  }, [confirmDelete, busy]);

  const set = <K extends keyof Draft>(key: K) => (value: Draft[K]) => {
    setDraft((d) => ({ ...d, [key]: value }));
    setSaved(false);
  };
  const changes = changesOf(draft, project);
  const dirty = Object.keys(changes).length > 0;
  const tooLong = backgroundTooLong(draft.background);

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!draft.name.trim()) return setError(tx("项目名称不能为空。", "A project name is required."));
    if (!dirty || tooLong) return;
    setBusy(true);
    setError("");
    try {
      setDraft(draftOf(await updateProject(project.project_id, changes)));
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const previewDelete = async () => {
    setBusy(true);
    setDeleting(true);
    setDeleteError("");
    try {
      setConfirmDelete(await previewProjectDelete(project.project_id));
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      setDeleting(false);
    }
  };

  const remove = async () => {
    if (!confirmDelete) return;
    setBusy(true);
    setDeleting(true);
    setDeleteError("");
    try {
      const pending = await deleteProject(project.project_id, "confirmation_id" in confirmDelete ? confirmDelete : undefined);
      if (pending) setConfirmDelete(pending);
      else onDeleted();
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : String(err));
      setConfirmDelete(null);
    } finally {
      setBusy(false);
      setDeleting(false);
    }
  };

  return (
    <div className="space-y-4">
      <form onSubmit={save} className="space-y-4 rounded-lg border border-border bg-card px-5 py-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <label htmlFor={`${id}-name`} className="text-xs font-medium text-muted-foreground">
              {tx("项目名称 *", "Name *")}
            </label>
            <Input id={`${id}-name`} value={draft.name} maxLength={80} onChange={(e) => set("name")(e.target.value)} />
          </div>
          <div className="space-y-1">
            <label htmlFor={`${id}-dir`} className="text-xs font-medium text-muted-foreground">
              {tx("默认工作目录", "Default directory")}
            </label>
            <Input
              id={`${id}-dir`}
              value={draft.workDir}
              onChange={(e) => set("workDir")(e.target.value)}
              placeholder={tx("未设置默认目录", "No default directory")}
              className="font-mono"
            />
            <p className="text-xs text-muted-foreground">
              {tx(
                "仅修改记录的路径，不会移动文件；如需迁移文件，请使用下方的「迁移目录」。",
                "Changes the stored path only; files stay where they are. To move the files, use Move directory below.",
              )}
            </p>
          </div>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-desc`} className="text-xs font-medium text-muted-foreground">
            {tx("项目描述", "Description")}
          </label>
          <textarea
            id={`${id}-desc`}
            value={draft.description}
            onChange={(e) => set("description")(e.target.value)}
            rows={2}
            className="w-full resize-none rounded-md border border-input bg-transparent px-3 py-2 text-sm text-foreground shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
        </div>
        <ProjectBackgroundField id={`${id}-background`} value={draft.background} onChange={set("background")} />
        <div className="space-y-1">
          <label htmlFor={`${id}-knowledge-dir`} className="text-xs font-medium text-muted-foreground">
            {tx("知识目录", "Knowledge directory")}
          </label>
          <Input id={`${id}-knowledge-dir`} value={draft.knowledgeDir} onChange={(e) => set("knowledgeDir")(e.target.value)} placeholder="projects/example" className="font-mono" />
          <p className="text-xs text-muted-foreground">
            {tx(
              "相对于知识库的目录。留空保持当前行为；保存不会迁移现有文档。",
              "Directory relative to the knowledge vault. Leave empty to keep current behavior; saving does not move existing documents.",
            )}
          </p>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-default-manager`} className="text-xs font-medium text-muted-foreground">
            {tx("默认派发 Bot", "Default dispatch Bot")}
          </label>
          <select
            id={`${id}-default-manager`}
            value={draft.defaultManagerId}
            onChange={(e) => set("defaultManagerId")(e.target.value)}
            aria-describedby={`${id}-default-manager-hint`}
            className={SELECT}
          >
            <option value="">{tx("默认（秘书）", "Default (Secretary)")}</option>
            {enabledBots.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name} ({m.id})
              </option>
            ))}
            {savedMissingManager && (
              <option value={draft.defaultManagerId}>
                {savedManager && !savedManager.enabled
                  ? `${savedManager.name} (${savedManager.id})${tx("（已停用）", " (disabled)")}`
                  : managers !== null
                    ? `${project.default_manager_name || draft.defaultManagerId}${tx("（不可用）", " (unavailable)")}`
                    : project.default_manager_name || draft.defaultManagerId}
              </option>
            )}
          </select>
          {savedUnavailableNotice && (
            <p role="status" className="text-xs text-warning">
              {savedManager && !savedManager.enabled
                ? tx(
                    "当前配置的 Bot 已停用，新建任务将回退到默认秘书，请重新启用或改选其他 Bot。",
                    "The configured Bot is disabled; new tasks will fall back to the default Secretary until it is re-enabled or changed.",
                  )
                : tx(
                    "当前配置的 Bot 已不可用或已删除，新建任务将回退到默认秘书，请改选其他 Bot 或恢复默认。",
                    "The configured Bot is unavailable or deleted; new tasks will fall back to the default Secretary until changed.",
                  )}
            </p>
          )}
          <p id={`${id}-default-manager-hint`} className="text-xs text-muted-foreground">
            {tx(
              "未显式指定目标 Bot 时，该项目的新建任务（如 loopercli task-create）和新建定时任务将默认派发给此 Bot。",
              "New tasks (e.g. loopercli task-create) and new schedules in this project default to this Bot when no target Bot is explicitly specified.",
            )}
          </p>
        </div>
        <ProjectExecutionFields idPrefix={id} draft={draft.execution} onChange={set("execution")} />
        <ProjectAcceptanceChecks key={project.project_id} project={project} />
        <ProjectSandboxExemption key={`${project.project_id}-sandbox`} project={project} />
        <ProjectMemoryCloseout key={`${project.project_id}-memory`} project={project} />
        {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
        <div className="flex flex-wrap items-center justify-end gap-2">
          {saved && !dirty && (
            <span role="status" className="mr-auto flex items-center gap-1 text-xs text-success">
              <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
              {tx("已保存，将在下次运行时生效", "Saved; it applies to the next run")}
            </span>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!dirty || busy}
            onClick={() => {
              setDraft(draftOf(project));
              setError("");
            }}
          >
            {tx("放弃更改", "Discard changes")}
          </Button>
          <Button type="submit" size="sm" disabled={!dirty || busy || tooLong}>
            {busy && !deleting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
            {tx("保存", "Save")}
          </Button>
        </div>
      </form>

      <SkillProposalsSetting key={project.project_id} projectId={project.project_id} initial={project.skill_proposals} />

      <ProjectDirectoryMove project={project} projectsRoot={projectsRoot} disabled={busy || dirty} unsaved={dirty} onBusy={setBusy}
        onMoved={(moved) => { setDraft(draftOf(moved)); setSaved(false); }} />

      <section aria-labelledby={`${id}-delete`} className="rounded-lg border border-border bg-card px-5 py-4">
        <h2 id={`${id}-delete`} className="text-sm font-semibold">{tx("删除项目", "Delete project")}</h2>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <p className="mr-auto text-xs text-muted-foreground">
            {isZh ? (
              <>
                将删除该项目及其知识库与技能
                {project.task_count > 0 && <>、包含的 {project.task_count} 个任务（{project.active_count > 0 && <>其中 {project.active_count} 个运行中的任务会先停止；</>}结果分支会保留）</>}
                {project.schedule_count > 0 && <>以及 {project.schedule_count} 个定时任务及其运行记录</>}。
              </>
            ) : (
              <>
                Removes the project with its knowledge and skills
                {project.task_count > 0 && <>, its {project.task_count} tasks ({project.active_count > 0 && <>the {project.active_count} running ones are stopped first; </>}result branches stay)</>}
                {project.schedule_count > 0 && <>, and its {project.schedule_count} schedules with their run history</>}.
              </>
            )}
          </p>
          {confirmDelete ? (
            <>
              <p className="w-full whitespace-pre-wrap break-words text-xs text-muted-foreground">
                {confirmDelete.impact}
              </p>
              <Button type="button" variant="destructive" size="sm" onClick={remove} disabled={busy}>
                {deleting && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                {deleting ? tx("正在停止并删除…", "Stopping and deleting…") : tx("确认删除", "Delete")}
              </Button>
              <Button ref={cancelDeleteRef} type="button" variant="ghost" size="sm" onClick={() => setConfirmDelete(null)} disabled={busy}>
                {tx("取消", "Cancel")}
              </Button>
            </>
          ) : (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={previewDelete}
              disabled={busy}
              className="text-destructive hover:bg-destructive/10 hover:text-destructive"
            >
              {deleting ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <Trash2 className="h-3.5 w-3.5" />}
              {deleting ? tx("正在检查影响…", "Checking impact…") : tx("删除项目", "Delete project")}
            </Button>
          )}
        </div>
        {deleteError && <p role="alert" className="mt-2 text-xs text-destructive">{deleteError}</p>}
      </section>
    </div>
  );
}
