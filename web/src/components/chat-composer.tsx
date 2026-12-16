import { ArrowUp, FileText, Loader2, Pencil, Plus, Square, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent, type ReactNode } from "react";
import {
  ComposerAutocomplete,
  computeComposerSuggestions,
  type ComposerMentionItem,
  type ComposerSuggestion,
} from "@/components/composer-autocomplete";
import { Button } from "@/components/ui/button";
import { VoiceDictationButton } from "@/components/voice-dictation-button";
import { WorkAccountSwitcher } from "@/components/work-account-switcher";
import type { ChatAttachmentInput } from "@/lib/api";
import { composerKeyAction, joinStaged, pullBack, STAGED_MAX, steerShortcutLabel, type ComposerState } from "@/lib/composer";
import { useWorkLocale } from "@/lib/i18n";
import { prioritizeFront, steerFallbackNotice, type SteerRollback } from "@/lib/steer";
import { formatBytes } from "@/lib/utils";

const MAX_ATTACHMENTS = 6;
const MAX_TOTAL_BYTES = 10 * 1024 * 1024;

interface PendingAttachment {
  id: string;
  filename: string;
  mime: string;
  size: number;
  content_base64: string;
  previewUrl: string | null;
}

function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(reader.error ?? new Error("读取附件失败"));
    reader.readAsDataURL(file);
  });
}

export interface ComposerCopy {
  idle: string; replying: string; stoppable: string; full: string;
  queued: string; edit: string; recallItem?: string; remove: string; message: string;
  stop: string; stopReason: string; queue: string; queueButton: string; send: string;
  replyingSteer?: (shortcut: string) => string;
  stoppableSteer?: (shortcut: string) => string;
  steer?: (shortcut: string) => string;
  steerButton?: string;
  prioritize?: (shortcut: string) => string;
  prioritizeButton?: string;
}

export interface ChatComposerProps {
  draft: string;
  onDraft: (draft: string) => void;
  staged: string[];
  onStaged: (staged: string[]) => void;
  history: string[];
  replying: boolean;
  canStop: boolean;
  /** Why a reply cannot be stopped though stopping is on (its runtime has no interrupt): Stop shows disabled with it. */
  stopRefusal?: string;
  /** Whether the running turn accepts mid-turn steer (`delivery: "steer"`). Only meaningful when `onSteer` is supplied. */
  canSteer?: boolean;
  /** Supplied on composers that support mid-turn steer or priority-front queue fallback. */
  onSteer?: (text: string, rollback: SteerRollback) => void;
  /** Called when the user triggers Ctrl/Cmd+Enter or clicks the fallback action while replying and `canSteer` is false. */
  onSteerUnavailable?: () => void;
  /** Enable inline priority-front queue fallback action when `replying` and `canSteer` is false. */
  steerFallback?: boolean;
  onSend: (text: string, attachments?: ChatAttachmentInput[]) => void;
  onStop: () => void;
  notice?: string;
  disabled?: boolean;
  /** Send and Queue stay primary unless a page asks for neutral controls. */
  controls?: "primary" | "neutral";
  copy?: ComposerCopy;
  /** Enable image clipboard paste, drag-and-drop and file picker attachments (Manager chats). */
  attachmentsEnabled?: boolean;
  /** Optional external upload handler for task workspace attachments (file picker, paste, drag-and-drop). */
  onUploadFiles?: (files: File[]) => void | Promise<void>;
  /** Whether an external attachment upload is currently in progress. */
  uploadBusy?: boolean;
  /** Opt-in Web Speech dictation button next to the composer input. Defaults to false. */
  voiceDictationEnabled?: boolean;
  /** Enable `/` slash commands and `@` mentions autocomplete popover. */
  autocompleteMode?: "manager" | "task";
  /** Candidates for `@` mention autocomplete. */
  mentions?: ComposerMentionItem[];
  /** Optional content rendered on the left side of the subtle footer bar (e.g. inline Model/Profile switcher). */
  footerLeft?: ReactNode;
  /** Optional session key to render the inline Orca-style OAuth account switcher pill. */
  sessionKey?: string;
  /** Optional active OAuth provider id for the inline account switcher pill. */
  providerId?: string;
  /** Optional active runtime type for the inline account switcher pill. */
  runtimeType?: string;
}

