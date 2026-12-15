import { useEffect, useMemo, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  deleteCrossReviewPreset,
  listCrossReviewPresets,
  saveCrossReviewPreset,
  type CrossReviewPreset,
  type CrossReviewSynthesis,
  type ReviewSeverity,
  type ReviewVerdict,
  type SaveCrossReviewPresetInput,
  type SynthesizedReviewFinding,
} from "@/lib/api-cross-review";

export type {
  CrossReviewPreset,
  CrossReviewSynthesis,
  ReviewSeverity,
  ReviewVerdict,
  SaveCrossReviewPresetInput,
  SynthesizedReviewFinding,
};

export interface CrossReviewProfileOption {
  id: string;
  name: string;
  runtime_type?: string;
}

export interface DispatchBlockingFindingsPayload {
  prompt: string;
  findings: SynthesizedReviewFinding[];
  synthesis: CrossReviewSynthesis;
}

export interface WorkCrossReviewCardProps {
  profiles: CrossReviewProfileOption[];
  initialPresets?: CrossReviewPreset[];
  selectedPresetId?: string | null;
  onSelectPreset?: (preset: CrossReviewPreset) => void;
  synthesis?: CrossReviewSynthesis | null;
  onDispatchBlockingFindings?: (
    payload: DispatchBlockingFindingsPayload,
  ) => void | Promise<void>;
  onSavePreset?: (payload: SaveCrossReviewPresetInput) => Promise<CrossReviewPreset>;
  onDeletePreset?: (presetId: string) => Promise<void>;
  autoLoadPresets?: boolean;
}

const SEVERITY_META: Record<
  ReviewSeverity,
  { label: string; badgeVariant: "destructive" | "warning" | "outline" }
> = {
  blocking: { label: "阻塞项", badgeVariant: "destructive" },
  advisory: { label: "建议项", badgeVariant: "warning" },
  nit: { label: "细节项", badgeVariant: "outline" },
};

const VERDICT_META: Record<
  ReviewVerdict,
  { label: string; variant: "success" | "destructive" | "warning" }
> = {
  approved: { label: "已通过", variant: "success" },
  changes_requested: { label: "需修改", variant: "destructive" },
  needs_human: { label: "需人工裁决", variant: "warning" },
};

const SEVERITY_ORDER: ReviewSeverity[] = ["blocking", "advisory", "nit"];

export function formatConsensusBadge(finding: Pick<SynthesizedReviewFinding, "consensus_count" | "total_reviewers">): string {
  if (finding.consensus_count >= 2) {
    return `${finding.consensus_count}/${finding.total_reviewers} 共识`;
  }
  return "单模型提示";
}

export function formatLineRange(finding: Pick<SynthesizedReviewFinding, "line_start" | "line_end">): string {
  if (finding.line_end > finding.line_start) {
    return `L${finding.line_start}-L${finding.line_end}`;
  }
  return `L${finding.line_start}`;
}

export function formatBlockingFixPrompt(
  synthesis: CrossReviewSynthesis,
  blockingFindings: SynthesizedReviewFinding[],
): string {
  const lines: string[] = [
    `请针对当前提交 \`${synthesis.head_sha}\`（交叉评审结论：${synthesis.verdict}）修复以下 ${blockingFindings.length} 条阻塞项：`,
    "",
  ];
  for (const [idx, item] of blockingFindings.entries()) {
    const loc = `\`${item.path}:${formatLineRange(item)}\``;
    const consensus = formatConsensusBadge(item);
    lines.push(
      `${idx + 1}. [${item.category}] ${loc}（${consensus}）：${item.summary}`,
    );
    if (item.suggestion) {
      lines.push(`   建议修改：${item.suggestion}`);
    }
  }
  lines.push("");
  lines.push("修复完成后请运行相关测试并确认 HEAD SHA 对应改动无回归。");
  return lines.join("\n");
}

