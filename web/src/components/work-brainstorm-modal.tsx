import { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Check,
  Copy,
  FileDown,
  GitBranch,
  MessageSquarePlus,
  Play,
  Plus,
  Scale,
  Send,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { Markdown } from "@/components/markdown";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  askBrainstormRoom,
  convertBrainstormToTask,
  createBrainstormRoom,
  exportBrainstormErd,
  fetchBrainstormRoom,
  fetchBrainstormRooms,
  fetchProfilesList,
  runBrainstormCritique,
  runBrainstormRound1,
  synthesizeBrainstormRoom,
  type AgentProfile,
  type BrainstormExportErdResult,
  type BrainstormMessage,
  type BrainstormRoom,
  type BrainstormRoomDetail,
  type Project,
} from "@/lib/api";
import { errorText } from "@/lib/use-action";
import { cn } from "@/lib/utils";

const MIN_SEATS = 2;
const MAX_SEATS = 4;

const INPUT_CLASS =
  "w-full rounded-md border border-input bg-background px-3 py-2 text-sm text-foreground "
  + "placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring "
  + "disabled:cursor-not-allowed disabled:opacity-50 pointer-coarse:text-base";

const LENS_PRESETS: { key: string; label: string; lens: string }[] = [
  {
    key: "architecture",
    label: "架构权衡",
    lens: "重点从系统架构、模块边界、可扩展性与长期可维护性角度提出方案并明确取舍。",
  },
  {
    key: "performance_cost",
    label: "性能成本",
    lens: "重点从延迟预算、吞吐容量、资源/Token 成本、缓存与降级策略角度量化评估方案。",
  },
  {
    key: "risk_adversarial",
    label: "风险对抗",
    lens: "重点从安全边界、单点故障、并发竞争与最坏失效场景挑战假设并给出兜底设计。",
  },
  {
    key: "minimal_delivery",
    label: "极简落地",
    lens: "重点从最小可行实现、最小改动面、低故障半径与快速验收角度提出可落地路径。",
  },
];

interface EditableSeat {
  localId: string;
  seat_id: string;
  label: string;
  profile_id: string;
  lens: string;
}

let seatSeq = 1;
function makeSeat(partial?: Partial<Omit<EditableSeat, "localId">>): EditableSeat {
  const n = seatSeq++;
  return {
    localId: `bs-seat-${n}`,
    seat_id: partial?.seat_id ?? `seat-${n}`,
    label: partial?.label ?? `席位 ${n}`,
    profile_id: partial?.profile_id ?? "",
    lens: partial?.lens ?? "",
  };
}

function defaultSeats(profiles: AgentProfile[]): EditableSeat[] {
  const first = profiles[0]?.profile_id ?? "";
  const second = profiles[1]?.profile_id ?? first;
  return [
    makeSeat({
      seat_id: "architect",
      label: "架构权衡",
      profile_id: first,
      lens: LENS_PRESETS[0].lens,
    }),
    makeSeat({
      seat_id: "skeptic",
      label: "风险对抗",
      profile_id: second,
      lens: LENS_PRESETS[2].lens,
    }),
  ];
}

function profileOptionLabel(profile: AgentProfile): string {
  const model = profile.model?.name || profile.model_id || "";
  const runtime = profile.runtime_name || profile.runtime_type || "";
  const detail = [runtime, model].filter(Boolean).join(" / ");
  return detail ? `${profile.name} (${detail})` : profile.name;
}

function roomStatusLabel(status: BrainstormRoom["status"]): string {
  switch (status) {
    case "draft":
      return "草稿";
    case "round1_ready":
      return "盲写完成";
    case "critiqued":
      return "已交叉评议";
    case "discussing":
      return "追问讨论中";
    case "completed":
      return "已收敛共识";
    default:
      return status;
  }
}

