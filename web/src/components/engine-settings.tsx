import { useEffect, useId, useRef, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { fetchEngineSettings, isConfirmation, updateEngineSettings, type EngineSettings, type FailureMode } from "@/lib/api-task-failures";
import { useLocale } from "@/lib/i18n";
import { V1Error, type V1PendingConfirmation } from "@/lib/v1";

export function EngineSettingsSection() {
  const id = useId();
  const { tx } = useLocale();
  const [saved, setSaved] = useState<EngineSettings | null>(null);
  const [value, setValue] = useState<FailureMode | "default">("default");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ unavailable: boolean; message: string } | null>(null);
  const [pending, setPending] = useState<V1PendingConfirmation | null>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);

  const captureError = (err: unknown) => {
    if (err instanceof V1Error && err.code === "unavailable") {
      setError({ unavailable: true, message: err.message });
    } else {
      setError({ unavailable: false, message: String(err) });
    }
  };

  const load = async () => {
    setError(null);
    try {
      const result = await fetchEngineSettings();
      setSaved(result);
      setValue(result.failure_typing.source === "built-in" ? "default" : result.failure_typing.value);
    } catch (err) {
      captureError(err);
    }
  };

  useEffect(() => {
    void load();
  }, []);

  useEffect(() => {
    if (pending) cancel.current?.focus();
    else saveButton.current?.focus();
  }, [pending]);

  const save = async (confirmation?: V1PendingConfirmation) => {
    setBusy(true);
    setError(null);
    try {
      const result = await updateEngineSettings(value === "default" ? null : value, confirmation);
      if (isConfirmation(result)) {
        setPending(result);
      } else {
        setSaved(result);
        setPending(null);
        setValue(result.failure_typing.source === "built-in" ? "default" : result.failure_typing.value);
      }
    } catch (err) {
      captureError(err);
      setPending(null);
    } finally {
      setBusy(false);
    }
  };

  const dirty = saved && value !== (saved.failure_typing.source === "built-in" ? "default" : saved.failure_typing.value);
  const errorText = error
    ? error.unavailable
      ? tx(`服务暂时不可用：${error.message}`, `Service temporarily unavailable: ${error.message}`)
      : error.message
    : "";

  return (
    <Card>
      <CardHeader>
        <CardTitle>{tx("引擎失败处理", "Engine failure handling")}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm text-muted-foreground">
          {tx(
            "默认 record，只记录失败类型。act 会有界重试额度或瞬时故障，并将环境问题和连续失败交给你处理。",
            "Default is record, which only logs failure types. act applies bounded retries for quota or transient errors and escalates environment issues and repeated failures to you.",
          )}
        </p>
        {saved ? (
          <>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="outline">
                {tx(`当前：${saved.failure_typing.value}`, `Current: ${saved.failure_typing.value}`)}
              </Badge>
              <span className="text-xs text-muted-foreground">
                {tx(
                  `来源：${saved.failure_typing.source === "built-in" ? "内置默认" : "系统设置"}`,
                  `Source: ${saved.failure_typing.source === "built-in" ? "Built-in default" : "System setting"}`,
                )}
              </span>
            </div>
            <div className="space-y-2">
              <label htmlFor={id} className="text-sm font-medium">
                {tx("失败处理模式", "Failure handling mode")}
              </label>
              <select
                id={id}
                value={value}
                disabled={busy || pending !== null}
                onChange={(event) => setValue(event.target.value as FailureMode | "default")}
                className="block w-full rounded-md border border-border bg-background px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:min-h-11 pointer-coarse:text-base"
              >
                <option value="default">{tx("使用内置默认（record）", "Use built-in default (record)")}</option>
                <option value="off">{tx("off · 关闭", "off · Disabled")}</option>
                <option value="record">{tx("record · 仅记录", "record · Record only")}</option>
                <option value="act">{tx("act · 处理失败", "act · Handle failures")}</option>
              </select>
            </div>
            <p className="text-xs text-muted-foreground">
              {tx(
                "从 act 切到其他模式会解除已有失败等待，交回原失败路径；历史保留。账号准入和限流信号开关独立。",
                "Switching away from act releases existing failure holds back to the normal failure path while preserving history. Account admission and rate-limit signal switches are independent.",
              )}
            </p>
            <Button ref={saveButton} disabled={busy || pending !== null || !dirty} onClick={() => void save()}>
              {tx("保存模式", "Save mode")}
            </Button>
          </>
        ) : (
          !error && (
            <p role="status" className="text-sm text-muted-foreground">
              {tx("正在读取设置…", "Loading settings…")}
            </p>
          )
        )}
        {pending && (
          <div
            role="group"
            aria-label={tx("确认引擎设置", "Confirm engine settings")}
            className="space-y-3 rounded-md border border-border p-4"
          >
            <p className="whitespace-pre-wrap break-words text-sm">{pending.impact}</p>
            <div className="flex flex-wrap gap-2">
              <Button disabled={busy} onClick={() => void save(pending)}>
                {tx("确认保存", "Confirm save")}
              </Button>
              <Button ref={cancel} variant="outline" disabled={busy} onClick={() => setPending(null)}>
                {tx("取消", "Cancel")}
              </Button>
            </div>
          </div>
        )}
        {error && (
          <div className="space-y-2">
            <p role="alert" className="break-words text-sm text-destructive">
              {errorText}
            </p>
            {!saved && (
              <Button variant="outline" disabled={busy} onClick={() => void load()}>
                {tx("重新读取", "Reload")}
              </Button>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
