import { useEffect, useRef, useState } from "react";
import { taskConversationHint, WORK_COMPOSER_COPY } from "@/components/work-conversation";
import { ChatComposer } from "@/components/chat-composer";
import { WorkTaskManagerModel, type TaskManagerSnapshot } from "@/components/work-task-manager-model";
import { Button } from "@/components/ui/button";
import { editTaskRequirement, startReadyTask, type TaskDetail } from "@/lib/api";
import { getTaskManagerProfile, type TaskManagerProfileView } from "@/lib/task-manager-profile";
import { useWorkConversationState } from "@/lib/use-work-conversation-state";
import { errorText } from "@/lib/use-action";
import { V1Error } from "@/lib/v1";
import { isUnstartedTask } from "@/lib/work";

function snapshotFrom(view: TaskManagerProfileView): TaskManagerSnapshot {
  const effectiveName = view.choices.find(choice => choice.profile_id === view.effective.profile_id)?.label
    ?? view.effective.profile_id;
  return {
    choices: view.choices.map(choice => ({
      profile_id: choice.profile_id,
      name: choice.label,
      model: choice.model,
      runtime: choice.runtime,
      provider: "",
      source: "",
    })),
    effective: {
      profile_id: view.effective.profile_id,
      name: effectiveName,
      model: view.effective.model,
      runtime: view.effective.runtime,
      provider: view.effective.provider,
      source: view.source,
    },
    inherit: true,
    selectedProfileId: view.override_profile_id,
    warnings: view.warnings ?? [],
  };
}

/** Reads the draft's Manager profile. Saving stays inside the picker and does not start the task. */
function DraftTaskManager({ taskId }: { taskId: string }) {
  const [snapshot, setSnapshot] = useState<TaskManagerSnapshot | null>(null);
  const [error, setError] = useState("");
  const [nonce, setNonce] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let live = true;
    setError("");
    getTaskManagerProfile(taskId, controller.signal).then(view => {
      if (live) setSnapshot(view ? snapshotFrom(view) : null);
    }).catch((err: unknown) => {
      if (!live || controller.signal.aborted) return;
      setSnapshot(null);
      setError(errorText(err));
    });
    return () => { live = false; controller.abort(); };
  }, [taskId, nonce]);
  const reread = async () => {
    const view = await getTaskManagerProfile(taskId);
    if (!view) throw new Error("任务管家模型读取失败");
    const next = snapshotFrom(view);
    setSnapshot(next);
    return next;
  };
  if (error && !snapshot) {
    return <section aria-label="任务管家模型" className="space-y-2 border-b border-border p-4">
      <h2 className="text-sm font-semibold">任务管家模型</h2>
      <p role="alert" className="break-words text-sm text-destructive">{error}</p>
      <Button type="button" variant="outline" onClick={() => setNonce(value => value + 1)}>重新读取</Button>
    </section>;
  }
  return <WorkTaskManagerModel mode="task" taskId={taskId} snapshot={snapshot} onReread={reread} />;
}

