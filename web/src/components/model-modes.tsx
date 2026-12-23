import { useEffect, useRef, useState } from "react";

import { OutsideModeBadge } from "@/components/outside-mode-badge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import type { ModelUseItem } from "@/lib/api-model-uses";
import { fetchLlmRecords, type LlmRecordSummary } from "@/lib/api";
import { callV1, V1Error } from "@/lib/v1";

type Assignments = Record<string, string | null>;
type Rejection = { use_id: string; reasons: string[] };
type Mode = {
  key: string;
  name: string;
  builtin: boolean;
  usable: boolean;
  strict?: boolean;
  items: (Rejection & { profile_id: string | null; profile_name: string; follows: string | null })[];
  deviations: {
    use_id: string;
    current_profile_id: string | null;
    current_profile_name: string;
    assigned_profile_id: string | null;
    assigned_profile_name: string;
  }[];
};
type ModeList = {
  modes: Mode[];
  current_key: string | null;
  active_key?: string | null;
  matching_keys: string[];
  assignments: Assignments;
  operator: boolean;
};
type SwitchResult = {
  status: "applied" | "needs_acknowledgement";
  mode: Mode;
  affected_subscriptions?: number;
  running_steps?: { worker: number; reviewer: number };
  unchanged_overrides?: { total: number };
  warnings?: { reason: string; message: string }[];
};
type Editor = {
  action: "create" | "update" | "save_current";
  name: string;
  assignments: Assignments;
  source?: Mode;
};
type Confirmation = {
  action: "switch" | "save_current" | "update";
  args: Record<string, unknown>;
  impact: SwitchResult;
};

async function request<T>(action: string, body: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  const result = await callV1<T>(`/api/v1/model_modes/${action}`, body, { signal });
  if (result && typeof result === "object" && "status" in result && result.status === "needs_confirmation") {
    throw new Error("无法读取模式操作的确认结果。");
  }
  return result as T;
}

const selectClass = "w-full rounded-md border border-input bg-background px-2 py-2 text-sm focus-visible:outline-ring pointer-coarse:min-h-11 pointer-coarse:text-base";

const BUILTIN_MODE_HINTS: Record<string, string> = {
  claude: "Claude Code 内置默认基线",
  deepseek: "DSH · DeepSeek-V4.1-Flash",
  "deepseek-ark": "DSH · Ark DeepSeek（OpenAI 协议）",
  gemini: "Agy · Gemini 4 三档分层（Neon / Carbon / Hydrogen）",
};

