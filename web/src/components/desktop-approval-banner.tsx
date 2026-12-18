import { useCallback, useState } from "react";
import { Monitor, ShieldAlert, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useWorkLocale } from "@/lib/i18n";
import { useRealtimeTopic } from "@/lib/polling";
import { callV1, V1Error } from "@/lib/v1";
import { errorText } from "@/lib/use-action";

export interface PendingDesktopGrant {
  grant_request_id: string;
  bundle_id: string;
  scope: string;
  owner_key: string;
  expires_at: number;
}

export interface PendingDesktopConfirmation {
  confirmation_id: string;
  binding_hash: string;
  effect: string;
  bundle_id: string;
  ref: string | null;
  role: string | null;
  is_secure: boolean;
  requires_foreground: boolean;
  model_stated_purpose: string | null;
  bound_arguments: Record<string, unknown>;
  owner_key: string;
  expires_at: number;
}

export interface DesktopPendingListResponse {
  grants: PendingDesktopGrant[];
  confirmations: PendingDesktopConfirmation[];
}

function scopeLabel(scope: string, tx: (zh: string, en: string) => string): string {
  if (scope === "control") return tx("控制 (当前轮次)", "Control (turn)");
  if (scope === "read") return tx("只读 (当前会话)", "Read-only (session)");
  return scope;
}

/**
 * Compact top banner in the Work view surfacing pending Mode C desktop app grants
 * and action confirmations so operators can approve/reject inline without leaving chat.
 * Renders nothing when Mode C is disabled or there are zero pending items.
 */
export function DesktopApprovalBanner({ pollIntervalMs = 4000 }: { pollIntervalMs?: number }) {
  const { tx } = useWorkLocale();
  const [grants, setGrants] = useState<PendingDesktopGrant[]>([]);
  const [confirmations, setConfirmations] = useState<PendingDesktopConfirmation[]>([]);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState("");

  const fetchPending = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    try {
      const res = await callV1<DesktopPendingListResponse>(
        "/api/v1/browser/desktop_pending_list",
        {},
        signal ? { signal } : undefined,
      );
      if (signal?.aborted) return true;
      if ("status" in res) {
        return true;
      }
      if (!Array.isArray(res.grants) && !Array.isArray(res.confirmations)) {
        setGrants([]);
        setConfirmations([]);
        return true;
      }
      setGrants(Array.isArray(res.grants) ? res.grants : []);
      setConfirmations(Array.isArray(res.confirmations) ? res.confirmations : []);
      return false;
    } catch (err) {
      if (signal?.aborted) return true;
      if (err instanceof V1Error && (err.status === 403 || err.status === 404)) {
        setGrants([]);
        setConfirmations([]);
        return true;
      }
      return false;
    }
  }, []);

  useRealtimeTopic(["desktop_approval.changed"], (signal) => fetchPending(signal), {
    fallbackPollMs: pollIntervalMs,
    deps: [fetchPending],
  });

  const decideGrant = async (item: PendingDesktopGrant, decision: "approve" | "reject") => {
    setBusyId(item.grant_request_id);
    setError("");
    try {
      await callV1("/api/v1/browser/desktop_grant_decide", {
        grant_request_id: item.grant_request_id,
        decision,
      });
      setGrants((prev) => prev.filter((g) => g.grant_request_id !== item.grant_request_id));
      await fetchPending();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const decideConfirmation = async (item: PendingDesktopConfirmation, decision: "approve" | "reject") => {
    setBusyId(item.confirmation_id);
    setError("");
    try {
      await callV1("/api/v1/browser/desktop_confirm", {
        confirmation_id: item.confirmation_id,
        decision,
        expected_binding_hash: item.binding_hash,
      });
      setConfirmations((prev) => prev.filter((c) => c.confirmation_id !== item.confirmation_id));
      await fetchPending();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId(null);
    }
  };

  const totalPending = grants.length + confirmations.length;
  if (totalPending === 0) return null;

  return (
    <section
      role="region"
      aria-label={tx("桌面控制待审批", "Pending Desktop Approvals")}
      className="shrink-0 border-b border-warning/40 bg-warning/10 px-4 py-2.5 text-sm text-foreground"
    >
      <div className="flex flex-wrap items-center gap-2 pb-1.5">
        <Monitor className="h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
        <span className="font-medium">
          {tx(`桌面控制待审批 (${totalPending})`, `Pending Desktop Approvals (${totalPending})`)}
        </span>
      </div>
      {error && (
        <div
          role="alert"
          className="mb-1.5 flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/10 px-2.5 py-1.5 text-xs text-destructive"
        >
          <span className="min-w-0 break-words">{error}</span>
          <button
            type="button"
            aria-label={tx("关闭提示", "Dismiss")}
            onClick={() => setError("")}
            className="shrink-0 rounded p-0.5 text-current opacity-80 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}
      <div className="space-y-1.5">
        {grants.map((item) => (
          <div
            key={item.grant_request_id}
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/80 bg-background/85 px-3 py-1.5"
          >
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <Badge variant="outline">{tx("应用授权", "App Grant")}</Badge>
              <span className="truncate font-mono text-xs">{item.bundle_id}</span>
              <Badge variant="outline">{scopeLabel(item.scope, tx)}</Badge>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <Button
                type="button"
                size="sm"
                className="h-7 px-2.5 text-xs"
                disabled={busyId !== null}
                onClick={() => void decideGrant(item, "approve")}
              >
                {tx("批准", "Approve")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-7 px-2.5 text-xs"
                disabled={busyId !== null}
                onClick={() => void decideGrant(item, "reject")}
              >
                {tx("拒绝", "Reject")}
              </Button>
            </div>
          </div>
        ))}
        {confirmations.map((item) => (
          <div
            key={item.confirmation_id}
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/80 bg-background/85 px-3 py-1.5"
          >
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-warning" aria-hidden="true" />
              <Badge variant="outline">{tx("操作确认", "Action Confirm")}</Badge>
              <span className="truncate font-mono text-xs">{item.bundle_id}</span>
              <Badge variant="outline">{item.effect}</Badge>
              {item.role && <span className="font-mono text-xs text-muted-foreground">{item.role}</span>}
              {item.ref && <span className="font-mono text-xs text-muted-foreground">[{item.ref}]</span>}
              {item.is_secure && <Badge variant="destructive">{tx("敏感输入", "Sensitive input")}</Badge>}
              {item.requires_foreground && <Badge variant="outline">{tx("需切前台", "Foreground required")}</Badge>}
              {item.model_stated_purpose && (
                <span className="truncate text-xs text-muted-foreground">{item.model_stated_purpose}</span>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <Button
                type="button"
                size="sm"
                className="h-7 px-2.5 text-xs"
                disabled={busyId !== null}
                onClick={() => void decideConfirmation(item, "approve")}
              >
                {tx("批准", "Approve")}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-7 px-2.5 text-xs"
                disabled={busyId !== null}
                onClick={() => void decideConfirmation(item, "reject")}
              >
                {tx("拒绝", "Reject")}
              </Button>
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}