export function WorkCrossReviewCard({
  profiles,
  initialPresets = [],
  selectedPresetId: controlledPresetId,
  onSelectPreset,
  synthesis = null,
  onDispatchBlockingFindings,
  onSavePreset,
  onDeletePreset,
  autoLoadPresets = false,
}: WorkCrossReviewCardProps) {
  const [presets, setPresets] = useState<CrossReviewPreset[]>(initialPresets);
  const [activePresetId, setActivePresetId] = useState<string | null>(
    controlledPresetId ?? initialPresets[0]?.id ?? null,
  );
  const [editing, setEditing] = useState(false);
  const [editingId, setEditingId] = useState<string | undefined>(undefined);
  const [draftName, setDraftName] = useState("");
  const [draftReviewers, setDraftReviewers] = useState<string[]>([]);
  const [draftArbiter, setDraftArbiter] = useState<string>("");
  const [draftMinConsensus, setDraftMinConsensus] = useState<number>(1);
  const [draftRequireSha, setDraftRequireSha] = useState<boolean>(true);
  const [saving, setSaving] = useState(false);
  const [dispatching, setDispatching] = useState(false);
  const [dispatchDone, setDispatchDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setPresets(initialPresets);
  }, [initialPresets]);

  useEffect(() => {
    if (controlledPresetId !== undefined) {
      setActivePresetId(controlledPresetId);
    }
  }, [controlledPresetId]);

  useEffect(() => {
    if (!autoLoadPresets) return;
    const controller = new AbortController();
    void listCrossReviewPresets(controller.signal)
      .then((loaded) => {
        setPresets(loaded);
        setActivePresetId((prev) => prev ?? loaded[0]?.id ?? null);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : "加载交叉评审预设失败");
        }
      });
    return () => controller.abort();
  }, [autoLoadPresets]);

  const profileNameMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const profile of profiles) {
      map.set(profile.id, profile.name);
    }
    return map;
  }, [profiles]);

  const resolveProfileName = (id: string) => profileNameMap.get(id) ?? id;

  const groupedFindings = useMemo(() => {
    const groups: Record<ReviewSeverity, SynthesizedReviewFinding[]> = {
      blocking: [],
      advisory: [],
      nit: [],
    };
    for (const item of synthesis?.findings ?? []) {
      groups[item.severity].push(item);
    }
    return groups;
  }, [synthesis]);

  const blockingFindings = groupedFindings.blocking;

  const openCreateForm = () => {
    setError(null);
    setEditingId(undefined);
    setDraftName("");
    setDraftReviewers(profiles.slice(0, 2).map((p) => p.id));
    setDraftArbiter("");
    setDraftMinConsensus(1);
    setDraftRequireSha(true);
    setEditing(true);
  };

  const openEditForm = (preset: CrossReviewPreset) => {
    setError(null);
    setEditingId(preset.id);
    setDraftName(preset.name);
    setDraftReviewers([...preset.reviewer_profile_ids]);
    setDraftArbiter(preset.arbiter_profile_id ?? "");
    setDraftMinConsensus(preset.min_blocking_consensus);
    setDraftRequireSha(preset.require_head_sha_match);
    setEditing(true);
  };

  const toggleReviewer = (profileId: string) => {
    setDraftReviewers((prev) => {
      if (prev.includes(profileId)) {
        const next = prev.filter((id) => id !== profileId);
        if (draftMinConsensus > Math.max(1, next.length)) {
          setDraftMinConsensus(Math.max(1, next.length));
        }
        return next;
      }
      if (prev.length >= 4) return prev;
      return [...prev, profileId];
    });
  };

  const handleSave = async () => {
    setError(null);
    const trimmedName = draftName.trim();
    if (!trimmedName) {
      setError("请填写预设名称");
      return;
    }
    if (draftReviewers.length < 2 || draftReviewers.length > 4) {
      setError("请选择 2 至 4 个不同的评审 Agent Profile");
      return;
    }
    const payload: SaveCrossReviewPresetInput = {
      ...(editingId ? { id: editingId } : {}),
      name: trimmedName,
      reviewer_profile_ids: draftReviewers,
      arbiter_profile_id: draftArbiter || null,
      min_blocking_consensus: Math.min(draftMinConsensus, draftReviewers.length),
      require_head_sha_match: draftRequireSha,
    };
    setSaving(true);
    try {
      const saved = onSavePreset
        ? await onSavePreset(payload)
        : await saveCrossReviewPreset(payload);
      setPresets((prev) => {
        const idx = prev.findIndex((item) => item.id === saved.id);
        if (idx >= 0) {
          const copy = [...prev];
          copy[idx] = saved;
          return copy;
        }
        return [...prev, saved];
      });
      setActivePresetId(saved.id);
      onSelectPreset?.(saved);
      setEditing(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存预设失败");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (preset: CrossReviewPreset) => {
    setError(null);
    try {
      if (onDeletePreset) {
        await onDeletePreset(preset.id);
      } else {
        await deleteCrossReviewPreset(preset.id);
      }
      setPresets((prev) => {
        const next = prev.filter((item) => item.id !== preset.id);
        if (activePresetId === preset.id) {
          setActivePresetId(next[0]?.id ?? null);
        }
        return next;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除预设失败");
    }
  };

  const handleDispatchBlocking = async () => {
    if (!synthesis || blockingFindings.length === 0 || !onDispatchBlockingFindings) return;
    setError(null);
    setDispatching(true);
    setDispatchDone(false);
    try {
      const prompt = formatBlockingFixPrompt(synthesis, blockingFindings);
      await onDispatchBlockingFindings({
        prompt,
        findings: blockingFindings,
        synthesis,
      });
      setDispatchDone(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "派发修复任务失败");
    } finally {
      setDispatching(false);
    }
  };

  const activePreset = presets.find((p) => p.id === activePresetId) ?? null;

  return (
    <section
      aria-labelledby="work-cross-review-title"
      className="min-w-0 max-w-full space-y-4 rounded-xl border border-border bg-card p-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h2 id="work-cross-review-title" className="text-sm font-semibold">
            多模型交叉评审
          </h2>
          {synthesis && (
            <>
              <Badge variant={VERDICT_META[synthesis.verdict].variant}>
                {VERDICT_META[synthesis.verdict].label}
              </Badge>
              <span className="font-mono text-xs text-muted-foreground">
                HEAD {synthesis.head_sha.slice(0, 7)}
              </span>
            </>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={openCreateForm}
            disabled={profiles.length < 2}
          >
            新建预设
          </Button>
        </div>
      </div>

      {error && (
        <p role="alert" className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {error}
        </p>
      )}

      {/* Preset list */}
      <div className="space-y-2">
        <div className="flex items-center justify-between">
          <span className="text-xs font-medium text-muted-foreground">评审预设（仅使用已配置 Agent Profile）</span>
          {activePreset && !editing && (
            <div className="flex items-center gap-1.5">
              <Button type="button" variant="ghost" size="sm" onClick={() => openEditForm(activePreset)}>
                编辑预设
              </Button>
              <Button type="button" variant="ghost" size="sm" onClick={() => void handleDelete(activePreset)}>
                删除预设
              </Button>
            </div>
          )}
        </div>

        {presets.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            尚未配置交叉评审预设{profiles.length < 2 ? "（需要至少 2 个已配置 Agent Profile）" : "，可点击「新建预设」创建"}。
          </p>
        ) : (
          <div className="flex flex-wrap gap-2" role="listbox" aria-label="交叉评审预设列表">
            {presets.map((preset) => {
              const selected = preset.id === activePresetId;
              return (
                <button
                  key={preset.id}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onClick={() => {
                    setActivePresetId(preset.id);
                    onSelectPreset?.(preset);
                  }}
                  className={`rounded-lg border px-3 py-2 text-left text-xs transition-colors ${
                    selected
                      ? "border-primary bg-primary/10 text-foreground"
                      : "border-border bg-background/60 text-muted-foreground hover:bg-accent/50"
                  }`}
                >
                  <div className="font-medium text-foreground">{preset.name}</div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1 text-[11px] text-muted-foreground">
                    <span>
                      评审：{preset.reviewer_profile_ids.map(resolveProfileName).join(" + ")}
                    </span>
                    {preset.arbiter_profile_id && (
                      <span>· 仲裁：{resolveProfileName(preset.arbiter_profile_id)}</span>
                    )}
                    <span>· 阻塞共识 ≥{preset.min_blocking_consensus}</span>
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* Inline preset editor */}
      {editing && (
        <div className="space-y-3 rounded-lg border border-border bg-background/60 p-3">
          <div className="space-y-1">
            <label htmlFor="cr-preset-name" className="text-xs font-medium">
              预设名称
            </label>
            <Input
              id="cr-preset-name"
              value={draftName}
              onChange={(event) => setDraftName(event.target.value)}
              placeholder="例如：核心链路双审 + 仲裁"
            />
          </div>

          <fieldset className="space-y-1.5">
            <legend className="text-xs font-medium">
              评审 Agent Profiles（选择 2-4 个，已选 {draftReviewers.length} 个）
            </legend>
            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
              {profiles.map((profile) => {
                const checked = draftReviewers.includes(profile.id);
                const disabled = !checked && draftReviewers.length >= 4;
                return (
                  <label
                    key={profile.id}
                    className={`flex cursor-pointer items-center gap-2 rounded-md border border-border px-2.5 py-1.5 text-xs ${
                      disabled ? "opacity-50" : ""
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={disabled}
                      onChange={() => toggleReviewer(profile.id)}
                    />
                    <span className="truncate font-medium">{profile.name}</span>
                    {profile.runtime_type && (
                      <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                        {profile.runtime_type}
                      </span>
                    )}
                  </label>
                );
              })}
            </div>
          </fieldset>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <label htmlFor="cr-arbiter-select" className="text-xs font-medium">
                仲裁 Agent Profile（可选）
              </label>
              <select
                id="cr-arbiter-select"
                value={draftArbiter}
                onChange={(event) => setDraftArbiter(event.target.value)}
                className="h-9 w-full rounded-lg border border-input bg-background px-2.5 text-xs"
              >
                <option value="">不使用仲裁者</option>
                {profiles.map((profile) => (
                  <option key={profile.id} value={profile.id}>
                    {profile.name}
                  </option>
                ))}
              </select>
            </div>

            <div className="space-y-1">
              <label htmlFor="cr-consensus-select" className="text-xs font-medium">
                阻塞项最小共识人数
              </label>
              <select
                id="cr-consensus-select"
                value={draftMinConsensus}
                onChange={(event) => setDraftMinConsensus(Number(event.target.value))}
                className="h-9 w-full rounded-lg border border-input bg-background px-2.5 text-xs"
              >
                {Array.from(
                  { length: Math.max(1, draftReviewers.length) },
                  (_, index) => index + 1,
                ).map((count) => (
                  <option key={count} value={count}>
                    ≥ {count} 位评审共识
                  </option>
                ))}
              </select>
            </div>
          </div>

          <label className="flex items-center gap-2 text-xs text-muted-foreground">
            <input
              type="checkbox"
              checked={draftRequireSha}
              onChange={(event) => setDraftRequireSha(event.target.checked)}
            />
            强制校验 HEAD SHA 一致性（防止评审结果滞后于最新提交）
          </label>

          <div className="flex items-center justify-end gap-2">
            <Button type="button" variant="outline" size="sm" onClick={() => setEditing(false)}>
              取消
            </Button>
            <Button type="button" size="sm" onClick={() => void handleSave()} disabled={saving}>
              {saving ? "保存中…" : "保存预设"}
            </Button>
          </div>
        </div>
      )}

      {/* Findings grouped by blocking / advisory / nit */}
      {synthesis ? (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3">
            <div className="space-y-0.5">
              <p className="text-xs text-muted-foreground">
                共 {synthesis.findings.length} 条去重发现（阻塞 {synthesis.blocking_count} · 建议 {synthesis.advisory_count} · 细节 {synthesis.nit_count}）
              </p>
              <p className="text-[11px] text-muted-foreground">{synthesis.reason}</p>
            </div>
            <Button
              type="button"
              variant="default"
              size="sm"
              disabled={blockingFindings.length === 0 || dispatching || !onDispatchBlockingFindings}
              onClick={() => void handleDispatchBlocking()}
            >
              {dispatching ? "派发中…" : "派发阻塞项给任务 Agent 修复"}
            </Button>
          </div>

          {dispatchDone && (
            <p role="status" className="text-xs text-success">
              已将 {blockingFindings.length} 条阻塞项派发给任务 Agent 修复。
            </p>
          )}

          {synthesis.findings.length === 0 ? (
            <p className="text-xs text-muted-foreground">本轮交叉评审未发现需要处理的问题。</p>
          ) : (
            <div className="space-y-3">
              {SEVERITY_ORDER.map((severity) => {
                const items = groupedFindings[severity];
                if (items.length === 0) return null;
                const meta = SEVERITY_META[severity];
                return (
                  <div key={severity} className="space-y-2" data-severity-group={severity}>
                    <div className="flex items-center gap-2">
                      <Badge variant={meta.badgeVariant}>{meta.label}</Badge>
                      <span className="text-xs text-muted-foreground">{items.length} 条</span>
                    </div>
                    <ul className="space-y-2">
                      {items.map((finding) => {
                        const consensusLabel = formatConsensusBadge(finding);
                        const isConsensus = finding.consensus_count >= 2;
                        return (
                          <li
                            key={finding.finding_id}
                            className="space-y-1.5 rounded-lg border border-border bg-background/50 p-3 text-xs"
                          >
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-mono text-[11px] font-medium text-foreground">
                                {finding.path}:{formatLineRange(finding)}
                              </span>
                              <Badge variant="outline">{finding.category}</Badge>
                              <Badge variant={isConsensus ? "success" : "warning"}>
                                {consensusLabel}
                              </Badge>
                              {finding.severity === "blocking" && !finding.qualifies_blocking && (
                                <Badge variant="warning">待仲裁</Badge>
                              )}
                            </div>
                            <p className="text-foreground [overflow-wrap:anywhere]">{finding.summary}</p>
                            {finding.suggestion && (
                              <p className="text-muted-foreground [overflow-wrap:anywhere]">
                                建议：{finding.suggestion}
                              </p>
                            )}
                            <p className="text-[11px] text-muted-foreground">
                              来源评审：{finding.supporting_profiles.map(resolveProfileName).join("、")}
                            </p>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      ) : (
        <p className="border-t border-border pt-3 text-xs text-muted-foreground">
          暂无交叉评审结果。选择评审预设并执行评估后将在此展示去重后的共识发现。
        </p>
      )}
    </section>
  );
}
