import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Bookmark, Plus, Rocket, Sparkles, Trash2, Users, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  deleteQuickSquadPreset,
  fetchProfilesList,
  fetchQuickSquadPresets,
  launchQuickSquad,
  saveQuickSquadPreset,
  type AgentProfile,
  type Project,
  type QuickSquadMember,
  type QuickSquadPreset,
  type QuickSquadRoleKind,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

type ModalTab = "single" | "squad";

const MAX_MEMBERS = 6;
const INPUT_CLASS =
  "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground "
  + "placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring "
  + "disabled:cursor-not-allowed disabled:opacity-50 pointer-coarse:text-base";

interface EditableMember {
  localId: string;
  name: string;
  kind: QuickSquadRoleKind;
  profile_id: string;
  instructions: string;
}

let nextLocalId = 1;
function makeMember(partial?: Partial<QuickSquadMember>): EditableMember {
  const id = `member-${nextLocalId++}`;
  return {
    localId: id,
    name: partial?.name ?? "",
    kind: partial?.kind ?? "work",
    profile_id: partial?.profile_id ?? "",
    instructions: partial?.instructions ?? "",
  };
}

function profileOptionLabel(profile: AgentProfile): string {
  const model = profile.model?.name || profile.model_id || "";
  const runtime = profile.runtime_name || profile.runtime_type || "";
  const detail = [runtime, model].filter(Boolean).join(" / ");
  return detail ? `${profile.name} (${detail})` : profile.name;
}

function defaultSquadMembers(): EditableMember[] {
  return [
    makeMember({
      name: "frontend_dev",
      kind: "work",
      instructions: "负责前端页面、交互逻辑与自动化测试。",
    }),
    makeMember({
      name: "backend_dev",
      kind: "work",
      instructions: "负责后端接口、数据模型、权限校验与服务端单测。",
    }),
  ];
}