export function ModelModes({ uses, revision, locked, onApplied }: {
  uses: ModelUseItem[];
  revision: number;
  locked: boolean;
  onApplied: () => void;
}) {
  const [data, setData] = useState<ModeList | null>(null);
  const [outsideRuns, setOutsideRuns] = useState<LlmRecordSummary[]>([]);
  const [outsideError, setOutsideError] = useState(false);
  const [version, setVersion] = useState(0);
  const [error, setError] = useState("");
  const [issues, setIssues] = useState<Rejection[]>([]);
  const [warnings, setWarnings] = useState<SwitchResult["warnings"]>([]);
  const [busy, setBusy] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  const [editor, setEditor] = useState<Editor | null>(null);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [deletion, setDeletion] = useState<Mode | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const hasDialog = Boolean(editor || confirmation || deletion);

  useEffect(() => {
    const controller = new AbortController();
    void request<ModeList>("list", {}, controller.signal).then((value) => {
      if (!controller.signal.aborted) {
        setData(value);
        setError("");
      }
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setError(String(reason instanceof Error ? reason.message : reason));
    });
    return () => controller.abort();
  }, [revision, version]);

  useEffect(() => {
    if (!data?.operator) return;
    let cancelled = false;
    void fetchLlmRecords({ outside_mode: true, limit: 5 }).then((rows) => {
      if (cancelled) return;
      setOutsideRuns(rows);
      setOutsideError(false);
    }).catch(() => {
      if (!cancelled) setOutsideError(true);
    });
    return () => { cancelled = true; };
  }, [data?.operator, revision, version]);

  useEffect(() => {
    if (hasDialog) dialog.current?.showModal();
    else dialog.current?.close();
  }, [hasDialog]);

  const disabled = locked || !data?.operator || busy || forbidden;
  const active = data?.modes.find((mode) => mode.key === data.current_key);
  const matching = data?.modes.filter((mode) => mode.key !== active?.key && data.matching_keys.includes(mode.key));

  function close() {
    setEditor(null);
    setConfirmation(null);
    setDeletion(null);
    setError("");
    setIssues([]);
  }

  async function write(action: string, args: Record<string, unknown>) {
    setBusy(true);
    setError("");
    setIssues([]);
    try {
      const result = await request<SwitchResult | Mode | { key: string }>(action, args);
      if ("status" in result && result.status === "needs_acknowledgement") {
        setConfirmation({ action: action as Confirmation["action"], args, impact: result });
        return;
      }
      if ("warnings" in result) setWarnings(result.warnings ?? []);
      close();
      setVersion((value) => value + 1);
      if (action === "switch" || action === "update") onApplied();
    } catch (reason) {
      if (reason instanceof V1Error) {
        if (reason.status === 403) setForbidden(true);
        const details = reason.details as { items?: Rejection[] } | undefined;
        setIssues(details?.items ?? []);
      }
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }

  function start(action: Editor["action"], source?: Mode) {
    setError("");
    setIssues([]);
    const assignments = source
      ? Object.fromEntries(source.items.filter((row) => !row.follows).map((row) => [row.use_id, row.profile_id]))
      : { ...data?.assignments };
    setEditor({ action, source, assignments, name: action === "update" ? source?.name ?? "" : "" });
  }

  function save(use = false) {
    if (!editor) return;
    const { action, name, source, assignments } = editor;
    if (action === "save_current") void write(action, { name, use });
    else if (action === "update") void write(action, { name, key: source?.key, assignments });
    else void write(action, { name, assignments, ...(source && { source_key: source.key }) });
  }

  function showErrors() {
    if (!error) return null;
    return <div role="alert" className="break-words text-sm text-destructive">
      <p>{error}</p>
      {issues.map((item) => <p key={item.use_id}>{item.use_id} · {item.reasons.join("、")}</p>)}
    </div>;
  }

  return (
    <Card className="space-y-4 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h2 className="text-sm font-semibold">模型模式</h2>
          <p className="text-sm text-muted-foreground">
            {data ? <>当前模式 <strong className="break-all text-foreground">{active?.name ?? "自定义未保存"}</strong></> : "正在读取模式…"}
          </p>
          {data?.active_key === null && active && <p className="text-xs text-muted-foreground">指派匹配，尚未激活模式</p>}
          {!!matching?.length && <p className="text-xs text-muted-foreground">相同指派：{matching.map((mode) => mode.name).join("、")}</p>}
          {data && disabled && !busy && <p className="text-xs text-muted-foreground">仅操作者可更改模式</p>}
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" disabled={disabled} onClick={() => start("create")}>新建模式</Button>
          <Button size="sm" variant="outline" disabled={disabled} onClick={() => start("save_current")}>另存当前</Button>
        </div>
      </div>

      {!hasDialog && showErrors()}
      {warnings?.map((warning) => <p key={warning.reason} role="status" className="text-sm text-muted-foreground">{warning.message}</p>)}

      {!!active?.deviations.length && <div className="space-y-1 rounded-md border border-border p-3">
        <h3 className="text-sm font-medium">已偏离模式的使用点</h3>
        <ul className="space-y-1 break-words text-xs text-muted-foreground">
          {active.deviations.map((item) => <li key={item.use_id}>
            {item.use_id} · 当前 {item.current_profile_name || item.current_profile_id || "未配置"}
            {" · 模式 "}{item.assigned_profile_name || item.assigned_profile_id || "未配置"}
          </li>)}
        </ul>
      </div>}

      {data?.operator && outsideError && <p role="status" className="text-xs text-muted-foreground">无法读取模式外运行。</p>}
      {data?.operator && !!outsideRuns.length && <div className="space-y-1 rounded-md border border-border p-3">
        <h3 className="text-sm font-medium">最近的模式外运行</h3>
        <ul className="space-y-1 break-words text-xs text-muted-foreground">
          {outsideRuns.map((run) => <li key={run.id} className="flex flex-wrap items-center gap-2">
            <span>{run.mode_selection?.use_id} #{run.id}</span>
            <OutsideModeBadge selection={run.mode_selection} />
          </li>)}
        </ul>
      </div>}
      {data && <ul className="divide-y divide-border rounded-md border border-border">
        {data.modes.map((mode) => <li key={mode.key} className="space-y-2 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <h3 className="break-all text-sm font-medium">{mode.name}</h3>
              <Badge variant="outline">{mode.builtin ? "内置" : "自定义"}</Badge>
              {mode.builtin && BUILTIN_MODE_HINTS[mode.key] && (
                <span className="text-xs text-muted-foreground">{BUILTIN_MODE_HINTS[mode.key]}</span>
              )}
              {!mode.usable && <Badge variant="warning">不可用</Badge>}
            </div>
            <div className="flex flex-wrap gap-1">
              <Button size="sm" variant="outline" disabled={disabled} aria-pressed={!!mode.strict}
                aria-label={`限制代理选择 · ${mode.name}`}
                onClick={() => void write("update", { key: mode.key, strict: !mode.strict })}>
                严格限制代理选择{mode.strict ? "：开" : "：关"}
              </Button>
              <Button size="sm" variant="outline" disabled={disabled || !mode.usable}
                onClick={() => void write("switch", { key: mode.key })}>切换</Button>
              <Button size="sm" variant="ghost" disabled={disabled} onClick={() => start("create", mode)}>复制</Button>
              {!mode.builtin && <>
                <Button size="sm" variant="ghost" disabled={disabled} onClick={() => start("update", mode)}>编辑</Button>
                <Button size="sm" variant="ghost" disabled={disabled || active?.key === mode.key}
                  onClick={() => setDeletion(mode)}>删除</Button>
              </>}
            </div>
          </div>
          {!mode.usable && <ul className="space-y-1 break-words text-xs text-muted-foreground">
            {mode.items.filter((item) => item.reasons.length > 0).map((item) => <li key={item.use_id}>
              {item.use_id} · {item.reasons.join("、")}
            </li>)}
          </ul>}
          <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer">查看指派</summary>
            <ul className="mt-2 space-y-1 break-words">
              {mode.items.map((item) => <li key={item.use_id}>
                {item.use_id} · {item.profile_name || "未配置"}
                {["advisor", "advice_check"].includes(item.use_id) && " · 平台功能，仅用全局角色层"}
                {item.follows && ` · 派生于 ${item.follows}`}
              </li>)}
            </ul>
          </details>
        </li>)}
      </ul>}

      <dialog ref={dialog} aria-labelledby="mode-dialog-title" onCancel={(event) => {
        event.preventDefault();
        if (!busy) close();
      }}
      className="m-auto max-h-[85dvh] w-[min(36rem,calc(100%_-_2rem))] overflow-y-auto rounded-lg border border-border bg-card p-4 text-card-foreground backdrop:bg-background/75">
        {confirmation ? <div className="space-y-4">
          <h3 id="mode-dialog-title" className="break-words font-semibold">确认使用 {confirmation.impact.mode.name}</h3>
          <ul className="space-y-2 text-sm text-muted-foreground">
            <li>需重新确认的订阅 {confirmation.impact.affected_subscriptions ?? 0}</li>
            <li>保留原 Profile 的运行：Worker {confirmation.impact.running_steps?.worker ?? 0}，Reviewer {confirmation.impact.running_steps?.reviewer ?? 0}</li>
            <li>保留的覆盖 {confirmation.impact.unchanged_overrides?.total ?? 0}</li>
          </ul>
          {showErrors()}
          <div className="flex flex-wrap justify-end gap-2">
            <Button variant="outline" disabled={busy} onClick={close}>取消</Button>
            <Button disabled={disabled} onClick={() => void write(confirmation.action, { ...confirmation.args, acknowledge: true })}>确认使用</Button>
          </div>
        </div> : deletion ? <div className="space-y-4">
          <h3 id="mode-dialog-title" className="break-words font-semibold">删除 {deletion.name}？</h3>
          {showErrors()}
          <div className="flex justify-end gap-2">
            <Button variant="outline" disabled={busy} onClick={close}>取消</Button>
            <Button variant="destructive" disabled={disabled} onClick={() => void write("delete", { key: deletion.key })}>删除模式</Button>
          </div>
        </div> : editor && <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); save(); }}>
          <h3 id="mode-dialog-title" className="font-semibold">
            {editor.action === "update" ? "编辑模式" : editor.action === "save_current" ? "另存当前模式" : editor.source ? "复制模式" : "新建模式"}
          </h3>
          <label className="block space-y-1 text-sm">模式名称
            <Input required maxLength={240} value={editor.name} onChange={(event) => setEditor({ ...editor, name: event.target.value })} />
          </label>
          {editor.action !== "save_current" && <div className="grid gap-3">
            {uses.filter((item) => !item.follows).map((item) => {
              const id = editor.assignments[item.id] ?? "";
              const choices = item.compatible_profiles;
              const source = editor.source?.items.find((row) => row.use_id === item.id);
              const canClear = item.no_default && (!editor.source || source?.profile_id === null);
              return <label key={item.id} className="space-y-1 text-sm">
                <span>{item.id}</span>
                {["advisor", "advice_check"].includes(item.id) &&
                  <span className="block text-xs text-muted-foreground">平台功能，仅用全局角色层</span>}
                <select className={selectClass} value={id} required={!canClear} onChange={(event) => {
                  const assignments = { ...editor.assignments };
                  for (const use of uses.filter((use) => use.role === item.role && !use.follows)) {
                    assignments[use.id] = event.target.value || null;
                  }
                  setEditor({ ...editor, assignments });
                }}>
                  <option value="" disabled={!canClear}>{canClear ? "未配置" : "选择 Profile"}</option>
                  {id && !choices.some((choice) => choice.profile_id === id) &&
                    <option value={id}>{source?.profile_name || id}</option>}
                  {choices.map((choice) => <option key={choice.profile_id} value={choice.profile_id}>
                    {choice.name}{choice.compatible ? "" : ` · ${choice.reasons.join("、")}`}
                  </option>)}
                </select>
              </label>;
            })}
          </div>}
          {showErrors()}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" variant="outline" disabled={busy} onClick={close}>取消</Button>
            {editor.action === "save_current" &&
              <Button type="button" variant="outline" disabled={disabled || !editor.name.trim()} onClick={() => save(true)}>另存并使用</Button>}
            <Button type="submit" disabled={disabled || !editor.name.trim()}>保存</Button>
          </div>
        </form>}
      </dialog>
    </Card>
  );
}
