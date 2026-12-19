import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { editTaskRequirement, type RequirementVersion, type TaskDetail } from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { isMissingOperation } from "@/lib/work";

/**
 * Statuses whose requirement the server accepts an edit for: a draft, a task that has not started,
 * and one that is running or starting. Every other status, including an unknown one, is read-only.
 */
const REQUIREMENT_EDITABLE = new Set([
  "draft",
  "init",
  "assigned",
  "running",
  "planning",
  "executing",
  "verifying",
  "stopping",
  "waiting_user",
  "awaiting_budget",
  "waiting",
  "pending",
]);

const FIELD = "mt-2 w-full min-w-0 rounded-md border border-border bg-background px-3 py-2 text-sm pointer-coarse:min-h-11 pointer-coarse:text-base focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const BODY = "whitespace-pre-wrap break-words [overflow-wrap:anywhere]";

function requirementText(task: TaskDetail): string {
  return typeof task.requirement === "string" ? task.requirement : "";
}

/** The collapsed preview is three lines. More newlines cannot fit, even before layout. */
function longerThanThreeLines(text: string): boolean {
  let lines = 1;
  for (let i = 0; i < text.length; i += 1) if (text.charCodeAt(i) === 10 && ++lines > 3) return true;
  return false;
}

function versionsOf(task: TaskDetail): RequirementVersion[] {
  return Array.isArray(task.requirement_versions)
    ? [...task.requirement_versions].sort((a, b) => a.version - b.version)
    : [];
}

function Delivery({ version, isEmployeeMode }: { version: RequirementVersion; isEmployeeMode: boolean }) {
  if (version.delivered_at) return <> · <time dateTime={version.delivered_at}>{version.delivered_at}</time></>;
  if (version.version > 1 && !isEmployeeMode) return <> · 规划者尚未读取</>;
  return null;
}

