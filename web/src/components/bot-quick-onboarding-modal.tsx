import { useState, type FormEvent } from "react";
import { ArrowRight, Loader2, Sliders, Sparkles, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { quickCreateBot } from "@/lib/api-chat-onboarding";
import { useWorkLocale } from "@/lib/i18n";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const ICON_PRESETS = [
  { id: "ops", zh: "运维巡检", en: "Ops" },
  { id: "release", zh: "发布验收", en: "Release" },
  { id: "research", zh: "调研分析", en: "Research" },
  { id: "review", zh: "代码评审", en: "Review" },
  { id: "assistant", zh: "日常助理", en: "Assistant" },
] as const;

export interface BotQuickOnboardingModalProps {
  onCreated: (botId: string, workHash: string) => void;
  onSwitchToAdvanced: () => void;
  onClose: () => void;
}

export function BotQuickOnboardingModal({
  onCreated,
  onSwitchToAdvanced,
  onClose,
}: BotQuickOnboardingModalProps) {
  const { tx } = useWorkLocale();
  const [goal, setGoal] = useState("");
  const [name, setName] = useState("");
  const [icon, setIcon] = useState<string>("assistant");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmedGoal = goal.trim();
    if (!trimmedGoal || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      const result = await quickCreateBot({
        goal: trimmedGoal,
        name: name.trim() || null,
        icon,
      });
      onCreated(result.manager.id, result.work_hash);
    } catch (caught) {
      setError(errorText(caught));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Card
      data-bot-quick-onboarding=""
      className="space-y-4 border-primary/35 bg-card p-4 sm:p-5"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 className="text-sm font-semibold text-foreground">
              {tx("一步新建 Bot（对话即配置）", "Quick Create Bot (Chat-as-Config)")}
            </h2>
          </div>
          <p className="text-xs text-muted-foreground">
            {tx(
              "用一句话描述职责即可立即开聊；首轮真实任务后会自动沉淀 SOUL.md 草案供你一键确认。",
              "Describe what this Bot should own in one sentence and start chatting. After its first real task, a reviewable SOUL.md draft will be prepared for your confirmation.",
            )}
          </p>
        </div>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          aria-label={tx("关闭快速创建", "Close quick create")}
          onClick={onClose}
          className="h-7 w-7 shrink-0 p-0"
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>

      {error && (
        <div
          role="alert"
          className="flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            onClick={() => setError("")}
            aria-label={tx("关闭错误提示", "Dismiss error")}
            className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded hover:bg-destructive/15 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-3.5">
        <div className="space-y-1.5">
          <label
            htmlFor="bot-quick-goal"
            className="block text-xs font-medium text-foreground"
          >
            {tx("你想让这个数字员工帮你负责什么？", "What should this Bot handle for you?")}
          </label>
          <textarea
            id="bot-quick-goal"
            data-quick-bot-goal=""
            rows={3}
            required
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder={tx(
              "例如：帮我盯每周发版检查清单、汇总 PR 风险并提醒缺失测试。",
              "e.g. Track weekly release checklists, summarize PR risks, and flag missing tests.",
            )}
            className="w-full rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring pointer-coarse:text-base"
          />
        </div>

        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1.5">
            <label
              htmlFor="bot-quick-name"
              className="block text-xs font-medium text-muted-foreground"
            >
              {tx("名称（可选，留空自动提取）", "Name (optional, auto-derived if empty)")}
            </label>
            <Input
              id="bot-quick-name"
              data-quick-bot-name=""
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder={tx("例如：发版助手", "e.g. Release Helper")}
              maxLength={60}
            />
          </div>

          <div className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">
              {tx("角色预设（可选）", "Role preset (optional)")}
            </span>
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label={tx("角色预设", "Role preset")}>
              {ICON_PRESETS.map((preset) => {
                const selected = icon === preset.id;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => setIcon(preset.id)}
                    className={cn(
                      "rounded-full border px-2.5 py-1 text-xs transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                      selected
                        ? "border-primary/50 bg-primary/15 font-medium text-primary"
                        : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground",
                    )}
                  >
                    {tx(preset.zh, preset.en)}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-3">
          <button
            type="button"
            data-switch-advanced-form=""
            onClick={onSwitchToAdvanced}
            className="inline-flex items-center gap-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <Sliders className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{tx("切换到完整高级表单", "Switch to full advanced form")}</span>
          </button>

          <div className="flex items-center gap-2">
            <Button type="button" variant="ghost" size="sm" onClick={onClose} disabled={submitting}>
              {tx("取消", "Cancel")}
            </Button>
            <Button
              type="submit"
              size="sm"
              data-quick-bot-submit=""
              disabled={submitting || !goal.trim()}
              className="gap-1.5"
            >
              {submitting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
              ) : (
                <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>{tx("创建并开始对话", "Create & Start Chat")}</span>
            </Button>
          </div>
        </div>
      </form>
    </Card>
  );
}
