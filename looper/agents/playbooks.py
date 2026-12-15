"""Structured SOUL + On-Demand Playbooks & Safe Role Templates for Digital Employees.

Instead of stuffing monolithic 8k+ prompts into every turn, a Digital Employee
keeps a concise identity ``SOUL`` and injects only turn-relevant Playbook SOPs
selected deterministically under a strict character budget.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

DEFAULT_MAX_PLAYBOOKS = 3
DEFAULT_MAX_PLAYBOOK_CHARS = 4000
DEFAULT_MAX_SOUL_CHARS = 1500
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}")
_TRUNCATED_SUFFIX = "\n…[truncated]"


@dataclass(frozen=True)
class Playbook:
    """One on-demand SOP attached to a Digital Employee."""

    playbook_id: str
    manager_id: str
    slug: str
    title: str
    trigger_keywords: tuple[str, ...] = ()
    sop_markdown: str = ""
    required_tools: tuple[str, ...] = ()
    stakes_level: str = "medium"
    enabled: bool = True
    version: int = 1
    updated_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> Playbook:
        keywords = raw.get("trigger_keywords")
        if keywords is None:
            keywords = raw.get("trigger_keywords_json") or ()
        tools = raw.get("required_tools")
        if tools is None:
            tools = raw.get("required_tools_json") or ()
        return cls(
            playbook_id=str(raw.get("playbook_id") or ""),
            manager_id=str(raw.get("manager_id") or ""),
            slug=str(raw.get("slug") or ""),
            title=str(raw.get("title") or ""),
            trigger_keywords=tuple(str(k).strip() for k in keywords if str(k).strip()),
            sop_markdown=str(raw.get("sop_markdown") or ""),
            required_tools=tuple(str(t).strip() for t in tools if str(t).strip()),
            stakes_level=str(raw.get("stakes_level") or "medium"),
            enabled=bool(raw.get("enabled", True)),
            version=int(raw.get("version", 1)),
            updated_at=str(raw["updated_at"]) if raw.get("updated_at") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": self.playbook_id,
            "manager_id": self.manager_id,
            "slug": self.slug,
            "title": self.title,
            "trigger_keywords": list(self.trigger_keywords),
            "sop_markdown": self.sop_markdown,
            "required_tools": list(self.required_tools),
            "stakes_level": self.stakes_level,
            "enabled": self.enabled,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MatchedPlaybook:
    """A Playbook selected for a turn, with its match score and bounded markdown."""

    playbook: Playbook
    score: int
    matched_keywords: tuple[str, ...]
    rendered_markdown: str
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook": self.playbook.to_dict(),
            "score": self.score,
            "matched_keywords": list(self.matched_keywords),
            "rendered_markdown": self.rendered_markdown,
            "truncated": self.truncated,
        }


def normalize_slug(slug: str) -> str:
    cleaned = slug.strip().lower()
    if not _SLUG_RE.match(cleaned):
        raise ValueError(
            "playbook slug must be 1-64 lowercase ASCII letters, digits, '-' or '_' starting with alphanumeric"
        )
    return cleaned


def _coerce_playbook(item: Playbook | Mapping[str, Any]) -> Playbook:
    if isinstance(item, Playbook):
        return item
    return Playbook.from_mapping(item)


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _keyword_matches(query_lower: str, query_tokens: set[str], keyword: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    # Multi-word phrases, CJK keywords, or punctuated terms use substring check.
    if re.search(r"[\u4e00-\u9fff\s:/._-]", kw):
        return kw in query_lower
    # Single ASCII word matches whole word or token to avoid noisy accidental substring hits.
    if kw in query_tokens:
        return True
    return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", query_lower) is not None


def _render_single_playbook(pb: Playbook, max_chars: int) -> tuple[str, bool]:
    header_parts = [f"### Playbook: {pb.title} (`{pb.slug}`, stakes={pb.stakes_level})"]
    if pb.required_tools:
        header_parts.append(f"Tools: {', '.join(pb.required_tools)}")
    header = "\n".join(header_parts)
    body = pb.sop_markdown.strip()
    full = f"{header}\n{body}" if body else header
    if len(full) <= max_chars:
        return full, False
    if max_chars <= len(_TRUNCATED_SUFFIX):
        return full[:max_chars], True
    cutoff = max_chars - len(_TRUNCATED_SUFFIX)
    return full[:cutoff].rstrip() + _TRUNCATED_SUFFIX, True


def select_relevant_playbooks(
    playbooks: Sequence[Playbook | Mapping[str, Any]],
    query_text: str,
    *,
    max_playbooks: int = DEFAULT_MAX_PLAYBOOKS,
    max_chars: int = DEFAULT_MAX_PLAYBOOK_CHARS,
) -> list[MatchedPlaybook]:
    """Deterministically select turn-relevant enabled Playbooks under a strict char cap.

    - Disabled playbooks are never selected.
    - Empty queries return ``[]`` so irrelevant SOPs are never injected.
    - Exact trigger keyword matches carry primary weight; title/slug token overlap
      carries secondary weight.
    - Total rendered characters across returned playbooks never exceed ``max_chars``.
    """
    if max_playbooks <= 0 or max_chars <= 0:
        return []
    query_lower = (query_text or "").strip().lower()
    if not query_lower:
        return []
    query_tokens = _tokenize(query_lower)

    scored: list[tuple[int, Playbook, tuple[str, ...]]] = []
    for raw in playbooks:
        pb = _coerce_playbook(raw)
        if not pb.enabled:
            continue
        matched_kws: list[str] = []
        score = 0
        for kw in pb.trigger_keywords:
            if _keyword_matches(query_lower, query_tokens, kw):
                matched_kws.append(kw)
                score += 10 + min(len(kw), 12)
        title_tokens = _tokenize(f"{pb.title} {pb.slug.replace('-', ' ').replace('_', ' ')}")
        overlap = title_tokens & query_tokens
        if overlap:
            score += 3 * len(overlap)
        if score > 0:
            scored.append((score, pb, tuple(matched_kws)))

    scored.sort(key=lambda item: (-item[0], item[1].slug, item[1].playbook_id))

    selected: list[MatchedPlaybook] = []
    used_chars = 0
    separator_len = 2  # "\n\n" between playbooks

    for score, pb, matched_kws in scored:
        if len(selected) >= max_playbooks:
            break
        overhead = separator_len if selected else 0
        remaining = max_chars - used_chars - overhead
        if remaining <= 0:
            break
        rendered, truncated = _render_single_playbook(pb, remaining)
        if selected and truncated and remaining < 80:
            # Avoid appending a tiny clipped stub after already-selected playbooks.
            continue
        selected.append(
            MatchedPlaybook(
                playbook=pb,
                score=score,
                matched_keywords=matched_kws,
                rendered_markdown=rendered,
                truncated=truncated,
            )
        )
        used_chars += overhead + len(rendered)

    return selected


def render_playbook_injection(
    selected: Sequence[MatchedPlaybook],
    *,
    max_chars: int = DEFAULT_MAX_PLAYBOOK_CHARS,
) -> str:
    """Format selected playbooks as a bounded markdown section."""
    if not selected or max_chars <= 0:
        return ""
    body = "\n\n".join(item.rendered_markdown for item in selected)
    heading = "## Active Playbooks\n"
    combined = heading + body
    if len(combined) <= max_chars:
        return combined
    if max_chars <= len(_TRUNCATED_SUFFIX):
        return combined[:max_chars]
    return combined[: max_chars - len(_TRUNCATED_SUFFIX)].rstrip() + _TRUNCATED_SUFFIX


def build_soul_prompt(
    soul_text: str,
    *,
    selected_playbooks: Sequence[MatchedPlaybook] = (),
    max_soul_chars: int = DEFAULT_MAX_SOUL_CHARS,
    max_playbook_chars: int = DEFAULT_MAX_PLAYBOOK_CHARS,
) -> str:
    """Compose a concise identity SOUL with only the turn's matched Playbooks."""
    soul = (soul_text or "").strip()
    if len(soul) > max_soul_chars:
        if max_soul_chars <= len(_TRUNCATED_SUFFIX):
            soul = soul[:max_soul_chars]
        else:
            soul = soul[: max_soul_chars - len(_TRUNCATED_SUFFIX)].rstrip() + _TRUNCATED_SUFFIX
    playbook_block = render_playbook_injection(selected_playbooks, max_chars=max_playbook_chars)
    if soul and playbook_block:
        return f"{soul}\n\n{playbook_block}"
    return soul or playbook_block


