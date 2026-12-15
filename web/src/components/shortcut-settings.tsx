import { useEffect, useMemo, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { AlertTriangle, Keyboard, RotateCcw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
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
  type ShortcutId,
} from "@/lib/shortcuts-registry";

const LABEL_BY_ID = Object.fromEntries(
  DEFAULT_SHORTCUTS.map((item) => [item.id, item.label]),
) as Record<ShortcutId, string>;

export function ShortcutSettingsSection() {
  const isMac = useMemo(() => detectMacPlatform(), []);
  const [bindings, setBindings] = useState<Record<ShortcutId, string>>(() => getEffectiveBindings());
  const [overrides, setOverrides] = useState<Partial<Record<ShortcutId, string>>>(() => loadShortcutOverrides());
  const [recordingId, setRecordingId] = useState<ShortcutId | null>(null);
  const [draftValues, setDraftValues] = useState<Partial<Record<ShortcutId, string>>>({});
  const [errorMessage, setErrorMessage] = useState<string>("");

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
        setErrorMessage("");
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
      setErrorMessage("");
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [recordingId, isMac]);

  const commitManualBinding = (id: ShortcutId) => {
    const raw = draftValues[id];
    if (raw === undefined) return;
    const normalized = normalizeBinding(raw);
    if (!normalized) {
      setErrorMessage(`Invalid shortcut syntax for ${LABEL_BY_ID[id]}. Use chords like Mod+K or Option+Space.`);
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
    setErrorMessage("");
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
      setErrorMessage("");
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
    setErrorMessage("");
  };

  const handleResetAll = () => {
    const next = resetAllShortcutBindings();
    setBindings(next);
    setOverrides({});
    setDraftValues({});
    setRecordingId(null);
    setErrorMessage("");
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-3 space-y-0">
          <div className="flex items-center gap-2">
            <Keyboard className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
            <CardTitle className="text-base">Workbench Keyboard Shortcuts</CardTitle>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!hasCustomOverrides}
            onClick={handleResetAll}
          >
            <RotateCcw className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
            Reset all to defaults
          </Button>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-sm text-muted-foreground">
            Overrides are stored locally in this browser. Click Record and press a key combination, or type a canonical chord (for example <code className="font-mono text-xs">Mod+K</code> or <code className="font-mono text-xs">Option+Space</code>).
          </p>

          {conflicts.length > 0 && (
            <div
              role="alert"
              className="flex items-start gap-2.5 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-sm text-destructive"
            >
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <div className="space-y-1">
                <p className="font-medium">
                  Shortcut conflict detected ({conflicts.length})
                </p>
                <ul className="list-disc pl-4 text-xs">
                  {conflicts.map((conflict) => (
                    <li key={conflict.binding}>
                      <span className="font-mono font-medium">{conflict.binding}</span>
                      {" is assigned to "}
                      {conflict.ids.map((id) => LABEL_BY_ID[id]).join(", ")}.
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          {errorMessage && (
            <p role="alert" className="text-xs text-destructive">
              {errorMessage}
            </p>
          )}

          <div className="divide-y divide-border rounded-lg border border-border">
            {DEFAULT_SHORTCUTS.map((item) => {
              const current = bindings[item.id];
              const isCustomized = overrides[item.id] !== undefined;
              const isRecording = recordingId === item.id;
              const collidingIds = conflictMap.get(item.id) ?? [];
              const draftValue = draftValues[item.id] ?? current;

              return (
                <div
                  key={item.id}
                  data-shortcut-id={item.id}
                  className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-foreground">{item.label}</span>
                      <Badge variant="outline" className="text-[11px]">
                        {item.category}
                      </Badge>
                      {isCustomized && (
                        <Badge variant="default" className="text-[11px]">
                          Custom
                        </Badge>
                      )}
                      {collidingIds.length > 0 && (
                        <Badge variant="destructive" className="text-[11px]">
                          Conflicts with {collidingIds.map((other) => LABEL_BY_ID[other]).join(", ")}
                        </Badge>
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground">{item.description}</p>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
                    <kbd className="rounded border border-border bg-muted px-2 py-1 font-mono text-xs text-foreground">
                      {formatBindingForDisplay(current, isMac)}
                    </kbd>
                    <Input
                      aria-label={`Shortcut binding for ${item.label}`}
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
                      aria-label={`Record shortcut for ${item.label}`}
                      onClick={() => {
                        setErrorMessage("");
                        setRecordingId((prev) => (prev === item.id ? null : item.id));
                      }}
                    >
                      {isRecording ? "Press keys… (Esc)" : "Record"}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      aria-label={`Reset ${item.label} to default`}
                      disabled={!isCustomized}
                      onClick={() => handleResetOne(item.id)}
                      title={`Default: ${DEFAULT_BINDINGS[item.id]}`}
                    >
                      Reset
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
