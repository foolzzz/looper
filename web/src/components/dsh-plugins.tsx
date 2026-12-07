import { useCallback, useEffect, useId, useState } from "react";
import { AlertTriangle, CheckCircle2, Loader2, RefreshCw, Terminal, Trash2 } from "lucide-react";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import {
  DSH_PLUGIN_CONFIRM_CLI,
  DSH_PLUGIN_KEY_WARNING,
  DSH_PLUGIN_REGISTER_CLI,
  DSH_PLUGIN_SANDBOX_WARNING,
  fetchDshPlugins,
  fetchDshPluginsSwitch,
  hasCustomPluginConfig,
  isPendingConfirmation,
  selectDshPluginVersion,
  shortFingerprint,
  unregisterDshPlugin,
  updateDshPluginsSwitch,
  type DshPlugin,
  type DshPluginVersion,
} from "@/lib/api-dsh-plugins";
import type { ProfileDshPluginView } from "@/lib/api";
import { settingsHref } from "@/lib/settings-pages";
import { errorText } from "@/lib/use-action";
import { V1Error, type V1PendingConfirmation } from "@/lib/v1";

function selectedVersionOf(plugin: DshPlugin): DshPluginVersion | undefined {
  if (!plugin.selected) return undefined;
  return plugin.versions.find((item) => item.fingerprint === plugin.selected);
}

