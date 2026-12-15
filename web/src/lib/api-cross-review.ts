import { callV1, V1Error, type V1PendingConfirmation } from "@/lib/v1";

export type ReviewSeverity = "blocking" | "advisory" | "nit";
export type ConsensusTier = "unanimous" | "majority" | "single";
export type ReviewVerdict = "approved" | "changes_requested" | "needs_human";

export interface CrossReviewPreset {
  id: string;
  name: string;
  reviewer_profile_ids: string[];
  arbiter_profile_id: string | null;
  min_blocking_consensus: number;
  require_head_sha_match: boolean;
}

export interface SaveCrossReviewPresetInput {
  id?: string;
  name: string;
  reviewer_profile_ids: string[];
  arbiter_profile_id?: string | null;
  min_blocking_consensus?: number;
  require_head_sha_match?: boolean;
}

export interface ReviewFindingInput {
  reviewer_profile_id: string;
  path: string;
  line_start: number;
  line_end?: number;
  severity: ReviewSeverity;
  category: string;
  summary: string;
  suggestion?: string;
}

export interface SynthesizedReviewFinding {
  finding_id: string;
  path: string;
  line_start: number;
  line_end: number;
  severity: ReviewSeverity;
  category: string;
  summary: string;
  suggestion: string;
  consensus_count: number;
  total_reviewers: number;
  consensus_tier: ConsensusTier;
  supporting_profiles: string[];
  supporting_summaries: string[];
  merged_count: number;
  qualifies_blocking: boolean;
}

export interface CrossReviewSynthesis {
  verdict: ReviewVerdict;
  head_sha: string;
  fingerprint: string;
  reviewer_profile_ids: string[];
  arbiter_profile_id: string | null;
  min_blocking_consensus: number;
  findings: SynthesizedReviewFinding[];
  blocking_count: number;
  qualifying_blocking_count: number;
  disputed_blocking_count: number;
  advisory_count: number;
  nit_count: number;
  needs_arbiter: boolean;
  reason: string;
}

export interface EvaluateCrossReviewInput {
  head_sha: string;
  expected_head_sha?: string | null;
  preset_id?: string | null;
  reviewer_profile_ids?: string[];
  arbiter_profile_id?: string | null;
  min_blocking_consensus?: number;
  require_head_sha_match?: boolean;
  line_tolerance?: number;
  findings: ReviewFindingInput[];
}

function unwrap<T>(answer: T | V1PendingConfirmation): T {
  if (
    answer &&
    typeof answer === "object" &&
    "status" in answer &&
    answer.status === "needs_confirmation"
  ) {
    throw new V1Error(202, "needs_confirmation", "Cross-review operation requires confirmation.");
  }
  return answer as T;
}

export async function listCrossReviewPresets(signal?: AbortSignal): Promise<CrossReviewPreset[]> {
  const result = unwrap(
    await callV1<{ presets: CrossReviewPreset[] }>("/api/v1/cross_review/presets_list", {}, { signal }),
  );
  return result.presets;
}

export async function saveCrossReviewPreset(
  payload: SaveCrossReviewPresetInput,
  signal?: AbortSignal,
): Promise<CrossReviewPreset> {
  const result = unwrap(
    await callV1<{ preset: CrossReviewPreset }>("/api/v1/cross_review/presets_save", payload, { signal }),
  );
  return result.preset;
}

export async function deleteCrossReviewPreset(
  presetId: string,
  signal?: AbortSignal,
): Promise<{ preset_id: string; deleted: boolean }> {
  return unwrap(
    await callV1<{ preset_id: string; deleted: boolean }>(
      "/api/v1/cross_review/presets_delete",
      { preset_id: presetId },
      { signal },
    ),
  );
}

export async function evaluateCrossReviewFindings(
  payload: EvaluateCrossReviewInput,
  signal?: AbortSignal,
): Promise<CrossReviewSynthesis> {
  return unwrap(
    await callV1<CrossReviewSynthesis>("/api/v1/cross_review/evaluate_findings", payload, { signal }),
  );
}
