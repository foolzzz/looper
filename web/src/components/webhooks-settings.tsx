import { useCallback, useEffect, useState } from "react";
import {
  Check,
  Copy,
  KeyRound,
  Play,
  Plus,
  RefreshCw,
  Trash2,
  Webhook,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  createWebhook,
  deleteWebhook,
  fetchWebhookDeliveries,
  fetchWebhooks,
  rotateWebhookSecret,
  testFireWebhook,
  updateWebhook,
  type WebhookDefinition,
  type WebhookDelivery,
  type WebhookDeliveryStatus,
  type WebhookTargetKind,
  type WebhookWhereOp,
  type WebhookWhereRule,
} from "@/lib/api-webhooks";
import { errorText } from "@/lib/use-action";

const WHERE_OPS: { value: WebhookWhereOp; label: string }[] = [
  { value: "eq", label: "等于 (eq)" },
  { value: "neq", label: "不等于 (neq)" },
  { value: "in", label: "在集合中 (in)" },
  { value: "contains", label: "包含 (contains)" },
  { value: "prefix", label: "前缀匹配 (prefix)" },
  { value: "exists", label: "字段存在 (exists)" },
];

interface DraftWhereRule {
  path: string;
  op: WebhookWhereOp;
  valueText: string;
}

interface WebhookFormState {
  editingId: string | null;
  webhookId: string;
  name: string;
  enabled: boolean;
  signatureHeader: string;
  targetKind: WebhookTargetKind;
  targetManagerId: string;
  targetProjectId: string;
  whereRules: DraftWhereRule[];
  pickPathsText: string;
  subjectFromText: string;
  promptTemplate: string;
}

const EMPTY_FORM: WebhookFormState = {
  editingId: null,
  webhookId: "",
  name: "",
  enabled: true,
  signatureHeader: "X-Hub-Signature-256",
  targetKind: "manager",
  targetManagerId: "manager",
  targetProjectId: "",
  whereRules: [],
  pickPathsText: "",
  subjectFromText: "",
  promptTemplate: "",
};