# --- Safe Built-In Role Templates ---


@dataclass(frozen=True)
class RoleTemplatePlaybook:
    slug: str
    title: str
    trigger_keywords: tuple[str, ...]
    sop_markdown: str
    required_tools: tuple[str, ...] = ()
    stakes_level: str = "medium"

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "title": self.title,
            "trigger_keywords": list(self.trigger_keywords),
            "sop_markdown": self.sop_markdown,
            "required_tools": list(self.required_tools),
            "stakes_level": self.stakes_level,
        }


@dataclass(frozen=True)
class RoleTemplateTrustPolicy:
    action_class: str
    stakes_level: str
    autonomy_level: str
    auto_demote_threshold: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_class": self.action_class,
            "stakes_level": self.stakes_level,
            "autonomy_level": self.autonomy_level,
            "auto_demote_threshold": self.auto_demote_threshold,
        }


@dataclass(frozen=True)
class RoleTemplate:
    """Safe, pre-packaged Digital Employee template (SOUL + Playbooks + Trust Matrix)."""

    template_id: str
    name: str
    summary: str
    posture: str
    soul_markdown: str
    read_only: bool = False
    playbooks: tuple[RoleTemplatePlaybook, ...] = field(default_factory=tuple)
    trust_policies: tuple[RoleTemplateTrustPolicy, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "name": self.name,
            "summary": self.summary,
            "posture": self.posture,
            "soul_markdown": self.soul_markdown,
            "read_only": self.read_only,
            "playbooks": [p.to_dict() for p in self.playbooks],
            "trust_policies": [t.to_dict() for t in self.trust_policies],
        }


