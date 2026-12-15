import { Badge } from "@/components/ui/badge";
import { useLocale } from "@/lib/i18n";

/** Shown only while a project is exempt from process confinement. The reason is the accessible title. */
export function SandboxExemptBadge({
  project, className,
}: {
  project: { sandbox_exemption?: string | null; sandbox_exemption_reason?: string | null };
  className?: string;
}) {
  const { tx } = useLocale();
  if (project.sandbox_exemption !== "exempt") return null;
  return (
    <Badge variant="warning" title={project.sandbox_exemption_reason ?? undefined} className={className}>
      {tx("沙箱豁免", "Sandbox exempt")}
    </Badge>
  );
}
