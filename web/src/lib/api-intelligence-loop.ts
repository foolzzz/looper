import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

function unwrap<T>(res: T | V1PendingConfirmation): T {
  if (res && typeof res === "object" && "pending" in res) {
    throw new V1Error(409, "conflict", "Unexpected confirmation requirement.");
  }
  return res as T;
}

export interface FirstPassRate {
  insufficient?: boolean;
  n: number;
  k?: number;
  value?: number;
  wilson?: [number, number];
}

export interface AttemptsPerAccepted {
  n: number;
  mean: number | null;
  buckets?: Record<string, number>;
}

export interface CostBasisSummary {
  mean_usd: number | null;
  n_known: number;
  unknown: number;
  cost_status: string;
}

export interface UnpricedOffender {
  cause: string;
  provider_id: string;
  model: string;
  count: number;
  total_tokens: number;
  target_hash: string;
}

export interface EvalCandidate {
  source_kind: string;
  task_id: string | null;
  circuit_break_id: string | null;
  project_id: string | null;
  status: string;
  title: string;
  max_attempt: number;
  failed_attempts: number;
  failure_kinds: string[];
  updated_at: string | null;
}

export interface IntelligenceLoopMetrics {
  days: number;
  filters: { project_id: string | null; bot_id: string | null };
  window: {
    start: string;
    end: string;
    days: number;
    comparison_start: string;
    comparison_end: string;
  };
  task_quality: {
    first_pass_rate: FirstPassRate;
    mean_attempts_per_accepted: AttemptsPerAccepted;
    cost_per_completed_task: {
      provider_priced: CostBasisSummary;
      equivalent: CostBasisSummary;
    };
    unpriced_runs: {
      total: number;
      rate: number;
      by_cause: Record<string, number>;
      top_offenders: UnpricedOffender[];
    };
  };
  bot_memory: {
    hit_rate: {
      eligible_turns: number;
      injected_turns: number;
      ratio: number;
      by_tier: Record<string, number>;
      avg_injected_chars: number;
      budget_utilization_ratio: number;
    };
    guardrails: {
      total_events: number;
      by_guardrail: Record<string, number>;
      false_positive_overrides: number;
      false_positive_rate: number;
    };
    tidy_up: {
      runs_total: number;
      runs_applied: number;
      runs_skipped: number;
      actions_total: Record<string, number>;
      batches_applied: number;
      batches_undone: number;
      undo_rate: number;
    };
  };
  smart_routing_health: {
    routed_turns: number;
    fast_share: number;
    active_open_circuits: number;
    circuit_breaks_in_window: number;
    estimated_savings_usd: number | null;
  };
  eval_flywheel: {
    captured_cases_total: number;
    exported_repo_cases_total: number;
    last_smoke_pass_rate: number | null;
    pending_circuit_break_leads: number;
    candidates: EvalCandidate[];
  };
}

export interface UnpricedCauseDetail {
  cause: string;
  count: number;
  total_tokens: number;
  remediation: string;
  target_hash: string;
  top_groups: Array<{
    key: string;
    model_or_error: string;
    suggested_model: string | null;
    count: number;
    total_tokens: number;
  }>;
  recent_records: Array<{
    record_id: number;
    task_id: string | null;
    agent_id: string;
    agent_kind: string;
    status: string;
    provider_id: string | null;
    model: string;
    suggested_model: string | null;
    cause: string;
    tokens: number;
    error_summary: string;
    created_at: string | null;
  }>;
}

export interface UnpricedRunsDiagnosis {
  days: number;
  window: { start: string; end: string };
  total_ended_runs: number;
  unpriced_total: number;
  unpriced_rate: number;
  by_cause: Record<string, number>;
  top_offenders: UnpricedOffender[];
  causes: UnpricedCauseDetail[];
}

export interface ExportTaskCaseResult {
  case: {
    case_id: string;
    title: string;
    source_kind: string;
    source_ref: string;
  };
  export: {
    export_id: string;
    case_id: string;
    export_path: string;
    redaction_sha256: string;
    ci_gate_status: string;
  };
}

export async function fetchIntelligenceLoopMetrics(params: {
  days?: number;
  project_id?: string;
  bot_id?: string;
} = {}): Promise<IntelligenceLoopMetrics> {
  return unwrap(await callV1<IntelligenceLoopMetrics>("/api/v1/metrics/intelligence_loop", params));
}

export async function diagnoseUnpricedRuns(params: {
  days?: number;
  project_id?: string;
  limit?: number;
} = {}): Promise<UnpricedRunsDiagnosis> {
  return unwrap(await callV1<UnpricedRunsDiagnosis>("/api/v1/metrics/unpriced_runs_diagnose", params));
}

export async function exportTaskEvalCase(params: {
  task_id?: string;
  circuit_break_id?: string;
  target_mode?: "local_only" | "repo_evals";
  title?: string;
}): Promise<ExportTaskCaseResult> {
  return unwrap(await callV1<ExportTaskCaseResult>("/api/v1/eval_flywheel/export_task_case", params));
}
