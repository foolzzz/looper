import { useCallback, useEffect, useState } from "react";
import {
  Archive,
  BookOpen,
  Check,
  Cpu,
  Edit3,
  Globe,
  History,
  Loader2,
  MessageSquare,
  Plus,
  RotateCcw,
  Save,
  ShieldCheck,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  approveSpecialistMemoryDraft,
  archiveSpecialist,
  createSpecialist,
  emptyMemorySections,
  getSpecialist,
  listSpecialists,
  rollbackSpecialistMemory,
  SPECIALIST_MEMORY_SECTION_LIMITS,
  SPECIALIST_MEMORY_TOTAL_LIMIT,
  updateSpecialist,
  updateSpecialistMemory,
  type SpecialistDetailResult,
  type SpecialistMemoryDistillMode,
  type SpecialistMemoryRevision,
  type SpecialistMemorySectionKey,
  type SpecialistMemorySections,
  type SpecialistRoleKind,
  type SpecialistScope,
  type SpecialistWorktreeMode,
  type WorkerSpecialist,
} from "@/lib/specialists-api";
import { useLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { workSpecialistSub } from "@/lib/work";
import { cn } from "@/lib/utils";

const FOCUS = "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

const MEMORY_SECTION_META: {
  key: SpecialistMemorySectionKey;
  zh: string;
  en: string;
  placeholderZh: string;
  placeholderEn: string;
}[] = [
  {
    key: "architecture_map",
    zh: "架构地图 (architecture_map)",
    en: "Architecture Map (architecture_map)",
    placeholderZh: "核心模块路径、数据流向、接口边界…",
    placeholderEn: "Key modules, data flow, and interface boundaries…",
  },
  {
    key: "build_test_commands",
    zh: "构建与测试命令 (build_test_commands)",
    en: "Build & Test Commands (build_test_commands)",
    placeholderZh: "常用构建、单测、lint 与本地验证命令…",
    placeholderEn: "Build, test, lint, and smoke verification commands…",
  },
  {
    key: "known_pitfalls",
    zh: "已知坑点 (known_pitfalls)",
    en: "Known Pitfalls (known_pitfalls)",
    placeholderZh: "常见陷阱、并发约束、历史回归点…",
    placeholderEn: "Common pitfalls, concurrency constraints, regression traps…",
  },
  {
    key: "recent_decisions",
    zh: "近期决策 (recent_decisions)",
    en: "Recent Decisions (recent_decisions)",
    placeholderZh: "已锁定的架构约定与近期重要改动理由…",
    placeholderEn: "Recent design conventions and architectural decisions…",
  },
];

interface SpecialistFormState {
  scope: SpecialistScope;
  slug: string;
  display_name: string;
  role_kind: SpecialistRoleKind;
  role_key: string;
  charter: string;
  owned_paths: string;
  worktree_mode: SpecialistWorktreeMode;
  max_concurrency: number;
  direct_chat_enabled: boolean;
  memory_distill_mode: SpecialistMemoryDistillMode;
}

function emptyForm(defaultScope: SpecialistScope): SpecialistFormState {
  return {
    scope: defaultScope,
    slug: "",
    display_name: "",
    role_kind: "work",
    role_key: "worker",
    charter: "",
    owned_paths: "",
    worktree_mode: "worktree",
    max_concurrency: 2,
    direct_chat_enabled: true,
    memory_distill_mode: "auto",
  };
}

function formFromSpecialist(spec: WorkerSpecialist): SpecialistFormState {
  return {
    scope: spec.scope,
    slug: spec.slug,
    display_name: spec.display_name,
    role_kind: spec.role_kind,
    role_key: spec.role_key,
    charter: spec.charter,
    owned_paths: spec.owned_paths.join("\n"),
    worktree_mode: spec.worktree_mode,
    max_concurrency: spec.max_concurrency,
    direct_chat_enabled: spec.direct_chat_enabled,
    memory_distill_mode: spec.memory_distill_mode,
  };
}

function totalMemoryChars(sections: SpecialistMemorySections): number {
  return (
    sections.architecture_map.length
    + sections.build_test_commands.length
    + sections.known_pitfalls.length
    + sections.recent_decisions.length
  );
}

export interface ProjectSpecialistsPanelProps {
  projectId: string;
  onOpenDirectChat?: (specialist: WorkerSpecialist) => void;
}

/**
 * Project Specialists & 4-Section Bounded Module Memory management panel.
 * Lists Global & Project specialists, supports CRUD modal, 4-section memory editing,
 * draft approval (CAS-checked), and revision rollback.
 */
export function ProjectSpecialistsPanel({ projectId, onOpenDirectChat }: ProjectSpecialistsPanelProps) {
  const { tx } = useLocale();
  const [specialists, setSpecialists] = useState<WorkerSpecialist[]>([]);
  const [loading, setLoading] = useState(true);
  const [unsupported, setUnsupported] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<SpecialistDetailResult | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [memoryDraft, setMemoryDraft] = useState<SpecialistMemorySections>(emptyMemorySections);
  const [savingMemory, setSavingMemory] = useState(false);
  const [busyRevisionId, setBusyRevisionId] = useState<number | null>(null);

  const [modalMode, setModalMode] = useState<"create" | "edit" | null>(null);
  const [editingSpec, setEditingSpec] = useState<WorkerSpecialist | null>(null);
  const [form, setForm] = useState<SpecialistFormState>(() => emptyForm("project"));
  const [savingSpec, setSavingSpec] = useState(false);
  const [modalError, setModalError] = useState("");
  const [confirmArchiveId, setConfirmArchiveId] = useState<string | null>(null);

  useEffect(() => {
    if (!modalMode) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape" && !savingSpec) {
        event.preventDefault();
        event.stopPropagation();
        setModalMode(null);
        setModalError("");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalMode, savingSpec]);

  const loadList = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      const res = await listSpecialists(
        { scope: "all", project_id: projectId, status: "active" },
        signal,
      );
      if (signal?.aborted) return;
      if (res.unsupported) {
        setUnsupported(true);
        setSpecialists([]);
      } else {
        setUnsupported(false);
        setSpecialists(res.specialists);
        setSelectedId((prev) =>
          prev && res.specialists.some((s) => s.id === prev)
            ? prev
            : (res.specialists[0]?.id ?? null),
        );
      }
    } catch (err) {
      if (!signal?.aborted) setError(errorText(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    const ctrl = new AbortController();
    void loadList(ctrl.signal);
    return () => ctrl.abort();
  }, [loadList]);

  const loadDetail = useCallback(async (id: string, signal?: AbortSignal) => {
    setDetailLoading(true);
    try {
      const res = await getSpecialist(id, signal);
      if (signal?.aborted) return;
      setDetail(res);
      setMemoryDraft(res?.memory?.sections ? { ...res.memory.sections } : emptyMemorySections());
    } catch (err) {
      if (!signal?.aborted) setError(errorText(err));
    } finally {
      if (!signal?.aborted) setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      setMemoryDraft(emptyMemorySections());
      return;
    }
    const ctrl = new AbortController();
    void loadDetail(selectedId, ctrl.signal);
    return () => ctrl.abort();
  }, [selectedId, loadDetail]);

  const openCreateModal = () => {
    setEditingSpec(null);
    setForm(emptyForm("project"));
    setModalMode("create");
    setModalError("");
  };

  const openEditModal = (spec: WorkerSpecialist) => {
    setEditingSpec(spec);
    setForm(formFromSpecialist(spec));
    setModalMode("edit");
    setModalError("");
  };

  const handleSaveSpecialist = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingSpec) return;
    setSavingSpec(true);
    setModalError("");
    setNotice("");
    const ownedPaths = form.owned_paths
      .split(/[\n,]/)
      .map((line) => line.trim())
      .filter(Boolean);
    try {
      if (modalMode === "create") {
        const created = await createSpecialist({
          scope: form.scope,
          ...(form.scope === "project" ? { project_id: projectId } : {}),
          slug: form.slug.trim().toLowerCase(),
          display_name: form.display_name.trim(),
          role_kind: form.role_kind,
          role_key: form.role_key.trim() || "worker",
          charter: form.charter.trim(),
          owned_paths: ownedPaths,
          worktree_mode: form.worktree_mode,
          max_concurrency: form.max_concurrency,
          direct_chat_enabled: form.direct_chat_enabled,
          memory_distill_mode: form.memory_distill_mode,
        });
        setModalMode(null);
        setModalError("");
        setNotice(tx(`已创建常驻专岗 ${created.display_name}。`, `Created specialist ${created.display_name}.`));
        await loadList();
        setSelectedId(created.id);
      } else if (modalMode === "edit" && editingSpec) {
        const updated = await updateSpecialist({
          specialist_id: editingSpec.id,
          display_name: form.display_name.trim(),
          role_kind: form.role_kind,
          role_key: form.role_key.trim() || "worker",
          charter: form.charter.trim(),
          owned_paths: ownedPaths,
          worktree_mode: form.worktree_mode,
          max_concurrency: form.max_concurrency,
          direct_chat_enabled: form.direct_chat_enabled,
          memory_distill_mode: form.memory_distill_mode,
        });
        setModalMode(null);
        setModalError("");
        setNotice(tx(`已更新常驻专岗 ${updated.display_name}。`, `Updated specialist ${updated.display_name}.`));
        await loadList();
        if (selectedId === updated.id) await loadDetail(updated.id);
      }
    } catch (err) {
      setModalError(errorText(err));
    } finally {
      setSavingSpec(false);
    }
  };

  const handleArchive = async (spec: WorkerSpecialist) => {
    setError("");
    setNotice("");
    try {
      await archiveSpecialist(spec.id);
      setConfirmArchiveId(null);
      setNotice(tx(`已归档专岗 ${spec.display_name}。`, `Archived specialist ${spec.display_name}.`));
      await loadList();
    } catch (err) {
      setError(errorText(err));
    }
  };

  const totalChars = totalMemoryChars(memoryDraft);
  const memoryOverLimit =
    totalChars > SPECIALIST_MEMORY_TOTAL_LIMIT
    || MEMORY_SECTION_META.some(
      ({ key }) => memoryDraft[key].length > SPECIALIST_MEMORY_SECTION_LIMITS[key],
    );

  const handleSaveMemory = async () => {
    if (!detail || savingMemory || memoryOverLimit) return;
    setSavingMemory(true);
    setError("");
    setNotice("");
    try {
      const updated = await updateSpecialistMemory({
        specialist_id: detail.specialist.id,
        sections: memoryDraft,
      });
      setNotice(
        tx(
          `模块记忆已更新至 v${updated.version}。`,
          `Module memory updated to v${updated.version}.`,
        ),
      );
      await loadDetail(detail.specialist.id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSavingMemory(false);
    }
  };

  const handleApproveDraft = async (rev: SpecialistMemoryRevision) => {
    if (!detail || busyRevisionId !== null) return;
    setBusyRevisionId(rev.id);
    setError("");
    setNotice("");
    try {
      const updated = await approveSpecialistMemoryDraft({
        specialist_id: detail.specialist.id,
        version: rev.version,
      });
      setNotice(
        tx(
          `已批准草稿并发布为 v${updated.version}。`,
          `Draft approved and applied as v${updated.version}.`,
        ),
      );
      await loadDetail(detail.specialist.id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyRevisionId(null);
    }
  };

  const handleRollback = async (rev: SpecialistMemoryRevision) => {
    if (!detail || busyRevisionId !== null) return;
    setBusyRevisionId(rev.id);
    setError("");
    setNotice("");
    try {
      const updated = await rollbackSpecialistMemory({
        specialist_id: detail.specialist.id,
        target_version: rev.version,
      });
      setNotice(
        tx(
          `已回滚至 v${rev.version}（当前生效 v${updated.version}）。`,
          `Rolled back to v${rev.version} (active v${updated.version}).`,
        ),
      );
      await loadDetail(detail.specialist.id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyRevisionId(null);
    }
  };

  const openChat = (spec: WorkerSpecialist) => {
    if (onOpenDirectChat) {
      onOpenDirectChat(spec);
      return;
    }
    window.location.hash = `work/${workSpecialistSub(spec.id, spec.project_id ?? projectId)}`;
  };

  const draftRevisions = (detail?.revisions ?? []).filter((r) => r.state === "draft");
  const historyRevisions = (detail?.revisions ?? []).filter((r) => r.state !== "draft");

  return (
    <div data-project-specialists-panel="" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-foreground">
            {tx("常驻专岗与模块记忆", "Resident Specialists & Module Memory")}
          </h2>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {tx(
              "维护本项目与全局常驻专岗的职责边界、4 段有界模块记忆（≤ 8,000 字符）及版本修订。",
              "Manage project & global resident specialists, 4-section bounded module memory (≤ 8,000 chars), and revisions.",
            )}
          </p>
        </div>
        {!unsupported && (
          <Button
            type="button"
            size="sm"
            data-create-specialist-btn=""
            onClick={openCreateModal}
            className="gap-1.5 pointer-coarse:min-h-11"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{tx("新建常驻专岗", "New specialist")}</span>
          </Button>
        )}
      </div>

      {error && (
        <div role="alert" className="flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          <span>{error}</span>
          <button
            type="button"
            onClick={() => setError("")}
            aria-label={tx("关闭错误", "Dismiss error")}
            className={cn("flex h-6 w-6 items-center justify-center rounded hover:bg-destructive/15 pointer-coarse:h-11 pointer-coarse:w-11", FOCUS)}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {notice && (
        <div role="status" className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/10 px-3 py-2 text-xs text-foreground">
          <span>{notice}</span>
          <button
            type="button"
            onClick={() => setNotice("")}
            aria-label={tx("关闭提示", "Dismiss notice")}
            className={cn("flex h-6 w-6 items-center justify-center rounded hover:bg-accent pointer-coarse:h-11 pointer-coarse:w-11", FOCUS)}
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {loading ? (
        <div className="flex items-center gap-2 py-6 text-xs text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          <span>{tx("正在加载常驻专岗…", "Loading specialists…")}</span>
        </div>
      ) : unsupported ? (
        <div
          data-specialists-unsupported=""
          className="rounded-lg border border-dashed border-border px-4 py-8 text-center text-xs text-muted-foreground"
        >
          {tx(
            "当前服务端尚未启用常驻专岗 API（/api/v1/specialists/*）。升级后端后即可在此管理项目与全局专岗及模块记忆。",
            "Resident Specialists API (/api/v1/specialists/*) is not enabled on this server yet.",
          )}
        </div>
      ) : specialists.length === 0 ? (
        <div
          data-specialists-empty=""
          className="rounded-lg border border-dashed border-border px-4 py-8 text-center text-xs text-muted-foreground"
        >
          <p>{tx("暂无常驻专岗。你可以新建专岗，或在任务执行中将优秀临时席位一键沉淀为专岗。", "No resident specialists yet. Create one here or promote an active task seat.")}</p>
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          {/* Left roster */}
          <div className="space-y-2 lg:col-span-4">
            {specialists.map((spec) => {
              const selected = spec.id === selectedId;
              return (
                <div
                  key={spec.id}
                  data-specialist-card={spec.slug}
                  className={cn(
                    "rounded-lg border p-3 transition-colors",
                    selected
                      ? "border-primary/50 bg-primary/5"
                      : "border-border bg-card hover:bg-accent/40",
                  )}
                >
                  <button
                    type="button"
                    onClick={() => setSelectedId(spec.id)}
                    className={cn("w-full text-left", FOCUS)}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground">
                        {spec.role_kind === "review" ? (
                          <ShieldCheck className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                        ) : (
                          <Cpu className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                        )}
                        <span>{spec.display_name}</span>
                      </span>
                      <Badge variant={spec.scope === "global" ? "secondary" : "outline"} className="text-[10px]">
                        {spec.scope === "global" ? (
                          <span className="inline-flex items-center gap-0.5">
                            <Globe className="h-2.5 w-2.5" aria-hidden="true" />
                            {tx("全局", "Global")}
                          </span>
                        ) : (
                          tx("项目", "Project")
                        )}
                      </Badge>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-1.5 font-mono text-[11px] text-muted-foreground">
                      <span>@{spec.slug}</span>
                      {spec.memory_version != null && (
                        <span>· v{spec.memory_version}</span>
                      )}
                      {(spec.pending_draft_count ?? 0) > 0 && (
                        <Badge variant="warning" className="h-4 px-1 text-[10px]">
                          {tx(`${spec.pending_draft_count} 草稿`, `${spec.pending_draft_count} draft`)}
                        </Badge>
                      )}
                    </div>
                  </button>
                  <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2">
                    {spec.direct_chat_enabled && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => openChat(spec)}
                        className="h-7 gap-1 px-2 text-[11px] pointer-coarse:min-h-11"
                      >
                        <MessageSquare className="h-3 w-3" aria-hidden="true" />
                        <span>{tx("直聊", "Chat")}</span>
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => openEditModal(spec)}
                      className="h-7 gap-1 px-2 text-[11px] pointer-coarse:min-h-11"
                    >
                      <Edit3 className="h-3 w-3" aria-hidden="true" />
                      <span>{tx("编辑", "Edit")}</span>
                    </Button>
                    {confirmArchiveId === spec.id ? (
                      <div className="ml-auto inline-flex items-center gap-1">
                        <Button
                          type="button"
                          variant="destructive"
                          size="sm"
                          onClick={() => void handleArchive(spec)}
                          className="h-7 px-2 text-[11px]"
                        >
                          {tx("确认归档", "Confirm")}
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          onClick={() => setConfirmArchiveId(null)}
                          className="h-7 px-1.5 text-[11px]"
                        >
                          {tx("取消", "Cancel")}
                        </Button>
                      </div>
                    ) : (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setConfirmArchiveId(spec.id)}
                        className="ml-auto h-7 gap-1 px-2 text-[11px] text-muted-foreground hover:text-destructive pointer-coarse:min-h-11"
                      >
                        <Archive className="h-3 w-3" aria-hidden="true" />
                        <span>{tx("归档", "Archive")}</span>
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          {/* Right detail & 4-section Bounded Module Memory */}
          <div className="space-y-4 lg:col-span-8">
            {detailLoading && !detail ? (
              <div className="flex items-center gap-2 rounded-lg border border-border bg-card p-5 text-xs text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                <span>{tx("加载专岗记忆中…", "Loading specialist memory…")}</span>
              </div>
            ) : detail ? (
              <>
                <section
                  data-specialist-memory-editor=""
                  className="space-y-3 rounded-lg border border-border bg-card p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 pb-3">
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <BookOpen className="h-4 w-4 text-primary" aria-hidden="true" />
                        <h3 className="text-sm font-semibold">
                          {detail.specialist.display_name} · {tx("模块记忆", "Module Memory")}
                        </h3>
                        <Badge variant="outline" data-memory-version-badge="" className="font-mono text-[11px]">
                          {tx(`当前记忆版本 v${detail.memory?.version ?? 1}`, `Active memory v${detail.memory?.version ?? 1}`)}
                        </Badge>
                      </div>
                      <p className="mt-0.5 text-[11px] text-muted-foreground">
                        {tx(
                          `蒸馏策略：${
                            detail.specialist.memory_distill_mode === "auto"
                              ? "自动应用"
                              : detail.specialist.memory_distill_mode === "draft"
                                ? "草稿审批"
                                : "关闭"
                          } · 更新来源：${
                            detail.memory?.updated_by === "operator"
                              ? "人工编辑"
                              : detail.memory?.updated_by === "distiller"
                                ? "自动蒸馏"
                                : "系统初始化"
                          }`,
                          `Distill mode: ${
                            detail.specialist.memory_distill_mode === "auto"
                              ? "Auto apply"
                              : detail.specialist.memory_distill_mode === "draft"
                                ? "Draft approval"
                                : "Off"
                          } · Updated by: ${
                            detail.memory?.updated_by === "operator"
                              ? "Operator"
                              : detail.memory?.updated_by === "distiller"
                                ? "Distiller"
                                : "System"
                          }`,
                        )}
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <span
                        className={cn(
                          "font-mono text-xs tabular-nums",
                          totalChars > SPECIALIST_MEMORY_TOTAL_LIMIT ? "text-destructive" : "text-muted-foreground",
                        )}
                      >
                        {totalChars.toLocaleString()} / {SPECIALIST_MEMORY_TOTAL_LIMIT.toLocaleString()}
                      </span>
                      <Button
                        type="button"
                        size="sm"
                        data-save-memory-btn=""
                        disabled={savingMemory || memoryOverLimit}
                        onClick={() => void handleSaveMemory()}
                        className="gap-1.5 pointer-coarse:min-h-11"
                      >
                        {savingMemory ? (
                          <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />
                        ) : (
                          <Save className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>{tx("保存记忆", "Save memory")}</span>
                      </Button>
                    </div>
                  </div>

                  <div className="grid grid-cols-1 gap-3">
                    {MEMORY_SECTION_META.map((sec) => {
                      const val = memoryDraft[sec.key];
                      const limit = SPECIALIST_MEMORY_SECTION_LIMITS[sec.key];
                      const over = val.length > limit;
                      return (
                        <label key={sec.key} className="block space-y-1">
                          <div className="flex items-center justify-between gap-2 text-xs">
                            <span className="font-medium text-foreground">{tx(sec.zh, sec.en)}</span>
                            <span
                              className={cn(
                                "font-mono text-[11px] tabular-nums",
                                over ? "text-destructive" : "text-muted-foreground",
                              )}
                            >
                              {val.length} / {limit}
                            </span>
                          </div>
                          <textarea
                            data-memory-section={sec.key}
                            rows={3}
                            value={val}
                            onChange={(e) =>
                              setMemoryDraft((prev) => ({ ...prev, [sec.key]: e.target.value }))
                            }
                            placeholder={tx(sec.placeholderZh, sec.placeholderEn)}
                            className={cn(
                              "w-full rounded-md border bg-background px-3 py-2 font-mono text-xs text-foreground pointer-coarse:text-base",
                              over ? "border-destructive" : "border-input",
                              FOCUS,
                            )}
                          />
                        </label>
                      );
                    })}
                  </div>
                </section>

                {/* Pending Draft Revisions */}
                {draftRevisions.length > 0 && (
                  <section
                    data-specialist-memory-drafts=""
                    className="space-y-2 rounded-lg border border-warning/40 bg-warning/5 p-4"
                  >
                    <h3 className="text-xs font-semibold text-warning">
                      {tx(`待审批蒸馏草稿 (${draftRevisions.length})`, `Pending memory drafts (${draftRevisions.length})`)}
                    </h3>
                    <ul className="space-y-2">
                      {draftRevisions.map((rev) => (
                        <li
                          key={rev.id}
                          data-memory-draft={rev.id}
                          className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-warning/30 bg-card p-3 text-xs"
                        >
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
                              <Badge variant="warning">{tx(`草稿 v${rev.version}`, `Draft v${rev.version}`)}</Badge>
                              <span className="text-muted-foreground">{tx(`基于 v${rev.base_version}`, `Base v${rev.base_version}`)}</span>
                              {rev.source_task_id && (
                                <span className="text-muted-foreground">{tx(`来源任务 ${rev.source_task_id}`, `Task ${rev.source_task_id}`)}</span>
                              )}
                            </div>
                            {rev.diff_summary && (
                              <p className="text-foreground/90 [overflow-wrap:anywhere]">{rev.diff_summary}</p>
                            )}
                          </div>
                          <Button
                            type="button"
                            size="sm"
                            data-approve-draft-btn={rev.id}
                            disabled={busyRevisionId !== null}
                            onClick={() => void handleApproveDraft(rev)}
                            className="h-7 gap-1 px-2.5 text-xs pointer-coarse:min-h-11"
                          >
                            {busyRevisionId === rev.id ? (
                              <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                            ) : (
                              <Check className="h-3 w-3" aria-hidden="true" />
                            )}
                            <span>{tx("批准应用", "Approve draft")}</span>
                          </Button>
                        </li>
                      ))}
                    </ul>
                  </section>
                )}

                {/* Applied / Historical Revisions with Rollback */}
                {historyRevisions.length > 0 && (
                  <section
                    data-specialist-memory-revisions=""
                    className="space-y-2 rounded-lg border border-border bg-card p-4"
                  >
                    <div className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                      <History className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
                      <span>{tx("记忆修订历史", "Memory revision history")}</span>
                    </div>
                    <ul className="space-y-1.5">
                      {historyRevisions.map((rev) => {
                        const isCurrent = detail.memory?.version === rev.version && rev.state === "applied";
                        return (
                          <li
                            key={rev.id}
                            data-memory-revision={rev.version}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-muted/20 px-3 py-2 text-xs"
                          >
                            <div className="min-w-0 flex-1 space-y-0.5">
                              <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
                                <span className="font-semibold text-foreground">v{rev.version}</span>
                                <Badge variant={isCurrent ? "success" : "outline"} className="h-4 px-1.5 text-[10px]">
                                  {isCurrent
                                    ? tx("当前生效", "Active")
                                    : rev.state === "applied"
                                      ? tx("已应用", "Applied")
                                      : rev.state === "superseded"
                                        ? tx("已替代", "Superseded")
                                        : rev.state === "rejected"
                                          ? tx("已拒绝", "Rejected")
                                          : tx("草稿", "Draft")}
                                </Badge>
                                {rev.diff_summary && (
                                  <span className="truncate font-sans text-muted-foreground">{rev.diff_summary}</span>
                                )}
                              </div>
                            </div>
                            {!isCurrent && (
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                data-rollback-version-btn={rev.version}
                                disabled={busyRevisionId !== null}
                                onClick={() => void handleRollback(rev)}
                                className="h-7 gap-1 px-2 text-[11px] pointer-coarse:min-h-11"
                              >
                                {busyRevisionId === rev.id ? (
                                  <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />
                                ) : (
                                  <RotateCcw className="h-3 w-3" aria-hidden="true" />
                                )}
                                <span>{tx("回滚", "Rollback")}</span>
                              </Button>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  </section>
                )}
              </>
            ) : null}
          </div>
        </div>
      )}

      {/* Create / Edit Modal */}
      {modalMode && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[1px]"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !savingSpec) setModalMode(null);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="specialist-crud-title"
            data-specialist-crud-modal=""
            className="max-h-[90dvh] w-full max-w-lg overflow-y-auto rounded-xl border border-border bg-card text-foreground shadow-xl"
          >
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
              <h3 id="specialist-crud-title" className="text-sm font-semibold">
                {modalMode === "create"
                  ? tx("新建常驻专岗", "Create Resident Specialist")
                  : tx("编辑常驻专岗", "Edit Resident Specialist")}
              </h3>
              <button
                type="button"
                disabled={savingSpec}
                onClick={() => {
                  setModalMode(null);
                  setModalError("");
                }}
                aria-label={tx("关闭弹窗", "Close dialog")}
                className={cn(
                  "flex h-7 w-7 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground pointer-coarse:h-11 pointer-coarse:w-11",
                  FOCUS,
                )}
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </button>
            </div>
            <form onSubmit={(e) => void handleSaveSpecialist(e)} className="space-y-3 p-4 text-xs">
              {modalError && (
                <div
                  role="alert"
                  data-specialist-modal-error=""
                  className="flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
                >
                  <span className="[overflow-wrap:anywhere]">{modalError}</span>
                  <button
                    type="button"
                    onClick={() => setModalError("")}
                    aria-label={tx("关闭表单错误", "Dismiss form error")}
                    className={cn("flex h-6 w-6 shrink-0 items-center justify-center rounded hover:bg-destructive/15", FOCUS)}
                  >
                    <X className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              )}

              {modalMode === "create" && (
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <label className="space-y-1">
                    <span className="block font-medium">{tx("作用域", "Scope")}</span>
                    <select
                      value={form.scope}
                      onChange={(e) => setForm((f) => ({ ...f, scope: e.target.value as SpecialistScope }))}
                      className={cn("h-9 w-full rounded-md border border-input bg-background px-2 text-xs pointer-coarse:h-11 pointer-coarse:text-base", FOCUS)}
                    >
                      <option value="project">{tx("本项目专岗", "Project specialist")}</option>
                      <option value="global">{tx("全局通用专岗", "Global specialist")}</option>
                    </select>
                  </label>
                  <label className="space-y-1">
                    <span className="block font-medium">{tx("标识 Slug", "Slug")}</span>
                    <Input
                      required
                      value={form.slug}
                      onChange={(e) => setForm((f) => ({ ...f, slug: e.target.value }))}
                      placeholder="backend-api"
                      className="font-mono text-xs pointer-coarse:text-base"
                    />
                  </label>
                </div>
              )}

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="block font-medium">{tx("显示名称", "Display name")}</span>
                  <Input
                    required
                    value={form.display_name}
                    onChange={(e) => setForm((f) => ({ ...f, display_name: e.target.value }))}
                    placeholder={tx("后端架构专岗", "Backend Specialist")}
                    className="text-xs pointer-coarse:text-base"
                  />
                </label>
                <label className="space-y-1">
                  <span className="block font-medium">{tx("角色类型", "Role kind")}</span>
                  <select
                    value={form.role_kind}
                    onChange={(e) => setForm((f) => ({ ...f, role_kind: e.target.value as SpecialistRoleKind }))}
                    className={cn("h-9 w-full rounded-md border border-input bg-background px-2 text-xs pointer-coarse:h-11 pointer-coarse:text-base", FOCUS)}
                  >
                    <option value="work">{tx("执行专岗", "Worker")}</option>
                    <option value="review">{tx("同行质询评审", "Peer Critic Reviewer")}</option>
                  </select>
                </label>
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <label className="space-y-1">
                  <span className="block font-medium">{tx("工作区隔离", "Worktree mode")}</span>
                  <select
                    value={form.worktree_mode}
                    onChange={(e) => setForm((f) => ({ ...f, worktree_mode: e.target.value as SpecialistWorktreeMode }))}
                    className={cn("h-9 w-full rounded-md border border-input bg-background px-2 text-xs pointer-coarse:h-11 pointer-coarse:text-base", FOCUS)}
                  >
                    <option value="worktree">{tx("独立工作区", "Isolated worktree")}</option>
                    <option value="shared">{tx("共享目录", "Shared directory")}</option>
                  </select>
                </label>
                <label className="space-y-1">
                  <span className="block font-medium">{tx("记忆蒸馏策略", "Memory distill")}</span>
                  <select
                    value={form.memory_distill_mode}
                    onChange={(e) =>
                      setForm((f) => ({ ...f, memory_distill_mode: e.target.value as SpecialistMemoryDistillMode }))
                    }
                    className={cn("h-9 w-full rounded-md border border-input bg-background px-2 text-xs pointer-coarse:h-11 pointer-coarse:text-base", FOCUS)}
                  >
                    <option value="auto">{tx("自动应用", "Auto")}</option>
                    <option value="draft">{tx("草稿审批", "Draft")}</option>
                    <option value="off">{tx("关闭", "Off")}</option>
                  </select>
                </label>
              </div>

              <label className="block space-y-1">
                <span className="block font-medium">{tx("负责路径（每行一个）", "Owned paths (one per line)")}</span>
                <textarea
                  rows={2}
                  value={form.owned_paths}
                  onChange={(e) => setForm((f) => ({ ...f, owned_paths: e.target.value }))}
                  placeholder={"web/src/\nlooper/agents/"}
                  spellCheck={false}
                  className={cn("w-full rounded-md border border-input bg-background px-2.5 py-1.5 font-mono text-xs pointer-coarse:text-base", FOCUS)}
                />
              </label>

              <label className="block space-y-1">
                <span className="block font-medium">{tx("职责契约", "Charter")}</span>
                <textarea
                  rows={3}
                  value={form.charter}
                  onChange={(e) => setForm((f) => ({ ...f, charter: e.target.value }))}
                  placeholder={tx("描述该常驻专岗的长期职责与红线…", "Describe long-lived responsibilities and guardrails…")}
                  className={cn("w-full rounded-md border border-input bg-background px-2.5 py-1.5 text-xs pointer-coarse:text-base", FOCUS)}
                />
              </label>

              <div className="flex justify-end gap-2 border-t border-border pt-3">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={savingSpec}
                  onClick={() => {
                    setModalMode(null);
                    setModalError("");
                  }}
                >
                  {tx("取消", "Cancel")}
                </Button>
                <Button type="submit" size="sm" disabled={savingSpec}>
                  {savingSpec && <Loader2 className="mr-1.5 h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden="true" />}
                  {tx("保存", "Save")}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
