import { useCallback, useEffect, useId, useState } from "react";
import { Loader2, Pencil, Plus, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { callV1 } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

export type IntentRuleAction = "push_for_confirmation" | "create_task" | "record_only";

export interface IntentRuleItem {
  id: string;
  version: number;
  enabled: boolean;
  position: number;
  intent_type: string;
  scope: { kind: "all" } | { kind: "named_chats"; chats: { source_id: string; chat_id: string }[] };
  conditions: Record<string, unknown>[];
  action: IntentRuleAction;
  project_id: string | null;
  template_key: string | null;
}

export interface IntentRulesListResponse {
  generation: number;
  runtime_ready: boolean;
  rules: IntentRuleItem[];
  fallback: {
    id: "fallback";
    position: number;
    intent_type: "any";
    action: "push_for_confirmation";
  };
  configurable_types: { key: string; name: string; enabled: boolean; available_when_rules_on: boolean }[];
  projects: { id: string; name: string; auto_task_daily_cap: number | null; config_version: number }[];
  templates: { workflow_key: string; version: number }[];
  settings: {
    enabled: boolean;
    intents_enabled: boolean;
    delivery_enabled: boolean;
    runtime_ready: boolean;
    generation: number;
    preconditions: { code: string; ok: boolean }[];
  };
}

interface PreviewResponse {
  preview_id: string;
  expires_at: string;
  generation: number;
  required_acceptance: string[];
  impact: { warnings: string[] };
}

interface RuleFormState {
  editingId: string | null;
  editingVersion: number | null;
  intentType: string;
  position: string;
  action: IntentRuleAction;
  enabled: boolean;
  projectId: string;
  templateKey: string;
}

const ACTION_LABELS: Record<IntentRuleAction, string> = {
  push_for_confirmation: "推送确认",
  create_task: "自动建任务",
  record_only: "仅记录",
};

const SELECT =
  "w-full rounded-md border border-input bg-transparent px-3 py-1.5 text-sm text-foreground " +
  "pointer-coarse:h-11 pointer-coarse:text-base focus:outline-none focus:ring-2 focus:ring-primary/50";

function emptyForm(nextPosition: number): RuleFormState {
  return {
    editingId: null,
    editingVersion: null,
    intentType: "any",
    position: String(nextPosition),
    action: "push_for_confirmation",
    enabled: true,
    projectId: "",
    templateKey: "",
  };
}

/** Operator UI for Intent Rules (list, create/edit/delete, priority & action selector, enabled toggle). */
export function IntentRulesSettings() {
  const id = useId();
  const [data, setData] = useState<IntentRulesListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState<RuleFormState>(() => emptyForm(1));
  const [pendingPreview, setPendingPreview] = useState<PreviewResponse | null>(null);
  const [acceptedRisks, setAcceptedRisks] = useState<string[]>([]);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const value = await callV1<IntentRulesListResponse>("/api/v1/intent_rules/list", {});
      if ("status" in value) {
        setError(value.impact);
      } else {
        setData(value);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const executeChange = async (change: Record<string, unknown>, successText: string) => {
    if (!data) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const preview = await callV1<PreviewResponse>("/api/v1/intent_rules/preview", {
        expected_generation: data.generation,
        change,
      });
      if ("status" in preview) {
        setError(preview.impact);
        return;
      }
      if (preview.required_acceptance.length > 0) {
        setPendingPreview(preview);
        setAcceptedRisks([]);
        return;
      }
      const confirmed = await callV1<{ generation: number }>("/api/v1/intent_rules/confirm", {
        preview_id: preview.preview_id,
        acceptance: [],
      });
      if ("status" in confirmed) {
        setError(confirmed.impact);
        return;
      }
      setNotice(successText);
      setShowForm(false);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const confirmPendingPreview = async () => {
    if (!pendingPreview) return;
    setBusy(true);
    setError("");
    try {
      const confirmed = await callV1<{ generation: number }>("/api/v1/intent_rules/confirm", {
        preview_id: pendingPreview.preview_id,
        acceptance: acceptedRisks,
      });
      if ("status" in confirmed) {
        setError(confirmed.impact);
        return;
      }
      setPendingPreview(null);
      setAcceptedRisks([]);
      setNotice("意图规则已保存。");
      setShowForm(false);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const openCreate = () => {
    const nextPos = Math.max(0, ...(data?.rules.map((r) => r.position) ?? [0])) + 1;
    setForm(emptyForm(nextPos));
    setShowForm(true);
    setError("");
    setNotice("");
  };

  const openEdit = (rule: IntentRuleItem) => {
    setForm({
      editingId: rule.id,
      editingVersion: rule.version,
      intentType: rule.intent_type,
      position: String(rule.position),
      action: rule.action,
      enabled: rule.enabled,
      projectId: rule.project_id ?? "",
      templateKey: rule.template_key ?? "",
    });
    setShowForm(true);
    setError("");
    setNotice("");
  };

  const submitForm = async (event: React.FormEvent) => {
    event.preventDefault();
    const pos = Number(form.position.trim());
    if (!Number.isInteger(pos) || pos < 1) {
      setError("优先级位置必须是大于等于 1 的整数。");
      return;
    }
    const projectId = form.action === "record_only" ? null : (form.projectId || null);
    const templateKey = form.action === "record_only" ? null : (form.templateKey || null);
    if (form.editingId && form.editingVersion !== null) {
      await executeChange(
        {
          kind: "rule_update",
          rule_id: form.editingId,
          expected_version: form.editingVersion,
          fields: {
            enabled: form.enabled,
            position: pos,
            intent_type: form.intentType,
            action: form.action,
            project_id: projectId,
            template_key: templateKey,
          },
        },
        "已更新意图规则。",
      );
    } else {
      await executeChange(
        {
          kind: "rule_create",
          rule: {
            enabled: form.enabled,
            position: pos,
            intent_type: form.intentType,
            scope: { kind: "all" },
            conditions: [],
            action: form.action,
            project_id: projectId,
            template_key: templateKey,
          },
        },
        "已新增意图规则。",
      );
    }
  };

  const toggleRule = (rule: IntentRuleItem, nextEnabled: boolean) => {
    void executeChange(
      {
        kind: "rule_update",
        rule_id: rule.id,
        expected_version: rule.version,
        fields: { enabled: nextEnabled },
      },
      nextEnabled ? "规则已启用。" : "规则已停用。",
    );
  };

  const deleteRule = (rule: IntentRuleItem) => {
    void executeChange(
      {
        kind: "rule_delete",
        rule_id: rule.id,
        expected_version: rule.version,
      },
      "规则已删除。",
    );
  };

  const typeOptions = data
    ? [
        { key: "any", name: "任意意图 (any)" },
        ...data.configurable_types.map((t) => ({ key: t.key, name: `${t.name} (${t.key})` })),
      ]
    : [{ key: "any", name: "任意意图 (any)" }];

  return (
    <Card className="min-w-0 space-y-4 p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-base font-semibold">意图规则（Intent Rules）</h2>
            {data && (
              <Badge variant={data.settings.enabled ? "success" : "outline"}>
                {data.settings.enabled ? "规则引擎已启用" : "规则引擎未启用"}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">
            按优先级顺序匹配识别到的意图，决定推送确认、自动建任务或仅记录；所有修改均经过版本化 Preview + Confirm 审计提交。
          </p>
        </div>
        {data && (
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={openCreate}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            新增规则
          </Button>
        )}
      </div>

      {loading && !data && <p role="status" className="text-sm text-muted-foreground">加载意图规则中…</p>}
      {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
      {notice && <p role="status" className="text-sm text-muted-foreground">{notice}</p>}

      {showForm && data && (
        <form onSubmit={(event) => void submitForm(event)} className="space-y-3 rounded-md border border-border bg-muted/20 p-4">
          <h3 className="text-sm font-medium">{form.editingId ? "编辑意图规则" : "新建意图规则"}</h3>
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="space-y-1">
              <label htmlFor={`${id}-type`} className="block text-xs font-medium text-muted-foreground">意图类型</label>
              <select
                id={`${id}-type`}
                value={form.intentType}
                disabled={busy}
                className={SELECT}
                onChange={(event) => setForm((f) => ({ ...f, intentType: event.target.value }))}
              >
                {typeOptions.map((opt) => (
                  <option key={opt.key} value={opt.key}>{opt.name}</option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-priority`} className="block text-xs font-medium text-muted-foreground">优先级（数字越小越先）</label>
              <Input
                id={`${id}-priority`}
                type="number"
                inputMode="numeric"
                min={1}
                value={form.position}
                disabled={busy}
                onChange={(event) => setForm((f) => ({ ...f, position: event.target.value }))}
              />
            </div>
            <div className="space-y-1">
              <label htmlFor={`${id}-action`} className="block text-xs font-medium text-muted-foreground">命中动作</label>
              <select
                id={`${id}-action`}
                value={form.action}
                disabled={busy}
                className={SELECT}
                onChange={(event) => setForm((f) => ({ ...f, action: event.target.value as IntentRuleAction }))}
              >
                <option value="push_for_confirmation">推送确认（push_for_confirmation）</option>
                <option value="create_task">自动建任务（create_task）</option>
                <option value="record_only">仅记录（record_only）</option>
              </select>
            </div>
          </div>

          {form.action !== "record_only" && (
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label htmlFor={`${id}-project`} className="block text-xs font-medium text-muted-foreground">目标项目（可选）</label>
                <select
                  id={`${id}-project`}
                  value={form.projectId}
                  disabled={busy}
                  className={SELECT}
                  onChange={(event) => setForm((f) => ({ ...f, projectId: event.target.value }))}
                >
                  <option value="">不限定项目</option>
                  {data.projects.map((p) => (
                    <option key={p.id} value={p.id}>{p.name} ({p.id})</option>
                  ))}
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-template`} className="block text-xs font-medium text-muted-foreground">工作流模板（可选）</label>
                <select
                  id={`${id}-template`}
                  value={form.templateKey}
                  disabled={busy}
                  className={SELECT}
                  onChange={(event) => setForm((f) => ({ ...f, templateKey: event.target.value }))}
                >
                  <option value="">不限定模板</option>
                  {data.templates.map((t) => (
                    <option key={t.workflow_key} value={t.workflow_key}>{t.workflow_key}</option>
                  ))}
                </select>
              </div>
            </div>
          )}

          <div className="flex min-h-11 items-center gap-3 text-sm">
            <Switch
              label="启用该规则"
              checked={form.enabled}
              disabled={busy}
              onChange={(enabled) => setForm((f) => ({ ...f, enabled }))}
            />
            <span>启用该规则</span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button type="submit" size="sm" disabled={busy}>
              {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
              {form.editingId ? "保存修改" : "创建规则"}
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setShowForm(false)}>
              取消
            </Button>
          </div>
        </form>
      )}

      {data && (
        <div className="space-y-2">
          {data.rules.length === 0 ? (
            <p className="text-xs text-muted-foreground">暂无自定义规则，所有意图当前走默认兜底策略。</p>
          ) : (
            <ul className="divide-y divide-border rounded-md border border-border">
              {data.rules.map((rule) => (
                <li key={rule.id} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2.5 text-sm">
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline" className="font-mono">#{rule.position}</Badge>
                      <span className="font-medium">{rule.intent_type}</span>
                      <Badge variant={rule.action === "create_task" ? "default" : "outline"}>
                        {ACTION_LABELS[rule.action]}
                      </Badge>
                      {!rule.enabled && <Badge variant="outline">已停用</Badge>}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      范围：{rule.scope.kind === "all" ? "全部授权会话" : `指定会话 (${rule.scope.chats.length})`}
                      {rule.project_id ? ` · 项目：${rule.project_id}` : ""}
                      {rule.template_key ? ` · 模板：${rule.template_key}` : ""}
                      {` · v${rule.version}`}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <Switch
                      label={`切换规则 ${rule.intent_type} 优先级 ${rule.position}`}
                      checked={rule.enabled}
                      disabled={busy}
                      onChange={(next) => toggleRule(rule, next)}
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label={`编辑规则 ${rule.intent_type}`}
                      disabled={busy}
                      onClick={() => openEdit(rule)}
                    >
                      <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label={`删除规则 ${rule.intent_type}`}
                      disabled={busy}
                      onClick={() => deleteRule(rule)}
                    >
                      <Trash2 className="h-3.5 w-3.5 text-destructive" aria-hidden="true" />
                    </Button>
                  </div>
                </li>
              ))}
            </ul>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-dashed border-border px-3 py-2 text-xs text-muted-foreground">
            <span>
              默认兜底（#{data.fallback.position}）：任意意图 → {ACTION_LABELS[data.fallback.action]}
            </span>
            <span className="font-mono">gen {data.generation}</span>
          </div>
        </div>
      )}

      {pendingPreview && (
        <ConfirmDialog title="确认意图规则风险声明" onClose={() => { if (!busy) setPendingPreview(null); }}>
          <div className="space-y-3 text-xs">
            <p className="text-muted-foreground">请勾选并确认以下风险项后提交变更：</p>
            {pendingPreview.required_acceptance.map((risk) => (
              <label key={risk} className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={acceptedRisks.includes(risk)}
                  onChange={(event) => {
                    setAcceptedRisks((prev) =>
                      event.target.checked ? [...prev, risk] : prev.filter((item) => item !== risk),
                    );
                  }}
                />
                <span className="font-mono">{risk}</span>
              </label>
            ))}
            <div className="flex gap-2 pt-2">
              <Button
                type="button"
                disabled={busy || acceptedRisks.length < pendingPreview.required_acceptance.length}
                onClick={() => void confirmPendingPreview()}
              >
                确认提交
              </Button>
              <Button type="button" variant="outline" disabled={busy} onClick={() => setPendingPreview(null)}>
                取消
              </Button>
            </div>
          </div>
        </ConfirmDialog>
      )}
    </Card>
  );
}