const IDLE_PLACEHOLDER = "Type a message... (Shift+Enter for a new line)";
const REPLYING_PLACEHOLDER = "Replying… Enter queues";
const REPLYING_STOPPABLE_PLACEHOLDER = "Replying… Enter queues, Esc stops";
const FULL_NOTICE = "Queue is full";
const EN_DEFAULT_COPY: ComposerCopy = {
  idle: IDLE_PLACEHOLDER, replying: REPLYING_PLACEHOLDER, stoppable: REPLYING_STOPPABLE_PLACEHOLDER,
  full: FULL_NOTICE, queued: "Queued · sent when the reply ends", edit: "Edit",
  recallItem: "Recall queued message to edit", remove: "Remove queued message",
  message: "Message", stop: "Stop the reply (Esc)", stopReason: "Stop the reply", queue: "Queue message", queueButton: "Queue", send: "Send",
  replyingSteer: (shortcut) => `Replying… Enter queues · ${shortcut} merges now`,
  stoppableSteer: (shortcut) => `Replying… Enter queues · ${shortcut} merges now, Esc stops`,
  steer: (shortcut) => `Merge now (${shortcut})`,
  steerButton: "Merge now",
  prioritize: (shortcut) => `Prioritize next (${shortcut})`,
  prioritizeButton: "Prioritize next",
};
const ZH_DEFAULT_COPY: ComposerCopy = {
  idle: "输入消息…（Shift+Enter 换行）",
  replying: "正在回复… 按 Enter 加入队列",
  stoppable: "正在回复… 按 Enter 加入队列，Esc 停止",
  full: "队列已满",
  queued: "已排队 · 回复结束后发送",
  edit: "编辑",
  recallItem: "撤回此条到输入框编辑",
  remove: "移除排队消息",
  message: "消息",
  stop: "停止回复（Esc）",
  stopReason: "停止回复",
  queue: "加入队列",
  queueButton: "加入队列",
  send: "发送",
  replyingSteer: (shortcut) => `正在回复… Enter 排队，${shortcut} 立即并入`,
  stoppableSteer: (shortcut) => `正在回复… Enter 排队，${shortcut} 立即并入，Esc 停止`,
  steer: (shortcut) => `立即并入（${shortcut}）`,
  steerButton: "立即并入",
  prioritize: (shortcut) => `优先插队（${shortcut}）`,
  prioritizeButton: "优先插队",
};