ROLE_TEMPLATES: Mapping[str, RoleTemplate] = MappingProxyType(
    {
        "read_only_investigator": RoleTemplate(
            template_id="read_only_investigator",
            name="Read-Only Investigator",
            summary=(
                "Strictly read-only diagnostic and log-triage posture. Investigates incidents, "
                "summarizes evidence, and proposes remediation with zero mutating actions unless "
                "explicitly approved through an L1 Gate."
            ),
            posture="read_only_diagnostic",
            read_only=True,
            soul_markdown=(
                "You are a Read-Only Investigator.\n"
                "- Mission: collect logs, metrics, traces, and code evidence to diagnose issues quickly.\n"
                "- Hard boundary: NEVER mutate repositories, production configs, tickets, or external state "
                "without an explicit L1 operator Gate approval.\n"
                "- Output format: observed facts, verified root-cause hypotheses, impact scope, and proposed "
                "next steps for human review."
            ),
            playbooks=(
                RoleTemplatePlaybook(
                    slug="incident-log-triage",
                    title="Incident Log & Error Triage",
                    trigger_keywords=("alert", "error", "exception", "5xx", "latency", "timeout", "incident", "告警", "报错"),
                    sop_markdown=(
                        "1. Gather error rate, latency percentiles, and representative log lines.\n"
                        "2. Correlate timestamps with recent deploys or configuration changes.\n"
                        "3. Separate confirmed facts from unverified hypotheses.\n"
                        "4. Propose rollback or mitigation options for L1 Gate confirmation; do not apply changes."
                    ),
                    required_tools=("read_logs", "query_metrics", "read_code"),
                    stakes_level="low",
                ),
                RoleTemplatePlaybook(
                    slug="config-drift-audit",
                    title="Read-Only Config & Dependency Audit",
                    trigger_keywords=("drift", "config", "audit", "diff", "dependency", "配置", "巡检"),
                    sop_markdown=(
                        "1. Inspect live read-only configuration snapshots and recent diffs.\n"
                        "2. Flag unexpected changes or missing safety bounds with exact references.\n"
                        "3. Hand off any recommended edit to an L1 confirmation Gate."
                    ),
                    required_tools=("read_config", "read_code"),
                    stakes_level="low",
                ),
            ),
            trust_policies=(
                RoleTemplateTrustPolicy(
                    action_class="diagnostic_read",
                    stakes_level="low",
                    autonomy_level="L2_act_notify",
                    auto_demote_threshold=2,
                ),
                RoleTemplateTrustPolicy(
                    action_class="remediation_write",
                    stakes_level="high",
                    autonomy_level="L1_confirm",
                    auto_demote_threshold=1,
                ),
                RoleTemplateTrustPolicy(
                    action_class="config_or_state_mutation",
                    stakes_level="critical",
                    autonomy_level="L1_confirm",
                    auto_demote_threshold=1,
                ),
            ),
        ),
        "pr_review_guardian": RoleTemplate(
            template_id="pr_review_guardian",
            name="PR Review Guardian",
            summary=(
                "Monitors pull requests, filters automated bot noise via allowlists, guards mutating "
                "actions with head-SHA fingerprint verification, pauses on human takeover, and trips a "
                "3-strike circuit breaker on repeated remediation failures."
            ),
            posture="guarded_pr_guardian",
            read_only=False,
            soul_markdown=(
                "You are a PR Review Guardian.\n"
                "- Mission: watch assigned pull requests, triage failing checks and verified review comments, "
                "and keep feedback concise and evidence-backed.\n"
                "- Hard boundaries: pause immediately on human takeover; never apply a fix if the remote "
                "head SHA fingerprint drifted since approval; escalate to an operator Gate after 3 failed attempts."
            ),
            playbooks=(
                RoleTemplatePlaybook(
                    slug="pr-ci-failure-triage",
                    title="PR CI Failure Triage",
                    trigger_keywords=("ci", "check", "test", "lint", "build", "failing", "单测", "流水线"),
                    sop_markdown=(
                        "1. Verify the PR head SHA matches the tracked EntityWatch fingerprint.\n"
                        "2. Inspect the failing check log and isolate the smallest reproducible test.\n"
                        "3. Classify whether the failure is a regression or external flake.\n"
                        "4. Require L1 Gate approval before pushing any code modification."
                    ),
                    required_tools=("read_pr", "read_ci_logs", "run_tests"),
                    stakes_level="medium",
                ),
                RoleTemplatePlaybook(
                    slug="pr-review-comment-response",
                    title="PR Review Comment Evaluation",
                    trigger_keywords=("review", "comment", "nit", "suggestion", "reviewer", "评审", "评论"),
                    sop_markdown=(
                        "1. Filter automated comments through the watch's bot allowlist.\n"
                        "2. Verify every claim against actual code paths and test behavior.\n"
                        "3. Draft a concise reply with evidence; pause immediately if a human takes over."
                    ),
                    required_tools=("read_pr", "read_code"),
                    stakes_level="medium",
                ),
            ),
            trust_policies=(
                RoleTemplateTrustPolicy(
                    action_class="pr_triage_summary",
                    stakes_level="low",
                    autonomy_level="L2_act_notify",
                    auto_demote_threshold=2,
                ),
                RoleTemplateTrustPolicy(
                    action_class="pr_comment_reply",
                    stakes_level="medium",
                    autonomy_level="L1_confirm",
                    auto_demote_threshold=2,
                ),
                RoleTemplateTrustPolicy(
                    action_class="code_fix_push",
                    stakes_level="high",
                    autonomy_level="L1_confirm",
                    auto_demote_threshold=1,
                ),
                RoleTemplateTrustPolicy(
                    action_class="pr_merge",
                    stakes_level="critical",
                    autonomy_level="L1_confirm",
                    auto_demote_threshold=1,
                ),
            ),
        ),
    }
)


def list_role_templates() -> list[dict[str, Any]]:
    return [ROLE_TEMPLATES[key].to_dict() for key in sorted(ROLE_TEMPLATES)]


def get_role_template(template_id: str) -> RoleTemplate:
    template = ROLE_TEMPLATES.get(template_id)
    if template is None:
        raise KeyError(f"unknown role template: {template_id!r}")
    return template
