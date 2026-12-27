import { useState } from "react";
import { Check, ExternalLink, Loader2, Pencil, Plug, Sparkles, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  applySoulDraft,
  dismissSetupCard,
  dismissSoulDraft,
  type SetupCardRecord,
  type SoulDraftRecord,
} from "@/lib/api-chat-onboarding";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

function diffLineClass(line: string): string {
  if (line.startsWith("@@")) return "bg-muted/80 font-semibold text-muted-foreground";
  if (line.startsWith("+++") || line.startsWith("---")) return "text-muted-foreground";
  if (line.startsWith("+")) return "bg-success/15 text-success";
  if (line.startsWith("-")) return "bg-destructive/15 text-destructive";
  return "text-foreground/85";
}

export interface InlineSoulDraftCardProps {
  draft: SoulDraftRecord;
  readOnly?: boolean;
  onApplied?: (botId: string) => void;
  onDismissed?: (botId: string) => void;
}

export function InlineSoulDraftCard({
  draft,
  readOnly = false,
  onApplied,
  onDismissed,
}: InlineSoulDraftCardProps) {
  const { tx } = useWorkLocale();
  const [editing, setEditing] = useState(false);
  const [editedContent, setEditedContent] = useState(draft.proposed_soul);
  const [busy, setBusy] = useState<"apply" | "dismiss" | null>(null);
  const [error, setError] = useState("");
  const [statusMessage, setStatusMessage] = useState("");

  const diffLines = (draft.diff_preview || draft.proposed_soul)
    .replace(/\r\n/g, "\n")
    .split("\n");

  const handleApply = async () => {
    if (busy || readOnly) return;
    setBusy("apply");
    setError("");
    try {
      await applySoulDraft({
        bot_id: draft.bot_id,
        draft_id: draft.draft_id,
        content: editing ? editedContent : draft.proposed_soul,
      });
      setStatusMessage(tx("已写入 SOUL.md 并同步到该 Bot。", "Applied to SOUL.md and synced to this Bot."));
      onApplied?.(draft.bot_id);
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusy(null);
    }
  };

  const handleDismiss = async () => {
    if (busy || readOnly) return;
    setBusy("dismiss");
    setError("");
    try {
      await dismissSoulDraft({
        bot_id: draft.bot_id,
        draft_id: draft.draft_id,
      });
      onDismissed?.(draft.bot_id);
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusy(null);
    }
  };

  return (
    <Card
      data-inline-soul-draft-card={draft.draft_id}
      className="my-2.5 space-y-3 border-primary/35 bg-primary/5 p-3.5"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Sparkles className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
          <span className="truncate text-sm font-semibold text-foreground">
            {tx("SOUL.md 草案已生成", "SOUL.md Draft Ready")}
          </span>
          <Badge variant="outline" className="text-[10px]">
            {draft.bot_name}
          </Badge>
        </div>
        <Badge variant="secondary" className="text-[10px]">
          {tx("需人工确认", "Review Required")}
        </Badge>
      </div>

      {draft.mission && (
        <p className="text-xs text-muted-foreground">{draft.mission}</p>
      )}

      {error && (
        <div
          role="alert"
          className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError("")}
            aria-label={tx("关闭错误", "Dismiss error")}
            className="shrink-0 rounded p-0.5 hover:bg-destructive/15"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}

      {statusMessage && (
        <p role="status" className="text-xs text-success">
          {statusMessage}
        </p>
      )}

      {editing ? (
        <textarea
          data-soul-draft-editor=""
          rows={8}
          value={editedContent}
          onChange={(e) => setEditedContent(e.target.value)}
          className="w-full rounded-lg border border-border bg-background p-2.5 font-mono text-xs leading-relaxed text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:text-base"
        />
      ) : (
        <pre
          data-soul-draft-diff=""
          className="max-h-52 overflow-auto rounded-lg border border-border/80 bg-background p-2.5 font-mono text-[11px] leading-relaxed"
        >
          {diffLines.map((line, idx) => (
            <div key={idx} className={cn("whitespace-pre-wrap px-1", diffLineClass(line))}>
              {line || " "}
            </div>
          ))}
        </pre>
      )}

      {readOnly ? (
        <p data-soul-draft-readonly="" className="text-xs text-muted-foreground">
          {tx(
            "只读会话仅可预览草案，请在操作者控制台确认写入。",
            "Read-only view: confirm and apply this draft from the operator console.",
          )}
        </p>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            data-soul-draft-apply=""
            disabled={busy !== null}
            onClick={handleApply}
            className="gap-1.5"
          >
            {busy === "apply" ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Check className="h-3.5 w-3.5" aria-hidden="true" />
            )}
            <span>{tx("确认并写入 SOUL.md", "Confirm & Write SOUL.md")}</span>
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            data-soul-draft-edit-toggle=""
            disabled={busy !== null}
            onClick={() => setEditing((prev) => !prev)}
            className="gap-1.5"
          >
            <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{editing ? tx("返回 Diff 预览", "Back to Diff") : tx("编辑后应用", "Edit & Apply")}</span>
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            data-soul-draft-dismiss=""
            disabled={busy !== null}
            onClick={handleDismiss}
            className="text-muted-foreground hover:text-foreground"
          >
            {tx("暂不需要", "Not now")}
          </Button>
        </div>
      )}
    </Card>
  );
}

