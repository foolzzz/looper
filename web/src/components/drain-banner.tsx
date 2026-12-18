import { useState } from "react";
import { PauseCircle } from "lucide-react";
import { fetchStatus, type SystemStatus } from "@/lib/api";
import { useRealtimeTopic } from "@/lib/polling";

/** Keep the last observed state visible while the server is restarting. */
export function DrainBanner() {
  const [drain, setDrain] = useState<SystemStatus["drain"]>();

  useRealtimeTopic(["system.changed"], async (signal) => {
    const status = await fetchStatus(signal);
    if (!signal.aborted) setDrain(status.drain);
  }, { fallbackPollMs: 3000 });

  if (drain?.phase !== "draining" && drain?.phase !== "drained") return null;
  const activeRuns = drain.waiting?.runs?.length ?? 0;
  const activeTurns = (drain.waiting?.manager_turns?.length ?? 0) + (drain.waiting?.planner_turns?.length ?? 0);
  const parts: string[] = [];
  if (activeRuns > 0) parts.push(`${activeRuns} active ${activeRuns === 1 ? "run" : "runs"}`);
  if (activeTurns > 0) parts.push(`${activeTurns} active ${activeTurns === 1 ? "turn" : "turns"}`);
  const message = drain.phase === "draining" && parts.length > 0
    ? `Upgrading: finishing ${parts.join(" and ")} before restart — new turns and runs start after the restart`
    : "Upgrading: new turns and runs start after the restart";
  return (
    <div role="status" className="flex shrink-0 items-start gap-2 border-b border-warning/50 bg-warning/10 px-4 py-2 text-sm text-foreground">
      <PauseCircle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}
