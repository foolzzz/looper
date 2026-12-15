import { CalendarClock } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { TaskInfo } from "@/lib/api";
import { useLocale } from "@/lib/i18n";

/** "Scheduled" on a task a schedule created: a link to that schedule's row on its project's Schedules tab. Clicking
 * it does not also open the row it sits in. */
export function ScheduledBadge({ task }: { task: Pick<TaskInfo, "project_id" | "schedule_id" | "schedule_name"> }) {
  const { tx, isZh } = useLocale();
  if (!task.schedule_id) return null;
  const name = task.schedule_name || task.schedule_id;
  return (
    <a
      href={`#projects/${task.project_id}/schedules/${task.schedule_id}`}
      onClick={(e) => e.stopPropagation()}
      title={isZh ? `由定时任务「${name}」创建` : `Created by the schedule “${name}”`}
      aria-label={isZh ? `由定时任务 ${name} 触发` : `Scheduled by ${name}`}
      className="inline-flex shrink-0 rounded-md focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
    >
      <Badge variant="outline" className="gap-1 hover:text-foreground">
        <CalendarClock className="h-3 w-3" aria-hidden="true" />
        {tx("定时触发", "Scheduled")}
      </Badge>
    </a>
  );
}
