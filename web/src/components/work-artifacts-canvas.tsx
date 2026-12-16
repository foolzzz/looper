import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Check,
  Code2,
  Crosshair,
  Download,
  Eye,
  FileDiff,
  FolderOutput,
  Layers,
  Loader2,
  Minus,
  Monitor,
  Plus,
  RotateCcw,
  Search,
  Send,
  ShieldCheck,
  Smartphone,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { fetchTaskFileRead, writeTaskFile } from "@/lib/api";
import {
  buildSandboxedSrcDoc,
  computeUnifiedLineDiff,
  formatArtifactRevisionPrompt,
  parseArtifactCanvas,
  parseArtifactTable,
  parseMermaidGraph,
  tableToCsv,
  type ArtifactGroup,
  type ArtifactKind,
  type ArtifactVersion,
  type CanvasNode,
} from "@/lib/artifacts";
import { useWorkLocale } from "@/lib/i18n";
import { randomId } from "@/lib/ids";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";
import { isMissingOperation } from "@/lib/work";

export type ArtifactViewMode = "preview" | "code" | "diff";

export interface WorkArtifactsCanvasProps {
  artifacts: ArtifactGroup[];
  selectedArtifactId?: string | null;
  selectedVersion?: number | null;
  onSelectArtifact?: (artifactId: string, version?: number) => void;
  onSendRevision?: (revisionMessage: string) => void;
  taskId?: string | null;
  projectId?: string | null;
  onSaveToWorkspace?: (path: string, content: string, artifact: ArtifactVersion) => Promise<void>;
}

interface BannerState {
  tone: "success" | "warning" | "error" | "info";
  text: string;
  retryable?: boolean;
  createPromptPath?: string;
}

const KIND_LABELS: Record<ArtifactKind, { zh: string; en: string }> = {
  html: { zh: "HTML 原型", en: "HTML" },
  svg: { zh: "SVG 图形", en: "SVG" },
  mermaid: { zh: "Mermaid 图表", en: "Mermaid" },
  table: { zh: "结构化表格", en: "Table" },
  canvas: { zh: "JSON 画布", en: "Canvas" },
};

