import type { ScheduleInfo } from "@/lib/api";
import { resolveLocale, type Locale } from "@/lib/i18n";

/** A number of seconds as hours, minutes or seconds, whichever is whole. */
export function seconds(value: number, locale: Locale = resolveLocale()): string {
  const isZh = locale === "zh";
  if (value % 3600 === 0) return isZh ? `${value / 3600} 小时` : `${value / 3600} h`;
  if (value % 60 === 0) return isZh ? `${value / 60} 分钟` : `${value / 60} min`;
  return isZh ? `${value} 秒` : `${value} s`;
}

/** A schedule's run timeout in words; a schedule that follows the default says what that is now. */
export function runTimeoutText(
  schedule: Pick<ScheduleInfo, "run_timeout_seconds" | "run_timeout_effective_seconds">,
  locale: Locale = resolveLocale(),
) {
  const isZh = locale === "zh";
  if (schedule.run_timeout_seconds === "default") {
    const effective = schedule.run_timeout_effective_seconds;
    if (isZh) {
      return `默认（${effective == null ? "无限制" : seconds(effective, locale)}）`;
    }
    return `The default (${effective == null ? "no limit" : seconds(effective, locale)})`;
  }
  if (schedule.run_timeout_seconds == null) return isZh ? "无" : "None";
  return seconds(schedule.run_timeout_seconds, locale);
}
