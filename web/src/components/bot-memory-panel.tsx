import { useCallback, useEffect, useId, useRef, useState } from "react";
import { ChevronDown, ChevronRight, FolderSync, History, Plus, RefreshCw, RotateCcw, Save, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LABEL } from "@/components/registry-ui";
import { StudioBanner } from "@/components/digital-employee-copilot-panels";
import {
  convergeBotMemories,
  getBotMemory,
  listBotMemories,
  runBotMemoryTidy,
  undoBotMemory,
  updateBotMemory,
  type BotMemoryDoc,
  type BotMemoryHistoryEntry,
  type BotMemorySummary,
  type BotMemoryTidyResponse,
} from "@/lib/api-bot-memories";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";

const DEFAULT_DOCS = ["MEMORY.md", "memory/archive.md"] as const;

function tierLabel(tier: string, tx: (zh: string, en: string) => string): string {
  if (tier === "tier1_soul") return tx("L1 身份", "L1 Soul");
  if (tier === "tier2_hot_memory") return tx("L2 核心记忆", "L2 Hot Index");
  if (tier === "tier4_archive") return tx("L4 归档", "L4 Archive");
  return tx("L3 主题笔记", "L3 Topic");
}

function actorLabel(actor: string, tx: (zh: string, en: string) => string): string {
  if (actor === "operator") return tx("操作者", "Operator");
  if (actor === "tidy_up") return tx("夜间整理", "Tidy-up");
  if (actor === "mirror_sync") return tx("本地镜像同步", "Mirror Sync");
  if (actor === "bot") return "Bot";
  if (actor === "worker") return tx("执行者", "Worker");
  if (actor === "backfill") return tx("存量归并", "Backfill");
  if (actor === "undo") return tx("撤回", "Undo");
  return tx("系统", "System");
}