function parsePathList(text: string): string[] {
  return text
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function formatRuleValue(value: unknown): string {
  if (value === undefined) return "";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

function parseRuleValue(op: WebhookWhereOp, text: string): unknown {
  const trimmed = text.trim();
  if (op === "exists") {
    if (!trimmed) return true;
    return trimmed.toLowerCase() !== "false";
  }
  if (op === "in") {
    if (!trimmed) return [];
    if (trimmed.startsWith("[")) {
      return JSON.parse(trimmed);
    }
    return trimmed
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  if (trimmed === "true") return true;
  if (trimmed === "false") return false;
  if (trimmed !== "" && /^-?\d+(?:\.\d+)?$/.test(trimmed)) {
    return Number(trimmed);
  }
  return trimmed;
}

function formFromWebhook(webhook: WebhookDefinition): WebhookFormState {
  return {
    editingId: webhook.webhook_id,
    webhookId: webhook.webhook_id,
    name: webhook.name,
    enabled: webhook.enabled,
    signatureHeader: webhook.signature_header,
    targetKind: webhook.target_kind,
    targetManagerId: webhook.target_manager_id || "manager",
    targetProjectId: webhook.target_project_id || "",
    whereRules: webhook.where_rules.map((r) => ({
      path: r.path,
      op: r.op,
      valueText: formatRuleValue(r.value),
    })),
    pickPathsText: webhook.pick_paths.join(", "),
    subjectFromText: webhook.subject_from.join(", "),
    promptTemplate: webhook.prompt_template,
  };
}

function deliveryStatusBadge(status: WebhookDeliveryStatus) {
  switch (status) {
    case "accepted":
      return <Badge variant="outline" className="text-primary">已接收</Badge>;
    case "folded":
      return <Badge variant="default">已折叠</Badge>;
    case "filtered":
      return <Badge variant="outline">已过滤</Badge>;
    case "duplicate":
      return <Badge variant="outline">重复忽略</Badge>;
    case "failed":
      return <Badge variant="destructive">失败</Badge>;
  }
}

export function WebhooksSettingsSection() {
  const [webhooks, setWebhooks] = useState<WebhookDefinition[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState<WebhookFormState>(EMPTY_FORM);
  const [formError, setFormError] = useState<string | null>(null);
  const [revealedSecret, setRevealedSecret] = useState<{ webhookId: string; secret: string } | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [selectedWebhookId, setSelectedWebhookId] = useState<string | null>(null);
  const [deliveries, setDeliveries] = useState<WebhookDelivery[]>([]);
  const [deliveriesLoading, setDeliveriesLoading] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const loadWebhooks = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const items = await fetchWebhooks(signal);
      setWebhooks(items);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") {
        setError(errorText(err));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  const loadDeliveries = useCallback(async (webhookId: string, signal?: AbortSignal) => {
    setDeliveriesLoading(true);
    try {
      const rows = await fetchWebhookDeliveries({ webhook_id: webhookId, limit: 30 }, signal);
      setDeliveries(rows);
    } catch (err) {
      if ((err as Error)?.name !== "AbortError") {
        setError(errorText(err));
      }
    } finally {
      setDeliveriesLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadWebhooks(controller.signal);
    return () => controller.abort();
  }, [loadWebhooks]);

  useEffect(() => {
    if (!selectedWebhookId) {
      setDeliveries([]);
      return;
    }
    const controller = new AbortController();
    void loadDeliveries(selectedWebhookId, controller.signal);
    return () => controller.abort();
  }, [selectedWebhookId, loadDeliveries]);

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((curr) => (curr === key ? null : curr)), 2000);
    } catch {
      setNotice("复制失败，请手动选中复制。");
    }
  };

  const openCreateForm = () => {
    setForm(EMPTY_FORM);
    setFormError(null);
    setShowForm(true);
  };

  const openEditForm = (webhook: WebhookDefinition) => {
    setForm(formFromWebhook(webhook));
    setFormError(null);
    setShowForm(true);
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setFormError(null);
    const name = form.name.trim();
    if (!name) {
      setFormError("请填写 Webhook 名称");
      return;
    }
    if (form.targetKind === "task" && !form.targetProjectId.trim()) {
      setFormError("目标为项目任务时必须填写项目 ID");
      return;
    }

    let whereRules: WebhookWhereRule[] = [];
    try {
      whereRules = form.whereRules
        .filter((rule) => rule.path.trim() !== "")
        .map((rule) => ({
          path: rule.path.trim(),
          op: rule.op,
          value: parseRuleValue(rule.op, rule.valueText),
        }));
    } catch {
      setFormError("过滤规则中的值格式无效");
      return;
    }

    const pickPaths = parsePathList(form.pickPathsText);
    const subjectFrom = parsePathList(form.subjectFromText);
    setBusyId("form");
    try {
      if (form.editingId) {
        await updateWebhook({
          webhook_id: form.editingId,
          name,
          enabled: form.enabled,
          signature_header: form.signatureHeader.trim() || "X-Hub-Signature-256",
          where_rules: whereRules,
          pick_paths: pickPaths,
          subject_from: subjectFrom,
          target_kind: form.targetKind,
          target_manager_id: form.targetManagerId.trim() || "manager",
          target_project_id: form.targetKind === "task" ? form.targetProjectId.trim() : null,
          prompt_template: form.promptTemplate,
        });
        setNotice(`已更新 Webhook「${name}」`);
      } else {
        const created = await createWebhook({
          ...(form.webhookId.trim() ? { webhook_id: form.webhookId.trim() } : {}),
          name,
          enabled: form.enabled,
          signature_header: form.signatureHeader.trim() || "X-Hub-Signature-256",
          where_rules: whereRules,
          pick_paths: pickPaths,
          subject_from: subjectFrom,
          target_kind: form.targetKind,
          target_manager_id: form.targetManagerId.trim() || "manager",
          target_project_id: form.targetKind === "task" ? form.targetProjectId.trim() : null,
          prompt_template: form.promptTemplate,
        });
        setRevealedSecret({
          webhookId: created.webhook.webhook_id,
          secret: created.signing_secret,
        });
        setNotice(`已创建 Webhook「${created.webhook.name}」，请妥善保存下方一次性签名密钥`);
      }
      setShowForm(false);
      await loadWebhooks();
    } catch (err) {
      setFormError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleToggleEnabled = async (webhook: WebhookDefinition) => {
    setBusyId(webhook.webhook_id);
    setError(null);
    try {
      await updateWebhook({ webhook_id: webhook.webhook_id, enabled: !webhook.enabled });
      await loadWebhooks();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleRotateSecret = async (webhook: WebhookDefinition) => {
    setBusyId(webhook.webhook_id);
    setError(null);
    try {
      const rotated = await rotateWebhookSecret(webhook.webhook_id);
      setRevealedSecret({
        webhookId: rotated.webhook.webhook_id,
        secret: rotated.signing_secret,
      });
      setNotice(`已轮换「${webhook.name}」的签名密钥，旧密钥已立即失效`);
      await loadWebhooks();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (webhook: WebhookDefinition) => {
    setBusyId(webhook.webhook_id);
    setError(null);
    try {
      await deleteWebhook(webhook.webhook_id);
      if (selectedWebhookId === webhook.webhook_id) setSelectedWebhookId(null);
      if (revealedSecret?.webhookId === webhook.webhook_id) setRevealedSecret(null);
      setNotice(`已删除 Webhook「${webhook.name}」`);
      await loadWebhooks();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const handleTestFire = async (webhook: WebhookDefinition) => {
    setBusyId(webhook.webhook_id);
    setError(null);
    try {
      const res = await testFireWebhook({ webhook_id: webhook.webhook_id });
      setNotice(
        `测试触发完成：status=${res.status}（HTTP ${res.http_status}）${res.target_ref ? ` · ${res.target_ref}` : ""}`,
      );
      setSelectedWebhookId(webhook.webhook_id);
      await loadDeliveries(webhook.webhook_id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const addWhereRule = () => {
    if (form.whereRules.length >= 8) return;
    setForm((prev) => ({
      ...prev,
      whereRules: [...prev.whereRules, { path: "", op: "eq", valueText: "" }],
    }));
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle className="flex items-center gap-2 text-base">
              <Webhook className="h-4 w-4 text-primary" aria-hidden="true" />
              入站 Webhooks 网关
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              通过 HMAC-SHA256 验签接收外部事件，按 where 过滤、pick 裁剪与 subjectFrom 主题折叠自动路由到管家会话或项目任务。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" onClick={() => void loadWebhooks()} disabled={loading}>
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              刷新
            </Button>
            <Button type="button" size="sm" onClick={openCreateForm}>
              <Plus className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
              新建 Webhook
            </Button>
          </div>
        </CardHeader>

        <CardContent className="space-y-4">
          {error && (
            <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              {error}
            </div>
          )}

          {notice && (
            <div className="flex items-center justify-between gap-2 rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-foreground">
              <span>{notice}</span>
              <button
                type="button"
                aria-label="关闭提示"
                onClick={() => setNotice(null)}
                className="text-muted-foreground hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          )}

          {revealedSecret && (
            <div
              data-webhook-secret-banner=""
              className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-3 text-xs"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-foreground">
                  一次性签名密钥（仅展示一次，关闭后无法再次查看）：{revealedSecret.webhookId}
                </span>
                <button
                  type="button"
                  aria-label="关闭密钥提示"
                  onClick={() => setRevealedSecret(null)}
                  className="text-muted-foreground hover:text-foreground"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <code className="rounded bg-background px-2 py-1 font-mono text-xs break-all">
                  {revealedSecret.secret}
                </code>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => void copyText("secret", revealedSecret.secret)}
                >
                  {copiedKey === "secret" ? (
                    <>
                      <Check className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      已复制
                    </>
                  ) : (
                    <>
                      <Copy className="mr-1 h-3.5 w-3.5" aria-hidden="true" />
                      复制密钥
                    </>
                  )}
                </Button>
              </div>
            </div>
          )}

          {showForm && (
            <form onSubmit={handleSave} className="space-y-3 rounded-lg border border-border bg-muted/20 p-4">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-medium">
                  {form.editingId ? `编辑 Webhook（${form.editingId}）` : "新建入站 Webhook"}
                </h3>
                <Button type="button" size="sm" variant="ghost" onClick={() => setShowForm(false)}>
                  取消
                </Button>
              </div>

              {formError && (
                <p role="alert" className="text-xs text-destructive">
                  {formError}
                </p>
              )}

              <div className="grid gap-3 sm:grid-cols-2">
                <label className="space-y-1 text-xs">
                  <span className="font-medium">名称</span>
                  <Input
                    value={form.name}
                    onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
                    placeholder="例如：GitHub PR 告警"
                    required
                  />
                </label>

                {!form.editingId && (
                  <label className="space-y-1 text-xs">
                    <span className="font-medium">Webhook ID（可选，留空自动生成）</span>
                    <Input
                      value={form.webhookId}
                      onChange={(e) => setForm((prev) => ({ ...prev, webhookId: e.target.value }))}
                      placeholder="例如：github-pr-events"
                      className="font-mono"
                    />
                  </label>
                )}

                <label className="space-y-1 text-xs">
                  <span className="font-medium">目标类型</span>
                  <select
                    aria-label="目标类型"
                    value={form.targetKind}
                    onChange={(e) =>
                      setForm((prev) => ({ ...prev, targetKind: e.target.value as WebhookTargetKind }))
                    }
                    className="flex h-9 w-full rounded-md border border-input bg-background px-3 py-1 text-xs shadow-sm"
                  >
                    <option value="manager">管家会话 (manager)</option>
                    <option value="task">项目任务 (task)</option>
                  </select>
                </label>

                <label className="space-y-1 text-xs">
                  <span className="font-medium">签名请求头</span>
                  <Input
                    value={form.signatureHeader}
                    onChange={(e) => setForm((prev) => ({ ...prev, signatureHeader: e.target.value }))}
                    className="font-mono"
                  />
                </label>

                <label className="space-y-1 text-xs">
                  <span className="font-medium">目标 Manager ID</span>
                  <Input
                    value={form.targetManagerId}
                    onChange={(e) => setForm((prev) => ({ ...prev, targetManagerId: e.target.value }))}
                    className="font-mono"
                  />
                </label>

                {form.targetKind === "task" && (
                  <label className="space-y-1 text-xs">
                    <span className="font-medium">目标项目 ID</span>
                    <Input
                      value={form.targetProjectId}
                      onChange={(e) => setForm((prev) => ({ ...prev, targetProjectId: e.target.value }))}
                      placeholder="例如：proj-main"
                      className="font-mono"
                      required
                    />
                  </label>
                )}
              </div>

              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium">where 过滤规则（最多 8 条，全部满足才放行）</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={addWhereRule}
                    disabled={form.whereRules.length >= 8}
                  >
                    添加规则
                  </Button>
                </div>
                {form.whereRules.map((rule, idx) => (
                  <div key={idx} className="grid gap-2 sm:grid-cols-[1fr_10rem_1fr_auto]">
                    <Input
                      aria-label={`规则 ${idx + 1} 路径`}
                      placeholder="点路径，如 action"
                      value={rule.path}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          whereRules: prev.whereRules.map((item, i) =>
                            i === idx ? { ...item, path: e.target.value } : item,
                          ),
                        }))
                      }
                      className="font-mono text-xs"
                    />
                    <select
                      aria-label={`规则 ${idx + 1} 操作符`}
                      value={rule.op}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          whereRules: prev.whereRules.map((item, i) =>
                            i === idx ? { ...item, op: e.target.value as WebhookWhereOp } : item,
                          ),
                        }))
                      }
                      className="flex h-9 rounded-md border border-input bg-background px-2 text-xs"
                    >
                      {WHERE_OPS.map((op) => (
                        <option key={op.value} value={op.value}>
                          {op.label}
                        </option>
                      ))}
                    </select>
                    <Input
                      aria-label={`规则 ${idx + 1} 期望值`}
                      placeholder={rule.op === "in" ? "逗号分隔或 JSON 数组" : "匹配值"}
                      value={rule.valueText}
                      onChange={(e) =>
                        setForm((prev) => ({
                          ...prev,
                          whereRules: prev.whereRules.map((item, i) =>
                            i === idx ? { ...item, valueText: e.target.value } : item,
                          ),
                        }))
                      }
                      className="font-mono text-xs"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label={`删除规则 ${idx + 1}`}
                      onClick={() =>
                        setForm((prev) => ({
                          ...prev,
                          whereRules: prev.whereRules.filter((_, i) => i !== idx),
                        }))
                      }
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
              </div>

              <div className="grid gap-3 sm:grid-cols-2">
                <label className="space-y-1 text-xs">
                  <span className="font-medium">pick 字段裁剪（逗号或换行分隔，最多 24 个路径）</span>
                  <Input
                    value={form.pickPathsText}
                    onChange={(e) => setForm((prev) => ({ ...prev, pickPathsText: e.target.value }))}
                    placeholder="action, repository.full_name, pull_request.title"
                    className="font-mono text-xs"
                  />
                </label>

                <label className="space-y-1 text-xs">
                  <span className="font-medium">subjectFrom 主题折叠路径（逗号或换行分隔）</span>
                  <Input
                    value={form.subjectFromText}
                    onChange={(e) => setForm((prev) => ({ ...prev, subjectFromText: e.target.value }))}
                    placeholder="repository.full_name, pull_request.number"
                    className="font-mono text-xs"
                  />
                </label>
              </div>

              <label className="block space-y-1 text-xs">
                <span className="font-medium">前置提示词模板（可选）</span>
                <textarea
                  rows={2}
                  value={form.promptTemplate}
                  onChange={(e) => setForm((prev) => ({ ...prev, promptTemplate: e.target.value }))}
                  placeholder="收到事件后给管家/任务的说明，外部负载会自动附在不可信围栏内。"
                  className="w-full rounded-md border border-input bg-background px-3 py-2 text-xs shadow-sm"
                />
              </label>

              <div className="flex items-center justify-end gap-2">
                <Button type="submit" size="sm" disabled={busyId === "form"}>
                  {form.editingId ? "保存修改" : "创建 Webhook"}
                </Button>
              </div>
            </form>
          )}

          {loading ? (
            <p className="text-xs text-muted-foreground">正在加载 Webhooks…</p>
          ) : webhooks.length === 0 ? (
            <p className="rounded-md border border-dashed border-border p-4 text-center text-xs text-muted-foreground">
              尚未配置任何入站 Webhook，点击上方「新建 Webhook」开始接入外部事件流。
            </p>
          ) : (
            <ul className="space-y-3">
              {webhooks.map((wh) => {
                const isBusy = busyId === wh.webhook_id;
                const endpointUrl =
                  typeof window !== "undefined"
                    ? `${window.location.origin}${wh.endpoint_path}`
                    : wh.endpoint_path;
                return (
                  <li key={wh.webhook_id} className="space-y-2 rounded-lg border border-border bg-background/60 p-3">
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-medium">{wh.name}</span>
                          <Badge variant={wh.enabled ? "success" : "outline"}>
                            {wh.enabled ? "已启用" : "已停用"}
                          </Badge>
                          <Badge variant="outline" className="font-mono text-[11px]">
                            {wh.target_kind === "task"
                              ? `task:${wh.target_project_id ?? "-"}`
                              : `manager:${wh.target_manager_id}`}
                          </Badge>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]">
                            POST {wh.endpoint_path}
                          </code>
                          <button
                            type="button"
                            className="inline-flex items-center gap-1 text-[11px] text-muted-foreground hover:text-foreground"
                            onClick={() => void copyText(`url:${wh.webhook_id}`, endpointUrl)}
                          >
                            {copiedKey === `url:${wh.webhook_id}` ? "已复制地址" : "复制地址"}
                          </button>
                          <span>· 密钥提示 {wh.secret_hint || "—"}</span>
                          <span>· 签名头 {wh.signature_header}</span>
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          where: {wh.where_rules.length} 条 · pick: {wh.pick_paths.length} 路径 · subjectFrom:{" "}
                          {wh.subject_from.length > 0 ? wh.subject_from.join(", ") : "未设置"}
                        </p>
                      </div>

                      <div className="flex flex-wrap items-center gap-1.5">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={isBusy || !wh.enabled}
                          onClick={() => void handleTestFire(wh)}
                        >
                          <Play className="mr-1 h-3 w-3" aria-hidden="true" />
                          测试触发
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant={selectedWebhookId === wh.webhook_id ? "default" : "outline"}
                          onClick={() =>
                            setSelectedWebhookId((curr) => (curr === wh.webhook_id ? null : wh.webhook_id))
                          }
                        >
                          投递记录
                        </Button>
                        <Button type="button" size="sm" variant="outline" disabled={isBusy} onClick={() => openEditForm(wh)}>
                          编辑
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={isBusy}
                          onClick={() => void handleRotateSecret(wh)}
                        >
                          <KeyRound className="mr-1 h-3 w-3" aria-hidden="true" />
                          轮换密钥
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={isBusy}
                          onClick={() => void handleToggleEnabled(wh)}
                        >
                          {wh.enabled ? "停用" : "启用"}
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={isBusy}
                          aria-label={`删除 ${wh.name}`}
                          onClick={() => void handleDelete(wh)}
                        >
                          <Trash2 className="h-3.5 w-3.5 text-destructive" />
                        </Button>
                      </div>
                    </div>

                    {selectedWebhookId === wh.webhook_id && (
                      <div className="mt-2 space-y-2 border-t border-border/60 pt-2">
                        <div className="flex items-center justify-between text-xs">
                          <span className="font-medium">近期投递记录（{wh.webhook_id}）</span>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={deliveriesLoading}
                            onClick={() => void loadDeliveries(wh.webhook_id)}
                          >
                            刷新记录
                          </Button>
                        </div>
                        {deliveriesLoading ? (
                          <p className="text-xs text-muted-foreground">正在加载投递记录…</p>
                        ) : deliveries.length === 0 ? (
                          <p className="text-xs text-muted-foreground">暂无投递记录。</p>
                        ) : (
                          <ul className="space-y-1.5">
                            {deliveries.map((item) => (
                              <li
                                key={item.delivery_id}
                                className="flex flex-wrap items-center justify-between gap-2 rounded border border-border/60 bg-muted/20 px-2.5 py-1.5 text-xs"
                              >
                                <div className="flex flex-wrap items-center gap-2 min-w-0">
                                  {deliveryStatusBadge(item.status)}
                                  <span className="font-mono text-[11px]">{item.delivery_id}</span>
                                  {item.subject_key && (
                                    <span className="truncate text-[11px] text-muted-foreground">
                                      subject: {item.subject_key}
                                    </span>
                                  )}
                                  {item.target_ref && (
                                    <code className="rounded bg-background px-1 text-[11px]">{item.target_ref}</code>
                                  )}
                                  {item.error && <span className="text-destructive">{item.error}</span>}
                                </div>
                                <span className="tabular-nums text-[11px] text-muted-foreground">
                                  {item.received_at ? new Date(item.received_at).toLocaleString() : "—"}
                                </span>
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
