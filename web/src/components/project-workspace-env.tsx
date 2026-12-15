import { useCallback, useEffect, useId, useState } from "react";
import { CheckCircle2, Loader2, Play, RefreshCw, Server, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  fetchProjectWorkspaceEnv,
  listWorkspaceEnvInstances,
  provisionWorkspaceEnvTest,
  reapWorkspaceEnvInstance,
  updateProjectWorkspaceEnv,
  type WorkspaceEnvConfig,
  type WorkspaceEnvInstance,
  type WorkspaceEnvInstanceState,
  type WorkspaceEnvProviderKind,
  type WorkspaceEnvProvisionResult,
  type WorkspaceEnvRepoYamlSummary,
} from "@/lib/api";

const PROVIDER_OPTIONS: { value: WorkspaceEnvProviderKind; label: string }[] = [
  { value: "local", label: "本地宿主（local）" },
  { value: "ssh_devbox", label: "SSH / 云 DevBox（ssh_devbox）" },
  { value: "recipe", label: "自定义 Shell Recipe（recipe）" },
];

const STATE_VARIANT: Record<
  WorkspaceEnvInstanceState,
  "default" | "success" | "warning" | "destructive" | "outline"
> = {
  provisioning: "default",
  ready: "success",
  suspended: "warning",
  destroying: "warning",
  destroyed: "outline",
  failed: "destructive",
};

const STATE_LABEL: Record<WorkspaceEnvInstanceState, string> = {
  provisioning: "创建中",
  ready: "就绪",
  suspended: "已挂起",
  destroying: "回收中",
  destroyed: "已回收",
  failed: "失败",
};

interface EnvDraft {
  hooks_enabled: boolean;
  copy_files_text: string;
  setup_command: string;
  teardown_command: string;
  hook_timeout_seconds: string;
  provider_kind: WorkspaceEnvProviderKind;
  ssh_host: string;
  remote_workdir: string;
  create_command: string;
  resume_command: string;
  suspend_command: string;
  destroy_command: string;
}

function toDraft(cfg: WorkspaceEnvConfig): EnvDraft {
  return {
    hooks_enabled: cfg.hooks_enabled,
    copy_files_text: cfg.copy_files.join("\n"),
    setup_command: cfg.setup_command,
    teardown_command: cfg.teardown_command,
    hook_timeout_seconds: String(cfg.hook_timeout_seconds),
    provider_kind: cfg.provider_kind,
    ssh_host: cfg.ssh_host,
    remote_workdir: cfg.remote_workdir,
    create_command: cfg.create_command,
    resume_command: cfg.resume_command,
    suspend_command: cfg.suspend_command,
    destroy_command: cfg.destroy_command,
  };
}

