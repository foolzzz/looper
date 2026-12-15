import { useEffect, useMemo, useState, type DragEvent } from "react";
import {
  AtSign,
  ChevronDown,
  ChevronRight,
  Code2,
  Eye,
  FileCode2,
  FileImage,
  FileText,
  Folder,
  FolderOpen,
  RefreshCw,
  Search,
} from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Button } from "@/components/ui/button";
import {
  fetchTaskFileRead,
  fetchTaskFilesList,
  type TaskFileEntry,
  type TaskFileReadResponse,
  type TaskFileTreeResponse,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { cn, formatBytes } from "@/lib/utils";
import { isMissingOperation } from "@/lib/work";

export const FILE_PATH_DRAG_MIME = "application/x-looper-file-path";

export interface FileTreeNode {
  name: string;
  path: string;
  kind: "file" | "dir";
  size: number;
  children: FileTreeNode[];
}

export function buildFileTree(entries: TaskFileEntry[]): FileTreeNode[] {
  const roots: FileTreeNode[] = [];
  const byPath = new Map<string, FileTreeNode>();

  const ensureDir = (dirPath: string): FileTreeNode => {
    const existing = byPath.get(dirPath);
    if (existing) return existing;
    const parts = dirPath.split("/");
    const name = parts[parts.length - 1] || dirPath;
    const node: FileTreeNode = { name, path: dirPath, kind: "dir", size: 0, children: [] };
    byPath.set(dirPath, node);
    if (parts.length > 1) {
      const parent = ensureDir(parts.slice(0, -1).join("/"));
      parent.children.push(node);
    } else {
      roots.push(node);
    }
    return node;
  };

  for (const entry of entries) {
    if (entry.kind === "dir") {
      ensureDir(entry.path);
      continue;
    }
    if (byPath.has(entry.path)) continue;
    const parts = entry.path.split("/");
    const name = parts[parts.length - 1] || entry.path;
    const node: FileTreeNode = { name, path: entry.path, kind: "file", size: entry.size, children: [] };
    byPath.set(entry.path, node);
    if (parts.length > 1) {
      const parent = ensureDir(parts.slice(0, -1).join("/"));
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }

  const sortNodes = (nodes: FileTreeNode[]) => {
    nodes.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === "dir" ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    for (const node of nodes) {
      if (node.children.length > 0) sortNodes(node.children);
    }
  };
  sortNodes(roots);
  return roots;
}

export function filterFileTree(nodes: FileTreeNode[], rawQuery: string): FileTreeNode[] {
  const query = rawQuery.trim().toLowerCase();
  if (!query) return nodes;
  const walk = (list: FileTreeNode[]): FileTreeNode[] => {
    const out: FileTreeNode[] = [];
    for (const node of list) {
      const selfMatches = node.path.toLowerCase().includes(query);
      if (node.kind === "dir") {
        const filteredChildren = walk(node.children);
        if (selfMatches || filteredChildren.length > 0) {
          out.push({ ...node, children: selfMatches ? node.children : filteredChildren });
        }
      } else if (selfMatches) {
        out.push(node);
      }
    }
    return out;
  };
  return walk(nodes);
}

function isMarkdownPath(path: string, mimeType: string | null): boolean {
  if (mimeType === "text/markdown") return true;
  return /\.(md|markdown|mdx)$/i.test(path);
}

function isImagePath(path: string): boolean {
  return /\.(png|jpe?g|gif|webp|svg)$/i.test(path);
}

function fileIcon(path: string) {
  if (isImagePath(path)) return FileImage;
  if (/\.(md|markdown|mdx|txt|rst)$/i.test(path)) return FileText;
  return FileCode2;
}

export function WorkFileExplorer({
  taskId,
  onReferencePath,
}: {
  taskId: string;
  onReferencePath?: (refText: string) => void;
}) {
  const [treeData, setTreeData] = useState<TaskFileTreeResponse | null>(null);
  const [treeLoading, setTreeLoading] = useState(true);
  const [treeError, setTreeError] = useState("");
  const [revision, setRevision] = useState(0);
  const [filter, setFilter] = useState("");
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [selectedPath, setSelectedPath] = useState<string>("");
  const [fileData, setFileData] = useState<TaskFileReadResponse | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [fileError, setFileError] = useState("");
  const [rawMarkdown, setRawMarkdown] = useState(false);

  useEffect(() => {
    setSelectedPath("");
    setFileData(null);
    setFileError("");
    setFilter("");
    setExpanded({});
  }, [taskId]);

  useEffect(() => {
    const ctrl = new AbortController();
    let live = true;
    setTreeLoading(true);
    setTreeError("");
    fetchTaskFilesList(taskId, 500, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setTreeData(res);
        setTreeLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setTreeError(
          isMissingOperation(err)
            ? "当前服务器版本暂不支持工作区文件浏览（tasks.files_list）。"
            : errorText(err),
        );
        setTreeLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, revision]);

  useEffect(() => {
    if (!selectedPath) {
      setFileData(null);
      setFileError("");
      setFileLoading(false);
      return;
    }
    const ctrl = new AbortController();
    let live = true;
    setFileLoading(true);
    setFileError("");
    setRawMarkdown(false);
    fetchTaskFileRead(taskId, selectedPath, undefined, ctrl.signal)
      .then((res) => {
        if (!live || ctrl.signal.aborted) return;
        setFileData(res);
        setFileLoading(false);
      })
      .catch((err: unknown) => {
        if (!live || ctrl.signal.aborted) return;
        setFileError(
          isMissingOperation(err)
            ? "当前服务器版本暂不支持文件预览（tasks.file_read）。"
            : errorText(err),
        );
        setFileLoading(false);
      });
    return () => { live = false; ctrl.abort(); };
  }, [taskId, selectedPath, revision]);

  const tree = useMemo(
    () => buildFileTree(treeData?.kind === "ok" ? treeData.entries : []),
    [treeData],
  );
  const visibleTree = useMemo(() => filterFileTree(tree, filter), [tree, filter]);
  const filtering = filter.trim().length > 0;

  const toggleDir = (dirPath: string) => {
    setExpanded((prev) => ({ ...prev, [dirPath]: !prev[dirPath] }));
  };

  const handleDragStart = (event: DragEvent<HTMLElement>, filePath: string) => {
    const token = `@${filePath}`;
    event.dataTransfer.setData(FILE_PATH_DRAG_MIME, token);
    event.dataTransfer.setData("text/plain", token);
    event.dataTransfer.effectAllowed = "copy";
  };

  const renderNodes = (nodes: FileTreeNode[], depth = 0) => (
    <ul className="space-y-0.5" role={depth === 0 ? "tree" : "group"}>
      {nodes.map((node) => {
        const isDir = node.kind === "dir";
        const isOpen = isDir && (filtering || Boolean(expanded[node.path]));
        const isSelected = !isDir && selectedPath === node.path;
        const Icon = isDir ? (isOpen ? FolderOpen : Folder) : fileIcon(node.path);

        return (
          <li key={node.path} role="treeitem" aria-expanded={isDir ? isOpen : undefined} aria-selected={isSelected || undefined}>
            <div
              className={cn(
                "group flex items-center gap-1 rounded-md pr-1 text-xs transition-colors",
                isSelected
                  ? "bg-primary/12 font-medium text-foreground"
                  : "text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
              style={{ paddingLeft: `${depth * 12 + 6}px` }}
            >
              <button
                type="button"
                draggable={!isDir}
                onDragStart={!isDir ? (e) => handleDragStart(e, node.path) : undefined}
                onClick={() => (isDir ? toggleDir(node.path) : setSelectedPath(node.path))}
                title={node.path}
                className="flex min-w-0 flex-1 items-center gap-1.5 py-1 text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
              >
                {isDir ? (
                  isOpen
                    ? <ChevronDown className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
                    : <ChevronRight className="h-3 w-3 shrink-0 opacity-70" aria-hidden="true" />
                ) : (
                  <span className="w-3 shrink-0" aria-hidden="true" />
                )}
                <Icon className="h-3.5 w-3.5 shrink-0 opacity-80" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate font-mono">{node.name}</span>
              </button>
              {!isDir && onReferencePath && (
                <button
                  type="button"
                  aria-label={`引用 @${node.path}`}
                  title={`引用到对话 (@${node.path})`}
                  onClick={() => onReferencePath(`@${node.path}`)}
                  className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-muted-foreground opacity-0 transition-opacity hover:bg-primary/15 hover:text-primary focus-visible:opacity-100 group-hover:opacity-100"
                >
                  <AtSign className="h-3 w-3" aria-hidden="true" />
                </button>
              )}
            </div>
            {isDir && isOpen && node.children.length > 0 && renderNodes(node.children, depth + 1)}
          </li>
        );
      })}
    </ul>
  );

  const isMarkdown = Boolean(
    fileData?.kind === "ok"
      && fileData.encoding === "utf-8"
      && isMarkdownPath(fileData.path, fileData.mime_type),
  );
  const isImage = Boolean(
    fileData?.kind === "ok"
      && fileData.encoding === "base64"
      && fileData.mime_type?.startsWith("image/"),
  );
  const codeLines = useMemo(() => {
    if (fileData?.kind !== "ok" || fileData.encoding !== "utf-8") return [];
    return fileData.content.split(/\r?\n/);
  }, [fileData]);

  return (
    <section aria-label="工作区文件与产物" className="flex h-full min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-muted/20 px-3 py-2 text-xs">
        <div className="relative min-w-[10rem] flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
          <input
            type="search"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="过滤文件路径…"
            aria-label="过滤文件"
            className="h-7 w-full rounded-md border border-input bg-background pl-7 pr-2 text-xs text-foreground placeholder:text-muted-foreground outline-none focus:ring-1 focus:ring-ring"
          />
        </div>
        <div className="flex items-center gap-1.5">
          {treeData?.truncated && (
            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-500">已达上限</span>
          )}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={treeLoading}
            onClick={() => setRevision((n) => n + 1)}
            className="h-7 px-2 text-xs"
          >
            <RefreshCw className={cn("mr-1 h-3 w-3", treeLoading && "animate-spin")} aria-hidden="true" />
            刷新
          </Button>
        </div>
      </div>

      {treeLoading && !treeData ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">正在加载工作区文件树…</p>
      ) : treeError ? (
        <div role="alert" className="space-y-2 p-4 text-sm text-destructive">
          <p>{treeError}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => setRevision((n) => n + 1)}>重试</Button>
        </div>
      ) : treeData?.kind === "unavailable" ? (
        <p role="status" className="p-4 text-sm text-muted-foreground">
          工作区文件暂不可用（{treeData.reason ?? "unavailable"}）。
        </p>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          <aside
            aria-label="文件目录树"
            className="max-h-48 shrink-0 overflow-y-auto border-b border-border/80 bg-muted/15 p-2 md:max-h-none md:w-56 md:border-b-0 md:border-r"
          >
            {visibleTree.length === 0 ? (
              <p role="status" className="p-2 text-xs text-muted-foreground">
                {filtering ? "没有匹配的文件。" : "工作区暂无文件。"}
              </p>
            ) : (
              renderNodes(visibleTree)
            )}
          </aside>

          <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
            {!selectedPath ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-1 p-6 text-center text-xs text-muted-foreground">
                <p>从左侧选择一个文件进行预览</p>
                <p>支持 Markdown、图片与代码预览，也可直接拖放文件或点击按钮引用到对话</p>
              </div>
            ) : (
              <>
                <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border/80 bg-card/90 px-3 py-1.5 text-xs">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate font-mono font-medium text-foreground" title={selectedPath}>
                      {selectedPath}
                    </span>
                    {fileData?.kind === "ok" && (
                      <span className="shrink-0 text-[11px] text-muted-foreground">
                        {formatBytes(fileData.size)}
                      </span>
                    )}
                    {fileData?.truncated && (
                      <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-500">
                        仅展示前 256 KiB
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    {isMarkdown && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setRawMarkdown((prev) => !prev)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        {rawMarkdown ? (
                          <>
                            <Eye className="h-3 w-3" aria-hidden="true" />
                            <span>预览</span>
                          </>
                        ) : (
                          <>
                            <Code2 className="h-3 w-3" aria-hidden="true" />
                            <span>源码</span>
                          </>
                        )}
                      </Button>
                    )}
                    {onReferencePath && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => onReferencePath(`@${selectedPath}`)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        <AtSign className="h-3 w-3" aria-hidden="true" />
                        <span>引用到对话 (@path)</span>
                      </Button>
                    )}
                  </div>
                </div>

                <div className="min-h-0 flex-1 overflow-auto p-3">
                  {fileLoading ? (
                    <p role="status" className="text-xs text-muted-foreground">正在读取文件内容…</p>
                  ) : fileError ? (
                    <p role="alert" className="text-xs text-destructive">{fileError}</p>
                  ) : fileData?.kind === "unavailable" ? (
                    <p role="status" className="text-xs text-muted-foreground">
                      无法读取该文件（{fileData.reason ?? "unavailable"}）。
                    </p>
                  ) : fileData?.binary ? (
                    <p role="status" className="text-xs text-muted-foreground">
                      二进制文件（{formatBytes(fileData.size)}），不支持文本预览。
                    </p>
                  ) : isImage && fileData ? (
                    <div className="flex flex-col items-start gap-2">
                      {fileData.truncated && (
                        <p role="status" className="text-xs text-amber-500">
                          图片超过 256 KiB 上限，可能无法完整渲染。
                        </p>
                      )}
                      <img
                        src={fileData.content}
                        alt={fileData.path}
                        className="max-h-[70vh] max-w-full rounded-md border border-border bg-muted/20 object-contain"
                      />
                    </div>
                  ) : isMarkdown && !rawMarkdown && fileData ? (
                    <Markdown>{fileData.content}</Markdown>
                  ) : fileData?.kind === "ok" ? (
                    <div className="font-mono text-xs leading-5">
                      {codeLines.map((line, index) => (
                        <div key={index} className="flex items-start hover:bg-muted/35">
                          <span className="w-10 shrink-0 select-none pr-3 text-right text-[11px] text-muted-foreground/65">
                            {index + 1}
                          </span>
                          <pre className="min-w-0 flex-1 whitespace-pre-wrap break-all">{line}</pre>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
