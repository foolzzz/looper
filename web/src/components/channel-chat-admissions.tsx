import { useEffect, useId, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LABEL, SELECT } from "@/components/registry-ui";
import {
  ChatBindingConfirmation,
  confirmChatAdmission,
  deleteChatAdmission,
  fetchChatAdmissions,
  listCapabilitySets,
  putChatAdmission,
  type AdmissionSenderPolicy,
  type AdmitMode,
  type CapabilitySet,
  type ChatAdmission,
} from "@/lib/chat-bindings-api";
import type { V1PendingConfirmation } from "@/lib/v1";

interface Props {
  channelId: string;
  channelType: string;
}

export function ChannelChatAdmissions({ channelId, channelType }: Props) {
  const id = useId();
  const isLark = channelType === "lark" || channelType === "lark_bot";
  const [admissions, setAdmissions] = useState<ChatAdmission[]>([]);
  const [scopes, setScopes] = useState<CapabilitySet[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [chatId, setChatId] = useState("");
  const [admitMode, setAdmitMode] = useState<AdmitMode>("mention_only");
  const [senderPolicy, setSenderPolicy] = useState<AdmissionSenderPolicy>("listed");
  const [scopeCapId, setScopeCapId] = useState<string>("");
  const [saving, setSaving] = useState(false);
  const [confirmation, setConfirmation] = useState<V1PendingConfirmation | null>(null);

  const load = async () => {
    setLoading(true);
    setError("");
    try {
      const [rows, capSets] = await Promise.all([
        fetchChatAdmissions({ channel_id: channelId }),
        listCapabilitySets().catch(() => [] as CapabilitySet[]),
      ]);
      setAdmissions(rows);
      setScopes(capSets.filter((s) => s.id !== "full" && s.id !== "legacy"));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load chat admissions.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [channelId]);

  const handleSave = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const trimmed = chatId.trim();
    if (!trimmed) {
      setError("Enter a chat ID.");
      return;
    }
    setSaving(true);
    setError("");
    setConfirmation(null);
    try {
      await putChatAdmission({
        channel_id: channelId,
        chat_id: trimmed,
        admit_mode: admitMode,
        sender_policy: senderPolicy,
        scope_cap_id: scopeCapId || null,
      });
      setChatId("");
      await load();
    } catch (err) {
      if (err instanceof ChatBindingConfirmation) {
        setConfirmation(err.confirmation);
      } else {
        setError(err instanceof Error ? err.message : "Failed to save chat admission.");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleConfirm = async () => {
    if (!confirmation) return;
    setSaving(true);
    setError("");
    try {
      await confirmChatAdmission(confirmation);
      setConfirmation(null);
      setChatId("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to confirm chat admission.");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (targetChatId: string) => {
    setSaving(true);
    setError("");
    try {
      await deleteChatAdmission(channelId, targetChatId);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove chat admission.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section aria-label="Chat admissions" className="space-y-3 border-t border-border pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">Chat admissions (Global Router)</h4>
        <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => void load()}>
          Refresh
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Configure per-chat admission and capability caps independently of any Manager. Unlisted chats use the
        channel&apos;s default admit mode.
      </p>
      {loading && <p role="status" className="text-xs text-muted-foreground">Loading chat admissions…</p>}
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {confirmation && (
        <div role="alert" className="space-y-2 rounded-md border border-warning/50 bg-warning/10 p-3 text-xs">
          <p>{confirmation.impact}</p>
          <div className="flex gap-2">
            <Button type="button" size="sm" disabled={saving} onClick={() => void handleConfirm()}>
              Confirm
            </Button>
            <Button type="button" size="sm" variant="outline" disabled={saving} onClick={() => setConfirmation(null)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {admissions.length > 0 ? (
        <ul className="divide-y divide-border rounded-md border border-border">
          {admissions.map((item) => (
            <li key={item.chat_id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
              <div className="space-y-0.5">
                <div className="flex flex-wrap items-center gap-1.5">
                  <code className="font-mono text-foreground">{item.chat_id}</code>
                  <Badge variant={item.admit_mode === "ambient" ? "warning" : item.admit_mode === "off" ? "outline" : "success"}>
                    {item.admit_mode}
                  </Badge>
                  <Badge variant="outline">{item.sender_policy}</Badge>
                  <Badge variant="outline">cap: {item.scope_cap_id ?? "chat_only"}</Badge>
                </div>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={saving}
                aria-label={`Delete admission for ${item.chat_id}`}
                onClick={() => void handleDelete(item.chat_id)}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </li>
          ))}
        </ul>
      ) : (
        !loading && <p className="text-xs text-muted-foreground">No per-chat overrides configured yet.</p>
      )}
      <div className="grid gap-2 sm:grid-cols-4">
        <div className="space-y-1">
          <label htmlFor={`${id}-chat-id`} className={LABEL}>Chat ID</label>
          <Input
            id={`${id}-chat-id`}
            value={chatId}
            onChange={(e) => setChatId(e.target.value)}
            placeholder={isLark ? "oc_…" : "-100…"}
            className="font-mono"
          />
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-admit-mode`} className={LABEL}>Admit mode</label>
          <select
            id={`${id}-admit-mode`}
            className={SELECT}
            value={admitMode}
            onChange={(e) => setAdmitMode(e.target.value as AdmitMode)}
          >
            <option value="off">Off</option>
            <option value="mention_only">Mention only</option>
            <option value="ambient">Ambient</option>
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-sender-policy`} className={LABEL}>Sender policy</label>
          <select
            id={`${id}-sender-policy`}
            className={SELECT}
            value={senderPolicy}
            onChange={(e) => setSenderPolicy(e.target.value as AdmissionSenderPolicy)}
          >
            <option value="operator_only">Operator only</option>
            <option value="listed">Listed</option>
            {isLark && <option value="chat">Everyone in chat</option>}
          </select>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-scope-cap`} className={LABEL}>Scope cap</label>
          <select
            id={`${id}-scope-cap`}
            className={SELECT}
            value={scopeCapId}
            onChange={(e) => setScopeCapId(e.target.value)}
          >
            <option value="">Default (chat_only)</option>
            {scopes.map((scope) => (
              <option key={scope.id} value={scope.id}>{scope.name} ({scope.id})</option>
            ))}
          </select>
        </div>
      </div>
      <Button type="button" size="sm" variant="outline" disabled={saving} onClick={() => void handleSave()}>
        <Plus className="h-3.5 w-3.5" />
        Save chat admission
      </Button>
    </section>
  );
}
