import { Badge } from "@/components/ui/badge";

/** Shown only while a project is exempt from process confinement. The reason is the accessible title. */
export function SandboxExemptBadge({
  project, className,
}: {
  project: { sandbox_exemption?: string | null; sandbox_exemption_reason?: string | null };
  className?: string;
}) {
  if (project.sandbox_exemption !== "exempt") return null;
  return (
    <Badge variant="warning" title={project.sandbox_exemption_reason ?? undefined} className={className}>
      Sandbox exempt
    </Badge>
  );
}
