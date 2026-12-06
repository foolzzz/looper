import { useCallback, useEffect, useRef, useState } from "react";
import { Archive, ArchiveRestore, Check, ChevronDown, Loader2, Pencil, Plus, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SELECT } from "@/components/registry-ui";
import { fetchManagerSession, type ManagerProfileChoice } from "@/lib/api";
import { V1Error } from "@/lib/v1";
import {
  archiveOperatorSession,
  createOperatorSession,
  isOperatorRow,
  listManagerSessions,
  renameOperatorSession,
  restoreOperatorSession,
  type OperatorSessionRow,
} from "@/lib/operator-sessions";

/** The default Manager's main row carries no registry fields; its name is localized by the server. */
const MAIN_FALLBACK = "Main session";

function errorText(caught: unknown): string {
  if (caught instanceof V1Error) return caught.message;
  return caught instanceof Error ? caught.message : String(caught);
}

interface SwitcherProps {
  /** The open thread id when it is an operator session, else null (the main session's local thread). */
  operatorThreadId: string | null;
  /** null selects the main session; a thread id selects that operator session. */
  onSelect: (sessionId: string | null) => void;
  disabled?: boolean;
}

/**
 * The Manager chat's session switcher: main plus the operator's named dashboard sessions. Active sessions are listed
 * first; archived ones stay behind a toggle. Creating takes a name and an optional Agent Profile; rename is inline;
 * every refusal shows the server's typed message.
 */
