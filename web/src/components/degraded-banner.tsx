import { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";
import { startPolling } from "@/lib/polling";

/** Mirrors the HINT the server's degraded state and the CLIs print. */
const HINT = "the database is not reachable — is its container or server running?";

interface DegradedHealth {
  state: "degraded";
  reason: string;
  since: string;
  attempts: number;
  last_error_class: string | null;
}

function isDegraded(body: unknown): body is DegradedHealth {
  return typeof body === "object" && body !== null
    && (body as { state?: unknown }).state === "degraded"
    && (body as { reason?: unknown }).reason === "database_unreachable";
}

/** A start whose database is unreachable: the page still loads, and this banner explains the outage.
 * The liveness route answers while degraded without a working API, so it is polled with raw fetch. */
export function DegradedBanner() {
  const [degraded, setDegraded] = useState<DegradedHealth>();

  useEffect(() => startPolling(async (signal) => {
    try {
      const response = await fetch("/api/v1/system/health", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: "{}",
        signal,
      });
      if (!response.ok) {
        if (!signal.aborted) setDegraded(undefined);
        return;
      }
      const body: unknown = await response.json();
      if (!signal.aborted) setDegraded(isDegraded(body) ? body : undefined);
    } catch {
      // A server that does not answer at all keeps the last observed state, like the drain banner does.
    }
  }, 5000), []);

  if (!degraded) return null;
  return (
    <div role="status" className="flex shrink-0 items-start gap-2 border-b border-destructive/50 bg-destructive/10 px-4 py-2 text-sm text-foreground">
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" aria-hidden="true" />
      <span>
        Looper is degraded: {HINT} It retries automatically and will finish starting when the database answers
        ({degraded.attempts} connection attempt{degraded.attempts === 1 ? "" : "s"} so far).
      </span>
    </div>
  );
}