export function WorkQuickSquadModal({
  open,
  onClose,
  projects,
  preferredProjectId,
  onLaunched,
}: {
  open: boolean;
  onClose: () => void;
  projects: Pick<Project, "project_id" | "name">[];
  preferredProjectId: string | null;
  onLaunched: (taskId: string) => void;
}) {
  const titleId = useId();
  const [tab, setTab] = useState<ModalTab>("single");
  const [projectId, setProjectId] = useState("");
  const [profiles, setProfiles] = useState<AgentProfile[]>([]);
  const [presets, setPresets] = useState<QuickSquadPreset[]>([]);
  const [loadingMeta, setLoadingMeta] = useState(false);
  const [metaError, setMetaError] = useState("");

  // Tab 1: 3-field custom Agent (Name + Profile + Prompt)
  const [singleName, setSingleName] = useState("");
  const [singleKind, setSingleKind] = useState<QuickSquadRoleKind>("work");
  const [singleProfileId, setSingleProfileId] = useState("");
  const [singlePrompt, setSinglePrompt] = useState("");
  const [singleTitle, setSingleTitle] = useState("");

  // Tab 2: Quick Squad (1–6 members + presets)
  const [squadTitle, setSquadTitle] = useState("");
  const [squadGoal, setSquadGoal] = useState("");
  const [squadMembers, setSquadMembers] = useState<EditableMember[]>(() => defaultSquadMembers());
  const [savePresetName, setSavePresetName] = useState("");
  const [selectedPresetId, setSelectedPresetId] = useState<string | null>(null);

  const [submitting, setSubmitting] = useState(false);
  const [savingPreset, setSavingPreset] = useState(false);
  const [deletingPresetId, setDeletingPresetId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const firstInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    const defaultProj = preferredProjectId || projects[0]?.project_id || "";
    setProjectId((prev) => (prev && projects.some((p) => p.project_id === prev) ? prev : defaultProj));
    setError("");
    setNotice("");
    const focusTimer = window.setTimeout(() => firstInputRef.current?.focus(), 0);

    const ctrl = new AbortController();
    let alive = true;
    setLoadingMeta(true);
    setMetaError("");
    Promise.all([
      fetchProfilesList(ctrl.signal),
      fetchQuickSquadPresets(ctrl.signal),
    ])
      .then(([profileRes, presetRes]) => {
        if (!alive || ctrl.signal.aborted) return;
        setProfiles(profileRes.profiles ?? []);
        setPresets(presetRes.presets ?? []);
      })
      .catch((err: unknown) => {
        if (!alive || ctrl.signal.aborted) return;
        setMetaError(errorText(err));
      })
      .finally(() => {
        if (alive && !ctrl.signal.aborted) setLoadingMeta(false);
      });

    return () => {
      alive = false;
      ctrl.abort();
      window.clearTimeout(focusTimer);
    };
  }, [open, preferredProjectId, projects]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, onClose]);

  const activeProfiles = useMemo(
    () => profiles.filter((p) => !p.roles?.length || p.roles.includes("worker") || p.roles.includes("reviewer")),
    [profiles],
  );

  if (!open) return null;

  const applyPreset = (preset: QuickSquadPreset) => {
    setSelectedPresetId(preset.id);
    setSquadMembers(preset.members.map((m) => makeMember(m)));
    if (!squadTitle.trim()) setSquadTitle(preset.name);
    setError("");
    setNotice(`已套用模板「${preset.name}」`);
  };

  const updateMember = (localId: string, patch: Partial<EditableMember>) => {
    setSquadMembers((prev) => prev.map((m) => (m.localId === localId ? { ...m, ...patch } : m)));
  };

  const addMember = () => {
    if (squadMembers.length >= MAX_MEMBERS) return;
    setSquadMembers((prev) => [...prev, makeMember({ kind: "work" })]);
  };

  const removeMember = (localId: string) => {
    if (squadMembers.length <= 1) return;
    setSquadMembers((prev) => prev.filter((m) => m.localId !== localId));
  };

  const buildSquadPayloadMembers = (): QuickSquadMember[] =>
    squadMembers.map((m) => ({
      name: m.name.trim(),
      kind: m.kind,
      profile_id: m.profile_id || null,
      instructions: m.instructions.trim(),
    }));

  const handleSavePresetOnly = async () => {
    const presetName = savePresetName.trim();
    if (!presetName) {
      setError("请先填写预设名称再保存。");
      return;
    }
    const members = buildSquadPayloadMembers();
    if (members.some((m) => !m.name || !m.instructions)) {
      setError("请补全每位成员的名称与职责说明。");
      return;
    }
    setSavingPreset(true);
    setError("");
    setNotice("");
    try {
      const res = await saveQuickSquadPreset({
        name: presetName,
        description: squadTitle.trim() || `${members.length} 角色自定义小队`,
        members,
      });
      setPresets(res.presets);
      setSelectedPresetId(res.preset.id);
      setNotice(`已保存预设「${res.preset.name}」`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSavingPreset(false);
    }
  };

  const handleDeletePreset = async (preset: QuickSquadPreset) => {
    if (preset.builtin || deletingPresetId) return;
    setDeletingPresetId(preset.id);
    setError("");
    setNotice("");
    try {
      const res = await deleteQuickSquadPreset(preset.id);
      setPresets(res.presets);
      if (selectedPresetId === preset.id) setSelectedPresetId(null);
      setNotice(`已删除预设「${preset.name}」`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDeletingPresetId(null);
    }
  };

  const handleLaunch = async () => {
    if (submitting) return;
    if (!projectId) {
      setError("请先选择一个项目。");
      return;
    }
    setError("");
    setNotice("");

    if (tab === "single") {
      const name = singleName.trim();
      const instructions = singlePrompt.trim();
      if (!name || !instructions) {
        setError("请填写角色名称与职责指令（3 项即建）。");
        return;
      }
      const title = singleTitle.trim() || `${name} 专项任务`;
      setSubmitting(true);
      try {
        const result = await launchQuickSquad({
          project_id: projectId,
          title,
          goal: instructions,
          members: [{
            name,
            kind: singleKind,
            profile_id: singleProfileId || null,
            instructions,
          }],
        });
        onLaunched(result.task_id);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    const title = squadTitle.trim();
    const goal = squadGoal.trim();
    const members = buildSquadPayloadMembers();
    if (!title || !goal) {
      setError("请填写任务标题与整体目标。");
      return;
    }
    if (members.length < 1 || members.length > MAX_MEMBERS) {
      setError(`小队成员数需在 1–${MAX_MEMBERS} 人之间。`);
      return;
    }
    if (members.some((m) => !m.name || !m.instructions)) {
      setError("请补全每位成员的名称与职责说明。");
      return;
    }
    setSubmitting(true);
    try {
      const result = await launchQuickSquad({
        project_id: projectId,
        title,
        goal,
        members,
        ...(savePresetName.trim() ? { save_preset_name: savePresetName.trim() } : {}),
      });
      onLaunched(result.task_id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-background/75 p-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="flex max-h-[90dvh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border border-border bg-card text-card-foreground shadow-lg"
      >
        <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-5 py-3.5">
          <div className="flex min-w-0 items-center gap-2">
            <Users className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 id={titleId} className="truncate text-base font-semibold">
              快速组队与自定义 Agent
            </h2>
          </div>
          <button
            type="button"
            aria-label="关闭快速组队窗口"
            onClick={onClose}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/25 px-5 py-2.5">
          <div role="tablist" aria-label="快速启动模式" className="inline-flex rounded-lg border border-border/80 bg-background p-0.5">
            <button
              type="button"
              role="tab"
              aria-selected={tab === "single"}
              onClick={() => { setTab("single"); setError(""); }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors",
                tab === "single"
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
              新建自定义 Agent（3 项即建）
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "squad"}
              onClick={() => { setTab("squad"); setError(""); }}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-xs font-medium transition-colors",
                tab === "squad"
                  ? "bg-primary/15 text-primary"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Users className="h-3.5 w-3.5" aria-hidden="true" />
              快速组队（Quick Squad）
            </button>
          </div>

          <div className="flex items-center gap-2">
            <label htmlFor="quick-squad-project" className="text-xs text-muted-foreground">
              所属项目
            </label>
            <select
              id="quick-squad-project"
              aria-label="所属项目"
              value={projectId}
              onChange={(event) => setProjectId(event.target.value)}
              className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              {projects.length === 0 ? (
                <option value="">暂无可用项目</option>
              ) : (
                projects.map((p) => (
                  <option key={p.project_id} value={p.project_id}>
                    {p.name}
                  </option>
                ))
              )}
            </select>
          </div>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-5 py-4">
          {metaError && (
            <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              配置加载失败：{metaError}
            </p>
          )}
          {error && (
            <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              {error}
            </p>
          )}
          {notice && (
            <p role="status" className="rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-foreground">
              {notice}
            </p>
          )}

          {tab === "single" ? (
            <div className="space-y-4">
              <p className="text-xs text-muted-foreground">
                填写名称、选择已配置的 Agent Profile 与职责指令即可启动，任务仍受 Looper 规划、协作室、评审与预算护栏治理。
              </p>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <label htmlFor="quick-agent-name" className="text-xs font-medium text-foreground">
                    1. 角色名称
                  </label>
                  <Input
                    ref={firstInputRef}
                    id="quick-agent-name"
                    aria-label="角色名称"
                    placeholder="例如 security_auditor 或 前端专家"
                    value={singleName}
                    onChange={(event) => setSingleName(event.target.value)}
                  />
                </div>

                <div className="space-y-1.5">
                  <label htmlFor="quick-agent-profile" className="text-xs font-medium text-foreground">
                    2. Agent Profile（动态读取）
                  </label>
                  <select
                    id="quick-agent-profile"
                    aria-label="Agent Profile"
                    value={singleProfileId}
                    onChange={(event) => setSingleProfileId(event.target.value)}
                    disabled={loadingMeta}
                    className={INPUT_CLASS}
                  >
                    <option value="">跟随系统默认角色配置</option>
                    {activeProfiles.map((p) => (
                      <option key={p.profile_id} value={p.profile_id}>
                        {profileOptionLabel(p)}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <label htmlFor="quick-agent-kind" className="text-xs font-medium text-foreground">
                    角色类型
                  </label>
                  <select
                    id="quick-agent-kind"
                    aria-label="角色类型"
                    value={singleKind}
                    onChange={(event) => setSingleKind(event.target.value as QuickSquadRoleKind)}
                    className={INPUT_CLASS}
                  >
                    <option value="work">执行角色（Work）</option>
                    <option value="review">评审角色（Review）</option>
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label htmlFor="quick-agent-title" className="text-xs font-medium text-foreground">
                    任务标题（可选）
                  </label>
                  <Input
                    id="quick-agent-title"
                    aria-label="任务标题"
                    placeholder="留空则按角色名自动生成"
                    value={singleTitle}
                    onChange={(event) => setSingleTitle(event.target.value)}
                  />
                </div>
              </div>

              <div className="space-y-1.5">
                <label htmlFor="quick-agent-prompt" className="text-xs font-medium text-foreground">
                  3. 职责与任务指令（Prompt）
                </label>
                <textarea
                  id="quick-agent-prompt"
                  aria-label="职责与任务指令"
                  rows={5}
                  placeholder="说明这个自定义 Agent 的职责、边界与本次要完成的目标…"
                  value={singlePrompt}
                  onChange={(event) => setSinglePrompt(event.target.value)}
                  className={INPUT_CLASS}
                />
              </div>
            </div>
          ) : (
            <div className="space-y-4">
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-foreground">内置模板与自定义预设</span>
                  {loadingMeta && <span className="text-xs text-muted-foreground">加载中…</span>}
                </div>
                <div className="flex flex-wrap gap-2">
                  {presets.map((preset) => (
                    <div
                      key={preset.id}
                      className={cn(
                        "inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs transition-colors",
                        selectedPresetId === preset.id
                          ? "border-primary/60 bg-primary/10 text-foreground"
                          : "border-border bg-muted/30 text-muted-foreground hover:text-foreground",
                      )}
                    >
                      <button
                        type="button"
                        onClick={() => applyPreset(preset)}
                        className="inline-flex items-center gap-1.5 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        title={preset.description}
                      >
                        <span className="font-medium text-foreground">{preset.name}</span>
                        <Badge variant="outline" className="px-1.5 py-0 text-[10px]">
                          {preset.members.length} 人
                        </Badge>
                      </button>
                      {!preset.builtin && (
                        <button
                          type="button"
                          aria-label={`删除预设 ${preset.name}`}
                          disabled={deletingPresetId === preset.id}
                          onClick={() => void handleDeletePreset(preset)}
                          className="ml-1 rounded p-0.5 text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                        >
                          <Trash2 className="h-3 w-3" aria-hidden="true" />
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <label htmlFor="squad-title" className="text-xs font-medium text-foreground">
                    任务标题
                  </label>
                  <Input
                    ref={firstInputRef}
                    id="squad-title"
                    aria-label="小队任务标题"
                    placeholder="例如 实现登录限流并完成安全双审"
                    value={squadTitle}
                    onChange={(event) => setSquadTitle(event.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="squad-preset-name" className="text-xs font-medium text-foreground">
                    保存为自定义预设（可选）
                  </label>
                  <div className="flex gap-1.5">
                    <Input
                      id="squad-preset-name"
                      aria-label="自定义预设名称"
                      placeholder="填写名称以便下次一键复用"
                      value={savePresetName}
                      onChange={(event) => setSavePresetName(event.target.value)}
                    />
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={savingPreset || !savePresetName.trim()}
                      onClick={() => void handleSavePresetOnly()}
                      className="shrink-0 gap-1"
                    >
                      <Bookmark className="h-3.5 w-3.5" aria-hidden="true" />
                      保存预设
                    </Button>
                  </div>
                </div>
              </div>

              <div className="space-y-1.5">
                <label htmlFor="squad-goal" className="text-xs font-medium text-foreground">
                  整体任务目标
                </label>
                <textarea
                  id="squad-goal"
                  aria-label="整体任务目标"
                  rows={3}
                  placeholder="描述交付目标、验收标准与关键约束，Planner 将据此拆解步骤并分派给下列角色…"
                  value={squadGoal}
                  onChange={(event) => setSquadGoal(event.target.value)}
                  className={INPUT_CLASS}
                />
              </div>

              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-foreground">
                    小队成员（{squadMembers.length}/{MAX_MEMBERS}）
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={squadMembers.length >= MAX_MEMBERS}
                    onClick={addMember}
                    className="h-7 gap-1 px-2 text-xs"
                  >
                    <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                    添加成员
                  </Button>
                </div>

                <div className="space-y-2.5">
                  {squadMembers.map((member, index) => (
                    <div
                      key={member.localId}
                      className="space-y-2 rounded-lg border border-border/80 bg-muted/20 p-3"
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <Input
                          aria-label={`成员 ${index + 1} 名称`}
                          placeholder="角色名（如 frontend_dev）"
                          value={member.name}
                          onChange={(event) => updateMember(member.localId, { name: event.target.value })}
                          className="h-8 min-w-[9rem] flex-1 text-xs"
                        />
                        <select
                          aria-label={`成员 ${index + 1} 类型`}
                          value={member.kind}
                          onChange={(event) => updateMember(member.localId, { kind: event.target.value as QuickSquadRoleKind })}
                          className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <option value="work">执行 (work)</option>
                          <option value="review">评审 (review)</option>
                        </select>
                        <select
                          aria-label={`成员 ${index + 1} Agent Profile`}
                          value={member.profile_id}
                          onChange={(event) => updateMember(member.localId, { profile_id: event.target.value })}
                          className="h-8 max-w-[14rem] rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                        >
                          <option value="">默认角色配置</option>
                          {activeProfiles.map((p) => (
                            <option key={p.profile_id} value={p.profile_id}>
                              {profileOptionLabel(p)}
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          aria-label={`移除成员 ${index + 1}`}
                          disabled={squadMembers.length <= 1}
                          onClick={() => removeMember(member.localId)}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive disabled:opacity-40"
                        >
                          <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                        </button>
                      </div>
                      <textarea
                        aria-label={`成员 ${index + 1} 职责说明`}
                        rows={2}
                        placeholder="该成员的职责、协作方式与关注重点…"
                        value={member.instructions}
                        onChange={(event) => updateMember(member.localId, { instructions: event.target.value })}
                        className={cn(INPUT_CLASS, "py-1.5 text-xs")}
                      />
                    </div>
                  ))}
                </div>
              </div>
            </div>
          )}
        </div>

        <footer className="flex shrink-0 items-center justify-between gap-2 border-t border-border px-5 py-3">
          <span className="text-xs text-muted-foreground">
            启动后自动接入 Planner、AgentRoom、独立评审与 Cost Guard
          </span>
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" onClick={onClose} disabled={submitting}>
              取消
            </Button>
            <Button
              type="button"
              onClick={() => void handleLaunch()}
              disabled={submitting || !projectId}
              className="gap-1.5"
            >
              <Rocket className="h-3.5 w-3.5" aria-hidden="true" />
              {submitting ? "正在启动…" : tab === "single" ? "立即启动 Agent" : "启动 Quick Squad"}
            </Button>
          </div>
        </footer>
      </div>
    </div>
  );
}