function useDocumentTheme(): "dark" | "light" {
  const readTheme = (): "dark" | "light" =>
    typeof document !== "undefined" && document.documentElement.getAttribute("data-theme") === "light"
      ? "light"
      : "dark";
  const [theme, setTheme] = useState<"dark" | "light">(readTheme);

  useEffect(() => {
    if (typeof document === "undefined" || typeof MutationObserver === "undefined") return;
    const observer = new MutationObserver(() => {
      setTheme(readTheme());
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, []);

  return theme;
}

function downloadArtifactLocally(artifact: ArtifactVersion): { ok: true; filename: string } | { ok: false; error: string } {
  try {
    let payload = artifact.content;
    let mime = "text/plain;charset=utf-8";
    let filename = artifact.suggestedFilename;

    if (artifact.kind === "html") {
      mime = "text/html;charset=utf-8";
    } else if (artifact.kind === "svg") {
      mime = "image/svg+xml;charset=utf-8";
    } else if (artifact.kind === "canvas") {
      mime = "application/json;charset=utf-8";
    } else if (artifact.kind === "table") {
      const parsed = parseArtifactTable(artifact.content);
      if (parsed && artifact.sourceKind !== "markdown-table") {
        payload = tableToCsv(parsed);
        mime = "text/csv;charset=utf-8";
      } else if (artifact.sourceKind === "markdown-table") {
        mime = "text/markdown;charset=utf-8";
      } else {
        mime = "text/csv;charset=utf-8";
      }
    }

    const blob = new Blob([payload], { type: mime });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    return { ok: true, filename };
  } catch (err) {
    return { ok: false, error: errorText(err) };
  }
}

export function normalizeSaveDocsPath(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed || /[\0\r\n]/.test(trimmed)) return null;
  const slashed = trimmed.replace(/\\/g, "/");
  if (slashed.startsWith("/") || /^[a-zA-Z]:/.test(slashed)) return null;
  const parts = slashed.split("/").filter(Boolean);
  if (parts.length === 0 || parts.some((p) => p === "." || p === "..")) return null;
  const rel = parts[0] === "docs" ? parts.slice(1) : parts;
  if (rel.length === 0) return null;
  return `docs/${rel.join("/")}`;
}

function isLineInSelectedTarget(lineNo: number, selectedTarget: string): boolean {
  if (!selectedTarget) return false;
  const single = selectedTarget.match(/^L(\d+)$/);
  if (single) return Number(single[1]) === lineNo;
  const range = selectedTarget.match(/^L(\d+)-L(\d+)$/);
  if (range) {
    const start = Number(range[1]);
    const end = Number(range[2]);
    return lineNo >= start && lineNo <= end;
  }
  return false;
}

function canvasNodeAnchor(
  node: CanvasNode,
  side?: "top" | "right" | "bottom" | "left",
): { x: number; y: number } {
  if (side === "top") return { x: node.x + node.width / 2, y: node.y };
  if (side === "bottom") return { x: node.x + node.width / 2, y: node.y + node.height };
  if (side === "left") return { x: node.x, y: node.y + node.height / 2 };
  if (side === "right") return { x: node.x + node.width, y: node.y + node.height / 2 };
  return { x: node.x + node.width / 2, y: node.y + node.height / 2 };
}

function ZoomPanControls({
  zoom,
  onZoomIn,
  onZoomOut,
  onReset,
}: {
  zoom: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onReset: () => void;
}) {
  const { tx } = useWorkLocale();
  return (
    <div className="inline-flex items-center gap-0.5 rounded-md border border-border/80 bg-background/85 p-0.5">
      <button
        type="button"
        onClick={onZoomOut}
        aria-label={tx("缩小画布", "Zoom out")}
        title={tx("缩小", "Zoom out")}
        className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <Minus className="h-3 w-3" aria-hidden="true" />
      </button>
      <span className="min-w-[2.75rem] text-center font-mono text-[11px] tabular-nums text-muted-foreground">
        {Math.round(zoom * 100)}%
      </span>
      <button
        type="button"
        onClick={onZoomIn}
        aria-label={tx("放大画布", "Zoom in")}
        title={tx("放大", "Zoom in")}
        className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <Plus className="h-3 w-3" aria-hidden="true" />
      </button>
      <button
        type="button"
        onClick={onReset}
        aria-label={tx("重置缩放与位置", "Reset zoom and pan")}
        title={tx("重置视图", "Reset view")}
        className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
      >
        <RotateCcw className="h-3 w-3" aria-hidden="true" />
      </button>
    </div>
  );
}

function InteractiveTablePreview({
  content,
  selectedTarget,
  onSelectTarget,
}: {
  content: string;
  selectedTarget: string;
  onSelectTarget: (target: string) => void;
}) {
  const { tx } = useWorkLocale();
  const parsed = useMemo(() => parseArtifactTable(content), [content]);
  const [filter, setFilter] = useState("");
  const [sortCol, setSortCol] = useState<number | null>(null);
  const [sortDir, setSortDir] = useState<"asc" | "desc">("asc");
  const [warnDismissed, setWarnDismissed] = useState(false);

  useEffect(() => {
    setFilter("");
    setSortCol(null);
    setSortDir("asc");
    setWarnDismissed(false);
  }, [content]);

  const indexedRows = useMemo(() => {
    if (!parsed) return [];
    const q = filter.trim().toLowerCase();
    const list = parsed.rows
      .map((cells, idx) => ({ rowNumber: idx + 1, cells }))
      .filter((entry) => !q || entry.cells.some((c) => c.toLowerCase().includes(q)));

    if (sortCol !== null) {
      list.sort((a, b) => {
        const av = a.cells[sortCol] ?? "";
        const bv = b.cells[sortCol] ?? "";
        const an = Number(av.replace(/[,%$ms]+$/i, ""));
        const bn = Number(bv.replace(/[,%$ms]+$/i, ""));
        const cmp =
          av !== "" && bv !== "" && Number.isFinite(an) && Number.isFinite(bn)
            ? an - bn
            : av.localeCompare(bv, undefined, { numeric: true, sensitivity: "base" });
        return sortDir === "asc" ? cmp : -cmp;
      });
    }
    return list;
  }, [parsed, filter, sortCol, sortDir]);

  if (!parsed) {
    return (
      <div className="space-y-2 p-3">
        {!warnDismissed && (
          <div
            role="status"
            className="flex items-center justify-between gap-2 rounded-lg border border-warning/30 bg-warning/15 px-3 py-2 text-xs text-warning"
          >
            <span>{tx("无法解析为结构化表格，已回退为原始文本视图。", "Unable to parse structured table; showing raw source.")}</span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setWarnDismissed(true)}
              className="rounded p-0.5 hover:bg-background/30"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        <pre className="overflow-auto rounded-lg border border-border bg-card p-3 font-mono text-xs text-foreground">
          {content}
        </pre>
      </div>
    );
  }

  const toggleSort = (colIdx: number) => {
    if (sortCol !== colIdx) {
      setSortCol(colIdx);
      setSortDir("asc");
    } else if (sortDir === "asc") {
      setSortDir("desc");
    } else {
      setSortCol(null);
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-artifact-table="">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-3 py-1.5">
        <div className="relative flex min-w-[10rem] flex-1 max-w-xs items-center">
          <Search className="pointer-events-none absolute left-2 h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          <input
            type="text"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            aria-label={tx("筛选表格行", "Filter table rows")}
            placeholder={tx("筛选表格行…", "Filter rows…")}
            className="h-7 w-full rounded-md border border-input bg-background pl-7 pr-7 text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          {filter && (
            <button
              type="button"
              aria-label={tx("清除筛选", "Clear filter")}
              onClick={() => setFilter("")}
              className="absolute right-1.5 rounded p-0.5 text-muted-foreground hover:text-foreground"
            >
              <X className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
        </div>
        <span className="text-[11px] tabular-nums text-muted-foreground">
          {tx(
            `${indexedRows.length} / ${parsed.rows.length} 行 · 点击任意行选中批注`,
            `${indexedRows.length} / ${parsed.rows.length} rows · click a row to annotate`,
          )}
        </span>
      </div>
      <div className="min-h-0 flex-1 overflow-auto p-3">
        <table className="w-full border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-border bg-muted/40">
              <th className="w-10 px-2 py-1.5 font-mono text-[10px] font-medium text-muted-foreground">#</th>
              {parsed.headers.map((header, colIdx) => {
                const isSorted = sortCol === colIdx;
                const ariaSort = isSorted ? (sortDir === "asc" ? "ascending" : "descending") : "none";
                return (
                  <th key={`${header}-${colIdx}`} aria-sort={ariaSort} className="px-2.5 py-1.5 font-semibold text-foreground">
                    <button
                      type="button"
                      onClick={() => toggleSort(colIdx)}
                      className="inline-flex items-center gap-1 text-left transition-colors hover:text-primary focus-visible:outline-none focus-visible:underline"
                    >
                      <span>{header}</span>
                      {isSorted ? (
                        sortDir === "asc" ? (
                          <ArrowUp className="h-3 w-3 text-primary" aria-hidden="true" />
                        ) : (
                          <ArrowDown className="h-3 w-3 text-primary" aria-hidden="true" />
                        )
                      ) : (
                        <ArrowUpDown className="h-3 w-3 text-muted-foreground/60" aria-hidden="true" />
                      )}
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {indexedRows.map(({ rowNumber, cells }) => {
              const target = `row:${rowNumber}${cells[0] ? ` (${cells[0].slice(0, 32)})` : ""}`;
              const selected = selectedTarget === target;
              return (
                <tr
                  key={rowNumber}
                  data-artifact-table-row={String(rowNumber)}
                  onClick={() => onSelectTarget(target)}
                  className={cn(
                    "cursor-pointer transition-colors",
                    selected ? "bg-primary/15 text-foreground" : "hover:bg-accent",
                  )}
                >
                  <td className="px-2 py-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">{rowNumber}</td>
                  {cells.map((cell, cellIdx) => (
                    <td key={cellIdx} className="px-2.5 py-1.5 text-foreground">
                      {cell}
                    </td>
                  ))}
                </tr>
              );
            })}
            {indexedRows.length === 0 && (
              <tr>
                <td colSpan={parsed.headers.length + 1} className="px-3 py-6 text-center text-xs text-muted-foreground">
                  {tx("没有匹配的表格行。", "No matching rows.")}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function InteractiveMermaidPreview({
  content,
  selectedTarget,
  onSelectTarget,
}: {
  content: string;
  selectedTarget: string;
  onSelectTarget: (target: string) => void;
}) {
  const { tx } = useWorkLocale();
  const diagram = useMemo(() => parseMermaidGraph(content), [content]);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [warnDismissed, setWarnDismissed] = useState(false);
  const dragRef = useRef<{ startX: number; startY: number; origX: number; origY: number } | null>(null);

  useEffect(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setWarnDismissed(false);
  }, [content]);

  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("[data-mermaid-node]")) return;
    dragRef.current = { startX: e.clientX, startY: e.clientY, origX: pan.x, origY: pan.y };
  };
  const handlePointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return;
    setPan({
      x: dragRef.current.origX + (e.clientX - dragRef.current.startX),
      y: dragRef.current.origY + (e.clientY - dragRef.current.startY),
    });
  };
  const handlePointerUp = () => {
    dragRef.current = null;
  };

  if (!diagram) {
    return (
      <div className="space-y-2 p-3">
        {!warnDismissed && (
          <div
            role="status"
            className="flex items-center justify-between gap-2 rounded-lg border border-warning/30 bg-warning/15 px-3 py-2 text-xs text-warning"
          >
            <span>
              {tx(
                "当前 Mermaid 图表语法暂未内置可视化渲染，已展示可点选源码。",
                "This Mermaid diagram type is not natively rendered yet; showing clickable source.",
              )}
            </span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setWarnDismissed(true)}
              className="rounded p-0.5 hover:bg-background/30"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        <pre className="overflow-auto rounded-lg border border-border bg-card p-3 font-mono text-xs text-foreground">
          {content}
        </pre>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-artifact-mermaid="">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-3 py-1.5">
        <span className="text-[11px] text-muted-foreground">
          {tx("拖拽平移 · 点击节点选中批注目标", "Drag to pan · click any node to annotate")}
        </span>
        <ZoomPanControls
          zoom={zoom}
          onZoomOut={() => setZoom((z) => Math.max(0.4, Math.round((z - 0.15) * 100) / 100))}
          onZoomIn={() => setZoom((z) => Math.min(2.5, Math.round((z + 0.15) * 100) / 100))}
          onReset={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}
        />
      </div>
      <div
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerLeave={handlePointerUp}
        className="relative min-h-0 flex-1 cursor-grab overflow-auto bg-background active:cursor-grabbing"
      >
        <div
          style={{
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            transformOrigin: "top left",
          }}
          className="inline-block p-4"
        >
          <svg
            width={diagram.width}
            height={diagram.height}
            viewBox={`0 0 ${diagram.width} ${diagram.height}`}
            role="img"
            aria-label={tx("Mermaid 交互图表", "Interactive Mermaid diagram")}
            className="block select-none"
          >
            <defs>
              <marker id="looper-mmd-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--ink-muted)" />
              </marker>
            </defs>

            {diagram.diagramType === "sequence" ? (
              <>
                {diagram.participants.map((p) => {
                  const target = `participant:${p.id} (${p.label})`;
                  const active = selectedTarget === target;
                  return (
                    <g
                      key={p.id}
                      data-mermaid-node={p.id}
                      onClick={() => onSelectTarget(target)}
                      className="cursor-pointer"
                    >
                      <line
                        x1={p.x}
                        y1={56}
                        x2={p.x}
                        y2={diagram.height - 20}
                        stroke="var(--line-border)"
                        strokeDasharray="4 4"
                      />
                      <rect
                        x={p.x - 66}
                        y={16}
                        width={132}
                        height={36}
                        rx={8}
                        fill={active ? "var(--brand-primary)" : "var(--surface-card)"}
                        fillOpacity={active ? 0.2 : 1}
                        stroke={active ? "var(--brand-primary)" : "var(--line-input)"}
                        strokeWidth={active ? 2 : 1.2}
                      />
                      <text
                        x={p.x}
                        y={38}
                        textAnchor="middle"
                        fontSize={12}
                        fontWeight={500}
                        fill="var(--ink-fg)"
                      >
                        {p.label.slice(0, 18)}
                      </text>
                    </g>
                  );
                })}
                {diagram.messages.map((m) => {
                  const fromP = diagram.participants.find((p) => p.id === m.from);
                  const toP = diagram.participants.find((p) => p.id === m.to);
                  if (!fromP || !toP) return null;
                  const target = `step:${m.from}->${m.to} (${m.label})`;
                  const active = selectedTarget === target;
                  const midX = (fromP.x + toP.x) / 2;
                  return (
                    <g
                      key={m.id}
                      data-mermaid-node={m.id}
                      onClick={() => onSelectTarget(target)}
                      className="cursor-pointer"
                    >
                      <line
                        x1={fromP.x}
                        y1={m.y}
                        x2={toP.x}
                        y2={m.y}
                        stroke={active ? "var(--brand-primary)" : "var(--ink-muted)"}
                        strokeWidth={active ? 2.2 : 1.4}
                        strokeDasharray={m.dashed ? "5 4" : undefined}
                        markerEnd="url(#looper-mmd-arrow)"
                      />
                      <text
                        x={midX}
                        y={m.y - 8}
                        textAnchor="middle"
                        fontSize={11}
                        fill={active ? "var(--brand-primary)" : "var(--ink-fg)"}
                      >
                        {m.label.slice(0, 32)}
                      </text>
                    </g>
                  );
                })}
              </>
            ) : (
              <>
                {diagram.edges.map((edge) => {
                  const fromN = diagram.nodes.find((n) => n.id === edge.from);
                  const toN = diagram.nodes.find((n) => n.id === edge.to);
                  if (!fromN || !toN) return null;
                  const horizontal = diagram.direction === "LR" || diagram.direction === "RL";
                  const x1 = horizontal ? fromN.x + fromN.width : fromN.x + fromN.width / 2;
                  const y1 = horizontal ? fromN.y + fromN.height / 2 : fromN.y + fromN.height;
                  const x2 = horizontal ? toN.x : toN.x + toN.width / 2;
                  const y2 = horizontal ? toN.y + toN.height / 2 : toN.y;
                  const midX = (x1 + x2) / 2;
                  const midY = (y1 + y2) / 2;
                  return (
                    <g key={edge.id}>
                      <line
                        x1={x1}
                        y1={y1}
                        x2={x2}
                        y2={y2}
                        stroke="var(--ink-muted)"
                        strokeWidth={edge.thick ? 2.4 : 1.4}
                        strokeDasharray={edge.dashed ? "5 4" : undefined}
                        markerEnd="url(#looper-mmd-arrow)"
                      />
                      {edge.label && (
                        <>
                          <rect
                            x={midX - Math.min(64, edge.label.length * 4 + 8)}
                            y={midY - 10}
                            width={Math.min(128, edge.label.length * 8 + 16)}
                            height={18}
                            rx={4}
                            fill="var(--surface-bg)"
                          />
                          <text x={midX} y={midY + 3} textAnchor="middle" fontSize={10} fill="var(--ink-muted)">
                            {edge.label.slice(0, 20)}
                          </text>
                        </>
                      )}
                    </g>
                  );
                })}

                {diagram.nodes.map((node) => {
                  const target = `node:${node.id} (${node.label})`;
                  const active = selectedTarget === target;
                  const cx = node.x + node.width / 2;
                  const cy = node.y + node.height / 2;
                  const rx = node.shape === "stadium" || node.shape === "circle" ? 23 : node.shape === "round" ? 12 : 6;
                  return (
                    <g
                      key={node.id}
                      data-mermaid-node={node.id}
                      onClick={() => onSelectTarget(target)}
                      className="cursor-pointer"
                    >
                      {node.shape === "diamond" ? (
                        <polygon
                          points={`${cx},${node.y - 4} ${node.x + node.width + 6},${cy} ${cx},${node.y + node.height + 4} ${node.x - 6},${cy}`}
                          fill={active ? "var(--brand-primary)" : "var(--surface-card)"}
                          fillOpacity={active ? 0.2 : 1}
                          stroke={active ? "var(--brand-primary)" : "var(--line-input)"}
                          strokeWidth={active ? 2 : 1.2}
                        />
                      ) : (
                        <rect
                          x={node.x}
                          y={node.y}
                          width={node.width}
                          height={node.height}
                          rx={rx}
                          fill={active ? "var(--brand-primary)" : "var(--surface-card)"}
                          fillOpacity={active ? 0.2 : 1}
                          stroke={active ? "var(--brand-primary)" : "var(--line-input)"}
                          strokeWidth={active ? 2 : 1.2}
                        />
                      )}
                      <text
                        x={cx}
                        y={cy + 4}
                        textAnchor="middle"
                        fontSize={12}
                        fontWeight={500}
                        fill="var(--ink-fg)"
                      >
                        {node.label.slice(0, 22)}
                      </text>
                    </g>
                  );
                })}
              </>
            )}
          </svg>
        </div>
      </div>
    </div>
  );
}

function InteractiveJsonCanvasPreview({
  content,
  selectedTarget,
  onSelectTarget,
}: {
  content: string;
  selectedTarget: string;
  onSelectTarget: (target: string) => void;
}) {
  const { tx } = useWorkLocale();
  const canvas = useMemo(() => parseArtifactCanvas(content), [content]);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [warnDismissed, setWarnDismissed] = useState(false);
  const dragRef = useRef<{ startX: number; startY: number; origX: number; origY: number } | null>(null);

  useEffect(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setWarnDismissed(false);
  }, [content]);

  if (!canvas) {
    return (
      <div className="space-y-2 p-3">
        {!warnDismissed && (
          <div
            role="status"
            className="flex items-center justify-between gap-2 rounded-lg border border-warning/30 bg-warning/15 px-3 py-2 text-xs text-warning"
          >
            <span>{tx("JSON Canvas 格式无效，已回退为源码显示。", "Invalid JSON Canvas payload; showing raw source.")}</span>
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setWarnDismissed(true)}
              className="rounded p-0.5 hover:bg-background/30"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
        <pre className="overflow-auto rounded-lg border border-border bg-card p-3 font-mono text-xs text-foreground">
          {content}
        </pre>
      </div>
    );
  }

  const nodeMap = new Map(canvas.nodes.map((n) => [n.id, n]));
  const offsetX = -canvas.bounds.minX;
  const offsetY = -canvas.bounds.minY;

  const handlePointerDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("[data-canvas-node]")) return;
    dragRef.current = { startX: e.clientX, startY: e.clientY, origX: pan.x, origY: pan.y };
  };
  const handlePointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragRef.current) return;
    setPan({
      x: dragRef.current.origX + (e.clientX - dragRef.current.startX),
      y: dragRef.current.origY + (e.clientY - dragRef.current.startY),
    });
  };
  const handlePointerUp = () => {
    dragRef.current = null;
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-artifact-canvas="">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-3 py-1.5">
        <span className="text-[11px] text-muted-foreground">
          {tx(
            `${canvas.nodes.length} 节点 · ${canvas.edges.length} 连线 · 点击节点选中批注`,
            `${canvas.nodes.length} nodes · ${canvas.edges.length} edges · click a node to annotate`,
          )}
        </span>
        <ZoomPanControls
          zoom={zoom}
          onZoomOut={() => setZoom((z) => Math.max(0.35, Math.round((z - 0.15) * 100) / 100))}
          onZoomIn={() => setZoom((z) => Math.min(2.2, Math.round((z + 0.15) * 100) / 100))}
          onReset={() => { setZoom(1); setPan({ x: 0, y: 0 }); }}
        />
      </div>
      <div
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerLeave={handlePointerUp}
        className="relative min-h-0 flex-1 cursor-grab overflow-auto bg-background active:cursor-grabbing"
      >
        <div
          style={{
            width: `${canvas.bounds.width}px`,
            height: `${canvas.bounds.height}px`,
            transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
            transformOrigin: "top left",
          }}
          className="relative"
        >
          <svg
            width={canvas.bounds.width}
            height={canvas.bounds.height}
            className="pointer-events-none absolute inset-0"
          >
            <defs>
              <marker id="looper-canvas-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--ink-muted)" />
              </marker>
            </defs>
            {canvas.edges.map((edge) => {
              const fromNode = nodeMap.get(edge.fromNode);
              const toNode = nodeMap.get(edge.toNode);
              if (!fromNode || !toNode) return null;
              const p1 = canvasNodeAnchor(fromNode, edge.fromSide);
              const p2 = canvasNodeAnchor(toNode, edge.toSide);
              const x1 = p1.x + offsetX;
              const y1 = p1.y + offsetY;
              const x2 = p2.x + offsetX;
              const y2 = p2.y + offsetY;
              const midX = (x1 + x2) / 2;
              const midY = (y1 + y2) / 2;
              return (
                <g key={edge.id}>
                  <line
                    x1={x1}
                    y1={y1}
                    x2={x2}
                    y2={y2}
                    stroke="var(--ink-muted)"
                    strokeWidth={1.5}
                    markerEnd="url(#looper-canvas-arrow)"
                  />
                  {edge.label && (
                    <text x={midX} y={midY - 6} textAnchor="middle" fontSize={11} fill="var(--ink-muted)">
                      {edge.label}
                    </text>
                  )}
                </g>
              );
            })}
          </svg>

          {canvas.nodes.map((node) => {
            const label =
              node.label?.trim() ||
              node.text?.split("\n")[0]?.replace(/^#+\s*/, "").trim() ||
              node.file ||
              node.url ||
              node.id;
            const target = `node:${node.id} (${label.slice(0, 32)})`;
            const active = selectedTarget === target;
            const isGroup = node.type === "group";
            return (
              <button
                key={node.id}
                type="button"
                data-canvas-node={node.id}
                onClick={() => onSelectTarget(target)}
                style={{
                  left: `${node.x + offsetX}px`,
                  top: `${node.y + offsetY}px`,
                  width: `${node.width}px`,
                  height: `${node.height}px`,
                }}
                className={cn(
                  "absolute flex flex-col overflow-hidden rounded-lg border p-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                  isGroup
                    ? "border-dashed border-border bg-muted/20"
                    : "bg-card text-foreground shadow-sm",
                  active ? "border-primary bg-primary/15" : "border-border hover:border-primary/50",
                )}
              >
                <span className="mb-1 flex items-center justify-between gap-1 text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
                  <span>{node.type}</span>
                  <span className="font-mono">{node.id}</span>
                </span>
                <span className="line-clamp-4 whitespace-pre-wrap text-xs text-foreground [overflow-wrap:anywhere]">
                  {node.text ?? node.label ?? node.file ?? node.url ?? node.id}
                </span>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

/**
 * Interactive Artifacts Canvas for #work's split inspector.
 * Renders CSP-sandboxed HTML/SVG, interactive Mermaid diagrams, sortable/filterable tables,
 * JSON Canvas node graphs, version history, unified line diff, Point-and-Revise annotations,
 * and local/workspace export.
 */
export function WorkArtifactsCanvas({
  artifacts,
  selectedArtifactId,
  selectedVersion,
  onSelectArtifact,
  onSendRevision,
  taskId,
  onSaveToWorkspace,
}: WorkArtifactsCanvasProps) {
  const { tx } = useWorkLocale();
  const theme = useDocumentTheme();

  const [internalArtifactId, setInternalArtifactId] = useState<string>("");
  const [internalVersion, setInternalVersion] = useState<number | null>(null);
  const [mode, setMode] = useState<ArtifactViewMode>("preview");

  // HTML/SVG iframe state
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const [pickToken] = useState(() => `art_${randomId().replace(/[^a-zA-Z0-9]/g, "").slice(0, 16)}`);
  const [pickEnabled, setPickEnabled] = useState(false);
  const [iframeViewport, setIframeViewport] = useState<"desktop" | "mobile">("desktop");
  const [svgZoom, setSvgZoom] = useState(1);

  // Point-and-Revise state
  const [selectedTarget, setSelectedTarget] = useState("");
  const [codeAnchorLine, setCodeAnchorLine] = useState<number | null>(null);
  const [revisionComment, setRevisionComment] = useState("");

  // Save to workspace docs/ state
  const [saveOpen, setSaveOpen] = useState(false);
  const [savePath, setSavePath] = useState("");
  const [saving, setSaving] = useState(false);
  const [banner, setBanner] = useState<BannerState | null>(null);

  // Sync controlled focus changes from parent ("Open in Canvas" click).
  useEffect(() => {
    if (selectedArtifactId && artifacts.some((g) => g.id === selectedArtifactId)) {
      setInternalArtifactId(selectedArtifactId);
      setInternalVersion(selectedVersion ?? null);
    }
  }, [selectedArtifactId, selectedVersion, artifacts]);

  const activeGroup = useMemo(() => {
    if (artifacts.length === 0) return null;
    const wanted = selectedArtifactId || internalArtifactId;
    return artifacts.find((g) => g.id === wanted) ?? artifacts[artifacts.length - 1];
  }, [artifacts, selectedArtifactId, internalArtifactId]);

  const activeVersion = useMemo(() => {
    if (!activeGroup) return null;
    const wantedVersion = internalVersion ?? selectedVersion;
    if (wantedVersion !== null && wantedVersion !== undefined) {
      const hit = activeGroup.versions.find((v) => v.version === wantedVersion);
      if (hit) return hit;
    }
    return activeGroup.latest;
  }, [activeGroup, internalVersion, selectedVersion]);

  const previousVersion = useMemo(() => {
    if (!activeGroup || !activeVersion || activeVersion.version <= 1) return null;
    return activeGroup.versions.find((v) => v.version === activeVersion.version - 1) ?? null;
  }, [activeGroup, activeVersion]);

  // Reset per-artifact transient controls when switching artifacts.
  useEffect(() => {
    if (!activeVersion) return;
    setSelectedTarget("");
    setCodeAnchorLine(null);
    setSavePath(`docs/${activeVersion.suggestedFilename}`);
    setSaveOpen(false);
    setSvgZoom(1);
    if (mode === "diff" && activeVersion.version <= 1) {
      setMode("preview");
    }
  }, [activeVersion?.id, activeVersion?.version]);

  const syncIframePickMode = useCallback(() => {
    const win = iframeRef.current?.contentWindow;
    if (!win) return;
    try {
      win.postMessage({ type: "looper-artifact-pick-mode", token: pickToken, enabled: pickEnabled }, "*");
    } catch {
      // Ignore postMessage failures when iframe is not ready yet.
    }
  }, [pickEnabled, pickToken]);

  // Sync pick mode toggle into the sandboxed iframe via postMessage.
  useEffect(() => {
    syncIframePickMode();
  }, [syncIframePickMode]);

  // Listen for element selection messages from our sandboxed iframe.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (!pickEnabled) return;
      if (event.origin !== "null") return;
      if (!iframeRef.current?.contentWindow || event.source !== iframeRef.current.contentWindow) return;
      const data = event.data as { type?: string; token?: string; target?: string } | null;
      if (!data || data.type !== "looper-artifact-select" || data.token !== pickToken) return;
      if (typeof data.target === "string") {
        const sanitizedTarget = data.target.replace(/[\r\n\t]+/g, " ").trim().slice(0, 160);
        if (sanitizedTarget) {
          setSelectedTarget(sanitizedTarget);
        }
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [pickEnabled, pickToken]);

  const srcDoc = useMemo(() => {
    if (!activeVersion || (activeVersion.kind !== "html" && activeVersion.kind !== "svg")) return "";
    return buildSandboxedSrcDoc(activeVersion, {
      theme,
      pickToken,
      pickEnabled,
    });
  }, [activeVersion, theme, pickToken]);

  const diffResult = useMemo(() => {
    if (!activeVersion || !previousVersion) return null;
    return computeUnifiedLineDiff(previousVersion.content, activeVersion.content);
  }, [activeVersion, previousVersion]);

  const codeLines = useMemo(
    () => (activeVersion ? activeVersion.content.replace(/\r\n?/g, "\n").split("\n") : []),
    [activeVersion],
  );

  const handleSelectArtifactChange = (nextId: string) => {
    setInternalArtifactId(nextId);
    setInternalVersion(null);
    onSelectArtifact?.(nextId);
  };

  const handleSelectVersionChange = (nextVer: number) => {
    if (!activeGroup) return;
    setInternalVersion(nextVer);
    onSelectArtifact?.(activeGroup.id, nextVer);
  };

  const handleCodeLineClick = (lineNo: number, shiftKey: boolean) => {
    if (shiftKey && codeAnchorLine !== null) {
      const start = Math.min(codeAnchorLine, lineNo);
      const end = Math.max(codeAnchorLine, lineNo);
      setSelectedTarget(start === end ? `L${start}` : `L${start}-L${end}`);
    } else {
      setCodeAnchorLine(lineNo);
      setSelectedTarget(`L${lineNo}`);
    }
  };

  const handleSendRevision = () => {
    if (!activeVersion || !revisionComment.trim() || !onSendRevision) return;
    const formatted = formatArtifactRevisionPrompt(activeVersion, selectedTarget, revisionComment);
    onSendRevision(formatted);
    setRevisionComment("");
    setBanner({
      tone: "success",
      text: tx(
        `已将修订指令填入对话输入框（${activeVersion.id} v${activeVersion.version}）。`,
        `Revision prompt inserted into composer (${activeVersion.id} v${activeVersion.version}).`,
      ),
    });
  };

  const handleDownload = () => {
    if (!activeVersion) return;
    const outcome = downloadArtifactLocally(activeVersion);
    if (outcome.ok) {
      setBanner({
        tone: "success",
        text: tx(`已下载 ${outcome.filename}`, `Downloaded ${outcome.filename}`),
      });
    } else {
      setBanner({
        tone: "error",
        text: tx(`下载失败：${outcome.error}`, `Download failed: ${outcome.error}`),
      });
    }
  };

  const executeSaveToWorkspace = useCallback(async () => {
    if (!activeVersion || saving) return;
    const normalized = normalizeSaveDocsPath(savePath);
    if (!normalized) {
      setBanner({
        tone: "error",
        text: tx(
          "保存路径无效：请输入工作区 docs/ 下的相对路径且不能包含 ..。",
          "Invalid save path: enter a relative path under docs/ without '..'.",
        ),
      });
      return;
    }

    setSaving(true);
    setBanner(null);
    try {
      if (onSaveToWorkspace) {
        await onSaveToWorkspace(normalized, activeVersion.content, activeVersion);
        setSaveOpen(false);
        setBanner({
          tone: "success",
          text: tx(`已保存到工作区 ${normalized}`, `Saved to workspace ${normalized}`),
        });
        return;
      }

      if (!taskId) {
        setBanner({
          tone: "warning",
          text: tx(
            "当前视图没有绑定任务工作区，请使用本地下载。",
            "No active task workspace in this view; use local download instead.",
          ),
        });
        return;
      }

      const readRes = await fetchTaskFileRead(taskId, normalized);
      if (readRes.kind === "unavailable") {
        if (readRes.reason === "not_found") {
          setBanner({
            tone: "warning",
            text: tx(
              `工作区尚未存在 ${normalized}（tasks.file_write 仅覆盖已有文件）。可点击右侧按钮请智能体创建，或先本地下载。`,
              `${normalized} does not exist yet (tasks.file_write only updates existing files). Ask the agent to create it or download locally.`,
            ),
            createPromptPath: normalized,
          });
          return;
        }
        setBanner({
          tone: "error",
          text: tx(
            `工作区暂不可用（${readRes.reason ?? "unavailable"}）。`,
            `Workspace is unavailable (${readRes.reason ?? "unavailable"}).`,
          ),
          retryable: true,
        });
        return;
      }

      if (!readRes.sha256) {
        setBanner({
          tone: "error",
          text: tx("无法获取目标文件校验和，保存已中止。", "Could not obtain file SHA-256; save aborted."),
          retryable: true,
        });
        return;
      }

      const writeRes = await writeTaskFile(taskId, normalized, activeVersion.content, readRes.sha256);
      setSaveOpen(false);
      setBanner({
        tone: "success",
        text: tx(
          `已保存到工作区 ${writeRes.path}（${writeRes.bytes_written} 字节）`,
          `Saved to workspace ${writeRes.path} (${writeRes.bytes_written} bytes)`,
        ),
      });
    } catch (err) {
      const msg = isMissingOperation(err)
        ? tx("当前服务器版本暂不支持工作区文件保存（tasks.file_write）。", "This server version does not support tasks.file_write.")
        : errorText(err);
      setBanner({
        tone: "error",
        text: tx(`保存失败：${msg}`, `Save failed: ${msg}`),
        retryable: true,
      });
    } finally {
      setSaving(false);
    }
  }, [activeVersion, onSaveToWorkspace, savePath, saving, taskId, tx]);

  if (!activeGroup || !activeVersion) {
    return (
      <div
        data-work-artifacts-canvas="empty"
        className="flex min-h-0 flex-1 flex-col items-center justify-center gap-3 p-6 text-center"
      >
        <div className="flex h-11 w-11 items-center justify-center rounded-xl border border-border bg-card text-muted-foreground">
          <Layers className="h-5 w-5" aria-hidden="true" />
        </div>
        <div className="max-w-sm space-y-1">
          <h2 className="text-sm font-semibold text-foreground">
            {tx("暂无画布产物", "No canvas artifacts yet")}
          </h2>
          <p className="text-xs leading-relaxed text-muted-foreground">
            {tx(
              "当智能体在对话中输出 HTML 原型、SVG 图形、Mermaid 架构图、结构化表格或 JSON Canvas 代码块时，将自动聚合到此画布，支持版本对比、点选批注与一键导出。",
              "When an assistant replies with HTML prototypes, SVG graphics, Mermaid diagrams, structured tables, or JSON Canvas blocks, they appear here with version diffing, point-and-revise annotations, and export.",
            )}
          </p>
        </div>
      </div>
    );
  }

  const canSaveToWorkspace = Boolean(taskId || onSaveToWorkspace);
  const kindLabel = KIND_LABELS[activeVersion.kind];

  return (
    <div
      data-work-artifacts-canvas="ready"
      data-artifact-id={activeVersion.id}
      data-artifact-version={String(activeVersion.version)}
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-background"
    >
      {/* Top toolbar: artifact selector, version selector, mode switch, export/save */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/70 px-3 py-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          {artifacts.length > 1 ? (
            <select
              aria-label={tx("选择画布产物", "Select artifact")}
              value={activeGroup.id}
              onChange={(e) => handleSelectArtifactChange(e.target.value)}
              className="h-7 max-w-[13rem] truncate rounded-md border border-input bg-background px-2 text-xs font-medium text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              {artifacts.map((group) => (
                <option key={group.id} value={group.id}>
                  {group.title} (v{group.latest.version})
                </option>
              ))}
            </select>
          ) : (
            <span className="max-w-[13rem] truncate text-xs font-semibold text-foreground" title={activeGroup.title}>
              {activeGroup.title}
            </span>
          )}

          <span className="rounded border border-border/80 bg-muted/60 px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
            {tx(kindLabel.zh, kindLabel.en)}
          </span>

          <select
            aria-label={tx("选择产物版本", "Select artifact version")}
            value={String(activeVersion.version)}
            onChange={(e) => handleSelectVersionChange(Number(e.target.value))}
            className="h-7 rounded-md border border-input bg-background px-1.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            {activeGroup.versions.map((ver) => (
              <option key={ver.version} value={String(ver.version)}>
                v{ver.version}
              </option>
            ))}
          </select>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <div
            role="tablist"
            aria-label={tx("产物视图模式", "Artifact view mode")}
            className="inline-flex rounded-md border border-border/80 bg-background p-0.5"
          >
            <button
              type="button"
              role="tab"
              aria-selected={mode === "preview"}
              onClick={() => setMode("preview")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors",
                mode === "preview" ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Eye className="h-3 w-3" aria-hidden="true" />
              <span>{tx("预览", "Preview")}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "code"}
              onClick={() => setMode("code")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors",
                mode === "code" ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Code2 className="h-3 w-3" aria-hidden="true" />
              <span>{tx("源码", "Code")}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "diff"}
              disabled={!previousVersion}
              title={
                previousVersion
                  ? tx(`对比 v${previousVersion.version} → v${activeVersion.version}`, `Diff v${previousVersion.version} → v${activeVersion.version}`)
                  : tx("首个版本暂无历史对比", "No earlier version to diff against")
              }
              onClick={() => setMode("diff")}
              className={cn(
                "inline-flex items-center gap-1 rounded px-2 py-0.5 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-45",
                mode === "diff" ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground",
              )}
            >
              <FileDiff className="h-3 w-3" aria-hidden="true" />
              <span>
                {previousVersion
                  ? tx(`对比 v${previousVersion.version}→v${activeVersion.version}`, `Diff v${previousVersion.version}→v${activeVersion.version}`)
                  : tx("对比", "Diff")}
              </span>
            </button>
          </div>

          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleDownload}
            aria-label={tx("下载产物文件", "Download artifact file")}
            title={tx(`下载 ${activeVersion.suggestedFilename}`, `Download ${activeVersion.suggestedFilename}`)}
            className="h-7 gap-1 px-2 text-xs"
          >
            <Download className="h-3 w-3" aria-hidden="true" />
            <span>{tx("下载", "Download")}</span>
          </Button>

          {canSaveToWorkspace && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setSaveOpen((prev) => !prev)}
              aria-expanded={saveOpen}
              className="h-7 gap-1 px-2 text-xs"
            >
              <FolderOutput className="h-3 w-3" aria-hidden="true" />
              <span>{tx("保存到 docs/", "Save to docs/")}</span>
            </Button>
          )}
        </div>
      </div>

      {/* Inline Save to Workspace bar */}
      {saveOpen && canSaveToWorkspace && (
        <div
          data-artifact-save-bar=""
          className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border/80 bg-muted/30 px-3 py-2 text-xs"
        >
          <label className="text-muted-foreground" htmlFor="artifact-save-path">
            {tx("目标路径：", "Target path:")}
          </label>
          <input
            id="artifact-save-path"
            type="text"
            value={savePath}
            onChange={(e) => setSavePath(e.target.value)}
            placeholder={`docs/${activeVersion.suggestedFilename}`}
            className="h-7 min-w-[12rem] flex-1 rounded-md border border-input bg-background px-2 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          <Button
            type="button"
            size="sm"
            disabled={saving || !savePath.trim()}
            onClick={() => void executeSaveToWorkspace()}
            className="h-7 gap-1 px-2.5 text-xs"
          >
            {saving ? <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" /> : <Check className="h-3 w-3" aria-hidden="true" />}
            <span>{saving ? tx("保存中…", "Saving…") : tx("确认保存", "Confirm save")}</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={saving}
            onClick={() => setSaveOpen(false)}
            className="h-7 px-2 text-xs"
          >
            {tx("取消", "Cancel")}
          </Button>
        </div>
      )}

      {/* Dismissible status / error / warning banner */}
      {banner && (
        <div
          role={banner.tone === "error" ? "alert" : "status"}
          data-artifact-banner={banner.tone}
          className={cn(
            "flex shrink-0 items-center justify-between gap-2 border-b px-3 py-1.5 text-xs",
            banner.tone === "success" && "border-success/30 bg-success/15 text-success",
            banner.tone === "warning" && "border-warning/30 bg-warning/15 text-warning",
            banner.tone === "error" && "border-destructive/30 bg-destructive/15 text-destructive",
            banner.tone === "info" && "border-border bg-muted/40 text-muted-foreground",
          )}
        >
          <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{banner.text}</span>
          <div className="flex shrink-0 items-center gap-1">
            {banner.retryable && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => void executeSaveToWorkspace()}
                className="h-6 px-2 text-[11px]"
              >
                {tx("重试", "Retry")}
              </Button>
            )}
            {banner.createPromptPath && onSendRevision && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  const targetPath = banner.createPromptPath!;
                  onSendRevision(
                    tx(
                      `请将画布产物 ${activeVersion.id} (v${activeVersion.version}) 保存为工作区文件 \`${targetPath}\`。`,
                      `Please save artifact ${activeVersion.id} (v${activeVersion.version}) to workspace file \`${targetPath}\`.`,
                    ),
                  );
                  setBanner({
                    tone: "success",
                    text: tx(`已生成创建 ${targetPath} 的指令并填入输入框。`, `Inserted create prompt for ${targetPath} into composer.`),
                  });
                }}
                className="h-6 px-2 text-[11px]"
              >
                {tx("请智能体创建", "Ask agent to create")}
              </Button>
            )}
            <button
              type="button"
              aria-label={tx("关闭提示", "Dismiss")}
              onClick={() => setBanner(null)}
              className="flex h-6 w-6 items-center justify-center rounded transition-colors hover:bg-background/30 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      )}

      {/* Main content area */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {mode === "preview" && (activeVersion.kind === "html" || activeVersion.kind === "svg") && (
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
            <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-3 py-1.5">
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  aria-pressed={pickEnabled}
                  onClick={() => setPickEnabled((prev) => !prev)}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
                    pickEnabled
                      ? "border-primary/40 bg-primary/15 text-primary"
                      : "border-border bg-background text-muted-foreground hover:text-foreground",
                  )}
                >
                  <Crosshair className="h-3 w-3" aria-hidden="true" />
                  <span>{pickEnabled ? tx("点选中（点击元素）", "Picking (click element)") : tx("点选元素", "Pick element")}</span>
                </button>
                <span className="inline-flex items-center gap-1 rounded border border-success/30 bg-success/15 px-1.5 py-0.5 text-[10px] font-medium text-success">
                  <ShieldCheck className="h-3 w-3" aria-hidden="true" />
                  <span>{tx("严格 CSP 沙箱", "Strict CSP Sandbox")}</span>
                </span>
              </div>

              {activeVersion.kind === "svg" ? (
                <ZoomPanControls
                  zoom={svgZoom}
                  onZoomOut={() => setSvgZoom((z) => Math.max(0.5, Math.round((z - 0.15) * 100) / 100))}
                  onZoomIn={() => setSvgZoom((z) => Math.min(2.5, Math.round((z + 0.15) * 100) / 100))}
                  onReset={() => setSvgZoom(1)}
                />
              ) : (
                <div className="inline-flex items-center gap-0.5 rounded-md border border-border/80 bg-background p-0.5">
                  <button
                    type="button"
                    aria-pressed={iframeViewport === "desktop"}
                    aria-label={tx("桌面宽度", "Desktop width")}
                    title={tx("桌面宽度", "Desktop width")}
                    onClick={() => setIframeViewport("desktop")}
                    className={cn(
                      "flex h-6 w-6 items-center justify-center rounded transition-colors",
                      iframeViewport === "desktop" ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <Monitor className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    aria-pressed={iframeViewport === "mobile"}
                    aria-label={tx("移动端宽度", "Mobile width")}
                    title={tx("移动端宽度", "Mobile width")}
                    onClick={() => setIframeViewport("mobile")}
                    className={cn(
                      "flex h-6 w-6 items-center justify-center rounded transition-colors",
                      iframeViewport === "mobile" ? "bg-primary/15 text-primary" : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    <Smartphone className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
              )}
            </div>

            <div className="flex min-h-0 flex-1 items-stretch justify-center overflow-auto bg-muted/15 p-2">
              <div
                style={{
                  width: activeVersion.kind === "html" && iframeViewport === "mobile" ? "390px" : "100%",
                  transform: activeVersion.kind === "svg" && svgZoom !== 1 ? `scale(${svgZoom})` : undefined,
                  transformOrigin: "top center",
                }}
                className="flex min-h-[16rem] max-w-full flex-col overflow-hidden rounded-lg border border-border bg-background"
              >
                <iframe
                  ref={iframeRef}
                  data-artifact-iframe=""
                  title={`${activeVersion.title} (v${activeVersion.version})`}
                  sandbox="allow-scripts"
                  srcDoc={srcDoc}
                  onLoad={syncIframePickMode}
                  className="h-full min-h-[20rem] w-full flex-1 border-0 bg-background"
                />
              </div>
            </div>
          </div>
        )}

        {mode === "preview" && activeVersion.kind === "mermaid" && (
          <InteractiveMermaidPreview
            content={activeVersion.content}
            selectedTarget={selectedTarget}
            onSelectTarget={setSelectedTarget}
          />
        )}

        {mode === "preview" && activeVersion.kind === "table" && (
          <InteractiveTablePreview
            content={activeVersion.content}
            selectedTarget={selectedTarget}
            onSelectTarget={setSelectedTarget}
          />
        )}

        {mode === "preview" && activeVersion.kind === "canvas" && (
          <InteractiveJsonCanvasPreview
            content={activeVersion.content}
            selectedTarget={selectedTarget}
            onSelectTarget={setSelectedTarget}
          />
        )}

        {mode === "code" && (
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-artifact-code="">
            <div className="flex shrink-0 items-center justify-between border-b border-border/70 bg-muted/20 px-3 py-1 text-[11px] text-muted-foreground">
              <span>{tx("点击行号选中单行，按住 Shift 点击选择行范围", "Click a line to annotate; Shift+click for a range")}</span>
              <span className="font-mono tabular-nums">{codeLines.length} {tx("行", "lines")}</span>
            </div>
            <div className="min-h-0 flex-1 overflow-auto p-2 font-mono text-xs">
              {codeLines.map((line, idx) => {
                const lineNo = idx + 1;
                const isSelected = isLineInSelectedTarget(lineNo, selectedTarget);
                return (
                  <div
                    key={lineNo}
                    data-artifact-code-line={String(lineNo)}
                    data-selected={isSelected ? "true" : undefined}
                    onClick={(e) => handleCodeLineClick(lineNo, e.shiftKey)}
                    className={cn(
                      "flex cursor-pointer items-start gap-3 rounded px-2 py-0.5 transition-colors",
                      isSelected ? "bg-primary/15 text-foreground" : "hover:bg-accent",
                    )}
                  >
                    <span className="w-8 shrink-0 select-none text-right tabular-nums text-muted-foreground">
                      {lineNo}
                    </span>
                    <span className="min-w-0 flex-1 whitespace-pre-wrap break-all text-foreground">{line || " "}</span>
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {mode === "diff" && diffResult && previousVersion && (
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden" data-artifact-diff="">
            <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-muted/20 px-3 py-1.5 text-xs">
              <span className="font-medium text-foreground">
                {tx(
                  `版本对比：v${previousVersion.version} → v${activeVersion.version}`,
                  `Version diff: v${previousVersion.version} → v${activeVersion.version}`,
                )}
              </span>
              <div className="flex items-center gap-2 font-mono text-[11px] tabular-nums">
                <span className="rounded bg-success/15 px-1.5 py-0.5 text-success">+{diffResult.added}</span>
                <span className="rounded bg-destructive/15 px-1.5 py-0.5 text-destructive">-{diffResult.removed}</span>
              </div>
            </div>
            <div className="min-h-0 flex-1 overflow-auto p-2 font-mono text-xs">
              {diffResult.lines.map((line, idx) => (
                <div
                  key={idx}
                  className={cn(
                    "flex items-start gap-2 rounded px-2 py-0.5",
                    line.type === "add" && "bg-success/15 text-success",
                    line.type === "remove" && "bg-destructive/15 text-destructive",
                    line.type === "context" && "text-foreground/85",
                  )}
                >
                  <span className="w-7 shrink-0 select-none text-right tabular-nums text-muted-foreground">
                    {line.oldLine ?? ""}
                  </span>
                  <span className="w-7 shrink-0 select-none text-right tabular-nums text-muted-foreground">
                    {line.newLine ?? ""}
                  </span>
                  <span className="w-3 shrink-0 select-none font-bold">
                    {line.type === "add" ? "+" : line.type === "remove" ? "-" : " "}
                  </span>
                  <span className="min-w-0 flex-1 whitespace-pre-wrap break-all">{line.text || " "}</span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Point-and-Revise scoped annotation footer */}
      <div
        data-artifact-revision-bar=""
        className="shrink-0 space-y-1.5 border-t border-border/80 bg-card/60 px-3 py-2"
      >
        <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px]">
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="shrink-0 font-medium text-muted-foreground">
              {tx("批注目标：", "Target:")}
            </span>
            <span
              data-artifact-selected-target=""
              className={cn(
                "inline-flex max-w-[18rem] items-center gap-1 truncate rounded-md border px-1.5 py-0.5 font-mono text-[11px]",
                selectedTarget
                  ? "border-primary/30 bg-primary/15 text-primary"
                  : "border-border bg-muted/50 text-muted-foreground",
              )}
              title={selectedTarget || tx("整个产物", "whole artifact")}
            >
              <span className="truncate">@ {selectedTarget || tx("整个产物", "whole artifact")}</span>
              {selectedTarget && (
                <button
                  type="button"
                  aria-label={tx("清除选中目标", "Clear selected target")}
                  onClick={() => { setSelectedTarget(""); setCodeAnchorLine(null); }}
                  className="shrink-0 rounded hover:bg-background/40"
                >
                  <X className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </span>
          </div>
          <span className="font-mono text-[10px] text-muted-foreground">
            {activeVersion.id} · v{activeVersion.version}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <input
            type="text"
            value={revisionComment}
            onChange={(e) => setRevisionComment(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                handleSendRevision();
              }
            }}
            disabled={!onSendRevision}
            aria-label={tx("输入局部修订意见", "Artifact revision comment")}
            placeholder={
              onSendRevision
                ? tx("输入针对当前目标的修改意见，按 Enter 发送到对话…", "Describe the revision for this selection, press Enter…")
                : tx("当前对话只读，无法发送修订指令", "Conversation is read-only")
            }
            className="h-8 min-w-0 flex-1 rounded-md border border-input bg-background px-2.5 text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:opacity-50"
          />
          <Button
            type="button"
            size="sm"
            disabled={!onSendRevision || !revisionComment.trim()}
            onClick={handleSendRevision}
            className="h-8 shrink-0 gap-1 px-2.5 text-xs"
          >
            <Send className="h-3 w-3" aria-hidden="true" />
            <span>{tx("发送修订", "Revise")}</span>
          </Button>
        </div>
      </div>
    </div>
  );
}