/** Settings → Agent Runtimes: experimental DSH local plugins registry, version selection, unregister and switch. */
export function DshPluginsSection() {
  const [plugins, setPlugins] = useState<DshPlugin[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [forbidden, setForbidden] = useState(false);

  const [switchEnabled, setSwitchEnabled] = useState<boolean | null>(null);
  const [switchError, setSwitchError] = useState("");
  const [switchBusy, setSwitchBusy] = useState(false);
  const [pendingSwitch, setPendingSwitch] = useState<{ target: boolean; pending: V1PendingConfirmation } | null>(null);

  const [busyPlugins, setBusyPlugins] = useState<Record<string, boolean>>({});
  const [pluginErrors, setPluginErrors] = useState<Record<string, string>>({});
  const [pendingUnregister, setPendingUnregister] = useState<{ name: string; pending: V1PendingConfirmation } | null>(null);
  const setPluginBusy = (name: string, busy: boolean) => {
    setBusyPlugins((prev) => {
      if (busy) return { ...prev, [name]: true };
      const next = { ...prev };
      delete next[name];
      return next;
    });
  };
  const anyPluginBusy = Object.keys(busyPlugins).length > 0;

  const fetchAll = useCallback(async (signal?: AbortSignal) => {
    const [listResult, switchResult] = await Promise.allSettled([
      fetchDshPlugins(signal),
      fetchDshPluginsSwitch(signal),
    ]);
    if (signal?.aborted) return;

    let isForbidden = false;
    if (listResult.status === "fulfilled") {
      setPlugins(listResult.value.plugins);
      setLoadError("");
    } else {
      const reason = listResult.reason;
      if (reason instanceof V1Error && reason.status === 403) isForbidden = true;
      else setLoadError(errorText(reason));
    }

    if (switchResult.status === "fulfilled") {
      setSwitchEnabled(switchResult.value.enabled);
      setSwitchError("");
    } else {
      const reason = switchResult.reason;
      if (reason instanceof V1Error && reason.status === 403) isForbidden = true;
      else setSwitchError(errorText(reason));
    }

    setForbidden(isForbidden);
    setLoading(false);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError("");
    setSwitchError("");
    await fetchAll();
  }, [fetchAll]);

  useEffect(() => {
    const controller = new AbortController();
    void fetchAll(controller.signal);
    return () => controller.abort();
  }, [fetchAll]);

  const setPluginError = (name: string, message: string) => {
    setPluginErrors((prev) => ({ ...prev, [name]: message }));
  };

  const handleSelect = async (name: string, fingerprint: string) => {
    setPluginBusy(name, true);
    setPluginError(name, "");
    try {
      const updated = await selectDshPluginVersion(name, fingerprint);
      setPlugins((prev) =>
        prev ? prev.map((item) => (item.name === updated.name ? { ...item, selected: updated.selected } : item)) : prev,
      );
    } catch (err) {
      setPluginError(name, errorText(err));
    } finally {
      setPluginBusy(name, false);
    }
  };

  const handleUnregister = async (name: string) => {
    setPluginBusy(name, true);
    setPluginError(name, "");
    try {
      const answer = await unregisterDshPlugin(name);
      if (isPendingConfirmation(answer)) {
        setPendingUnregister({ name, pending: answer });
      } else {
        await load();
      }
    } catch (err) {
      setPluginError(name, errorText(err));
    } finally {
      setPluginBusy(name, false);
    }
  };

  const confirmUnregister = async () => {
    if (!pendingUnregister) return;
    const { name, pending } = pendingUnregister;
    setPluginBusy(name, true);
    setPluginError(name, "");
    try {
      const answer = await unregisterDshPlugin(name, pending);
      setPendingUnregister(null);
      if (isPendingConfirmation(answer)) {
        setPluginError(name, answer.impact);
        return;
      }
      await load();
    } catch (err) {
      setPendingUnregister(null);
      setPluginError(name, errorText(err));
    } finally {
      setPluginBusy(name, false);
    }
  };

  const handleSwitchToggle = async (nextEnabled: boolean) => {
    if (switchBusy || pendingSwitch !== null) return;
    setSwitchBusy(true);
    setSwitchError("");
    try {
      const answer = await updateDshPluginsSwitch(nextEnabled);
      if (isPendingConfirmation(answer)) {
        setPendingSwitch({ target: nextEnabled, pending: answer });
      } else {
        setSwitchEnabled(answer.enabled);
      }
    } catch (err) {
      setSwitchError(errorText(err));
    } finally {
      setSwitchBusy(false);
    }
  };

  const confirmSwitch = async () => {
    if (!pendingSwitch) return;
    const { target, pending } = pendingSwitch;
    setSwitchBusy(true);
    setSwitchError("");
    try {
      const answer = await updateDshPluginsSwitch(target, pending);
      setPendingSwitch(null);
      if (isPendingConfirmation(answer)) {
        setSwitchError(answer.impact);
        return;
      }
      setSwitchEnabled(answer.enabled);
    } catch (err) {
      setPendingSwitch(null);
      setSwitchError(errorText(err));
    } finally {
      setSwitchBusy(false);
    }
  };

  return (
    <Card id="dsh-plugins" className="min-w-0">
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-base font-semibold text-foreground">DSH 本地插件</CardTitle>
          <Badge variant="warning">Experimental · 实验</Badge>
          <div className="ml-auto">
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void load()}
              disabled={loading || anyPluginBusy || switchBusy}
              aria-label="刷新 DSH 插件列表"
              className="pointer-coarse:min-h-11"
            >
              {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" /> : <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />}
              刷新
            </Button>
          </div>
        </div>
      </CardHeader>
      <CardContent className="min-w-0 space-y-4">
        {forbidden ? (
          <p role="alert" className="text-sm text-destructive">
            仅操作者可查看和管理 DSH 本地插件。
          </p>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border bg-muted/30 px-4 py-3">
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                  <span>允许 Agent Profile 启用 DSH 插件</span>
                  {switchEnabled !== null && (
                    <Badge variant={switchEnabled ? "success" : "outline"}>
                      {switchEnabled ? "已启用" : "已关闭"}
                    </Badge>
                  )}
                </div>
                <p className="text-xs text-muted-foreground">
                  默认关闭。仅对 DSH 运行时的 Worker Profile 生效；关闭时不可新增插件，已有 Profile 仍可移除插件。
                </p>
              </div>
              {switchEnabled !== null && (
                <Switch
                  label="启用 Agent Profile 的 DSH 插件"
                  checked={switchEnabled}
                  disabled={switchBusy || loading || pendingSwitch !== null}
                  onChange={(next) => void handleSwitchToggle(next)}
                />
              )}
            </div>
            {switchError && (
              <p role="alert" className="break-words text-xs text-destructive">
                {switchError}
              </p>
            )}

            <div className="min-w-0 space-y-2 rounded-md border border-border bg-muted/30 px-4 py-3 text-xs">
              <div className="flex items-center gap-1.5 font-medium text-foreground">
                <Terminal className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                <span>通过 CLI 登记本地插件</span>
              </div>
              <p className="text-muted-foreground">
                登记需要在命令行核对服务端返回的暂存文件清单与 sha256 指纹，确认后才复制进只读存储并执行冒烟检查：
              </p>
              <pre className="max-w-full overflow-x-auto rounded border border-border bg-background px-3 py-2 font-mono text-[11px] leading-relaxed text-foreground">
                <code>{`${DSH_PLUGIN_REGISTER_CLI}\n${DSH_PLUGIN_CONFIRM_CLI}`}</code>
              </pre>
            </div>

            {loadError ? (
              <div role="alert" className="space-y-2 rounded-md border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm text-destructive">
                <p className="break-words">{loadError}</p>
                <Button type="button" size="sm" variant="outline" onClick={() => void load()}>
                  重试
                </Button>
              </div>
            ) : loading && plugins === null ? (
              <p role="status" className="text-sm text-muted-foreground">
                正在加载已登记的 DSH 插件…
              </p>
            ) : plugins && plugins.length === 0 ? (
              <p className="rounded-md border border-dashed border-border px-4 py-5 text-center text-sm text-muted-foreground">
                尚未登记任何本地 DSH 插件。请使用上方 CLI 命令登记，完成后点击「刷新」。
              </p>
            ) : (
              <ul className="space-y-3" aria-label="已登记的 DSH 插件">
                {(plugins ?? []).map((plugin) => {
                  const active = selectedVersionOf(plugin);
                  const isBusy = Boolean(busyPlugins[plugin.name]) || pendingUnregister?.name === plugin.name;
                  const error = pluginErrors[plugin.name];
                  return (
                    <li key={plugin.name} className="min-w-0 space-y-3 rounded-lg border border-border bg-card p-4">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="break-all font-mono text-sm font-semibold text-foreground">{plugin.name}</span>
                            {active ? (
                              <Badge variant="success">
                                <CheckCircle2 className="mr-1 h-3 w-3" aria-hidden="true" />
                                当前选用 v{active.version} · {shortFingerprint(active.fingerprint)}
                              </Badge>
                            ) : (
                              <Badge variant="outline">未选用版本</Badge>
                            )}
                          </div>
                          {active && (
                            <p className="break-words text-xs text-muted-foreground">
                              工具：
                              {active.tools.length > 0 ? (
                                <span className="font-mono text-foreground">{active.tools.join(", ")}</span>
                              ) : (
                                "无声明工具"
                              )}
                            </p>
                          )}
                        </div>
                        <Button
                          type="button"
                          size="sm"
                          variant="destructive"
                          onClick={() => void handleUnregister(plugin.name)}
                          disabled={isBusy}
                          aria-label={`卸载 ${plugin.name}`}
                          className="pointer-coarse:min-h-11"
                        >
                          {isBusy ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                          ) : (
                            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                          )}
                          卸载
                        </Button>
                      </div>

                      <ul className="space-y-2 border-t border-border pt-3" aria-label={`${plugin.name} 的已登记版本`}>
                        {plugin.versions.map((ver) => {
                          const isSelected = plugin.selected === ver.fingerprint;
                          return (
                            <li
                              key={ver.fingerprint}
                              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-muted/20 px-3 py-2 text-xs"
                            >
                              <div className="min-w-0 flex-1 space-y-0.5">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-mono font-medium text-foreground">v{ver.version}</span>
                                  <code
                                    className="font-mono text-muted-foreground"
                                    title={ver.fingerprint}
                                  >
                                    {shortFingerprint(ver.fingerprint)}
                                  </code>
                                  <span className="text-muted-foreground">DSH {ver.engines_dsh}</span>
                                </div>
                                <p className="break-words text-muted-foreground">
                                  工具：
                                  {ver.tools.length > 0 ? (
                                    <span className="font-mono text-foreground/90">{ver.tools.join(", ")}</span>
                                  ) : (
                                    "无"
                                  )}
                                </p>
                              </div>
                              {isSelected ? (
                                <Badge variant="success">已选用</Badge>
                              ) : (
                                <Button
                                  type="button"
                                  size="sm"
                                  variant="outline"
                                  disabled={isBusy}
                                  onClick={() => void handleSelect(plugin.name, ver.fingerprint)}
                                  className="pointer-coarse:min-h-11"
                                >
                                  选用此版本
                                </Button>
                              )}
                            </li>
                          );
                        })}
                      </ul>

                      {error && (
                        <p role="alert" className="break-words rounded-md border border-destructive/50 bg-destructive/10 px-3 py-2 text-xs text-destructive">
                          {error}
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </>
        )}

        {pendingUnregister && (() => {
          const unregisterBusy = Boolean(busyPlugins[pendingUnregister.name]);
          return (
            <ConfirmDialog
              title={`卸载插件 ${pendingUnregister.name}`}
              onClose={() => { if (!unregisterBusy) setPendingUnregister(null); }}
            >
              <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
                {pendingUnregister.pending.impact}
              </p>
              <div className="flex flex-wrap justify-end gap-2">
                <Button
                  type="button"
                  variant="outline"
                  disabled={unregisterBusy}
                  onClick={() => setPendingUnregister(null)}
                >
                  取消
                </Button>
                <Button
                  type="button"
                  variant="destructive"
                  disabled={unregisterBusy}
                  onClick={() => void confirmUnregister()}
                >
                  {unregisterBusy ? "卸载中…" : "确认卸载"}
                </Button>
              </div>
            </ConfirmDialog>
          );
        })()}

        {pendingSwitch && (
          <ConfirmDialog
            title={pendingSwitch.target ? "开启 DSH 插件实验开关" : "关闭 DSH 插件实验开关"}
            onClose={() => { if (!switchBusy) setPendingSwitch(null); }}
          >
            <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
              {pendingSwitch.pending.impact}
            </p>
            <div className="flex flex-wrap justify-end gap-2">
              <Button
                type="button"
                variant="outline"
                disabled={switchBusy}
                onClick={() => setPendingSwitch(null)}
              >
                取消
              </Button>
              <Button
                type="button"
                disabled={switchBusy}
                onClick={() => void confirmSwitch()}
              >
                {switchBusy ? "保存中…" : "确认更改"}
              </Button>
            </div>
          </ConfirmDialog>
        )}
      </CardContent>
    </Card>
  );
}

/** Checklist of registered DSH plugins embedded inside `AgentProfileForm` when the runtime is DSH. */
export function DshProfilePluginsChecklist({
  plugins,
  loading,
  loadError,
  savedPlugins,
  unreadable,
  selectedNames,
  error,
  onToggle,
}: {
  plugins: DshPlugin[] | null;
  loading: boolean;
  loadError: string;
  savedPlugins: ProfileDshPluginView[];
  unreadable?: string;
  selectedNames: string[];
  error: string;
  onToggle: (name: string) => void;
}) {
  const id = useId();
  const savedByName = new Map(savedPlugins.map((item) => [item.name, item]));
  const registeredNames = new Set((plugins ?? []).map((item) => item.name));
  const missingSaved = savedPlugins.filter((item) => !registeredNames.has(item.name));

  return (
    <div
      data-testid="dsh-plugins-editor"
      className="min-w-0 space-y-2.5 rounded-md border border-border bg-muted/20 p-3 sm:col-span-2"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-foreground">DSH 本地插件</span>
          <Badge variant="warning">Experimental · 实验</Badge>
        </div>
        <a
          href={settingsHref("runtimes")}
          className="text-[11px] text-primary underline underline-offset-2"
        >
          在 Agent Runtimes 管理或登记
        </a>
      </div>

      <div
        id={`${id}-warnings`}
        className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning"
      >
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <div className="space-y-1">
          <p>{DSH_PLUGIN_SANDBOX_WARNING}</p>
          <p>{DSH_PLUGIN_KEY_WARNING}</p>
        </div>
      </div>

      <p className="text-[11px] text-muted-foreground">
        仅 Worker 角色可使用携带插件的 Profile，且要求所在项目关闭 agent room。
      </p>

      {unreadable && (
        <p role="alert" className="break-words text-xs text-destructive">
          {unreadable}
        </p>
      )}

      {loadError ? (
        <p role="alert" className="break-words text-xs text-destructive">
          无法加载已登记的 DSH 插件：{loadError}
        </p>
      ) : loading && plugins === null ? (
        <p role="status" className="text-xs text-muted-foreground">
          正在加载已登记的 DSH 插件…
        </p>
      ) : (plugins?.length ?? 0) === 0 && missingSaved.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          尚未登记任何本地 DSH 插件。请先在 Agent Runtimes 查看 CLI 登记命令。
        </p>
      ) : (
        <ul className="space-y-1.5" aria-label="选择 DSH 插件" aria-describedby={`${id}-warnings`}>
          {(plugins ?? []).map((plugin) => {
            const checked = selectedNames.includes(plugin.name);
            const saved = savedByName.get(plugin.name);
            const pinned =
              (saved && plugin.versions.find((v) => v.fingerprint.startsWith(saved.fingerprint))) ??
              selectedVersionOf(plugin);
            const disabled = !checked && !pinned;
            const displayVersion = pinned?.version ?? saved?.version ?? "";
            const displayFingerprint = pinned ? shortFingerprint(pinned.fingerprint) : saved?.fingerprint ?? "";
            return (
              <li key={plugin.name} className="rounded border border-border/70 bg-card px-3 py-2">
                <label className="flex min-h-8 cursor-pointer items-start gap-2 text-xs pointer-coarse:min-h-11">
                  <input
                    type="checkbox"
                    className="mt-0.5 h-4 w-4 shrink-0 accent-primary"
                    checked={checked}
                    disabled={disabled}
                    onChange={() => onToggle(plugin.name)}
                    aria-describedby={error ? `${id}-error` : undefined}
                  />
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                      <span className="break-all font-mono font-medium text-foreground">{plugin.name}</span>
                      {displayVersion && (
                        <span className="font-mono text-muted-foreground">v{displayVersion}</span>
                      )}
                      {displayFingerprint && (
                        <code
                          className="font-mono text-muted-foreground"
                          title={pinned?.fingerprint ?? displayFingerprint}
                        >
                          {displayFingerprint}
                        </code>
                      )}
                    </span>
                    {pinned && pinned.tools.length > 0 && (
                      <span className="block break-words text-[11px] text-muted-foreground">
                        工具：<span className="font-mono">{pinned.tools.join(", ")}</span>
                      </span>
                    )}
                    {disabled && (
                      <span className="block text-[11px] text-warning">
                        未选用版本 — 请先在 Agent Runtimes 中选用版本
                      </span>
                    )}
                    {saved && hasCustomPluginConfig(saved.config_sha256) && (
                      <span className="block text-[11px] text-warning">
                        含 CLI 自定义 config（修改其他插件请改用 CLI 以保留配置）
                      </span>
                    )}
                  </span>
                </label>
              </li>
            );
          })}

          {missingSaved.map((saved) => {
            const checked = selectedNames.includes(saved.name);
            return (
              <li key={saved.name} className="rounded border border-warning/40 bg-card px-3 py-2">
                <label className="flex min-h-8 cursor-pointer items-start gap-2 text-xs pointer-coarse:min-h-11">
                  <input
                    type="checkbox"
                    className="mt-0.5 h-4 w-4 shrink-0 accent-primary"
                    checked={checked}
                    onChange={() => onToggle(saved.name)}
                  />
                  <span className="min-w-0 flex-1 space-y-0.5">
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                      <span className="break-all font-mono font-medium text-foreground">{saved.name}</span>
                      <span className="font-mono text-muted-foreground">v{saved.version}</span>
                      <code className="font-mono text-muted-foreground">{saved.fingerprint}</code>
                    </span>
                    <span className="block text-[11px] text-warning">
                      未在本地注册表中找到此插件（取消勾选后可移除）
                    </span>
                    {hasCustomPluginConfig(saved.config_sha256) && (
                      <span className="block text-[11px] text-warning">
                        含 CLI 自定义 config（修改其他插件请改用 CLI 以保留配置）
                      </span>
                    )}
                  </span>
                </label>
              </li>
            );
          })}
        </ul>
      )}

      {error && (
        <p id={`${id}-error`} role="alert" className="break-words rounded-md border border-destructive/50 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
