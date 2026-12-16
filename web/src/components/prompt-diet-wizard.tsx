import { useCallback, useEffect, useId, useState } from "react";
import { ChevronDown, ChevronRight, RotateCcw, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export interface PromptDietPlaybookCandidate {
  slug: string;
  title: string;
  trigger_keywords: string[];
  sop_markdown: string;
  required_tools: string[];
  stakes_level: "low" | "medium" | "high" | "critical";
  enabled: boolean;
  action: "create" | "update" | "unchanged";
}

export interface PromptDietPreviewResult {
  manager_id: string;
  manager_name: string;
  max_soul_chars: number;
  before_chars: number;
  after_soul_chars: number;
  saved_chars: number;
  saved_ratio: number;
  estimated_tokens_saved_per_turn: number;
  already_lean: boolean;
  soul_prompt: string;
  playbooks: PromptDietPlaybookCandidate[];
}

export interface PromptDietApplyResult extends PromptDietPreviewResult {
  dry_run: boolean;
  applied: boolean;
  changed: boolean;
  snapshot_id: string | null;
}

export interface PromptDietSnapshotSummary {
  snapshot_id: string;
  created_at: string;
  manager_id: string;
  before_chars: number;
  after_soul_chars: number;
  playbook_count: number;
  previous_playbook_count: number;
}

export interface PromptDietSnapshotsResult {
  manager_id: string;
  snapshots: PromptDietSnapshotSummary[];
}

export interface PromptDietRollbackResult {
  manager_id: string;
  snapshot_id: string;
  restored: boolean;
  restored_system_prompt_chars: number;
  restored_playbooks: string[];
  deleted_playbooks: string[];
}

export interface PromptDietWizardProps {
  managerId: string;
  managerName: string;
  systemPrompt: string | null | undefined;
  onApplied?: () => Promise<void> | void;
}

const DEFAULT_MAX_SOUL_CHARS = 800;
const MIN_MAX_SOUL_CHARS = 120;
const MAX_MAX_SOUL_CHARS = 8000;

const TEXTAREA_CLS =
  "w-full rounded-md border border-input bg-background p-2 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

function estimateTokens(chars: number): number {
  if (chars <= 0) return 0;
  return Math.max(0, Math.round(chars / 2.5));
}

function unwrapV1<T>(response: T | V1PendingConfirmation): T {
  if (response && typeof response === "object" && "status" in response && response.status === "needs_confirmation") {
    throw new V1Error(202, "unavailable", response.impact);
  }
  return response as T;
}

function formatSnapshotTime(iso: string): string {
  if (!iso) return "—";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toISOString().replace("T", " ").slice(0, 19) + "Z";
}

export function PromptDietWizard({
  managerId,
  managerName,
  systemPrompt,
  onApplied,
}: PromptDietWizardProps) {
  const id = useId();
  const { tx } = useLocale();
  const trimmedPrompt = (systemPrompt ?? "").trim();
  const currentChars = trimmedPrompt.length;
  const currentEstTokens = estimateTokens(currentChars);

  const [maxSoulCharsInput, setMaxSoulCharsInput] = useState(String(DEFAULT_MAX_SOUL_CHARS));
  const [preview, setPreview] = useState<PromptDietPreviewResult | null>(null);
  const [editedSoul, setEditedSoul] = useState("");
  const [expandedSlugs, setExpandedSlugs] = useState<Record<string, boolean>>({});
  const [snapshots, setSnapshots] = useState<PromptDietSnapshotSummary[]>([]);
  const [busy, setBusy] = useState<"preview" | "apply" | "rollback" | null>(null);
  const [rollingBackId, setRollingBackId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadSnapshots = useCallback(
    async ({ silent }: { silent: boolean }) => {
      try {
        const raw = await callV1<PromptDietSnapshotsResult>("/api/v1/prompt_diet/snapshots", {
          manager_id: managerId,
        });
        const res = unwrapV1(raw);
        setSnapshots(Array.isArray(res.snapshots) ? res.snapshots : []);
      } catch (err) {
        if (!silent) {
          setError(errorText(err));
        }
      }
    },
    [managerId],
  );

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const raw = await callV1<PromptDietSnapshotsResult>("/api/v1/prompt_diet/snapshots", {
          manager_id: managerId,
        });
        const res = unwrapV1(raw);
        if (!cancelled) {
          setSnapshots(Array.isArray(res.snapshots) ? res.snapshots : []);
        }
      } catch {
        // Silent background check so missing or unavailable snapshot routes never block Manager settings.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [managerId]);

  if (currentChars === 0 && snapshots.length === 0) {
    return null;
  }

  const parseMaxSoulChars = (): number | null => {
    const parsed = Number(maxSoulCharsInput);
    if (
      !maxSoulCharsInput.trim()
      || !Number.isInteger(parsed)
      || parsed < MIN_MAX_SOUL_CHARS
      || parsed > MAX_MAX_SOUL_CHARS
    ) {
      setError(
        tx(
          `max_soul_chars 必须是 ${MIN_MAX_SOUL_CHARS} 到 ${MAX_MAX_SOUL_CHARS} 之间的整数。`,
          `max_soul_chars must be an integer between ${MIN_MAX_SOUL_CHARS} and ${MAX_MAX_SOUL_CHARS}.`,
        ),
      );
      return null;
    }
    return parsed;
  };

  const runPreview = async () => {
    if (busy) return;
    const limit = parseMaxSoulChars();
    if (limit === null) return;
    setBusy("preview");
    setError("");
    setNotice("");
    try {
      const raw = await callV1<PromptDietPreviewResult>("/api/v1/prompt_diet/preview", {
        manager_id: managerId,
        max_soul_chars: limit,
      });
      const res = unwrapV1(raw);
      setPreview(res);
      setEditedSoul(res.soul_prompt);
      setExpandedSlugs({});
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(null);
    }
  };

  const runApply = async () => {
    if (busy || !preview) return;
    const limit = parseMaxSoulChars();
    if (limit === null) return;
    const trimmedSoul = editedSoul.trim();
    if (!trimmedSoul) {
      setError(tx("SOUL 提示词不能为空。", "SOUL prompt cannot be empty."));
      return;
    }
    setBusy("apply");
    setError("");
    setNotice("");
    try {
      const raw = await callV1<PromptDietApplyResult>("/api/v1/prompt_diet/apply", {
        manager_id: managerId,
        max_soul_chars: limit,
        dry_run: false,
        soul_prompt: trimmedSoul,
        playbooks: preview.playbooks.map((pb) => ({
          slug: pb.slug,
          title: pb.title,
          trigger_keywords: pb.trigger_keywords,
          sop_markdown: pb.sop_markdown,
          required_tools: pb.required_tools,
          stakes_level: pb.stakes_level,
          enabled: pb.enabled,
        })),
      });
      const res = unwrapV1(raw);
      setPreview(res);
      setEditedSoul(res.soul_prompt);
      if (res.applied) {
        setNotice(
          tx(
            `已应用拆解（快照 ${res.snapshot_id ?? "—"}），SOUL ${res.after_soul_chars} 字符，Playbooks ${res.playbooks.length} 个。`,
            `Applied decomposition (snapshot ${res.snapshot_id ?? "—"}): SOUL ${res.after_soul_chars} chars, ${res.playbooks.length} Playbooks.`,
          ),
        );
      } else {
        setNotice(
          tx(
            "当前提示词与 Playbooks 已与目标一致，无需重复写入。",
            "Prompt and Playbooks already match the target state; no changes written.",
          ),
        );
      }
      await loadSnapshots({ silent: true });
      await onApplied?.();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(null);
    }
  };

  const runRollback = async (snapshotId: string) => {
    if (busy) return;
    setBusy("rollback");
    setRollingBackId(snapshotId);
    setError("");
    setNotice("");
    try {
      const raw = await callV1<PromptDietRollbackResult>("/api/v1/prompt_diet/rollback", {
        manager_id: managerId,
        snapshot_id: snapshotId,
      });
      const res = unwrapV1(raw);
      setPreview(null);
      setEditedSoul("");
      setNotice(
        tx(
          `已回滚至快照 ${res.snapshot_id}（恢复 ${res.restored_system_prompt_chars} 字符，还原 ${res.restored_playbooks.length} 个 / 删除 ${res.deleted_playbooks.length} 个 Playbooks）。`,
          `Rolled back to snapshot ${res.snapshot_id} (restored ${res.restored_system_prompt_chars} chars, restored ${res.restored_playbooks.length} / removed ${res.deleted_playbooks.length} Playbooks).`,
        ),
      );
      await loadSnapshots({ silent: true });
      await onApplied?.();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(null);
      setRollingBackId(null);
    }
  };

  const togglePlaybook = (slug: string) => {
    setExpandedSlugs((prev) => ({ ...prev, [slug]: !prev[slug] }));
  };

  const previewAfterChars = preview ? editedSoul.trim().length : 0;
  const previewSavedChars = preview ? Math.max(0, preview.before_chars - previewAfterChars) : 0;
  const previewSavedPct =
    preview && preview.before_chars > 0 ? Math.round((previewSavedChars / preview.before_chars) * 100) : 0;
  const previewTokensSaved = estimateTokens(previewSavedChars);

  const actionLabel = (action: PromptDietPlaybookCandidate["action"]) => {
    if (action === "create") return tx("新建", "create");
    if (action === "update") return tx("更新", "update");
    return tx("无变化", "unchanged");
  };

  return (
    <div
      data-prompt-diet-wizard={managerId}
      className="space-y-2 rounded-md border border-border bg-muted/20 p-3 text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Sparkles className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          <span className="font-medium text-foreground">
            {tx("Prompt 瘦身与 Playbook 拆解向导", "Prompt Diet & Playbook Decomposer")}
          </span>
          <Badge variant="outline" className="font-mono text-[11px]">
            {tx(
              `${currentChars} 字符 · ~${currentEstTokens} tokens/轮`,
              `${currentChars} chars · ~${currentEstTokens} tokens/turn`,
            )}
          </Badge>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label htmlFor={`${id}-max-soul`} className="flex items-center gap-1.5 text-muted-foreground">
            <span>{tx("SOUL 上限", "Max SOUL chars")}</span>
            <Input
              id={`${id}-max-soul`}
              type="number"
              min={MIN_MAX_SOUL_CHARS}
              max={MAX_MAX_SOUL_CHARS}
              value={maxSoulCharsInput}
              disabled={busy !== null}
              aria-label={tx("SOUL 最大字符数", "Max SOUL chars")}
              onChange={(e) => {
                setMaxSoulCharsInput(e.target.value);
                setError("");
              }}
              className="h-7 w-20 px-2 font-mono text-xs"
            />
          </label>

          {currentChars > 0 && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={busy !== null}
              onClick={() => void runPreview()}
            >
              {busy === "preview"
                ? tx("分析中…", "Analyzing…")
                : tx("瘦身预览", "Preview Diet")}
            </Button>
          )}
        </div>
      </div>

      {error && (
        <p role="alert" className="break-words text-xs text-destructive">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="break-words text-xs text-foreground">
          {notice}
        </p>
      )}

      {preview && (
        <div className="space-y-2.5 rounded-md border border-border bg-background/70 p-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium text-foreground" data-diet-savings="">
                {tx(
                  `${preview.before_chars} → ${previewAfterChars} SOUL · -${previewSavedPct}% · ~${previewTokensSaved} tokens/轮`,
                  `${preview.before_chars} → ${previewAfterChars} SOUL · -${previewSavedPct}% · ~${previewTokensSaved} tokens/turn`,
                )}
              </span>
              {preview.already_lean && (
                <Badge variant="outline">{tx("已足够精简", "Already lean")}</Badge>
              )}
            </div>

            <Button
              type="button"
              size="sm"
              disabled={busy !== null || !editedSoul.trim()}
              onClick={() => void runApply()}
            >
              {busy === "apply"
                ? tx("应用中…", "Applying…")
                : tx("应用拆解", "Apply Decomposition")}
            </Button>
          </div>

          <div className="space-y-1">
            <div className="flex items-center justify-between gap-2">
              <label htmlFor={`${id}-soul-editor`} className="font-medium text-muted-foreground">
                {tx(`常驻 SOUL（可编辑 · ${managerName}）`, `Always-on SOUL (editable · ${managerName})`)}
              </label>
              <span className="font-mono text-[11px] text-muted-foreground">
                {editedSoul.length} / {preview.max_soul_chars}
              </span>
            </div>
            <textarea
              id={`${id}-soul-editor`}
              rows={5}
              value={editedSoul}
              disabled={busy !== null}
              aria-label={tx("编辑 SOUL 提示词", "Edit SOUL prompt")}
              onChange={(e) => setEditedSoul(e.target.value)}
              className={TEXTAREA_CLS}
            />
          </div>

          {preview.playbooks.length > 0 ? (
            <div className="space-y-1.5">
              <p className="font-medium text-muted-foreground">
                {tx(
                  `按需 Playbooks（${preview.playbooks.length}）`,
                  `On-demand Playbooks (${preview.playbooks.length})`,
                )}
              </p>
              <div className="space-y-1.5">
                {preview.playbooks.map((pb) => {
                  const expanded = Boolean(expandedSlugs[pb.slug]);
                  return (
                    <div
                      key={pb.slug}
                      data-diet-playbook={pb.slug}
                      className="rounded border border-border bg-muted/20 p-2"
                    >
                      <button
                        type="button"
                        aria-expanded={expanded}
                        onClick={() => togglePlaybook(pb.slug)}
                        className="flex w-full items-center justify-between gap-2 text-left"
                      >
                        <span className="flex min-w-0 items-center gap-1.5">
                          {expanded ? (
                            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                          )}
                          <span className="truncate font-medium text-foreground">{pb.title}</span>
                          <span className="font-mono text-[11px] text-muted-foreground">{pb.slug}</span>
                        </span>
                        <Badge variant="outline">{actionLabel(pb.action)}</Badge>
                      </button>

                      {pb.trigger_keywords.length > 0 && (
                        <div className="mt-1.5 flex flex-wrap gap-1 pl-5">
                          {pb.trigger_keywords.map((kw) => (
                            <Badge key={kw} variant="outline" className="text-[10px] font-normal">
                              {kw}
                            </Badge>
                          ))}
                        </div>
                      )}

                      {expanded && (
                        <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap rounded border border-border bg-background p-2 font-mono text-[11px] text-muted-foreground">
                          {pb.sop_markdown}
                        </pre>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          ) : (
            <p className="text-muted-foreground">
              {tx(
                "未发现需要拆出的大领域章节，保持当前轻量 SOUL 即可。",
                "No large domain sections to extract; current SOUL is already lean.",
              )}
            </p>
          )}
        </div>
      )}

      {snapshots.length > 0 && (
        <div className="space-y-1.5 border-t border-border pt-2" data-diet-snapshots="">
          <p className="font-medium text-muted-foreground">
            {tx(`回滚快照（最近 ${snapshots.length} 份）`, `Rollback Snapshots (${snapshots.length})`)}
          </p>
          <div className="space-y-1">
            {snapshots.map((snap) => (
              <div
                key={snap.snapshot_id}
                data-diet-snapshot={snap.snapshot_id}
                className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background/60 px-2 py-1.5"
              >
                <div className="flex flex-wrap items-center gap-2 text-muted-foreground">
                  <span className="font-mono text-foreground">{snap.snapshot_id}</span>
                  <span>{formatSnapshotTime(snap.created_at)}</span>
                  <span className="font-mono">
                    {snap.before_chars} → {snap.after_soul_chars}
                  </span>
                  <span>
                    {tx(`${snap.playbook_count} 个 Playbooks`, `${snap.playbook_count} Playbooks`)}
                  </span>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={busy !== null}
                  onClick={() => void runRollback(snap.snapshot_id)}
                >
                  <RotateCcw className="h-3 w-3" aria-hidden="true" />
                  {rollingBackId === snap.snapshot_id
                    ? tx("回滚中…", "Rolling back…")
                    : tx("一键回滚", "Rollback")}
                </Button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