export function BotMemoryPanel({
  managerId,
  managerName,
}: {
  managerId: string;
  managerName: string;
}) {
  const id = useId();
  const { tx } = useWorkLocale();
  const reqIdRef = useRef(0);
  const [mirrorDir, setMirrorDir] = useState("");
  const [docs, setDocs] = useState<BotMemorySummary[]>([]);
  const [activeKey, setActiveKey] = useState<string>("MEMORY.md");
  const [doc, setDoc] = useState<BotMemoryDoc | null>(null);
  const [draft, setDraft] = useState("");
  const [reason, setReason] = useState("");
  const [history, setHistory] = useState<BotMemoryHistoryEntry[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [metaOpen, setMetaOpen] = useState(false);
  const [newTopicSlug, setNewTopicSlug] = useState("");
  const [tidyPreview, setTidyPreview] = useState<BotMemoryTidyResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadList = useCallback(async () => {
    const res = await listBotMemories(managerId, true);
    setMirrorDir(res.mirror_dir);
    setDocs(res.documents);
    return res.documents;
  }, [managerId]);

  const loadDoc = useCallback(
    async (docKey: string) => {
      const seq = ++reqIdRef.current;
      const res = await getBotMemory(managerId, docKey, 30, true);
      if (seq !== reqIdRef.current) return;
      setDoc(res.document);
      setDraft(res.document.content);
      setHistory(res.history);
    },
    [managerId],
  );

  const refreshAll = useCallback(
    async (targetKey?: string) => {
      setLoading(true);
      setError("");
      try {
        await loadList();
        await loadDoc(targetKey ?? activeKey);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setLoading(false);
      }
    },
    [activeKey, loadDoc, loadList],
  );

  useEffect(() => {
    setActiveKey("MEMORY.md");
    setTidyPreview(null);
    setNotice("");
    setError("");
    void refreshAll("MEMORY.md");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [managerId]);

  const handleSelectDoc = async (docKey: string) => {
    setActiveKey(docKey);
    setLoading(true);
    setError("");
    try {
      await loadDoc(docKey);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  };

  const handleCreateTopic = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = newTopicSlug
      .trim()
      .toLowerCase()
      .replace(/^memory\//, "")
      .replace(/\.md$/, "")
      .replace(/[^a-z0-9_-]+/g, "-")
      .replace(/^-+|-+$/g, "");
    if (!cleaned || cleaned === "archive") {
      setError(tx("请输入有效的小写主题名（不能为 archive）。", "Enter a valid lowercase topic slug (not archive)."));
      return;
    }
    const key = `memory/${cleaned}.md`;
    setNewTopicSlug("");
    await handleSelectDoc(key);
  };

  const handleSave = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await updateBotMemory({
        bot_id: managerId,
        doc_key: activeKey,
        content: draft,
        expected_version: doc && doc.version > 0 ? doc.version : undefined,
        reason: reason.trim() || "operator edit",
      });
      setDoc(res.document);
      setDraft(res.document.content);
      setReason("");
      const guardCount = res.guardrail_events.length;
      setNotice(
        guardCount > 0
          ? tx(
              `已保存 ${activeKey}（v${res.document.version}），触发 ${guardCount} 项护栏校验并同步至本地镜像。`,
              `Saved ${activeKey} (v${res.document.version}) with ${guardCount} guardrail check(s) and synced local mirror.`,
            )
          : tx(
              `已保存 ${activeKey}（v${res.document.version}）并同步至本地 Markdown 镜像。`,
              `Saved ${activeKey} (v${res.document.version}) and synced local Markdown mirror.`,
            ),
      );
      await loadList();
      await loadDoc(activeKey);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleUndo = async (entry: BotMemoryHistoryEntry) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await undoBotMemory(
        entry.batch_id
          ? { bot_id: managerId, batch_id: entry.batch_id, reason: `undo batch ${entry.batch_id}` }
          : { bot_id: managerId, doc_key: entry.doc_key, target_version: entry.version, reason: `restore v${entry.version}` },
      );
      setNotice(
        res.undone_batch_id
          ? tx(
              `已一键撤回整理批次 ${res.undone_batch_id}（恢复 ${res.restored_documents.length} 份记忆文档）。`,
              `Undid Tidy-up batch ${res.undone_batch_id} (restored ${res.restored_documents.length} document(s)).`,
            )
          : tx(
              `已恢复 ${entry.doc_key} 至 v${entry.version} 内容。`,
              `Restored ${entry.doc_key} to v${entry.version}.`,
            ),
      );
      await refreshAll(activeKey);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleTidy = async (dryRun: boolean) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await runBotMemoryTidy({ bot_id: managerId, dry_run: dryRun, force: true });
      setTidyPreview(res);
      if (dryRun) {
        setNotice(
          tx(
            `整理预览完成：拟执行 ${res.actions.length} 条动作（预计移出 ${res.removed_lines} 行，原因：${res.reason}）。`,
            `Tidy-up preview ready: ${res.actions.length} action(s), -${res.removed_lines} line(s) (${res.reason}).`,
          ),
        );
      } else if (res.applied) {
        setNotice(
          tx(
            `夜间整理已执行（批次 ${res.batch_id}），原文已先写入 memory/archive.md，支持在历史中一键撤回。`,
            `Tidy-up applied (batch ${res.batch_id}); originals archived first in memory/archive.md with 1-click Undo.`,
          ),
        );
        await refreshAll(activeKey);
      } else {
        setNotice(tx(`本次无需整理（${res.reason}）。`, `No tidy-up changes applied (${res.reason}).`));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleConverge = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await convergeBotMemories(managerId);
      setNotice(
        tx(
          `存量记忆归并完成：专岗记忆 ${res.migrated_specialists}、经验教训 ${res.migrated_lessons}、草稿 ${res.migrated_scratchpads}。`,
          `Legacy convergence complete: ${res.migrated_specialists} specialist(s), ${res.migrated_lessons} lesson(s), ${res.migrated_scratchpads} scratchpad(s).`,
        ),
      );
      await refreshAll(activeKey);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const allDocKeys = Array.from(new Set([...DEFAULT_DOCS, ...docs.map((d) => d.doc_key), activeKey]));
  const docSummaryMap = new Map(docs.map((d) => [d.doc_key, d]));
  const isDirty = doc !== null && draft !== doc.content;

  return (
    <div className="space-y-3" data-bot-memory-panel={managerId}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          {tx(
            `${managerName} 的四层运行记忆账本（PostgreSQL 事务权威 + 本地 Markdown 自动镜像 + 六道宿主护栏）。`,
            `4-tier operational memory for ${managerName} (PostgreSQL authority + local Markdown mirror + 6 host guardrails).`,
          )}
        </p>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy || loading}
            data-bot-memory-tidy-preview=""
            onClick={() => void handleTidy(true)}
          >
            <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
            {tx("整理预览", "Preview Tidy-up")}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy || loading}
            data-bot-memory-tidy-apply=""
            onClick={() => void handleTidy(false)}
          >
            {tx("立即整理", "Apply Tidy-up")}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy || loading}
            data-bot-memory-converge=""
            onClick={() => void handleConverge()}
          >
            <FolderSync className="h-3.5 w-3.5" aria-hidden="true" />
            {tx("归并旧记忆", "Converge Legacy")}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={busy || loading}
            onClick={() => void refreshAll(activeKey)}
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            {tx("刷新", "Refresh")}
          </Button>
        </div>
      </div>

      {error && (
        <StudioBanner
          tone="error"
          role="alert"
          dismissLabel={tx("关闭错误提示", "Dismiss error")}
          onDismiss={() => setError("")}
        >
          <span className="flex flex-wrap items-center gap-2">
            <span>{error}</span>
            <Button type="button" size="sm" variant="outline" disabled={loading || busy} onClick={() => void refreshAll(activeKey)}>
              {tx("重试", "Retry")}
            </Button>
          </span>
        </StudioBanner>
      )}
      {notice && (
        <StudioBanner
          tone="success"
          role="status"
          dismissLabel={tx("关闭状态提示", "Dismiss notice")}
          onDismiss={() => setNotice("")}
        >
          {notice}
        </StudioBanner>
      )}

      <div className="flex flex-wrap items-center gap-1.5">
        {allDocKeys.map((key) => {
          const summary = docSummaryMap.get(key);
          const selected = key === activeKey;
          return (
            <Button
              key={key}
              type="button"
              size="sm"
              variant={selected ? "default" : "outline"}
              data-bot-memory-doc={key}
              onClick={() => void handleSelectDoc(key)}
            >
              <span className="font-mono text-xs">{key}</span>
              {summary && (
                <span className="ml-1 text-[11px] opacity-80">v{summary.version}</span>
              )}
            </Button>
          );
        })}
        <form className="flex items-center gap-1" onSubmit={(e) => void handleCreateTopic(e)}>
          <Input
            value={newTopicSlug}
            onChange={(e) => setNewTopicSlug(e.target.value)}
            placeholder={tx("新建主题名…", "New topic slug…")}
            aria-label={tx("新建主题记忆文件名", "New topic memory slug")}
            className="h-8 w-36 text-xs"
          />
          <Button type="submit" size="sm" variant="ghost" disabled={busy}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            {tx("主题", "Topic")}
          </Button>
        </form>
      </div>

      {loading && !doc && (
        <p role="status" className="text-xs text-muted-foreground">
          {tx("正在加载运行记忆…", "Loading Bot memory…")}
        </p>
      )}

      {doc && (
        <div className="space-y-2 rounded-md border border-border bg-card p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <code className="text-xs font-semibold">{doc.doc_key}</code>
              <Badge variant="outline">{tierLabel(doc.tier, tx)}</Badge>
              <Badge variant="outline">v{doc.version}</Badge>
              <span className="text-xs text-muted-foreground">
                {tx(`${doc.line_count} 行 · ${doc.chars} 字`, `${doc.line_count} lines · ${doc.chars} chars`)}
              </span>
            </div>
            <button
              type="button"
              aria-expanded={metaOpen}
              className="inline-flex items-center gap-1 rounded px-1 py-0.5 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
              onClick={() => setMetaOpen((v) => !v)}
            >
              {metaOpen ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" /> : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
              {tx(`护栏元数据（墓碑 ${doc.tombstones.length}）`, `Guardrail metadata (${doc.tombstones.length} tombstones)`)}
            </button>
          </div>

          {metaOpen && (
            <div className="space-y-1 rounded border border-border bg-muted/40 p-2 font-mono text-[11px] text-muted-foreground">
              {mirrorDir && (
                <div data-bot-memory-mirror="">
                  {tx("本地镜像：", "Mirror: ")}
                  {mirrorDir}
                </div>
              )}
              <div>sha256: {doc.sha256 || "—"}</div>
              <div>
                {tx("最近更新：", "Updated: ")}
                {doc.updated_at || "—"}
              </div>
              <div>
                {tx("防诈尸墓碑数：", "Active LRU tombstones: ")}
                {doc.tombstones.length}
              </div>
            </div>
          )}

          <div>
            <label className={LABEL} htmlFor={`${id}-editor`}>
              {tx("Markdown 正文（可用 [protected] 锁定规则行，用 [project:<slug>] 标注项目）", "Markdown content (use [protected] to pin rules and [project:<slug>] to scope entries)")}
            </label>
            <textarea
              id={`${id}-editor`}
              rows={10}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              disabled={busy || loading}
              className="mt-1 w-full rounded-md border border-input bg-background p-2.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            />
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Input
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder={tx("可选变更说明（写入审计历史）…", "Optional change reason (recorded in audit history)…")}
              aria-label={tx("变更说明", "Change reason")}
              className="h-8 min-w-[14rem] flex-1 text-xs"
            />
            <Button
              type="button"
              size="sm"
              data-bot-memory-save=""
              disabled={busy || loading || !isDirty}
              onClick={() => void handleSave()}
            >
              <Save className="h-3.5 w-3.5" aria-hidden="true" />
              {tx("保存并镜像", "Save & Mirror")}
            </Button>
          </div>
        </div>
      )}

      {tidyPreview && (
        <div className="space-y-1.5 rounded-md border border-border bg-muted/30 p-2.5 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium">
              {tx(
                `记忆整理${tidyPreview.dry_run ? "预览" : "执行结果"}（${tidyPreview.actions.length} 条动作）`,
                `Tidy-up ${tidyPreview.dry_run ? "Preview" : "Result"} (${tidyPreview.actions.length} action(s))`,
              )}
            </span>
            <Button type="button" size="sm" variant="ghost" onClick={() => setTidyPreview(null)}>
              {tx("收起", "Hide")}
            </Button>
          </div>
          {tidyPreview.actions.length === 0 ? (
            <p className="text-muted-foreground">{tx("暂无需要合并、归档或降级的内容。", "No lines need merging, retiring, or demoting.")}</p>
          ) : (
            <ul className="space-y-1 font-mono text-[11px]">
              {tidyPreview.actions.map((act, idx) => (
                <li key={idx} className="rounded bg-background/80 px-2 py-1">
                  <Badge variant="outline" className="mr-1.5">{String(act.op ?? "")}</Badge>
                  {Array.isArray(act.lines) ? act.lines.join(", ") : ""}
                  {typeof act.topic === "string" ? ` -> ${act.topic}` : ""}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      <div className="rounded-md border border-border p-2.5">
        <button
          type="button"
          className="flex w-full items-center justify-between rounded px-1 py-0.5 text-left text-xs font-medium focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring pointer-coarse:min-h-11"
          data-bot-memory-history-toggle=""
          aria-expanded={historyOpen}
          onClick={() => setHistoryOpen((v) => !v)}
        >
          <span className="inline-flex items-center gap-1.5">
            <History className="h-3.5 w-3.5" aria-hidden="true" />
            {tx(`修订历史与一键撤回（${history.length}）`, `Revision History & 1-Click Undo (${history.length})`)}
          </span>
          {historyOpen ? <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" /> : <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />}
        </button>

        {historyOpen && (
          <div className="mt-2 space-y-1.5">
            {history.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                {tx("暂无历史修订记录。", "No revisions yet.")}
              </p>
            ) : (
              <ul className="space-y-1.5">
                {history.map((entry) => (
                  <li
                    key={`${entry.doc_key}:${entry.version}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background/60 p-2 text-xs"
                  >
                    <div className="space-y-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge variant="outline">v{entry.version}</Badge>
                        <Badge variant="outline">{actorLabel(entry.actor, tx)}</Badge>
                        {entry.batch_id && (
                          <code className="text-[11px] text-muted-foreground">{entry.batch_id}</code>
                        )}
                        {entry.undone_at && (
                          <Badge variant="warning">{tx("已撤回", "undone")}</Badge>
                        )}
                      </div>
                      <p className="text-muted-foreground">
                        {entry.reason || tx("无说明", "No reason")}
                      </p>
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      data-bot-memory-undo={entry.batch_id ?? String(entry.version)}
                      disabled={busy || Boolean(entry.undone_at)}
                      onClick={() => void handleUndo(entry)}
                    >
                      <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                      {entry.batch_id
                        ? tx("撤回整批", "Undo Batch")
                        : tx("恢复此版", "Restore")}
                    </Button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
