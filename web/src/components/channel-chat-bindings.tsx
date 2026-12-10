import { useEffect, useId, useRef, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { LABEL, SELECT } from "@/components/registry-ui";
import { fetchManagers, type ManagerInfo } from "@/lib/api";
import {
  ChatBindingConfirmation, confirmChatBinding, deleteChatBinding, fetchChannelChats, fetchChatBindings,
  putChatBinding, setBoundChatsOnly,
  type Binding, type ChannelChats, type PoolAccessScope, type PoolManagerInput, type SeenChat,
} from "@/lib/chat-bindings-api";
import type { V1PendingConfirmation } from "@/lib/v1";

type Props = { channelId: string; botManagerId: string; botManagerName?: string };
type Snapshot = { pages: ChannelChats[]; bindings: Binding[]; managers: ManagerInfo[] };

function failure(error: unknown): string {
  const code = error && typeof error === "object" && "code" in error ? `${error.code}: ` : "";
  return code + (error instanceof Error ? error.message : "The request failed.");
}

function time(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "Unknown";
}

// Key the entire state lifetime by bot identity, including outstanding writes.
export function ChannelChatBindings(props: Props) {
  return <ChatBindings key={props.channelId} {...props} />;
}

function ChatBindings({ channelId, botManagerId, botManagerName }: Props) {
  const id = useId();
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [confirmations, setConfirmations] = useState<Record<string, V1PendingConfirmation>>({});
  const [poolDrafts, setPoolDrafts] = useState<Record<string, { managerId: string; accessScope: PoolAccessScope }>>({});
  const [addingPool, setAddingPool] = useState<Record<string, boolean>>({});
  const [pending, setPending] = useState<Set<string>>(new Set());
  const alive = useRef(false);
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const loadedRows = useRef(0);
  const writes = useRef(new Set<string>());

  const invalidate = () => {
    generation.current += 1;
    controller.current?.abort();
  };

  async function load(minimumRows = loadedRows.current) {
    invalidate();
    const current = generation.current;
    const abort = new AbortController();
    controller.current = abort;
    setLoading(true);
    setLoadError("");
    try {
      // Rebuild page boundaries from this read: newly observed chats can sort
      // before any previously loaded cursor.
      const readPages = async () => {
        const pages: ChannelChats[] = [];
        let after: string | undefined;
        let rows = 0;
        do {
          const page = await fetchChannelChats(channelId, { limit: 20, ...(after ? { after } : {}) }, abort.signal);
          pages.push(page);
          rows += page.chats.length;
          after = page.has_more ? page.next_cursor ?? undefined : undefined;
        } while (after && rows < minimumRows && current === generation.current);
        return pages;
      };
      const [pages, bindings, managers] = await Promise.all([
        readPages(),
        fetchChatBindings({ channel_id: channelId }, abort.signal),
        fetchManagers(),
      ]);
      if (!alive.current || current !== generation.current) return;
      loadedRows.current = pages.reduce((rows, page) => rows + page.chats.length, 0);
      setSnapshot({ pages, bindings, managers });
    } catch (error) {
      if (!alive.current || current !== generation.current) return;
      setLoadError(failure(error));
    } finally {
      if (alive.current && current === generation.current) setLoading(false);
    }
  }

  useEffect(() => {
    alive.current = true;
    void load();
    return () => { alive.current = false; invalidate(); };
    // The keyed parent gives each channel its own lifetime.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function mutate(key: string, action: () => Promise<unknown>) {
    if (writes.current.has(key)) return;
    writes.current.add(key);
    setPending(new Set(writes.current));
    setErrors((old) => ({ ...old, [key]: "" }));
    setConfirmations((old) => {
      if (!(key in old)) return old;
      const next = { ...old };
      delete next[key];
      return next;
    });
    invalidate();
    setLoading(false);
    let needsConfirmation = false;
    try {
      await action();
    } catch (error) {
      if (!alive.current) return;
      if (error instanceof ChatBindingConfirmation) {
        needsConfirmation = true;
        setConfirmations((old) => ({ ...old, [key]: error.confirmation }));
      } else {
        setErrors((old) => ({ ...old, [key]: failure(error) }));
      }
    } finally {
      if (alive.current && !needsConfirmation) {
        // Even a refused write may supersede an earlier successful write's
        // readback. Confirm all server state while preserving the write error.
        await load();
      }
      if (alive.current) {
        writes.current.delete(key);
        setPending(new Set(writes.current));
      }
    }
  }

  const policy = snapshot?.pages[0].bound_chats_only ?? false;
  const lastPage = snapshot?.pages.at(-1);
  const bindings = new Map(snapshot?.bindings.map((binding) => [binding.chat_id, binding]));
  const suppressed = new Map(snapshot?.pages[0].unbound_chats.slice(0, 20).map((chat) => [chat.chat_id, chat]));
  const chats = new Map<string, SeenChat>();
  for (const page of snapshot?.pages ?? []) for (const chat of page.chats) chats.set(chat.chat_id, chat);
  // Suppression is historical. Resolve its current binding even when the chat
  // falls outside the loaded catalog pages, with one selector per bot/chat pair.
  for (const chat of suppressed.values()) if (!chats.has(chat.chat_id)) {
    const binding = bindings.get(chat.chat_id) ?? null;
    chats.set(chat.chat_id, {
      chat_id: chat.chat_id, name: chat.name, count: null, last_at: null, binding,
      effective_manager_id: binding?.manager_id ?? (policy ? "" : botManagerId),
      effective_manager_name: binding?.manager_name ?? botManagerName ?? botManagerId,
      effective_manager_enabled: binding?.manager_enabled ?? snapshot?.managers.find((m) => m.id === botManagerId)?.enabled ?? true,
      effective_manager_deleted: binding?.manager_deleted ?? false,
    });
  }

  return (
    <section aria-label="Chat bindings" className="space-y-3 border-t border-border pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">Chat bindings</h4>
        <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => void load(0)}>Refresh chats</Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Chat observation starts after this upgrade; earlier chats may be missing. Bindings and Only bound chats apply immediately,
        to future messages. Already admitted turns and tasks keep their Manager. Sender allowlists apply unless the chat is open to everyone. Lark group @-mentions still apply.
        Binding a group to the default Manager gives non-operator members chat-only access (no Looper tools unless a legacy scope is selected); unbound default-Manager groups keep legacy any-audience tool access.
      </p>
      {loading && <p role="status" className="text-xs text-muted-foreground">Loading chats…</p>}
      {loadError && <p role="alert" className="text-xs text-destructive">{loadError} Refresh chats to retry or confirm server state.</p>}
      {snapshot && <>
        <div className="flex items-center justify-between gap-3">
          <div className="space-y-1">
            <p className="text-xs font-medium">Only bound chats</p>
            <p className="text-xs text-muted-foreground">When on, unbound new messages are silent: no Manager, reply, reaction or status. When off, unbound chats use {botManagerName ?? botManagerId}.</p>
          </div>
          <Switch label="Only bound chats" checked={policy} disabled={pending.has("policy")} onChange={(value) => void mutate("policy", () => setBoundChatsOnly(channelId, value))} />
        </div>
        {errors.policy && <p role="alert" className="text-xs text-destructive">{errors.policy}</p>}
        {!chats.size && <p className="text-xs text-muted-foreground">No chats observed or bound yet.</p>}
        <ul className="divide-y divide-border">
          {[...chats.values()].map((chat) => {
            const key = `${channelId}:${chat.chat_id}`;
            const recent = suppressed.get(chat.chat_id);
            const target = chat.binding;
            const deleted = target?.manager_deleted ?? chat.effective_manager_deleted;
            const off = target ? !target.manager_enabled : !chat.effective_manager_enabled;
            const silent = !target && policy;
            const name = chat.name || chat.chat_id;
            return <li key={key} className="space-y-2 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="break-all text-sm font-medium">{name}</span>
                <Badge variant={target ? "success" : "outline"}>{target ? "Bound" : silent ? "Silenced" : "Bot Manager"}</Badge>
              </div>
              {chat.name && <p className="break-all font-mono text-xs text-muted-foreground">{chat.chat_id}</p>}
              <p className="text-xs text-muted-foreground">Seen: {chat.count ?? "Unknown"} · Last seen: {time(chat.last_at)}</p>
              {recent && <p className="text-xs text-muted-foreground">Recent suppressed: {recent.count} · Last suppressed: {time(recent.last_at)} (history)</p>}
              <p className="text-xs text-muted-foreground">Effective Manager: {silent ? "None — silent" : `${target?.manager_name ?? chat.effective_manager_name}${deleted ? " (unavailable)" : off ? " (off)" : ""}`}{target && target.allowed_senders.length > 0 ? ` · ${target.allowed_senders.length} extra sender${target.allowed_senders.length === 1 ? "" : "s"}` : ""}{target?.sender_policy === "chat" ? " · Everyone in this chat" : ""}</p>
              {!silent && (deleted || off) && <p className="text-xs text-muted-foreground">{deleted ? "The bound Manager is unavailable." : "New messages get the existing turned-off response."} No fallback Manager is used.</p>}
              <label htmlFor={`${id}-${chat.chat_id}`} className={LABEL}>Bind {name} to</label>
              <select id={`${id}-${chat.chat_id}`} className={`${SELECT} focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
                value={target?.manager_id ?? ""} disabled={pending.has(key)}
                onChange={(event) => {
                  const value = event.target.value;
                  void mutate(key, () => value ? putChatBinding(channelId, chat.chat_id, value) : deleteChatBinding(channelId, chat.chat_id));
                }}>
                <option value="">{policy ? "Leave unbound (silent)" : "Use this bot's Manager (no binding)"}</option>
                {target && !snapshot.managers.some((m) => m.id === target.manager_id) && <option value={target.manager_id} disabled>{target.manager_name} (unavailable)</option>}
                {snapshot.managers.map((manager) => <option key={manager.id} value={manager.id}>{manager.name}{manager.enabled ? "" : " (off)"}</option>)}
              </select>
              {target && (() => {
                const pool = target.pool_managers ?? [];
                const usedIds = new Set([target.manager_id, ...pool.map((pm) => pm.manager_id)]);
                const available = snapshot.managers.filter((m) => !usedIds.has(m.id));
                const draft = poolDrafts[key] ?? { managerId: available[0]?.id ?? "", accessScope: "all_admitted" as PoolAccessScope };
                const selectedManagerId = available.some((m) => m.id === draft.managerId)
                  ? draft.managerId
                  : (available[0]?.id ?? "");
                const toInputs = (list: typeof pool): PoolManagerInput[] =>
                  list.map((pm) => ({ manager_id: pm.manager_id, access_scope: pm.access_scope, priority: pm.priority }));
                return (
                  <div className="space-y-2 rounded-md border border-border/70 bg-muted/20 p-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs font-medium">Additional Managers (capability pool)</span>
                      <span className="text-[11px] text-muted-foreground">{pool.length} / 7</span>
                    </div>
                    {pool.length > 0 && (
                      <ul className="space-y-1">
                        {pool.map((pm) => (
                          <li key={pm.manager_id} className="flex flex-wrap items-center justify-between gap-2 text-xs">
                            <span className="flex flex-wrap items-center gap-1.5">
                              <span>{pm.manager_name}{pm.manager_deleted ? " (unavailable)" : pm.manager_enabled ? "" : " (off)"}</span>
                              <Badge variant={pm.access_scope === "operator_only" ? "warning" : "default"}>
                                {pm.access_scope === "operator_only" ? "Operator only" : "All admitted"}
                              </Badge>
                            </span>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              disabled={pending.has(key)}
                              onClick={() => {
                                const nextPool = toInputs(pool.filter((item) => item.manager_id !== pm.manager_id));
                                void mutate(key, () => putChatBinding(channelId, chat.chat_id, target.manager_id, undefined, undefined, nextPool));
                              }}
                            >
                              Remove
                            </Button>
                          </li>
                        ))}
                      </ul>
                    )}
                    {available.length > 0 && pool.length < 7 && (
                      addingPool[key] ? (
                        <div className="flex flex-wrap items-center gap-2">
                          <select
                            aria-label={`Add Manager to ${name}`}
                            className={`${SELECT} w-auto min-w-[10rem]`}
                            value={selectedManagerId}
                            disabled={pending.has(key)}
                            onChange={(event) => setPoolDrafts((old) => ({
                              ...old,
                              [key]: { managerId: event.target.value, accessScope: draft.accessScope },
                            }))}
                          >
                            {available.map((manager) => (
                              <option key={manager.id} value={manager.id}>
                                {manager.name}{manager.enabled ? "" : " (off)"}
                              </option>
                            ))}
                          </select>
                          <select
                            aria-label={`Access for additional Manager in ${name}`}
                            className={`${SELECT} w-auto`}
                            value={draft.accessScope}
                            disabled={pending.has(key)}
                            onChange={(event) => setPoolDrafts((old) => ({
                              ...old,
                              [key]: { managerId: selectedManagerId, accessScope: event.target.value as PoolAccessScope },
                            }))}
                          >
                            <option value="all_admitted">All admitted</option>
                            <option value="operator_only">Operator only</option>
                          </select>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={pending.has(key) || !selectedManagerId}
                            onClick={() => {
                              if (!selectedManagerId) return;
                              const nextPool: PoolManagerInput[] = [
                                ...toInputs(pool),
                                { manager_id: selectedManagerId, access_scope: draft.accessScope },
                              ];
                              setAddingPool((old) => ({ ...old, [key]: false }));
                              void mutate(key, () => putChatBinding(channelId, chat.chat_id, target.manager_id, undefined, undefined, nextPool));
                            }}
                          >
                            Add
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={pending.has(key)}
                            onClick={() => setAddingPool((old) => ({ ...old, [key]: false }))}
                          >
                            Cancel
                          </Button>
                        </div>
                      ) : (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={pending.has(key)}
                          onClick={() => setAddingPool((old) => ({ ...old, [key]: true }))}
                        >
                          Add Manager
                        </Button>
                      )
                    )}
                  </div>
                );
              })()}
              {confirmations[key] && (
                <div role="alert" className="space-y-2 rounded-md border border-border bg-muted/30 p-2.5 text-xs">
                  <p>{confirmations[key].impact}</p>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      type="button"
                      size="sm"
                      disabled={pending.has(key)}
                      onClick={() => {
                        const pendingConfirmation = confirmations[key];
                        void mutate(key, () => confirmChatBinding(pendingConfirmation));
                      }}
                    >
                      Confirm
                    </Button>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={pending.has(key)}
                      onClick={() => setConfirmations((old) => {
                        const next = { ...old };
                        delete next[key];
                        return next;
                      })}
                    >
                      Cancel
                    </Button>
                  </div>
                </div>
              )}
              {target && <p className="text-xs text-muted-foreground">Binding this chat to another Manager clears its extra senders and resets its policy to listed senders; edit them in Settings → Managers.</p>}
              {policy && <p className="text-xs text-muted-foreground">Unbinding silences this chat while Only bound chats is on.</p>}
              {errors[key] && <p role="alert" className="text-xs text-destructive">{errors[key]}</p>}
            </li>;
          })}
        </ul>
        {lastPage?.has_more && lastPage.next_cursor && <Button type="button" variant="outline" size="sm" disabled={loading}
          onClick={() => void load(loadedRows.current + 20)}>Load more chats</Button>}
      </>}
    </section>
  );
}
