import { useEffect, useState } from "react";
import { Quote } from "lucide-react";

export function formatQuotedSelection(selected: string): string {
  const lines = selected
    .trim()
    .split(/\r?\n/)
    .map((line) => `> ${line}`);
  return `${lines.join("\n")}\n\n`;
}

/**
 * Shows a subtle floating "引用追问" pill when the user selects text inside the
 * conversation transcript container, allowing 1-click insertion into the composer.
 */
export function SelectionQuoteButton({
  containerRef,
  disabled = false,
  onQuote,
}: {
  containerRef: { current: HTMLElement | null };
  disabled?: boolean;
  onQuote: (quotedMarkdown: string) => void;
}) {
  const [selectedText, setSelectedText] = useState("");

  useEffect(() => {
    if (disabled) {
      setSelectedText("");
      return;
    }
    const readSelection = () => {
      const container = containerRef.current;
      const sel = window.getSelection?.();
      if (!container || !sel || sel.isCollapsed || sel.rangeCount === 0) {
        setSelectedText("");
        return;
      }
      const text = sel.toString().trim();
      if (text.length < 2) {
        setSelectedText("");
        return;
      }
      const range = sel.getRangeAt(0);
      if (!container.contains(range.commonAncestorContainer)) {
        setSelectedText("");
        return;
      }
      setSelectedText(text);
    };
    document.addEventListener("selectionchange", readSelection);
    document.addEventListener("mouseup", readSelection);
    return () => {
      document.removeEventListener("selectionchange", readSelection);
      document.removeEventListener("mouseup", readSelection);
    };
  }, [containerRef, disabled]);

  if (!selectedText || disabled) return null;

  return (
    <button
      type="button"
      aria-label="引用选中内容追问"
      onMouseDown={(e) => e.preventDefault()}
      onClick={() => {
        const markdown = formatQuotedSelection(selectedText);
        window.getSelection?.()?.removeAllRanges();
        setSelectedText("");
        onQuote(markdown);
      }}
      className="absolute bottom-3 left-4 z-20 inline-flex items-center gap-1.5 rounded-full border border-border bg-card/95 px-3 py-1.5 text-xs font-medium text-foreground shadow-md backdrop-blur transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
    >
      <Quote className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
      <span>引用追问</span>
    </button>
  );
}
