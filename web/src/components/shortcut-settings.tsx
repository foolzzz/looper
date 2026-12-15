import { useEffect, useMemo, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { AlertTriangle, Keyboard, RotateCcw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useLocale } from "@/lib/i18n";
import {
  DEFAULT_BINDINGS,
  DEFAULT_SHORTCUTS,
  bindingFromKeyboardEvent,
  detectMacPlatform,
  detectShortcutConflicts,
  formatBindingForDisplay,
  getEffectiveBindings,
  loadShortcutOverrides,
  normalizeBinding,
  resetAllShortcutBindings,
  resetShortcutBinding,
  saveShortcutOverride,
  type ShortcutCategory,
  type ShortcutId,
} from "@/lib/shortcuts-registry";

const SHORTCUT_COPY_ZH: Record<ShortcutId, { label: string; description: string }> = {
  command_palette: {
    label: "命令面板",
    description: "打开任务、会话、页面导航与主题的快速切换面板。",
  },
  terminal_drawer: {
    label: "终端抽屉",
    description: "切换工作台底部的终端抽屉。",
  },
  split_pane: {
    label: "分屏预览",
    description: "在当前视图旁切换分屏工作区预览。",
  },
  save_file: {
    label: "保存文件",
    description: "保存当前面板中的活动文件或表单改动。",
  },
  pop_out_window: {
    label: "弹出独立窗口",
    description: "在独立窗口中打开当前任务或对话。",
  },
  quick_ask: {
    label: "快速提问",
    description: "聚焦或唤起当前管家的快速提问输入框。",
  },
};

const CATEGORY_ZH: Record<ShortcutCategory, string> = {
  Navigation: "导航",
  Workbench: "工作台",
  Editor: "编辑器",
};

const LABEL_EN_BY_ID = Object.fromEntries(
  DEFAULT_SHORTCUTS.map((item) => [item.id, item.label]),
) as Record<ShortcutId, string>;

export function ShortcutSettingsSection() {
  const { locale, tx } = useLocale();
  const isMac = useMemo(() => detectMacPlatform(), []);
  const [bindings, setBindings] = useState<Record<ShortcutId, string>>(() => getEffectiveBindings());
  const [overrides, setOverrides] = useState<Partial<Record<ShortcutId, string>>>(() => loadShortcutOverrides());
  const [recordingId, setRecordingId] = useState<ShortcutId | null>(null);
  const [draftValues, setDraftValues] = useState<Partial<Record<ShortcutId, string>>>({});
  const [invalidShortcutId, setInvalidShortcutId] = useState<ShortcutId | null>(null);

  const shortcutLabel = (id: ShortcutId) =>
    locale === "zh" ? SHORTCUT_COPY_ZH[id].label : LABEL_EN_BY_ID[id];

  const conflicts = useMemo(() => detectShortcutConflicts(bindings), [bindings]);
  const conflictMap = useMemo(() => {
    const map = new Map<ShortcutId, ShortcutId[]>();
    for (const conflict of conflicts) {
      for (const id of conflict.ids) {
        map.set(
          id,
          conflict.ids.filter((other) => other !== id),
        );
      }
    }
    return map;
  }, [conflicts]);

  const hasCustomOverrides = Object.keys(overrides).length > 0;

  useEffect(() => {
    if (!recordingId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.key === "Escape") {
        setRecordingId(null);
        setInvalidShortcutId(null);
        return;
      }
      const captured = bindingFromKeyboardEvent(event, isMac);
      if (!captured) return;
      const next = saveShortcutOverride(recordingId, captured);
      setBindings(next);
      setOverrides(loadShortcutOverrides());
      setDraftValues((prev) => {
        const copy = { ...prev };
        delete copy[recordingId];
        return copy;
      });
      setRecordingId(null);
      setInvalidShortcutId(null);
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [recordingId, isMac]);

  const commitManualBinding = (id: ShortcutId) => {
    const raw = draftValues[id];
    if (raw === undefined) return;
    const normalized = normalizeBinding(raw);
    if (!normalized) {
      setInvalidShortcutId(id);
      return;
    }
    const next = saveShortcutOverride(id, normalized);
    setBindings(next);
    setOverrides(loadShortcutOverrides());
    setDraftValues((prev) => {
      const copy = { ...prev };
      delete copy[id];
      return copy;
    });
    setInvalidShortcutId(null);
  };

  const handleInputKeyDown = (id: ShortcutId, event: ReactKeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter") {
      event.preventDefault();
      commitManualBinding(id);
    } else if (event.key === "Escape") {
      event.preventDefault();
      setDraftValues((prev) => {
        const copy = { ...prev };
        delete copy[id];
        return copy;
      });
      setInvalidShortcutId(null);
    }
  };

  const handleResetOne = (id: ShortcutId) => {
    const next = resetShortcutBinding(id);
    setBindings(next);
    setOverrides(loadShortcutOverrides());
    setDraftValues((prev) => {
      const copy = { ...prev };
      delete copy[id];
      return copy;
    });
    if (recordingId === id) setRecordingId(null);
    setInvalidShortcutId(null);
  };

  const handleResetAll = () => {
    const next = resetAllShortcutBindings();
    setBindings(next);
    setOverrides({});
    setDraftValues({});
    setRecordingId(null);
    setInvalidShortcutId(null);
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-3 space-y-0">
          <div className="flex items-center gap-2">
            <Keyboard className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
            <CardTitle className="text-base">
              {tx("工作台键盘快捷键", "Workbench Keyboard Shortcuts")}
            </CardTitle>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!hasCustomOverrides}
            onClick={handleResetAll}
          >
            <RotateCcw className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
            {tx("全部恢复默认", "Reset all to defaults")}
          </Button>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-sm text-muted-foreground">
            {locale === "zh" ? (
              <>
                覆盖配置仅保存在当前浏览器本地。点击「录制」后按下组合键，或直接输入规范按键组合（例如{" "}
                <code className="font-mono text-xs">Mod+K</code> 或{" "}
                <code className="font-mono text-xs">Option+Space</code>）。
              </>
            ) : (
              <>
                Overrides are stored locally in this browser. Click Record and press a key combination, or type a
                canonical chord (for example <code className="font-mono text-xs">Mod+K</code> or{" "}
                <code className="font-mono text-xs">Option+Space</code>).
              </>
            )}
          </p>

          {conflicts.length > 0 && (
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-sm text-destructive"
            >
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <div className="space-y-1">
                <p className="font-medium">
                  {tx(`检测到快捷键冲突（${conflicts.length}）`, `Shortcut conflict detected (${conflicts.length})`)}
                </p>
                <ul className="list-disc pl-4 text-xs">
                  {conflicts.map((conflict) => (
                    <li key={conflict.binding}>
                      <span className="font-mono font-medium">{conflict.binding}</span>
                      {locale === "zh" ? (
                        <> 已被同时分配给 {conflict.ids.map(shortcutLabel).join("、")}。</>
                      ) : (
                        <> is assigned to {conflict.ids.map(shortcutLabel).join(", ")}.</>
                      )}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          {invalidShortcutId && (
            <p role="alert" className="text-xs text-destructive">
              {tx(
                `「${shortcutLabel(invalidShortcutId)}」的快捷键格式无效。请使用类似 Mod+K 或 Option+Space 的组合键。`,
                `Invalid shortcut syntax for ${shortcutLabel(invalidShortcutId)}. Use chords like Mod+K or Option+Space.`,
              )}
            </p>
          )}

          <div className="divide-y divide-border rounded-lg border border-border">
            {DEFAULT_SHORTCUTS.map((item) => {
              const current = bindings[item.id];
              const isCustomized = overrides[item.id] !== undefined;
              const isRecording = recordingId === item.id;
              const collidingIds = conflictMap.get(item.id) ?? [];
              const draftValue = draftValues[item.id] ?? current;
              const label = shortcutLabel(item.id);
              const description = locale === "zh" ? SHORTCUT_COPY_ZH[item.id].description : item.description;
              const category = locale === "zh" ? CATEGORY_ZH[item.category] : item.category;

              return (
                <div
                  key={item.id}
                  data-shortcut-id={item.id}
                  className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-foreground">{label}</span>
                      <Badge variant="outline" className="text-[11px]">
                        {category}
                      </Badge>
                      {isCustomized && (
                        <Badge variant="default" className="text-[11px]">
                          {tx("自定义", "Custom")}
                        </Badge>
                      )}
                      {collidingIds.length > 0 && (
                        <Badge variant="destructive" className="text-[11px]">
                          {tx(
                            `与 ${collidingIds.map(shortcutLabel).join("、")} 冲突`,
                            `Conflicts with ${collidingIds.map(shortcutLabel).join(", ")}`,
                          )}
                        </Badge>
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground">{description}</p>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
                    <kbd className="rounded border border-border bg-muted px-2 py-1 font-mono text-xs text-foreground">
                      {formatBindingForDisplay(current, isMac)}
                    </kbd>
                    <Input
                      aria-label={tx(`${label} 的快捷键绑定`, `Shortcut binding for ${label}`)}
                      value={draftValue}
                      onChange={(e) => {
                        setDraftValues((prev) => ({ ...prev, [item.id]: e.target.value }));
                      }}
                      onBlur={() => commitManualBinding(item.id)}
                      onKeyDown={(e) => handleInputKeyDown(item.id, e)}
                      className="h-8 w-36 font-mono text-xs"
                    />
                    <Button
                      type="button"
                      variant={isRecording ? "default" : "outline"}
                      size="sm"
                      aria-label={tx(`录制 ${label} 的快捷键`, `Record shortcut for ${label}`)}
                      onClick={() => {
                        setInvalidShortcutId(null);
                        setRecordingId((prev) => (prev === item.id ? null : item.id));
                      }}
                    >
                      {isRecording ? tx("请按键… (Esc)", "Press keys… (Esc)") : tx("录制", "Record")}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      aria-label={tx(`将 ${label} 恢复为默认`, `Reset ${label} to default`)}
                      disabled={!isCustomized}
                      onClick={() => handleResetOne(item.id)}
                      title={tx(`默认：${DEFAULT_BINDINGS[item.id]}`, `Default: ${DEFAULT_BINDINGS[item.id]}`)}
                    >
                      {tx("恢复默认", "Reset")}
                    </Button>
                  </div>
                </div>
              );
            })}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