export interface InlineSetupCardListProps {
  botId: string;
  cards: SetupCardRecord[];
  readOnly?: boolean;
  onNavigate?: (targetHash: string) => void;
  onDismissed?: (cardId: string) => void;
}

export function InlineSetupCardList({
  botId,
  cards,
  readOnly = false,
  onNavigate,
  onDismissed,
}: InlineSetupCardListProps) {
  const { tx } = useWorkLocale();
  const [busyCardId, setBusyCardId] = useState<string | null>(null);
  const [error, setError] = useState("");

  if (cards.length === 0) return null;

  const handleAction = (card: SetupCardRecord) => {
    if (readOnly) return;
    if (onNavigate) {
      onNavigate(card.action.target_hash);
      return;
    }
    if (typeof window !== "undefined") {
      window.location.hash = card.action.target_hash;
    }
  };

  const handleDismiss = async (card: SetupCardRecord) => {
    if (readOnly || busyCardId) return;
    setBusyCardId(card.card_id);
    setError("");
    try {
      await dismissSetupCard({ bot_id: botId, card_id: card.card_id });
      onDismissed?.(card.card_id);
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setBusyCardId(null);
    }
  };

  return (
    <div data-inline-setup-cards="" className="my-2.5 space-y-2">
      {error && (
        <div
          role="alert"
          className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError("")}
            aria-label={tx("关闭错误", "Dismiss error")}
            className="shrink-0 rounded p-0.5 hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </div>
      )}
      {cards.map((card) => (
        <Card
          key={card.card_id}
          data-inline-setup-card={card.card_id}
          data-setup-kind={card.kind}
          className="flex flex-col gap-2.5 border-border/80 bg-card/80 p-3 sm:flex-row sm:items-center sm:justify-between"
        >
          <div className="flex min-w-0 items-start gap-2.5">
            <Plug className="mt-0.5 h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <div className="min-w-0 space-y-0.5">
              <p className="text-xs font-semibold text-foreground">
                {tx(card.title_zh, card.title_en)}
              </p>
              <p className="text-xs text-muted-foreground">
                {tx(card.summary_zh, card.summary_en)}
              </p>
            </div>
          </div>

          {readOnly ? (
            <Badge variant="outline" data-setup-card-readonly="" className="shrink-0 self-start text-[10px] sm:self-center">
              {tx("仅操作者可配置", "Operator only")}
            </Badge>
          ) : (
            <div className="flex shrink-0 items-center gap-1.5 self-end sm:self-center">
              <Button
                type="button"
                size="sm"
                variant="outline"
                data-setup-card-action={card.card_id}
                onClick={() => handleAction(card)}
                className="h-7 gap-1 px-2.5 text-xs"
              >
                <ExternalLink className="h-3 w-3" aria-hidden="true" />
                <span>{tx("立即配置", "Configure")}</span>
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                data-setup-card-dismiss={card.card_id}
                disabled={busyCardId === card.card_id}
                onClick={() => handleDismiss(card)}
                className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
              >
                {busyCardId === card.card_id ? (
                  <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                ) : (
                  tx("忽略", "Dismiss")
                )}
              </Button>
            </div>
          )}
        </Card>
      ))}
    </div>
  );
}