function formatCost(usd: number): string {
  if (!Number.isFinite(usd)) return "$0.00";
  return usd < 0.01 && usd > 0 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

export function WorkBrainstormModal({
  open,
  onClose,
  projects,
  preferredProjectId,
  onOpenTask,
}: {
  open: boolean;
  onClose: () => void;
  projects: Pick<Project, "project_id" | "name">[];
  preferredProjectId: string | null;
  onOpenTask: (taskId: string) => void;
}) {
  const titleId = useId();
  const [profiles, setProfiles] = useState<AgentProfile[]>([]);
  const [rooms, setRooms] = useState<BrainstormRoom[]>([]);
  const [activeDetail, setActiveDetail] = useState<BrainstormRoomDetail | null>(null);
  const [viewMode, setViewMode] = useState<"create" | "room">("create");
  const [loadingMeta, setLoadingMeta] = useState(false);
  const [loadingRoomId, setLoadingRoomId] = useState<string | null>(null);

  // Create form state
  const [title, setTitle] = useState("");
  const [topic, setTopic] = useState("");
  const [projectId, setProjectId] = useState("");
  const [moderatorProfileId, setModeratorProfileId] = useState("");
  const [budgetCapUsd, setBudgetCapUsd] = useState("2.00");
  const [maxHops, setMaxHops] = useState("2");
  const [seats, setSeats] = useState<EditableSeat[]>(() => defaultSeats([]));

  // Room interaction state
  const [question, setQuestion] = useState("");
  const [convertProjectId, setConvertProjectId] = useState("");
  const [erdResult, setErdResult] = useState<BrainstormExportErdResult | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const firstInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    const defaultProj = preferredProjectId || projects[0]?.project_id || "";
    setProjectId((prev) => (prev && projects.some((p) => p.project_id === prev) ? prev : defaultProj));
    setConvertProjectId((prev) => (prev && projects.some((p) => p.project_id === prev) ? prev : defaultProj));
    setError("");
    setNotice("");
    const timer = window.setTimeout(() => {
      if (viewMode === "create") firstInputRef.current?.focus();
    }, 0);

    const ctrl = new AbortController();
    let alive = true;
    setLoadingMeta(true);
    Promise.all([
      fetchProfilesList(ctrl.signal),
      fetchBrainstormRooms({ limit: 30 }, ctrl.signal),
    ])
      .then(([profileRes, roomRes]) => {
        if (!alive || ctrl.signal.aborted) return;
        const loadedProfiles = profileRes.profiles ?? [];
        setProfiles(loadedProfiles);
        setRooms(roomRes.rooms ?? []);
        setSeats((prev) => {
          if (loadedProfiles.length === 0) return prev;
          const first = loadedProfiles[0].profile_id;
          const second = loadedProfiles[1]?.profile_id ?? first;
          return prev.map((seat, idx) => ({
            ...seat,
            profile_id: seat.profile_id || (idx === 0 ? first : second),
          }));
        });
      })
      .catch((err: unknown) => {
        if (!alive || ctrl.signal.aborted) return;
        setError(errorText(err));
      })
      .finally(() => {
        if (alive && !ctrl.signal.aborted) setLoadingMeta(false);
      });

    return () => {
      alive = false;
      ctrl.abort();
      window.clearTimeout(timer);
    };
  }, [open, preferredProjectId, projects]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, onClose]);

  const profileById = useMemo(
    () => new Map(profiles.map((p) => [p.profile_id, p])),
    [profiles],
  );

  if (!open) return null;

  const upsertRoomInList = (room: BrainstormRoom) => {
    setRooms((prev) => [room, ...prev.filter((r) => r.room_id !== room.room_id)]);
  };

  const handleOpenRoom = async (roomId: string) => {
    setLoadingRoomId(roomId);
    setError("");
    setNotice("");
    setErdResult(null);
    try {
      const detail = await fetchBrainstormRoom(roomId);
      setActiveDetail(detail);
      setViewMode("room");
      if (detail.room.project_id) setConvertProjectId(detail.room.project_id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoadingRoomId(null);
    }
  };

  const handleCopy = async (id: string, text: string) => {
    try {
      await navigator.clipboard?.writeText(text);
      setCopiedId(id);
      window.setTimeout(() => setCopiedId((curr) => (curr === id ? null : curr)), 1500);
    } catch {
      setError("复制失败，请手动选中复制。");
    }
  };

  const updateSeat = (localId: string, patch: Partial<EditableSeat>) => {
    setSeats((prev) => prev.map((seat) => (seat.localId === localId ? { ...seat, ...patch } : seat)));
  };

  const addSeat = () => {
    if (seats.length >= MAX_SEATS) return;
    const preset = LENS_PRESETS[seats.length % LENS_PRESETS.length];
    const fallbackProfile = profiles[seats.length % Math.max(1, profiles.length)]?.profile_id ?? "";
    setSeats((prev) => [
      ...prev,
      makeSeat({
        seat_id: `seat-${prev.length + 1}`,
        label: preset.label,
        profile_id: fallbackProfile,
        lens: preset.lens,
      }),
    ]);
  };

  const removeSeat = (localId: string) => {
    if (seats.length <= MIN_SEATS) return;
    setSeats((prev) => prev.filter((seat) => seat.localId !== localId));
  };

  const handleCreateRoom = async (autoRunRound1: boolean) => {
    if (busyAction) return;
    const cleanTitle = title.trim();
    const cleanTopic = topic.trim();
    if (!cleanTitle || !cleanTopic) {
      setError("请填写圆桌标题与讨论议题。");
      return;
    }
    if (seats.length < MIN_SEATS || seats.length > MAX_SEATS) {
      setError(`席位数需在 ${MIN_SEATS}–${MAX_SEATS} 之间。`);
      return;
    }
    if (seats.some((s) => !s.profile_id)) {
      setError("请为每个席位选择已配置的 Agent Profile。");
      return;
    }
    const parsedCap = Number.parseFloat(budgetCapUsd);
    if (!Number.isFinite(parsedCap) || parsedCap < 0.05 || parsedCap > 50) {
      setError("预算上限需在 $0.05–$50.00 之间。");
      return;
    }
    const parsedHops = Number.parseInt(maxHops, 10);
    if (!Number.isFinite(parsedHops) || parsedHops < 1 || parsedHops > 2) {
      setError("最大追问跳数需为 1 或 2。");
      return;
    }

    setBusyAction(autoRunRound1 ? "create_and_run" : "create");
    setError("");
    setNotice("");
    setErdResult(null);
    try {
      const created = await createBrainstormRoom({
        title: cleanTitle,
        topic: cleanTopic,
        project_id: projectId || null,
        seats: seats.map((s) => ({
          seat_id: s.seat_id.trim() || undefined,
          label: s.label.trim() || s.seat_id.trim(),
          profile_id: s.profile_id,
          lens: s.lens.trim(),
        })),
        moderator_profile_id: moderatorProfileId || null,
        max_hops: parsedHops,
        budget_cap_usd: parsedCap,
      });
      upsertRoomInList(created.room);
      setActiveDetail(created);
      setViewMode("room");
      if (created.room.project_id) setConvertProjectId(created.room.project_id);

      if (autoRunRound1) {
        const round1 = await runBrainstormRound1(created.room.room_id);
        upsertRoomInList(round1.room);
        setActiveDetail(round1);
        setNotice("Round 1 并行盲写提案已完成。");
      } else {
        setNotice("圆桌已创建，可随时启动 Round 1 盲写提案。");
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleRunRound1 = async () => {
    if (!activeDetail || busyAction) return;
    setBusyAction("round1");
    setError("");
    setNotice("");
    try {
      const res = await runBrainstormRound1(activeDetail.room.room_id);
      upsertRoomInList(res.room);
      setActiveDetail(res);
      setNotice("Round 1 并行盲写提案已完成。");
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleRunCritique = async () => {
    if (!activeDetail || busyAction) return;
    setBusyAction("critique");
    setError("");
    setNotice("");
    try {
      const res = await runBrainstormCritique(activeDetail.room.room_id);
      upsertRoomInList(res.room);
      setActiveDetail(res);
      setNotice("Round 2 交叉评议已完成。");
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleAsk = async () => {
    if (!activeDetail || busyAction) return;
    const cleanQ = question.trim();
    if (!cleanQ) {
      setError("请输入要追问的问题（支持 @seat_id 或 @all）。");
      return;
    }
    setBusyAction("ask");
    setError("");
    setNotice("");
    try {
      const res = await askBrainstormRoom({
        room_id: activeDetail.room.room_id,
        question: cleanQ,
      });
      upsertRoomInList(res.room);
      setActiveDetail(res);
      setQuestion("");
      setNotice(`已完成第 ${res.hop}/${res.room.max_hops} 跳追问。`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleSynthesize = async () => {
    if (!activeDetail || busyAction) return;
    setBusyAction("synthesize");
    setError("");
    setNotice("");
    try {
      const res = await synthesizeBrainstormRoom({
        room_id: activeDetail.room.room_id,
      });
      upsertRoomInList(res.room);
      setActiveDetail(res);
      setNotice("Moderator 已生成结构化共识结论。");
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleExportErd = async () => {
    if (!activeDetail || busyAction) return;
    setBusyAction("export_erd");
    setError("");
    setNotice("");
    try {
      const res = await exportBrainstormErd({ room_id: activeDetail.room.room_id });
      setErdResult(res);
      setNotice(
        res.saved_path
          ? `已导出 ERD 文档至 ${res.saved_path}`
          : `已生成 ERD 文档（${res.filename}），未绑定项目目录故仅返回预览。`,
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const handleConvertTask = async () => {
    if (!activeDetail || busyAction) return;
    const targetProject = activeDetail.room.project_id || convertProjectId;
    if (!targetProject) {
      setError("请先选择一个目标项目，再转为开发任务。");
      return;
    }
    setBusyAction("convert_task");
    setError("");
    setNotice("");
    try {
      const res = await convertBrainstormToTask({
        room_id: activeDetail.room.room_id,
        project_id: targetProject,
      });
      upsertRoomInList(res.room);
      setActiveDetail((prev) => (prev ? { ...prev, room: res.room } : prev));
      setNotice(`已转为受控开发任务 ${res.task_id}`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyAction(null);
    }
  };

  const room = activeDetail?.room ?? null;
  const messages = activeDetail?.messages ?? [];
  const currentHop = activeDetail?.current_hop ?? 0;
  const remainingBudget = activeDetail?.remaining_budget_usd ?? 0;

  const seatLabelById = new Map((room?.seats ?? []).map((s) => [s.seat_id, s.label]));
  const round1Messages = messages.filter((m) => m.round_no === 1 && m.author_kind === "seat");
  const round2Messages = messages.filter((m) => m.round_no === 2 && m.author_kind === "seat");
  const followupMessages = messages.filter((m) => m.round_no >= 3 && m.author_kind !== "moderator");
  const hasCompletedRound1 = round1Messages.some((m) => m.status === "completed");
  const hasCompletedSeat = messages.some((m) => m.author_kind === "seat" && m.status === "completed");
  const budgetExhausted = room !== null && remainingBudget <= 0;
  const hopExhausted = room !== null && currentHop >= room.max_hops;

  const renderMessageCard = (msg: BrainstormMessage) => {
    const profileName = msg.profile_id ? (profileById.get(msg.profile_id)?.name ?? msg.profile_id) : null;
    const seatLabel = msg.seat_id ? (seatLabelById.get(msg.seat_id) ?? msg.seat_id) : "席位";
    return (
      <article
        key={msg.message_id}
        className="flex flex-col rounded-lg border border-border/80 bg-background/70 p-3.5"
      >
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2 border-b border-border/60 pb-2">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            <span className="text-sm font-semibold text-foreground">{seatLabel}</span>
            {msg.seat_id && (
              <span className="font-mono text-[11px] text-muted-foreground">@{msg.seat_id}</span>
            )}
            {profileName && (
              <Badge variant="default" className="max-w-[14rem] truncate text-[11px] font-normal">
                {profileName}
              </Badge>
            )}
            {msg.blind && (
              <Badge variant="outline" className="text-[10px]">
                盲写
              </Badge>
            )}
            {msg.status === "failed" && (
              <Badge variant="destructive" className="text-[10px]">
                失败
              </Badge>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
            <span>{formatCost(msg.cost_usd)}</span>
            <button
              type="button"
              onClick={() => void handleCopy(msg.message_id, msg.content)}
              aria-label={`复制 ${seatLabel} 提案`}
              title="复制内容"
              className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
            >
              {copiedId === msg.message_id ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
            </button>
          </div>
        </div>
        <div className="min-w-0 text-sm">
          <Markdown>{msg.content}</Markdown>
        </div>
      </article>
    );
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-background/75 p-3 sm:p-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="flex h-[90dvh] w-full max-w-6xl flex-col overflow-hidden rounded-xl border border-border bg-card text-card-foreground shadow-lg"
      >
        <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-5 py-3">
          <div className="flex min-w-0 items-center gap-2">
            <Sparkles className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
            <h2 id={titleId} className="truncate text-base font-semibold">
              多模型脑暴圆桌
            </h2>
            {room && viewMode === "room" && (
              <Badge variant="outline" className="hidden text-[11px] sm:inline-flex">
                {roomStatusLabel(room.status)}
              </Badge>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant={viewMode === "create" ? "default" : "outline"}
              onClick={() => {
                setViewMode("create");
                setError("");
                setNotice("");
              }}
              className="h-7 gap-1 px-2.5 text-xs"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              新建圆桌
            </Button>
            <button
              type="button"
              aria-label="关闭脑暴圆桌窗口"
              onClick={onClose}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </header>

        <div className="flex min-h-0 flex-1 flex-col md:flex-row">
          {/* Sidebar: Recent Brainstorm Rooms */}
          <aside
            aria-label="近期脑暴圆桌"
            className="flex max-h-40 shrink-0 flex-col border-b border-border/80 bg-muted/20 md:max-h-none md:w-64 md:border-b-0 md:border-r"
          >
            <div className="flex items-center justify-between border-b border-border/60 px-3 py-2 text-xs font-medium text-muted-foreground">
              <span>近期圆桌 ({rooms.length})</span>
              {loadingMeta && <span>加载中…</span>}
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto p-2 space-y-1">
              {rooms.length === 0 ? (
                <p className="px-2 py-3 text-xs text-muted-foreground">暂无历史圆桌，点击「新建圆桌」开始。</p>
              ) : (
                rooms.map((item) => {
                  const selected = viewMode === "room" && room?.room_id === item.room_id;
                  return (
                    <button
                      key={item.room_id}
                      type="button"
                      disabled={loadingRoomId === item.room_id}
                      onClick={() => void handleOpenRoom(item.room_id)}
                      className={cn(
                        "flex w-full flex-col gap-0.5 rounded-lg border px-2.5 py-2 text-left transition-colors",
                        selected
                          ? "border-primary/40 bg-primary/10 text-foreground"
                          : "border-transparent hover:bg-accent/60 text-foreground/90",
                      )}
                    >
                      <span className="truncate text-xs font-medium">{item.title}</span>
                      <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                        <span>{roomStatusLabel(item.status)}</span>
                        <span>{formatCost(item.spent_usd)} / {formatCost(item.budget_cap_usd)}</span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </aside>

          {/* Main Workspace */}
          <main className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5 space-y-4">
            {error && (
              <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 px-3.5 py-2 text-xs text-destructive">
                {error}
              </div>
            )}
            {notice && (
              <div role="status" className="rounded-lg border border-primary/30 bg-primary/10 px-3.5 py-2 text-xs text-foreground">
                {notice}
              </div>
            )}

            {viewMode === "create" ? (
              <div className="space-y-4">
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="space-y-1">
                    <label htmlFor="bs-title" className="text-xs font-medium text-foreground">
                      圆桌标题
                    </label>
                    <Input
                      ref={firstInputRef}
                      id="bs-title"
                      value={title}
                      onChange={(e) => setTitle(e.target.value)}
                      placeholder="例如：异步事件总线与幂等重试架构权衡"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="bs-project" className="text-xs font-medium text-foreground">
                      关联项目（可选，用于导出 ERD 与转任务）
                    </label>
                    <select
                      id="bs-project"
                      value={projectId}
                      onChange={(e) => setProjectId(e.target.value)}
                      className={INPUT_CLASS}
                    >
                      <option value="">不绑定项目</option>
                      {projects.map((p) => (
                        <option key={p.project_id} value={p.project_id}>
                          {p.name}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div className="space-y-1">
                  <label htmlFor="bs-topic" className="text-xs font-medium text-foreground">
                    讨论议题与背景约束
                  </label>
                  <textarea
                    id="bs-topic"
                    rows={4}
                    value={topic}
                    onChange={(e) => setTopic(e.target.value)}
                    placeholder="描述业务背景、流量/延迟预算、硬性约束及需要权衡的关键问题…"
                    className={INPUT_CLASS}
                  />
                </div>

                <div className="space-y-2.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-medium text-foreground">
                      参会席位（{seats.length}/{MAX_SEATS}，严格使用已配置 Agent Profile）
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={seats.length >= MAX_SEATS}
                      onClick={addSeat}
                      className="h-7 gap-1 px-2.5 text-xs"
                    >
                      <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                      添加席位
                    </Button>
                  </div>

                  <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                    {seats.map((seat, idx) => (
                      <div key={seat.localId} className="space-y-2 rounded-lg border border-border/80 bg-background/60 p-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-xs font-semibold text-muted-foreground">席位 #{idx + 1}</span>
                          {seats.length > MIN_SEATS && (
                            <button
                              type="button"
                              aria-label={`移除席位 ${seat.label || idx + 1}`}
                              onClick={() => removeSeat(seat.localId)}
                              className="flex h-6 w-6 items-center justify-center rounded text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                            </button>
                          )}
                        </div>
                        <div className="grid grid-cols-2 gap-2">
                          <Input
                            aria-label={`席位 ${idx + 1} 标识`}
                            value={seat.seat_id}
                            onChange={(e) => updateSeat(seat.localId, { seat_id: e.target.value })}
                            placeholder="seat_id"
                          />
                          <Input
                            aria-label={`席位 ${idx + 1} 名称`}
                            value={seat.label}
                            onChange={(e) => updateSeat(seat.localId, { label: e.target.value })}
                            placeholder="展示名称"
                          />
                        </div>
                        <select
                          aria-label={`席位 ${idx + 1} Agent Profile`}
                          value={seat.profile_id}
                          onChange={(e) => updateSeat(seat.localId, { profile_id: e.target.value })}
                          className={INPUT_CLASS}
                        >
                          <option value="">选择 Agent Profile…</option>
                          {profiles.map((p) => (
                            <option key={p.profile_id} value={p.profile_id}>
                              {profileOptionLabel(p)}
                            </option>
                          ))}
                        </select>
                        <div className="flex flex-wrap gap-1">
                          {LENS_PRESETS.map((preset) => (
                            <button
                              key={preset.key}
                              type="button"
                              onClick={() => updateSeat(seat.localId, { label: preset.label, lens: preset.lens })}
                              className="rounded-md border border-border/70 bg-muted/40 px-2 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground"
                            >
                              {preset.label}
                            </button>
                          ))}
                        </div>
                        <textarea
                          rows={2}
                          aria-label={`席位 ${idx + 1} 视角`}
                          value={seat.lens}
                          onChange={(e) => updateSeat(seat.localId, { lens: e.target.value })}
                          placeholder="可选视角说明（如架构权衡、性能成本、风险对抗、极简落地）"
                          className={INPUT_CLASS}
                        />
                      </div>
                    ))}
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="space-y-1">
                    <label htmlFor="bs-moderator" className="text-xs font-medium text-foreground">
                      Moderator Profile（可选）
                    </label>
                    <select
                      id="bs-moderator"
                      value={moderatorProfileId}
                      onChange={(e) => setModeratorProfileId(e.target.value)}
                      className={INPUT_CLASS}
                    >
                      <option value="">默认使用 Manager Profile</option>
                      {profiles.map((p) => (
                        <option key={p.profile_id} value={p.profile_id}>
                          {profileOptionLabel(p)}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="bs-budget" className="text-xs font-medium text-foreground">
                      软预算上限 (USD)
                    </label>
                    <Input
                      id="bs-budget"
                      type="number"
                      step="0.1"
                      min="0.05"
                      max="50"
                      value={budgetCapUsd}
                      onChange={(e) => setBudgetCapUsd(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="bs-hops" className="text-xs font-medium text-foreground">
                      最大追问跳数
                    </label>
                    <select
                      id="bs-hops"
                      value={maxHops}
                      onChange={(e) => setMaxHops(e.target.value)}
                      className={INPUT_CLASS}
                    >
                      <option value="1">1 跳</option>
                      <option value="2">2 跳（推荐）</option>
                    </select>
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border/70 pt-3">
                  <Button
                    type="button"
                    variant="outline"
                    disabled={Boolean(busyAction)}
                    onClick={() => void handleCreateRoom(false)}
                  >
                    {busyAction === "create" ? "创建中…" : "仅创建草稿"}
                  </Button>
                  <Button
                    type="button"
                    disabled={Boolean(busyAction)}
                    onClick={() => void handleCreateRoom(true)}
                    className="gap-1.5"
                  >
                    <Play className="h-3.5 w-3.5" aria-hidden="true" />
                    {busyAction === "create_and_run" ? "盲写提案运行中…" : "创建并启动盲写提案"}
                  </Button>
                </div>
              </div>
            ) : room ? (
              <div className="space-y-5">
                {/* Room Summary & Controls */}
                <section className="rounded-lg border border-border/80 bg-muted/20 p-3.5 space-y-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 space-y-1">
                      <h3 className="text-base font-semibold text-foreground">{room.title}</h3>
                      <p className="whitespace-pre-wrap text-xs text-muted-foreground">{room.topic}</p>
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-1.5 text-xs">
                      <Badge variant="outline">
                        跳数 {currentHop}/{room.max_hops}
                      </Badge>
                      <Badge variant={budgetExhausted ? "destructive" : "default"}>
                        预算 {formatCost(room.spent_usd)} / {formatCost(room.budget_cap_usd)}
                      </Badge>
                      {room.converted_task_id && (
                        <a
                          href={`#work/task/${encodeURIComponent(room.converted_task_id)}`}
                          onClick={(e) => {
                            e.preventDefault();
                            onOpenTask(room.converted_task_id!);
                          }}
                          className="inline-flex items-center gap-1 rounded-md border border-primary/40 bg-primary/10 px-2 py-0.5 text-xs font-medium text-primary hover:underline"
                        >
                          <GitBranch className="h-3 w-3" aria-hidden="true" />
                          查看任务 {room.converted_task_id}
                        </a>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 border-t border-border/60 pt-2.5">
                    <Button
                      type="button"
                      size="sm"
                      variant={round1Messages.length === 0 ? "default" : "outline"}
                      disabled={Boolean(busyAction) || budgetExhausted}
                      onClick={() => void handleRunRound1()}
                      className="h-8 gap-1.5 text-xs"
                    >
                      <Play className="h-3.5 w-3.5" aria-hidden="true" />
                      {busyAction === "round1" ? "盲写中…" : "Round 1 盲写提案"}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={Boolean(busyAction) || !hasCompletedRound1 || budgetExhausted}
                      onClick={() => void handleRunCritique()}
                      className="h-8 gap-1.5 text-xs"
                    >
                      <Scale className="h-3.5 w-3.5" aria-hidden="true" />
                      {busyAction === "critique" ? "交叉评议中…" : "交叉评议"}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant={hasCompletedRound1 && !room.consensus_markdown ? "default" : "outline"}
                      disabled={Boolean(busyAction) || !hasCompletedSeat || budgetExhausted}
                      onClick={() => void handleSynthesize()}
                      className="h-8 gap-1.5 text-xs"
                    >
                      <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                      {busyAction === "synthesize" ? "收敛共识中…" : "收敛共识"}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={Boolean(busyAction)}
                      onClick={() => void handleExportErd()}
                      className="h-8 gap-1.5 text-xs"
                    >
                      <FileDown className="h-3.5 w-3.5" aria-hidden="true" />
                      {busyAction === "export_erd" ? "导出中…" : "导出 ERD 文档"}
                    </Button>
                    <div className="ml-auto flex flex-wrap items-center gap-1.5">
                      {!room.project_id && (
                        <select
                          aria-label="转任务目标项目"
                          value={convertProjectId}
                          onChange={(e) => setConvertProjectId(e.target.value)}
                          className="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground"
                        >
                          <option value="">选择项目…</option>
                          {projects.map((p) => (
                            <option key={p.project_id} value={p.project_id}>
                              {p.name}
                            </option>
                          ))}
                        </select>
                      )}
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={Boolean(busyAction)}
                        onClick={() => void handleConvertTask()}
                        className="h-8 gap-1.5 text-xs"
                      >
                        <GitBranch className="h-3.5 w-3.5" aria-hidden="true" />
                        {busyAction === "convert_task" ? "转换中…" : "转为开发任务"}
                      </Button>
                    </div>
                  </div>
                </section>

                {/* Round 1 Blind Parallel Proposals */}
                <section className="space-y-2.5">
                  <div className="flex items-center justify-between">
                    <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                      Round 1 · 并行盲写提案 ({round1Messages.length})
                    </h4>
                  </div>
                  {round1Messages.length === 0 ? (
                    <p className="rounded-lg border border-dashed border-border/80 px-4 py-6 text-center text-xs text-muted-foreground">
                      尚未运行 Round 1。点击「Round 1 盲写提案」并行收集各席位独立方案。
                    </p>
                  ) : (
                    <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                      {round1Messages.map(renderMessageCard)}
                    </div>
                  )}
                </section>

                {/* Round 2 Cross-Critique */}
                {round2Messages.length > 0 && (
                  <section className="space-y-2.5">
                    <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                      Round 2 · 交叉评议 ({round2Messages.length})
                    </h4>
                    <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
                      {round2Messages.map(renderMessageCard)}
                    </div>
                  </section>
                )}

                {/* Targeted @seat / @all Follow-ups */}
                <section className="space-y-2.5 rounded-lg border border-border/80 bg-muted/15 p-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <MessageSquarePlus className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                      <h4 className="text-xs font-semibold text-foreground">
                        定向追问（支持 @seat / @all，剩余 {Math.max(0, room.max_hops - currentHop)} 跳）
                      </h4>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      <button
                        type="button"
                        onClick={() => setQuestion((q) => (q.includes("@all") ? q : `@all ${q}`.trimStart()))}
                        className="rounded border border-border/70 bg-background px-2 py-0.5 font-mono text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground"
                      >
                        @all
                      </button>
                      {room.seats.map((seat) => (
                        <button
                          key={seat.seat_id}
                          type="button"
                          onClick={() =>
                            setQuestion((q) => (q.includes(`@${seat.seat_id}`) ? q : `@${seat.seat_id} ${q}`.trimStart()))
                          }
                          className="rounded border border-border/70 bg-background px-2 py-0.5 font-mono text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground"
                        >
                          @{seat.seat_id}
                        </button>
                      ))}
                    </div>
                  </div>

                  {followupMessages.length > 0 && (
                    <div className="space-y-2">
                      {followupMessages.map((msg) =>
                        msg.author_kind === "operator" ? (
                          <div
                            key={msg.message_id}
                            className="rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-xs text-foreground"
                          >
                            <span className="mr-2 font-semibold text-primary">
                              操作者追问 (Hop {msg.hop}/{room.max_hops}):
                            </span>
                            {msg.content}
                          </div>
                        ) : (
                          renderMessageCard(msg)
                        ),
                      )}
                    </div>
                  )}

                  <div className="flex gap-2">
                    <Input
                      aria-label="追问内容"
                      value={question}
                      disabled={Boolean(busyAction) || hopExhausted || budgetExhausted}
                      onChange={(e) => setQuestion(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.shiftKey) {
                          e.preventDefault();
                          void handleAsk();
                        }
                      }}
                      placeholder={
                        hopExhausted
                          ? `已达追问跳数上限 (${currentHop}/${room.max_hops})，请点击「收敛共识」`
                          : "输入 @seat_id 或 @all 追问细节与取舍…"
                      }
                    />
                    <Button
                      type="button"
                      size="sm"
                      disabled={Boolean(busyAction) || hopExhausted || budgetExhausted || !question.trim()}
                      onClick={() => void handleAsk()}
                      className="shrink-0 gap-1.5"
                    >
                      <Send className="h-3.5 w-3.5" aria-hidden="true" />
                      {busyAction === "ask" ? "发送中…" : "发送追问"}
                    </Button>
                  </div>
                </section>

                {/* Moderator Consensus Synthesis */}
                {room.consensus_markdown && (
                  <section className="space-y-2.5 rounded-lg border border-primary/35 bg-primary/5 p-4">
                    <div className="flex items-center justify-between gap-2 border-b border-primary/20 pb-2">
                      <div className="flex items-center gap-1.5">
                        <Sparkles className="h-4 w-4 text-primary" aria-hidden="true" />
                        <h4 className="text-sm font-semibold text-foreground">Moderator 共识与取舍结论</h4>
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        onClick={() => void handleCopy("consensus", room.consensus_markdown)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        {copiedId === "consensus" ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                        复制共识
                      </Button>
                    </div>
                    <div className="text-sm">
                      <Markdown>{room.consensus_markdown}</Markdown>
                    </div>
                  </section>
                )}

                {/* Exported ERD Result */}
                {erdResult && (
                  <section className="space-y-2 rounded-lg border border-border bg-muted/20 p-3.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="text-xs font-medium text-foreground">
                        ERD 导出结果：{erdResult.saved_path ? `已保存至 ${erdResult.saved_path}` : erdResult.filename}
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => void handleCopy("erd", erdResult.markdown)}
                        className="h-7 gap-1 px-2 text-xs"
                      >
                        {copiedId === "erd" ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                        复制 ERD Markdown
                      </Button>
                    </div>
                    <pre className="max-h-56 overflow-auto rounded-md border border-border/70 bg-background p-2.5 text-xs whitespace-pre-wrap">
                      {erdResult.markdown}
                    </pre>
                  </section>
                )}
              </div>
            ) : null}
          </main>
        </div>
      </div>
    </div>
  );
}
