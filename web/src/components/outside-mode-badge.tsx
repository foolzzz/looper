import { Badge } from "@/components/ui/badge";
import type { RunModeSelection } from "@/lib/api";

const SOURCE_LABEL: Record<RunModeSelection["source"], string> = {
  planner: "Planner",
  role: "Role",
  operator: "Operator",
  user: "User",
};

export function OutsideModeBadge({ selection }: { selection?: RunModeSelection | null }) {
  if (!selection?.outside_mode) return null;
  return <Badge variant="warning">Outside the mode · {SOURCE_LABEL[selection.source]}</Badge>;
}