function parseCopyFiles(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

function isDirty(draft: EnvDraft, saved: WorkspaceEnvConfig): boolean {
  const timeout = Number(draft.hook_timeout_seconds);
  return (
    draft.hooks_enabled !== saved.hooks_enabled ||
    JSON.stringify(parseCopyFiles(draft.copy_files_text)) !== JSON.stringify(saved.copy_files) ||
    draft.setup_command !== saved.setup_command ||
    draft.teardown_command !== saved.teardown_command ||
    timeout !== saved.hook_timeout_seconds ||
    draft.provider_kind !== saved.provider_kind ||
    draft.ssh_host !== saved.ssh_host ||
    draft.remote_workdir !== saved.remote_workdir ||
    draft.create_command !== saved.create_command ||
    draft.resume_command !== saved.resume_command ||
    draft.suspend_command !== saved.suspend_command ||
    draft.destroy_command !== saved.destroy_command
  );
}

function endpointSummary(instance: WorkspaceEnvInstance): string {
  const meta = instance.endpoint_meta ?? {};
  const parts: string[] = [];
  if (typeof meta.ssh_host === "string" && meta.ssh_host) parts.push(meta.ssh_host);
  if (typeof meta.remote_workdir === "string" && meta.remote_workdir) parts.push(meta.remote_workdir);
  else if (typeof meta.workdir === "string" && meta.workdir) parts.push(meta.workdir);
  return parts.join(" · ");
}

export function ProjectWorkspaceEnvCard({ projectId }: { projectId: string }) {
  const id = useId();
  const [config, setConfig] = useState<WorkspaceEnvConfig | null>(null);
  const [repoYaml, setRepoYaml] = useState<WorkspaceEnvRepoYamlSummary | null>(null);
  const [draft, setDraft] = useState<EnvDraft | null>(null);
  const [instances, setInstances] = useState<WorkspaceEnvInstance[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saving, setSaving] = useState(false);
  const [savedNotice, setSavedNotice] = useState(false);
  const [actionError, setActionError] = useState("");
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<WorkspaceEnvProvisionResult | null>(null);
  const [reapingId, setReapingId] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    try {
      const [envResp, instResp] = await Promise.all([
        fetchProjectWorkspaceEnv(projectId),
        listWorkspaceEnvInstances({ project_id: projectId, include_destroyed: true, limit: 25 }),
      ]);
      setConfig(envResp.config);
      setRepoYaml(envResp.repo_yaml);
      setDraft(toDraft(envResp.config));
      setInstances(instResp);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const reloadInstances = useCallback(async () => {
    try {
      const rows = await listWorkspaceEnvInstances({ project_id: projectId, include_destroyed: true, limit: 25 });
      setInstances(rows);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    }
  }, [projectId]);

  const updateField = <K extends keyof EnvDraft>(key: K, value: EnvDraft[K]) => {
    setDraft((prev) => (prev ? { ...prev, [key]: value } : prev));
    setSavedNotice(false);
    setActionError("");
  };

  const handleSave = async () => {
    if (!draft || !config || saving) return;
    const parsedTimeout = Number.parseInt(draft.hook_timeout_seconds, 10);
    if (!Number.isFinite(parsedTimeout) || parsedTimeout < 5 || parsedTimeout > 1800) {
      setActionError("钩子超时秒数需在 5 到 1800 之间。");
      return;
    }
    setSaving(true);
    setActionError("");
    setSavedNotice(false);
    try {
      const updated = await updateProjectWorkspaceEnv(projectId, {
        hooks_enabled: draft.hooks_enabled,
        copy_files: parseCopyFiles(draft.copy_files_text),
        setup_command: draft.setup_command,
        teardown_command: draft.teardown_command,
        hook_timeout_seconds: parsedTimeout,
        provider_kind: draft.provider_kind,
        ssh_host: draft.ssh_host.trim(),
        remote_workdir: draft.remote_workdir.trim(),
        create_command: draft.create_command,
        resume_command: draft.resume_command,
        suspend_command: draft.suspend_command,
        destroy_command: draft.destroy_command,
      });
      setConfig(updated);
      setDraft(toDraft(updated));
      setSavedNotice(true);
      const refreshed = await fetchProjectWorkspaceEnv(projectId);
      setRepoYaml(refreshed.repo_yaml);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const handleProvisionTest = async () => {
    if (testing) return;
    setTesting(true);
    setActionError("");
    setTestResult(null);
    try {
      const res = await provisionWorkspaceEnvTest(projectId);
      setTestResult(res);
      await reloadInstances();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
      await reloadInstances();
    } finally {
      setTesting(false);
    }
  };

  const handleReap = async (instanceId: string) => {
    if (reapingId) return;
    setReapingId(instanceId);
    setActionError("");
    try {
      const res = await reapWorkspaceEnvInstance(instanceId);
      if (!res.ok && res.error) {
        setActionError(`回收失败：${res.error}`);
      }
      await reloadInstances();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err));
    } finally {
      setReapingId(null);
    }
  };

  const dirty = !!(draft && config && isDirty(draft, config));
  const activeCount = instances.filter((item) => item.state !== "destroyed").length;

  return (
    <section
      aria-labelledby={`${id}-title`}
      className="space-y-4 rounded-lg border border-border bg-card px-5 py-4"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Server className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
          <h2 id={`${id}-title`} className="text-sm font-semibold">
            Worktree 钩子与执行环境（本地 / SSH &amp; 云 DevBox / 自定义 Recipe）
          </h2>
        </div>
        <Badge variant="outline" className="text-xs tabular-nums">
          活跃实例 {activeCount}
        </Badge>
      </div>

      {loading ? (
        <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-label="Loading" />
          <span>加载工作区环境配置…</span>
        </div>
      ) : loadError ? (
        <div className="flex items-center justify-between gap-2">
          <p role="alert" className="text-xs text-destructive">{loadError}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void loadAll()}>
            重试
          </Button>
        </div>
      ) : draft && config ? (
        <>
          <div className="space-y-3 rounded-md border border-border px-3.5 py-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label className="flex items-center gap-2 text-xs font-medium text-foreground">
                <Switch
                  checked={draft.hooks_enabled}
                  label="启用 Worktree 生命周期钩子"
                  disabled={saving}
                  onChange={(value) => updateField("hooks_enabled", value)}
                />
                <span>启用 Worktree 生命周期钩子（显式 Opt-in）</span>
              </label>
              {repoYaml?.found && !repoYaml.error && (
                <Badge variant="outline" className="font-mono text-xs">
                  仓库回退：{repoYaml.source}
                </Badge>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              默认关闭；关闭时绝不读取仓库内 <code className="font-mono">.looper/workspace.yaml</code> 或执行任何钩子命令。
            </p>
            {repoYaml?.error && (
              <p role="alert" className="text-xs text-destructive">
                仓库 workspace.yaml 校验异常：{repoYaml.error}
              </p>
            )}

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label htmlFor={`${id}-copy-files`} className="text-xs font-medium text-muted-foreground">
                  copy_files（每行一个相对路径，最多 32 个 / 10 MiB）
                </label>
                <textarea
                  id={`${id}-copy-files`}
                  value={draft.copy_files_text}
                  disabled={saving}
                  rows={3}
                  placeholder={".env.local\nconfig/local.json"}
                  onChange={(e) => updateField("copy_files_text", e.target.value)}
                  className="w-full resize-y rounded-md border border-input bg-transparent px-3 py-2 font-mono text-xs text-foreground shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                />
              </div>
              <div className="space-y-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-timeout`} className="text-xs font-medium text-muted-foreground">
                    超时秒数（5–1800）
                  </label>
                  <Input
                    id={`${id}-timeout`}
                    type="number"
                    min={5}
                    max={1800}
                    value={draft.hook_timeout_seconds}
                    disabled={saving}
                    onChange={(e) => updateField("hook_timeout_seconds", e.target.value)}
                    className="font-mono"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-setup`} className="text-xs font-medium text-muted-foreground">
                    setup_command（创建 worktree 后执行）
                  </label>
                  <Input
                    id={`${id}-setup`}
                    value={draft.setup_command}
                    disabled={saving}
                    placeholder="npm ci --prefer-offline"
                    onChange={(e) => updateField("setup_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-teardown`} className="text-xs font-medium text-muted-foreground">
                    teardown_command（清理 worktree 前执行）
                  </label>
                  <Input
                    id={`${id}-teardown`}
                    value={draft.teardown_command}
                    disabled={saving}
                    placeholder="rm -rf .tmp-cache"
                    onChange={(e) => updateField("teardown_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
              </div>
            </div>
          </div>

          <div className="space-y-3 rounded-md border border-border px-3.5 py-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label htmlFor={`${id}-provider`} className="text-xs font-medium text-muted-foreground">
                  执行环境提供器（provider_kind）
                </label>
                <select
                  id={`${id}-provider`}
                  value={draft.provider_kind}
                  disabled={saving}
                  onChange={(e) => updateField("provider_kind", e.target.value as WorkspaceEnvProviderKind)}
                  className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm text-foreground pointer-coarse:h-11 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                >
                  {PROVIDER_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
              <div className="space-y-1">
                <label htmlFor={`${id}-workdir`} className="text-xs font-medium text-muted-foreground">
                  remote_workdir（远端/目标工作目录）
                </label>
                <Input
                  id={`${id}-workdir`}
                  value={draft.remote_workdir}
                  disabled={saving}
                  placeholder="/workspace/project"
                  onChange={(e) => updateField("remote_workdir", e.target.value)}
                  className="font-mono text-xs"
                />
              </div>
            </div>

            {draft.provider_kind === "ssh_devbox" && (
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-ssh-host`} className="text-xs font-medium text-muted-foreground">
                    ssh_host（如 dev@box.example.com）
                  </label>
                  <Input
                    id={`${id}-ssh-host`}
                    value={draft.ssh_host}
                    disabled={saving}
                    placeholder="dev@devbox.example.com"
                    onChange={(e) => updateField("ssh_host", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-ssh-destroy`} className="text-xs font-medium text-muted-foreground">
                    destroy_command（可选远端回收命令）
                  </label>
                  <Input
                    id={`${id}-ssh-destroy`}
                    value={draft.destroy_command}
                    disabled={saving}
                    placeholder="留空则回收仅更新账本"
                    onChange={(e) => updateField("destroy_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
              </div>
            )}

            {draft.provider_kind === "recipe" && (
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1">
                  <label htmlFor={`${id}-create`} className="text-xs font-medium text-muted-foreground">
                    create_command *
                  </label>
                  <Input
                    id={`${id}-create`}
                    value={draft.create_command}
                    disabled={saving}
                    placeholder="devbox create --id $LOOPER_ENV_INSTANCE_ID"
                    onChange={(e) => updateField("create_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-destroy`} className="text-xs font-medium text-muted-foreground">
                    destroy_command
                  </label>
                  <Input
                    id={`${id}-destroy`}
                    value={draft.destroy_command}
                    disabled={saving}
                    placeholder="devbox destroy --id $LOOPER_ENV_INSTANCE_ID"
                    onChange={(e) => updateField("destroy_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-resume`} className="text-xs font-medium text-muted-foreground">
                    resume_command
                  </label>
                  <Input
                    id={`${id}-resume`}
                    value={draft.resume_command}
                    disabled={saving}
                    placeholder="devbox start --id $LOOPER_ENV_INSTANCE_ID"
                    onChange={(e) => updateField("resume_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor={`${id}-suspend`} className="text-xs font-medium text-muted-foreground">
                    suspend_command
                  </label>
                  <Input
                    id={`${id}-suspend`}
                    value={draft.suspend_command}
                    disabled={saving}
                    placeholder="devbox stop --id $LOOPER_ENV_INSTANCE_ID"
                    onChange={(e) => updateField("suspend_command", e.target.value)}
                    className="font-mono text-xs"
                  />
                </div>
              </div>
            )}

            {actionError && (
              <p role="alert" className="text-xs text-destructive">
                {actionError}
              </p>
            )}

            {testResult && (
              <div
                role="status"
                className="space-y-1 rounded-md border border-border bg-muted/40 px-3 py-2 text-xs"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={testResult.ok ? "success" : "destructive"}>
                    {testResult.ok ? "测试通过" : "测试失败"}
                  </Badge>
                  <span className="font-mono text-muted-foreground">{testResult.instance.instance_id}</span>
                  <span className="tabular-nums text-muted-foreground">{testResult.duration_ms} ms</span>
                </div>
                {testResult.error && <p className="text-destructive">{testResult.error}</p>}
                {testResult.stdout && (
                  <pre className="max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[11px] text-foreground/80">
                    {testResult.stdout}
                  </pre>
                )}
              </div>
            )}

            <div className="flex flex-wrap items-center justify-end gap-2">
              {savedNotice && !dirty && (
                <span role="status" className="mr-auto flex items-center gap-1 text-xs text-success">
                  <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />
                  已保存工作区环境配置
                </span>
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving || testing || dirty}
                title={dirty ? "请先保存配置再测试连通" : undefined}
                onClick={() => void handleProvisionTest()}
              >
                {testing ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                ) : (
                  <Play className="h-3.5 w-3.5" aria-hidden="true" />
                )}
                测试连通/建环境
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={saving || !dirty}
                onClick={() => void handleSave()}
              >
                {saving && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
                保存配置
              </Button>
            </div>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-xs font-semibold text-muted-foreground">
                环境实例账本（workspace_env_instances）
              </h3>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => void reloadInstances()}
                aria-label="刷新实例列表"
              >
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                刷新
              </Button>
            </div>
            {instances.length === 0 ? (
              <p className="text-xs text-muted-foreground">暂无环境实例记录。</p>
            ) : (
              <ul className="divide-y divide-border rounded-md border border-border">
                {instances.map((inst) => {
                  const summary = endpointSummary(inst);
                  const canReap = inst.state !== "destroyed";
                  return (
                    <li
                      key={inst.instance_id}
                      className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge variant={STATE_VARIANT[inst.state]}>{STATE_LABEL[inst.state]}</Badge>
                          <span className="font-mono font-medium text-foreground">{inst.instance_id}</span>
                          <span className="font-mono text-muted-foreground">{inst.provider_kind}</span>
                          {inst.task_id && (
                            <span className="font-mono text-muted-foreground">task:{inst.task_id}</span>
                          )}
                        </div>
                        {summary && (
                          <p className="truncate font-mono text-[11px] text-muted-foreground">{summary}</p>
                        )}
                        {inst.last_error && (
                          <p className="break-words text-[11px] text-destructive">{inst.last_error}</p>
                        )}
                      </div>
                      {canReap && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={reapingId !== null}
                          onClick={() => void handleReap(inst.instance_id)}
                        >
                          {reapingId === inst.instance_id ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                          ) : (
                            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                          )}
                          回收实例
                        </Button>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </>
      ) : null}
    </section>
  );
}