/** The Work column's requirement. It renders the task it is given and asks the page to read that task back after a save. */
export function WorkRequirement({ task, onRefresh }: { task: TaskDetail; onRefresh: () => Promise<void> }) {
  const isEmployeeMode = task.coordinator_mode === "employee";
  const body = requirementText(task);
  const versions = versionsOf(task);
  const current = versions.length > 0 ? versions[versions.length - 1] : null;
  const history = versions.length > 1 ? [...versions].reverse() : [];
  const editable = REQUIREMENT_EDITABLE.has(task.status);
  const [taskKey, setTaskKey] = useState(task.task_id);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(body);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [measuredOverflow, setMeasuredOverflow] = useState(false);
  const bodyRef = useRef<HTMLParagraphElement>(null);
  const ticket = useRef(0);
  const savingRef = useRef(false);
  const editVersion = useRef(1);
  const mounted = useRef(false);
  const taskIdRef = useRef(task.task_id);
  taskIdRef.current = task.task_id;
  if (task.task_id !== taskKey) {
    setTaskKey(task.task_id);
    setEditing(false);
    setExpanded(false);
    setMeasuredOverflow(false);
    setText(body);
    setError("");
    setSaving(false);
    savingRef.current = false;
    ticket.current += 1;
  }
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const lineOverflow = longerThanThreeLines(body);
  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (!el) {
      setMeasuredOverflow(false);
      return;
    }
    // Newlines already prove the preview is too short. Measuring again would fight an expanded clamp.
    if (expanded || lineOverflow) return;
    const measure = () => {
      const next = el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 1;
      setMeasuredOverflow((prev) => (prev === next ? prev : next));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [body, expanded, lineOverflow, task.task_id]);

  const begin = () => {
    if (unavailable || !editable) return;
    setText(body);
    editVersion.current = current?.version ?? 1;
    setError("");
    setEditing(true);
  };
  const cancel = () => {
    // A click while the write is in flight must not drop the lock or open another edit.
    if (savingRef.current) return;
    ticket.current += 1;
    setEditing(false);
    setText(body);
    setError("");
  };
  const save = () => {
    if (unavailable || savingRef.current || !editable) return;
    const requirement = text;
    if (!requirement.trim() || requirement === body) return;
    const id = task.task_id;
    const generation = ticket.current;
    const refresh = onRefresh;
    savingRef.current = true;
    setSaving(true);
    setError("");
    const ownsEdit = () => mounted.current && taskIdRef.current === id && ticket.current === generation;
    void (async () => {
      try {
        await editTaskRequirement(id, requirement, editVersion.current);
        // Mount, this edit, and the task still on screen. A late save must not read another task or a newer edit.
        if (!ownsEdit()) return;
        try {
          await refresh();
        } catch (err) {
          if (!ownsEdit()) return;
          setError(errorText(err));
          return;
        }
        if (!ownsEdit()) return;
        setEditing(false);
      } catch (err) {
        if (!mounted.current) return;
        if (isMissingOperation(err)) {
          setUnavailable(true);
          return;
        }
        if (taskIdRef.current !== id || ticket.current !== generation) return;
        setError(errorText(err));
      } finally {
        if (mounted.current && taskIdRef.current === id && ticket.current === generation) {
          savingRef.current = false;
          setSaving(false);
        }
      }
    })();
  };

  const open = expanded || editing;
  const overflows = lineOverflow || measuredOverflow;
  // A short requirement has nothing clamped to reveal, so edit and history stay reachable without 展开.
  const revealed = open || !overflows;
  return (
    <section aria-labelledby="work-requirement-title" data-work-requirement="" className="min-w-0 p-4">
      <h2 id="work-requirement-title" className="text-sm font-semibold">需求</h2>
      {current && (
        <p data-requirement-version className="mt-1 text-xs text-muted-foreground">
          版本 {current.version}
          <Delivery version={current} isEmployeeMode={isEmployeeMode} />
        </p>
      )}
      {editing ? (
        <textarea aria-label="需求正文" value={text} readOnly={!editable} rows={4} onChange={(event) => setText(event.target.value)} className={FIELD} />
      ) : body === "" ? (
        <p className="mt-2 text-sm text-muted-foreground">尚未填写需求</p>
      ) : (
        <p ref={bodyRef} data-requirement-body className={`mt-2 text-sm ${BODY}${open ? "" : " line-clamp-3"}`}>{body}</p>
      )}
      {!editing && overflows && (
        <Button type="button" variant="outline" className="mt-2" aria-expanded={open} onClick={() => setExpanded((value) => !value)}>
          {open ? "收起" : "展开"}
        </Button>
      )}
      {revealed && editable && !unavailable && !editing && (
        <Button type="button" variant="outline" className="mt-2" onClick={begin}>编辑</Button>
      )}
      {editing && (
        <div className="mt-2 flex flex-wrap gap-2">
          <Button type="button" variant="outline" onClick={save} disabled={saving || unavailable || !editable || !text.trim() || text === body}>
            {saving ? "保存中…" : "保存"}
          </Button>
          <Button type="button" variant="outline" onClick={cancel} disabled={saving}>取消</Button>
        </div>
      )}
      {unavailable && <p role="status" className="mt-2 text-sm text-muted-foreground">需求编辑暂不可用</p>}
      {error && <p role="alert" className="mt-2 text-sm text-destructive">{error}</p>}
      {revealed && history.length > 0 && (
        <ol data-requirement-history className="mt-3 space-y-2">
          {history.map((version) => (
            <li key={version.version} data-version={version.version} className="rounded-md border border-border bg-card px-3 py-2">
              <p className="text-xs text-muted-foreground">
                版本 {version.version} · 来源 {version.via} · <time dateTime={version.created_at}>{version.created_at}</time>
                <Delivery version={version} isEmployeeMode={isEmployeeMode} />
              </p>
              <p className={`mt-1 text-sm ${BODY}`}>{version.text}</p>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