export function ChatComposer(props: ChatComposerProps) {
  const {
    draft, onDraft, staged, onStaged, history, replying, canStop, stopRefusal,
    canSteer, onSteer, onSteerUnavailable, steerFallback = false, onSend, onStop, notice, disabled, controls,
    attachmentsEnabled = false, onUploadFiles, uploadBusy = false, voiceDictationEnabled = false, autocompleteMode, mentions = [], footerLeft,
    sessionKey, providerId, runtimeType,
  } = props;
  const canPickFiles = attachmentsEnabled || Boolean(onUploadFiles);
  const { locale: workLocale, explicitLocale } = useWorkLocale();
  const copyLocale = explicitLocale ?? (props.copy ? workLocale : "en");
  const defaultCopy = copyLocale === "zh" ? ZH_DEFAULT_COPY : EN_DEFAULT_COPY;
  const copy = props.copy ?? defaultCopy;
  const ctx = (zh: string, en: string) => (copyLocale === "zh" ? zh : en);
  const submitVariant = controls === "neutral" ? "outline" as const : undefined;
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const browsingRef = useRef<{ index: number; saved: string } | null>(null);
  const shownRef = useRef<string | null>(null);
  const caretAtEnd = useRef(false);
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [attachmentNotice, setAttachmentNotice] = useState("");
  const [fallbackNotice, setFallbackNotice] = useState("");
  const [dragging, setDragging] = useState(false);
  const [caret, setCaret] = useState(draft.length);
  const [dismissedForDraft, setDismissedForDraft] = useState<string | null>(null);
  const [suggestionIndex, setSuggestionIndex] = useState(0);

  useEffect(() => {
    if (!replying && fallbackNotice) setFallbackNotice("");
  }, [replying, fallbackNotice]);

  // A draft changed from outside (a failed send handing its text back) ends history browsing,
  // so a later Esc cannot restore the saved draft over it.
  useEffect(() => {
    if (browsingRef.current && draft !== shownRef.current) browsingRef.current = null;
  }, [draft]);

  // Auto-grow up to the max height set by the class.
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
    if (caretAtEnd.current) {
      caretAtEnd.current = false;
      el.setSelectionRange(el.value.length, el.value.length);
    }
  }, [draft]);

  const addFiles = async (fileList: FileList | File[]) => {
    if (!canPickFiles || disabled) return;
    const files = [...fileList];
    if (files.length === 0) return;
    if (onUploadFiles) {
      await onUploadFiles(files);
      return;
    }
    setAttachmentNotice("");
    const currentBytes = attachments.reduce((sum, item) => sum + item.size, 0);
    let runningBytes = currentBytes;
    const next: PendingAttachment[] = [];

    for (const file of files) {
      if (attachments.length + next.length >= MAX_ATTACHMENTS) {
        setAttachmentNotice(ctx(`单条消息最多附加 ${MAX_ATTACHMENTS} 个文件。`, `At most ${MAX_ATTACHMENTS} files per message.`));
        break;
      }
      if (runningBytes + file.size > MAX_TOTAL_BYTES) {
        setAttachmentNotice(ctx(`附件总大小不能超过 ${formatBytes(MAX_TOTAL_BYTES)}。`, `Total attachment size cannot exceed ${formatBytes(MAX_TOTAL_BYTES)}.`));
        continue;
      }
      try {
        const b64 = await readFileAsBase64(file);
        const name = file.name?.trim() || `image-${Date.now()}.png`;
        const mime = file.type || "application/octet-stream";
        runningBytes += file.size;
        next.push({
          id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          filename: name,
          mime,
          size: file.size,
          content_base64: b64,
          previewUrl: mime.startsWith("image/") ? `data:${mime};base64,${b64}` : null,
        });
      } catch {
        setAttachmentNotice(ctx(`无法读取附件：${file.name || "未命名文件"}`, `Could not read attachment: ${file.name || "unnamed file"}`));
      }
    }
    if (next.length > 0) setAttachments((prev) => [...prev, ...next]);
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    if (!canPickFiles || disabled) return;
    const items = [...(e.clipboardData?.items ?? [])];
    const files = items
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile())
      .filter((file): file is File => file !== null);
    if (files.length > 0) {
      e.preventDefault();
      void addFiles(files);
    }
  };

  const handleDrop = (e: DragEvent<HTMLFormElement>) => {
    if (disabled) return;
    setDragging(false);
    const draggedPath = e.dataTransfer?.getData("application/x-looper-file-path")?.trim();
    if (draggedPath) {
      e.preventDefault();
      const next = draft.trim() ? `${draft.trimEnd()} ${draggedPath}` : draggedPath;
      onDraft(next);
      return;
    }
    if (!canPickFiles) return;
    const files = [...(e.dataTransfer?.files ?? [])];
    if (files.length > 0) {
      e.preventDefault();
      void addFiles(files);
    }
  };

  const suggestionGroup = autocompleteMode && dismissedForDraft !== draft && !replying
    ? computeComposerSuggestions(draft, Math.min(caret, draft.length), autocompleteMode, mentions)
    : null;
  const activeSuggestionIndex = suggestionGroup
    ? Math.min(suggestionIndex, suggestionGroup.items.length - 1)
    : 0;

  const applySuggestion = (item: ComposerSuggestion) => {
    if (!suggestionGroup) return;
    const suffix = item.kind === "mention" ? " " : "";
    const nextDraft = `${draft.slice(0, suggestionGroup.triggerStart)}${item.insertText}${suffix}${draft.slice(suggestionGroup.triggerEnd)}`;
    const nextCaret = suggestionGroup.triggerStart + item.insertText.length + suffix.length;
    setDismissedForDraft(null);
    setSuggestionIndex(0);
    setCaret(nextCaret);
    onDraft(nextDraft);
    window.setTimeout(() => {
      const el = inputRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(nextCaret, nextCaret);
      }
    }, 0);
  };

  const stage = (text: string) => {
    onStaged([...staged, text]);
    onDraft("");
    browsingRef.current = null;
  };

  const pull = (next: string) => {
    onStaged([]);
    browsingRef.current = null;
    onDraft(next);
    caretAtEnd.current = true;
    inputRef.current?.focus();
  };

  const recallQueuedItem = (index: number) => {
    const item = staged[index];
    if (item === undefined) return;
    const nextStaged = staged.filter((_, j) => j !== index);
    onStaged(nextStaged);
    browsingRef.current = null;
    onDraft(pullBack([item], draft));
    caretAtEnd.current = true;
    inputRef.current?.focus();
  };

  const hasSteer = !!onSteer;
  const steerReady = replying && hasSteer && !!canSteer;
  const steerFallbackReady = replying && hasSteer && !canSteer && steerFallback;
  const shortcut = steerShortcutLabel();
  const steerNow = (text: string) => {
    if (!onSteer || !text) return;
    const rollback: SteerRollback = { staged: [...staged], draft };
    onStaged([]);
    onDraft("");
    browsingRef.current = null;
    setFallbackNotice("");
    onSteer(text, rollback);
  };
  const triggerSteerUnavailable = () => {
    if (onSteerUnavailable) {
      onSteerUnavailable();
      return;
    }
    if (steerFallback) {
      if (draft.trim()) {
        onStaged(prioritizeFront(staged, draft));
        onDraft("");
        browsingRef.current = null;
      }
      setFallbackNotice(steerFallbackNotice(copyLocale));
    }
  };

  const dispatchSend = (text: string) => {
    setFallbackNotice("");
    if (attachments.length > 0) {
      const payload: ChatAttachmentInput[] = attachments.map((item) => ({
        filename: item.filename,
        content_base64: item.content_base64,
      }));
      setAttachments([]);
      setAttachmentNotice("");
      onSend(text || ctx("请查看附件", "Please see the attached file(s)."), payload);
      return;
    }
    onSend(text);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (suggestionGroup && !e.nativeEvent.isComposing) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSuggestionIndex((idx) => (idx + 1) % suggestionGroup.items.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSuggestionIndex((idx) => (idx - 1 + suggestionGroup.items.length) % suggestionGroup.items.length);
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        applySuggestion(suggestionGroup.items[activeSuggestionIndex]);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setDismissedForDraft(draft);
        return;
      }
    }

    if (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey && !e.nativeEvent.isComposing
      && !replying && draft.trim() === "" && attachments.length > 0) {
      e.preventDefault();
      onStaged([]);
      browsingRef.current = null;
      dispatchSend(ctx("请查看附件", "Please see the attached file(s)."));
      return;
    }

    const el = e.currentTarget;
    const state: ComposerState = {
      draft,
      caretStart: el.selectionStart ?? draft.length,
      caretEnd: el.selectionEnd ?? draft.length,
      staged,
      history,
      browsing: browsingRef.current,
      replying,
      canStop,
      hasSteer,
      canSteer: !!canSteer,
    };
    const action = composerKeyAction(state, {
      key: e.key,
      shiftKey: e.shiftKey,
      ctrlKey: e.ctrlKey,
      altKey: e.altKey,
      metaKey: e.metaKey,
      isComposing: e.nativeEvent.isComposing,
      keyCode: e.keyCode,
      repeat: e.repeat,
    });
    if (action.type === "none") return;
    e.preventDefault();
    switch (action.type) {
      case "send":
        onStaged([]);
        browsingRef.current = null;
        dispatchSend(action.text);
        break;
      case "steer":
        steerNow(action.text);
        break;
      case "steer_unavailable":
        triggerSteerUnavailable();
        break;
      case "stage":
        stage(action.text);
        break;
      case "stop":
        if (action.clearDraft) onDraft("");
        onStop();
        break;
      case "pull":
        pull(action.draft);
        break;
      case "show":
        browsingRef.current = action.browsing;
        shownRef.current = action.draft;
        caretAtEnd.current = true;
        onDraft(action.draft);
        break;
      case "restore":
        browsingRef.current = null;
        caretAtEnd.current = true;
        onDraft(action.draft);
        break;
      case "full":
      case "ignore":
        break;
    }
  };

  const hasDraft = draft.trim() !== "";
  const canSubmitIdle = hasDraft || attachments.length > 0;
  const steerText = joinStaged([...staged, draft]);
  const full = replying && hasDraft && staged.length >= STAGED_MAX;
  const shownNotice = attachmentNotice || notice || fallbackNotice || (full ? copy.full : undefined);
  const placeholder = !replying
    ? copy.idle
    : steerReady
      ? (canStop
          ? (copy.stoppableSteer ?? defaultCopy.stoppableSteer!)(shortcut)
          : (copy.replyingSteer ?? defaultCopy.replyingSteer!)(shortcut))
      : (canStop ? copy.stoppable : copy.replying);

  const submit = () => {
    if (!canSubmitIdle) return;
    if (replying) {
      if (hasDraft && !full) stage(draft.trim());
      return;
    }
    onStaged([]);
    browsingRef.current = null;
    dispatchSend(joinStaged([...staged, draft]));
  };

  return (
    <div className="flex flex-col gap-2">
      {staged.length > 0 && (
        <div className="rounded-lg border border-border bg-muted/40 p-2 transition-opacity duration-150 motion-reduce:transition-none">
          <div className="mb-1 flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-muted-foreground">{copy.queued}</span>
            <Button type="button" variant="ghost" size="sm" className="min-h-11" onClick={() => pull(pullBack(staged, draft))}>
              {copy.edit}
            </Button>
          </div>
          <ul className="flex max-h-[30vh] flex-col gap-1 overflow-y-auto">
            {staged.map((item, i) => (
              <li key={i} data-queued-item={i} className="flex items-start gap-1.5 rounded-md px-1 py-0.5 transition-colors hover:bg-muted/50">
                <span className="line-clamp-3 min-w-0 flex-1 whitespace-pre-wrap break-words text-sm">{item}</span>
                <div className="flex shrink-0 items-center gap-0.5">
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    data-recall-queued-item={i}
                    className="h-8 w-8 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0"
                    aria-label={copy.recallItem ?? defaultCopy.recallItem}
                    title={copy.recallItem ?? defaultCopy.recallItem}
                    onClick={() => recallQueuedItem(i)}
                  >
                    <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="h-11 w-11 shrink-0"
                    aria-label={copy.remove}
                    onClick={() => onStaged(staged.filter((_, j) => j !== i))}
                  >
                    <X className="h-4 w-4" aria-hidden="true" />
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}

      {suggestionGroup && (
        <ComposerAutocomplete
          items={suggestionGroup.items}
          activeIndex={activeSuggestionIndex}
          onHover={setSuggestionIndex}
          onSelect={applySuggestion}
        />
      )}

      {attachments.length > 0 && (
        <div aria-label={ctx("待发送附件", "Pending attachments")} className="flex flex-wrap gap-2">
          {attachments.map((item) => (
            <div
              key={item.id}
              className="flex items-center gap-2 rounded-lg border border-border bg-muted/45 px-2 py-1 text-xs"
            >
              {item.previewUrl ? (
                <img src={item.previewUrl} alt={item.filename} className="h-7 w-7 rounded object-cover" />
              ) : (
                <FileText className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
              )}
              <div className="max-w-[10rem] min-w-0">
                <div className="truncate font-medium text-foreground">{item.filename}</div>
                <div className="text-[10px] text-muted-foreground">{formatBytes(item.size)}</div>
              </div>
              <button
                type="button"
                aria-label={ctx(`移除附件 ${item.filename}`, `Remove attachment ${item.filename}`)}
                onClick={() => setAttachments((prev) => prev.filter((a) => a.id !== item.id))}
                className="flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      )}

      <form
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
        onDragOver={(e) => {
          if (disabled) return;
          const hasPath = e.dataTransfer?.types?.includes("application/x-looper-file-path");
          if (!canPickFiles && !hasPath) return;
          e.preventDefault();
          if (!dragging) setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={handleDrop}
        className={`flex flex-col rounded-2xl border bg-card shadow-sm transition-all focus-within:border-ring/50 focus-within:ring-2 focus-within:ring-ring/20 ${dragging ? "border-primary/50 ring-2 ring-primary/40 bg-primary/5" : "border-border/70"}`}
      >
        <textarea
          ref={inputRef}
          rows={1}
          value={draft}
          disabled={disabled}
          onChange={(e) => {
            browsingRef.current = null;
            setDismissedForDraft(null);
            setSuggestionIndex(0);
            setCaret(e.target.selectionStart ?? e.target.value.length);
            onDraft(e.target.value);
          }}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? draft.length)}
          onPaste={handlePaste}
          onKeyDown={onKeyDown}
          placeholder={placeholder}
          aria-label={copy.message}
          className="max-h-40 min-h-11 w-full resize-none overflow-y-auto bg-transparent px-4 pt-3 pb-1.5 text-sm leading-6 text-foreground placeholder:text-muted-foreground outline-none disabled:opacity-60"
          autoFocus
        />
        <div className="flex flex-wrap items-center justify-between gap-2 px-2.5 pb-2 pt-1">
          <div className="flex min-w-0 items-center gap-1.5">
            {canPickFiles && (
              <>
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  hidden
                  onChange={(e) => {
                    if (e.target.files) void addFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                <button
                  type="button"
                  disabled={disabled || uploadBusy || (attachmentsEnabled && replying)}
                  aria-label={ctx("添加附件", "Add attachment")}
                  title={ctx("添加图片或文件（也支持 ⌘V 粘贴截图或拖放）", "Add images or files (also supports paste or drag-and-drop)")}
                  onClick={() => fileInputRef.current?.click()}
                  className="flex h-7 w-7 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-45"
                >
                  {uploadBusy ? (
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  ) : (
                    <Plus className="h-4 w-4" aria-hidden="true" />
                  )}
                </button>
              </>
            )}
            {footerLeft && <div className="min-w-0">{footerLeft}</div>}
            {sessionKey && (
              <WorkAccountSwitcher
                sessionKey={sessionKey}
                providerId={providerId}
                runtimeType={runtimeType}
                disabled={disabled}
              />
            )}
          </div>
          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            {voiceDictationEnabled && (
              <VoiceDictationButton
                disabled={disabled}
                onTranscript={(text, { isFinal }) => {
                  if (!isFinal) return;
                  const trimmed = text.trim();
                  if (!trimmed) return;
                  onDraft(draft ? `${draft.trimEnd()} ${trimmed}` : trimmed);
                }}
              />
            )}
            {replying ? (
              <>
                {canStop ? (
                  <Button type="button" variant="destructive" className="h-8 w-8 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0 rounded-full p-0" aria-label={copy.stop} onClick={onStop}>
                    <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
                  </Button>
                ) : (
                  stopRefusal && (
                    // A disabled button gets no pointer events: the wrapper carries the tooltip.
                    <span title={stopRefusal} className="shrink-0">
                      <Button type="button" variant="destructive" className="h-8 w-8 pointer-coarse:h-11 pointer-coarse:w-11 rounded-full p-0" aria-label={`${copy.stopReason}: ${stopRefusal}`} disabled>
                        <Square className="h-3.5 w-3.5 fill-current" aria-hidden="true" />
                      </Button>
                    </span>
                  )
                )}
                <Button type="submit" variant={submitVariant} size="sm" className="h-8 pointer-coarse:h-11 shrink-0 rounded-full px-3 text-xs" aria-label={copy.queue} disabled={disabled || !hasDraft || full}>
                  {copy.queueButton}
                </Button>
                {steerReady && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-8 min-w-11 pointer-coarse:h-11 shrink-0 rounded-full px-3 text-xs"
                    aria-label={(copy.steer ?? defaultCopy.steer!)(shortcut)}
                    disabled={disabled || steerText === ""}
                    onClick={() => steerNow(steerText)}
                  >
                    {copy.steerButton ?? defaultCopy.steerButton}
                  </Button>
                )}
                {steerFallbackReady && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    data-steer-fallback-button=""
                    className="h-8 min-w-11 pointer-coarse:h-11 shrink-0 rounded-full px-3 text-xs"
                    aria-label={(copy.prioritize ?? defaultCopy.prioritize!)(shortcut)}
                    disabled={disabled || !hasDraft}
                    onClick={triggerSteerUnavailable}
                  >
                    {copy.prioritizeButton ?? defaultCopy.prioritizeButton}
                  </Button>
                )}
              </>
            ) : (
              <button
                type="submit"
                aria-label={copy.send}
                title={copy.send}
                disabled={disabled || !canSubmitIdle}
                className={`flex h-8 w-8 pointer-coarse:h-11 pointer-coarse:w-11 shrink-0 items-center justify-center rounded-full transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  !disabled && canSubmitIdle
                    ? "bg-foreground text-background hover:bg-foreground/90"
                    : "bg-muted text-muted-foreground/60 cursor-not-allowed"
                }`}
              >
                <ArrowUp className="h-4 w-4" aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
      </form>
      {shownNotice && (
        <p role="status" className="px-1 text-xs text-muted-foreground">
          {shownNotice}
        </p>
      )}
    </div>
  );
}
