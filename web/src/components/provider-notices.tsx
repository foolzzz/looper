import type { ProviderNotice } from "@/lib/api";

/** "90 minutes" → "1 hour 30 minutes" style text for a window of minutes. */
export function windowText(minutes: number): string {
  const unit = (n: number, name: string) => `${n} ${name}${n === 1 ? "" : "s"}`;
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  const rest = minutes % 60;
  const parts = [days && unit(days, "day"), hours && unit(hours, "hour"), rest && unit(rest, "minute")].filter(Boolean);
  return parts.join(" ") || unit(0, "minute");
}

/** What a save of the processor's Agent Profile adds when a subscription's next run goes to another provider: a fact
 * (an informational status), not a warning. Nothing is rendered without notices. */
export function ProviderNotices({ notices, omitted = 0 }: { notices?: ProviderNotice[]; omitted?: number }) {
  if (!notices?.length) return null;
  return (
    <div role="status" aria-label="Provider change" className="space-y-1 rounded-lg border border-border bg-muted/40 px-4 py-2.5 text-sm">
      {notices.map((n) => (
        <p key={n.schedule_id}>
          {n.schedule_name}: the next run sends the pending messages (up to {n.max_events}, from the last{" "}
          {windowText(n.max_age_minutes)}) to {n.provider}, billed by it.
        </p>
      ))}
      {omitted > 0 && <p>{omitted} more subscriptions are affected the same way.</p>}
    </div>
  );
}