export function OperatorSessionSwitcher({ operatorThreadId, onSelect, disabled }: SwitcherProps) {
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<OperatorSessionRow[] | null>(null);
  const [loadError, setLoadError] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [creating, setCreating] = useState(false);
  const [newName, setNewName] = useState("");
  const [newProfileId, setNewProfileId] = useState("");
  const [choices, setChoices] = useState<ManagerProfileChoice[] | null>(null);
  const [renaming, setRenaming] = useState<{ id: string; name: string } | null>(null);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const panelRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const wasOpen = useRef(false);

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const list = await listManagerSessions(signal);
      if (signal?.aborted) return;
      setRows(list.sessions.filter(isOperatorRow));
      setLoadError("");
    } catch (caught) {
      if (signal?.aborted || (caught instanceof Error && caught.name === "AbortError")) return;
      setLoadError(errorText(caught));
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [open, load]);

  // Focus moves into the popover when it opens and back to the trigger when it closes, unless the user already
  // moved focus elsewhere (an outside click).
  useEffect(() => {
    if (open) {
      dialogRef.current?.focus();
    } else if (wasOpen.current) {
      const active = document.activeElement;
      if (!active || active === document.body || panelRef.current?.contains(active)) triggerRef.current?.focus();
    }
    wasOpen.current = open;
  }, [open]);

  // Close on Escape and an outside click.
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    const onDown = (event: MouseEvent) => {
      if (panelRef.current && !panelRef.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onDown);
    };
  }, [open]);

  const openCreate = async () => {
    setCreating(true);
    setActionError("");
    setNewName("");
    setNewProfileId("");
    if (choices === null) {
      try {
        const view = await fetchManagerSession("manager");
        setChoices(view.choices);
      } catch (caught) {
        // The profile select is optional: without the choices the name can still be submitted.
        setChoices([]);
        setActionError(errorText(caught));
      }
    }
  };

  const runAction = async (action: () => Promise<unknown>, onDone?: () => void) => {
    setBusy(true);
    setActionError("");
    try {
      await action();
      onDone?.();
      await load();
    } catch (caught) {
      setActionError(errorText(caught));
    } finally {
      setBusy(false);
    }
  };

  const submitCreate = () => runAction(async () => {
    const row = await createOperatorSession(newName, newProfileId || null);
    setCreating(false);
    onSelect(row.session_id);
    setOpen(false);
  });

  const submitRename = () => {
    if (!renaming) return;
    const target = renaming;
    return runAction(async () => {
      await renameOperatorSession(target.id, target.name);
      setRenaming(null);
    });
  };

  const active = (rows ?? []).filter((row) => row.state === "active");
  const archived = (rows ?? []).filter((row) => row.state === "archived");
  const selectedName = operatorThreadId
    ? (rows ?? []).find((row) => row.session_id === operatorThreadId)?.name
    : undefined;

  const rowButtons = (row: OperatorSessionRow) => (
    <div className="flex shrink-0 items-center gap-1">
      {renaming?.id === row.session_id ? (
        <>
          <button
            type="button"
            aria-label="Save the new name"
            disabled={busy}
            onClick={() => void submitRename()}
            className="flex h-7 w-7 items-center justify-center pointer-coarse:h-11 pointer-coarse:w-11 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50"
          >
            <Check className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            aria-label="Cancel the rename"
            disabled={busy}
            onClick={() => setRenaming(null)}
            className="flex h-7 w-7 items-center justify-center pointer-coarse:h-11 pointer-coarse:w-11 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </>
      ) : (
        <>
          <button
            type="button"
            aria-label={`Rename ${row.name}`}
            title="Rename"
            disabled={busy}
            onClick={() => { setActionError(""); setRenaming({ id: row.session_id, name: row.name }); }}
            className="flex h-7 w-7 items-center justify-center pointer-coarse:h-11 pointer-coarse:w-11 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50"
          >
            <Pencil className="h-3.5 w-3.5" />
          </button>
          {row.state === "active" ? (
            <button
              type="button"
              aria-label={`Archive ${row.name}`}
              title="Archive"
              disabled={busy}
              onClick={() => void runAction(async () => {
                await archiveOperatorSession(row.session_id);
                // An archived thread refuses new messages: an open chat on it returns to the main session.
                if (row.session_id === operatorThreadId) onSelect(null);
              })}
              className="flex h-7 w-7 items-center justify-center pointer-coarse:h-11 pointer-coarse:w-11 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50"
            >
              <Archive className="h-3.5 w-3.5" />
            </button>
          ) : (
            <button
              type="button"
              aria-label={`Restore ${row.name}`}
              title="Restore"
              disabled={busy}
              onClick={() => void runAction(() => restoreOperatorSession(row.session_id))}
              className="flex h-7 w-7 items-center justify-center pointer-coarse:h-11 pointer-coarse:w-11 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50"
            >
              <ArchiveRestore className="h-3.5 w-3.5" />
            </button>
          )}
        </>
      )}
    </div>
  );

  const renderRow = (row: OperatorSessionRow) => {
    const selected = row.session_id === operatorThreadId;
    const isRenaming = renaming?.id === row.session_id;
    return (
      <li key={row.session_id}>
        <div
          className={cnRow(selected)}
          aria-current={selected ? "true" : undefined}
        >
          {isRenaming ? (
            <Input
              autoFocus
              aria-label="New session name"
              value={renaming!.name}
              maxLength={40}
              disabled={busy}
              onChange={(event) => setRenaming({ id: row.session_id, name: event.target.value })}
              onKeyDown={(event) => {
                if (event.key === "Enter") void submitRename();
                if (event.key === "Escape") setRenaming(null);
              }}
              className="h-8 flex-1 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
            />
          ) : (
            <button
              type="button"
              disabled={disabled || row.state === "archived"}
              onClick={() => { onSelect(row.session_id); setOpen(false); }}
              className="flex min-h-0 min-w-0 flex-1 items-center gap-2 text-left disabled:cursor-default pointer-coarse:min-h-11"
              title={row.state === "archived" ? "Restore the session to open it" : row.session_id}
            >
              <span className="min-w-0 flex-1 truncate text-sm">{row.name}</span>
              {row.state === "archived" && <Badge variant="outline">Archived</Badge>}
              {row.resident && row.state === "active" && <Badge variant="success">Active</Badge>}
            </button>
          )}
          {!isRenaming && rowButtons(row)}
        </div>
      </li>
    );
  };

  return (
    <div ref={panelRef}>
      <button
        type="button"
        ref={triggerRef}
        onClick={() => { setOpen((value) => !value); setActionError(""); }}
        disabled={disabled}
        aria-haspopup="dialog"
        aria-expanded={open}
        className="flex h-8 items-center gap-1.5 rounded-md border border-border px-2.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground transition-colors disabled:opacity-50 pointer-coarse:h-11"
        title="Switch Manager session"
      >
        <span className="max-w-40 truncate">{selectedName ?? MAIN_FALLBACK}</span>
        <ChevronDown className="h-3.5 w-3.5 shrink-0" />
      </button>
      {open && (
        <div
          role="dialog"
          aria-label="Manager sessions"
          ref={dialogRef}
          tabIndex={-1}
          className="absolute inset-x-2 top-full z-50 mt-1 max-h-[65dvh] overflow-auto rounded-lg border border-border bg-popover p-2 shadow-lg sm:left-auto sm:right-5 sm:w-96"
        >
          {(loadError || actionError) && (
            <p role="alert" className="mb-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
              {actionError || loadError}
            </p>
          )}
          {rows === null && !loadError ? (
            <div className="flex justify-center py-6">
              <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
            </div>
          ) : (
            <ul className="max-h-[45dvh] space-y-1 overflow-y-auto">
              <li>
                <div className={cnRow(operatorThreadId === null)} aria-current={operatorThreadId === null ? "true" : undefined}>
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => { onSelect(null); setOpen(false); }}
                    className="min-h-0 min-w-0 flex-1 truncate text-left text-sm pointer-coarse:min-h-11"
                  >
                    {MAIN_FALLBACK}
                  </button>
                </div>
              </li>
              {active.map(renderRow)}
              {active.length === 0 && (
                <li className="px-2 py-1 text-xs text-muted-foreground">No named sessions yet.</li>
              )}
              {archived.length > 0 && (
                <li className="pt-1">
                  <button
                    type="button"
                    aria-expanded={showArchived}
                    onClick={() => setShowArchived((value) => !value)}
                    className="flex min-h-11 w-full items-center gap-1.5 rounded-md px-2 py-1.5 text-left pointer-coarse:min-h-11 text-xs text-muted-foreground hover:bg-accent transition-colors"
                  >
                    <ChevronDown className={`h-3 w-3 transition-transform ${showArchived ? "" : "-rotate-90"}`} />
                    {showArchived ? "Hide archived" : `Show archived (${archived.length})`}
                  </button>
                  {showArchived && <ul className="mt-1 space-y-1">{archived.map(renderRow)}</ul>}
                </li>
              )}
            </ul>
          )}
          {creating ? (
            <div className="mt-2 space-y-2 border-t border-border pt-2">
              <label htmlFor="operator-session-name" className="sr-only">Session name</label>
              <Input
                id="operator-session-name"
                autoFocus
                placeholder="Session name"
                value={newName}
                maxLength={40}
                disabled={busy}
                onChange={(event) => setNewName(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Escape") setCreating(false);
                  if (event.key === "Enter" && newName.trim()) void submitCreate();
                }}
                className="h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base"
              />
              <label htmlFor="operator-session-profile" className="sr-only">Agent Profile for the new session</label>
              <select
                id="operator-session-profile"
                value={newProfileId}
                disabled={busy || choices === null}
                onChange={(event) => setNewProfileId(event.target.value)}
                className={`${SELECT} h-8 text-xs pointer-coarse:h-11 pointer-coarse:text-base`}
              >
                <option value="">Follow Settings</option>
                {(choices ?? []).map((choice) => (
                  <option key={choice.profile_id} value={choice.profile_id} disabled={choice.problem != null}>
                    {choice.number}. {choice.name}
                    {choice.problem ? ` (${choice.problem})` : ""}
                  </option>
                ))}
              </select>
              <div className="flex gap-2">
                <Button type="button" size="sm" disabled={busy || !newName.trim()} onClick={() => void submitCreate()}>
                  {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  Create
                </Button>
                <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => setCreating(false)}>
                  Cancel
                </Button>
              </div>
            </div>
          ) : (
            <div className="mt-2 border-t border-border pt-2">
              <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void openCreate()}>
                <Plus className="h-3.5 w-3.5" />
                New named session
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function cnRow(selected: boolean): string {
  return `flex items-center gap-2 rounded-md px-2 py-1.5 ${selected ? "bg-accent/60" : "hover:bg-accent/40"} transition-colors`;
}