/** Unstarted task messages show immediate optimistic feedback, save the requirement, and start in 1 step by default. */
export function WorkDraft({ task, onRefresh, disabled, onBusy }: {
  task: TaskDetail;
  onRefresh: () => Promise<TaskDetail | undefined>;
  disabled: boolean;
  onBusy: (busy: boolean) => void;
}) {
  const composer = useWorkConversationState({ kind: "planner", taskId: task.task_id });
  const [busy, setBusy] = useState(false);
  const [autoStart, setAutoStart] = useState(true);
  const [optimistic, setOptimistic] = useState<{ text: string; phase: "saving" | "starting" } | null>(null);
  const [statusNote, setStatusNote] = useState("");
  const [error, setError] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const pending = useRef<{ requirement: string; text: string } | null>(null);
  const locked = useRef(false);
  const live = useRef(true);
  const footer = useRef<HTMLDivElement>(null);
  const restoreFocus = useRef(false);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; onBusy(false); };
  }, [onBusy]);
  useEffect(() => {
    if (busy || !restoreFocus.current) return;
    restoreFocus.current = false;
    // Disabling the input blurs it in browsers. Do not steal focus from another control.
    if (document.activeElement === document.body || footer.current?.contains(document.activeElement))
      footer.current?.querySelector("textarea")?.focus();
  }, [busy]);

  const lock = (value: boolean) => { locked.current = value; setBusy(value); onBusy(value); };
  const readback = async (): Promise<TaskDetail | undefined> => {
    const current = await onRefresh();
    if (!live.current) return undefined;
    if (!current || current.task_id !== task.task_id) throw new Error("尚未读到已保存的需求，请重新读取");
    if (current.requirement !== pending.current?.requirement)
      throw new Error("需求已在其他窗口修改，已显示最新版本；请核对后重新发送");
    if (composer.value.draft === pending.current.text) composer.setDraft("");
    composer.rememberHistory([...composer.value.history, pending.current.text]);
    pending.current = null;
    setUncertain(false); setError("");
    return current;
  };
  const send = async (text: string) => {
    if (disabled || locked.current || !text.trim()) return;
    restoreFocus.current = !!footer.current?.contains(document.activeElement);
    lock(true); setError(""); setStatusNote("");
    // Show immediate optimistic feedback and clear composer before awaiting network round-trips.
    setOptimistic({ text, phase: "saving" });
    composer.setDraft("");
    let writing = false;
    let savedTask: TaskDetail | undefined;
    try {
      // Append to a fresh server value, including edits made in the right panel.
      const current = await onRefresh();
      if (!live.current) return;
      if (!current || current.task_id !== task.task_id || !isUnstartedTask(current.status))
        throw new Error("任务已不在待开始阶段，请重新读取任务");
      const requirement = current.requirement ? `${current.requirement}\n\n${text}` : text;
      pending.current = { requirement, text };
      writing = true;
      const version = Math.max(1, ...(current.requirement_versions ?? []).map(item => item.version));
      await editTaskRequirement(task.task_id, requirement, version);
      if (live.current) savedTask = await readback();
    } catch (err) {
      if (!live.current) return;
      setOptimistic(null);
      composer.setDraft(text);
      if (err instanceof V1Error && err.code === "requirement_changed") {
        pending.current = null; setUncertain(false);
        try {
          const latest = await onRefresh();
          if (!latest || latest.task_id !== task.task_id) throw new Error("未能读取最新需求");
          if (live.current) setError("需求已在其他窗口修改，已显示最新版本；请核对后重新发送");
        } catch (refreshError) {
          if (live.current) setError(`需求已在其他窗口修改，读取最新需求失败：${errorText(refreshError)}`);
        }
        lock(false);
        return;
      }
      setError(errorText(err));
      // A failed read/network write may already have saved. Read retry never repeats the write.
      const unknown = writing && !(err instanceof V1Error && err.status >= 400 && err.status < 500);
      setUncertain(unknown);
      if (!unknown) pending.current = null;
      lock(false);
      return;
    }

    if (!live.current) return;
    if (autoStart && savedTask) {
      if (!savedTask.work_dir?.trim()) {
        setOptimistic(null);
        setStatusNote("需求已保存；请先选择有效目录后再点击「开始」。");
        lock(false);
        return;
      }
      setOptimistic({ text, phase: "starting" });
      try {
        await startReadyTask(task.task_id);
        if (live.current) await onRefresh();
      } catch (startErr) {
        if (live.current) {
          setError(`需求已保存，但启动任务失败：${errorText(startErr)}`);
        }
      }
    }
    if (live.current) {
      setOptimistic(null);
      lock(false);
    }
  };
  const retry = async () => {
    if (locked.current) return;
    lock(true);
    try { await readback(); }
    catch (err) { if (live.current) setError(errorText(err)); }
    finally { if (live.current) lock(false); }
  };
  const versions = task.requirement_versions ?? [];
  const version = versions.length ? Math.max(...versions.map(item => item.version)) : task.requirement ? 1 : null;
  return <section aria-label="草稿编辑" className="flex min-h-0 flex-1 flex-col">
    <div className="min-h-0 flex-1 overflow-y-auto">
      <DraftTaskManager taskId={task.task_id} />
      <section aria-label="需求草稿" className="space-y-3 p-4">
        <h2 className="text-sm font-semibold">需求草稿{version !== null && <span className="ml-2 text-xs font-normal text-muted-foreground">版本 {version}</span>}</h2>
        {task.requirement ? <p className="whitespace-pre-wrap break-words text-sm [overflow-wrap:anywhere]">{task.requirement}</p>
          : !optimistic && <p className="text-sm text-muted-foreground">描述你想完成的任务。发送后将保存需求并直接开始任务。</p>}
        {optimistic && (
          <div data-draft-optimistic="" className="rounded-lg border border-border bg-card px-3 py-2 text-sm">
            <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{optimistic.text}</p>
            <p role="status" className="mt-1 text-xs text-muted-foreground">
              {optimistic.phase === "starting" ? "正在启动任务…" : "正在保存需求…"}
            </p>
          </div>
        )}
      </section>
    </div>
    <div ref={footer} className="shrink-0 space-y-2 border-t border-border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          {autoStart ? "发送后将保存需求并立即开始任务。" : taskConversationHint("zh", "before_start")}
        </p>
        <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
          <input
            type="checkbox"
            checked={autoStart}
            disabled={disabled || busy}
            onChange={(event) => setAutoStart(event.target.checked)}
            className="h-3.5 w-3.5 rounded border-input accent-primary focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          <span>发送后立即开始</span>
        </label>
      </div>
      {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
      {statusNote && <p role="status" className="break-words text-xs text-muted-foreground">{statusNote}</p>}
      {uncertain && <Button variant="outline" onClick={() => void retry()}>重新读取需求</Button>}
      {busy && !uncertain && !optimistic && <p role="status" className="text-xs text-muted-foreground">正在保存需求…</p>}
      <ChatComposer draft={composer.value.draft} onDraft={composer.setDraft}
        staged={composer.value.staged} onStaged={composer.setStaged} history={composer.value.history}
        replying={false} canStop={false} onStop={() => {}} controls="neutral" copy={WORK_COMPOSER_COPY}
        disabled={disabled || busy} onSend={text => void send(text)} />
    </div>
  </section>;
}
