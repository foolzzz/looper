"""Deterministic Prompt Diet & On-Demand Playbook Decomposer.

Splits monolithic Manager ``system_prompt`` text into:

1. A concise always-on ``SOUL`` (bounded by ``max_soul_chars``, default 800) that
   preserves core identity and universal safety/boundary/style rules; and
2. Structured on-demand ``Playbooks`` (``diet-<slug>``) extracted from domain and
   workflow sections so detailed SOPs are injected only on matching turns.

All analysis is 100% deterministic Markdown parsing with zero LLM calls and zero
model/provider/runtime references (RFC 0001). Write operations default to
``dry_run=True`` and persist atomic rollback snapshots in ``system_settings``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import asyncpg

from ..db import (
    connection as db_connection,
    digital_employee_autonomy as db_autonomy,
    managers as db_managers,
    system_settings as db_system_settings,
)
from . import managers_api, playbooks as pb_mod

logger = logging.getLogger(__name__)

DEFAULT_MAX_SOUL_CHARS = 800
MIN_MAX_SOUL_CHARS = 120
MAX_MAX_SOUL_CHARS = 8000
MAX_SNAPSHOTS_PER_MANAGER = 5
SNAPSHOT_SETTING_PREFIX = "prompt_diet.snapshots."

_LARGE_DOMAIN_SECTION_CHARS = 240
_LARGE_DOMAIN_SECTION_CHARS_CJK = 120
_MAX_TRIGGER_KEYWORDS = 24
_PLAYBOOK_TITLE_MAX = 120
_PLAYBOOK_SOP_MAX = 20_000

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_H1_H2_RE = re.compile(r"^(#{1,2})\s+(.+?)\s*#*\s*$")
_H3_RE = re.compile(r"^(#{3})\s+(.+?)\s*#*\s*$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_BOLD_RE = re.compile(r"(?:\*\*|__)([^\n*_][^\n]{0,60}?)(?:\*\*|__)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]{2,48})`")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,31}|[\u4e00-\u9fff]{2,12}")
_SENTENCE_BREAK_RE = re.compile(r"(?:[。！？；]|[.!?;](?:\s|$))")

_CORE_HEADING_RE = re.compile(
    r"(?:边界|红线|安全|原则|风格|身份|角色|定位|核心|沟通|回复风格|输出格式|行为准则|禁区|限制|约束|硬规则"
    r"|boundary|boundaries|safety|guardrail|guardrails|red\s*line|hard\s*rule|rules?|principle|principles"
    r"|style|tone|identity|persona|soul|role|mission|constraint|constraints|communication|output\s*format|core)",
    re.IGNORECASE,
)

_WORKFLOW_HEADING_RE = re.compile(
    r"(?:流程|排查|排障|手册|指南|步骤|演练|巡检|评审|审查|工单|发布|部署|回滚|告警|监控|故障|迁移|测试|开发"
    r"|workflow|runbook|playbook|procedure|procedures|triage|checklist|pipeline|deploy|deployment|release"
    r"|incident|oncall|review|audit|migration|troubleshoot|troubleshooting|sop|guide|howto|how\s+to)",
    re.IGNORECASE,
)

_STRICT_SAFETY_HEADING_RE = re.compile(
    r"(?:边界|红线|安全|身份|角色|定位|原则|风格|禁区|硬规则"
    r"|boundary|boundaries|safety|guardrail|guardrails|red\s*line|identity|persona|soul|principle|principles|style|tone)",
    re.IGNORECASE,
)

_ASCII_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "when", "what", "where", "how",
    "into", "onto", "over", "under", "about", "after", "before", "your", "their", "our",
    "are", "was", "were", "have", "has", "had", "not", "but", "all", "any", "can", "will",
    "must", "should", "may", "use", "using", "used", "step", "steps", "section", "guide",
    "notes", "note", "general", "details", "detail", "misc", "other",
})

_POINTER_ZH = "详细领域流程与 SOP 已拆解至按需加载的 Playbooks，相关场景触发时自动注入。"
_POINTER_EN = (
    "Detailed domain workflows and SOPs live in on-demand Playbooks and are injected automatically when triggered."
)


@dataclass(frozen=True)
class _Section:
    level: int
    heading: str
    body: str
    is_core: bool

    @property
    def markdown(self) -> str:
        prefix = "#" * self.level
        if self.body:
            return f"{prefix} {self.heading}\n{self.body}"
        return f"{prefix} {self.heading}"


def snapshot_setting_key(manager_id: str) -> str:
    """Return the ``system_settings`` key holding rollback snapshots for ``manager_id``."""
    return f"{SNAPSHOT_SETTING_PREFIX}{manager_id}"


def _validate_max_soul_chars(max_soul_chars: int) -> int:
    if isinstance(max_soul_chars, bool) or not isinstance(max_soul_chars, int):
        raise ValueError("max_soul_chars must be an integer")
    if max_soul_chars < MIN_MAX_SOUL_CHARS or max_soul_chars > MAX_MAX_SOUL_CHARS:
        raise ValueError(
            f"max_soul_chars must be between {MIN_MAX_SOUL_CHARS} and {MAX_MAX_SOUL_CHARS}"
        )
    return max_soul_chars


def _validate_manager_id(manager_id: str) -> str:
    if not isinstance(manager_id, str) or not manager_id.strip():
        raise ValueError("manager_id must be a non-empty string")
    return manager_id.strip()


def _estimate_tokens(chars: int) -> int:
    if chars <= 0:
        return 0
    return max(0, round(chars / 2.5))


def _is_large_domain_section(sec: _Section) -> bool:
    md = sec.markdown
    threshold = _LARGE_DOMAIN_SECTION_CHARS_CJK if _CJK_RE.search(md) else _LARGE_DOMAIN_SECTION_CHARS
    return len(md) >= threshold


def _is_core_heading(heading: str) -> bool:
    cleaned = heading.strip()
    if not cleaned:
        return False
    if _WORKFLOW_HEADING_RE.search(cleaned) and not _STRICT_SAFETY_HEADING_RE.search(cleaned):
        return False
    return _CORE_HEADING_RE.search(cleaned) is not None


def _parse_markdown_sections(text: str, heading_re: re.Pattern[str]) -> tuple[str, list[tuple[int, str, str]]]:
    """Split Markdown into (intro, [(level, heading, body), ...]), ignoring headings inside fenced code blocks."""
    lines = text.split("\n")
    intro_lines: list[str] = []
    sections: list[tuple[int, str, list[str]]] = []
    in_fence_char: str | None = None
    in_fence_len = 0

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            ch = marker[0]
            if in_fence_char is None:
                in_fence_char = ch
                in_fence_len = len(marker)
            elif ch == in_fence_char and len(marker) >= in_fence_len:
                in_fence_char = None
                in_fence_len = 0

        if in_fence_char is None:
            heading_match = heading_re.match(line)
            if heading_match:
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                sections.append((level, title, []))
                continue

        if sections:
            sections[-1][2].append(line)
        else:
            intro_lines.append(line)

    intro = "\n".join(intro_lines).strip()
    parsed = [(level, heading, "\n".join(body_lines).strip()) for level, heading, body_lines in sections]
    return intro, parsed


def _diet_playbook_slug(heading: str, used_slugs: set[str], index: int) -> str:
    """Build a deterministic, collision-free ``diet-<slug>`` normalized to <= 64 chars."""
    normalized_heading = " ".join(heading.strip().split())
    ascii_stem = re.sub(r"[^a-z0-9]+", "-", normalized_heading.lower()).strip("-")
    has_non_ascii = any(ord(ch) > 127 for ch in normalized_heading)
    digest = hashlib.sha256(normalized_heading.encode("utf-8")).hexdigest()

    if not ascii_stem:
        base = f"diet-sec-{digest[:8]}"
    elif has_non_ascii:
        base = f"diet-{ascii_stem[:40].rstrip('-')}-{digest[:6]}"
    else:
        base = f"diet-{ascii_stem}"

    if len(base) > 64:
        stem = base[:57].rstrip("-_")
        base = f"{stem}-{digest[:6]}"

    candidate = pb_mod.normalize_slug(base)
    if candidate not in used_slugs:
        used_slugs.add(candidate)
        return candidate

    suffix_num = max(2, index + 1)
    while True:
        suffix = f"-{suffix_num}"
        stem = candidate[: 64 - len(suffix)].rstrip("-_")
        numbered = pb_mod.normalize_slug(f"{stem}{suffix}")
        if numbered not in used_slugs:
            used_slugs.add(numbered)
            return numbered
        suffix_num += 1


def _extract_trigger_keywords(heading: str, body: str, fallback_slug: str) -> list[str]:
    """Extract deduplicated trigger keywords from heading, bold terms, and inline code terms."""
    keywords: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = raw.strip().strip(".,:;!?()[]{}<>\"'，。：；！？（）【】《》")
        if not cleaned or len(cleaned) < 2 or len(cleaned) > 48:
            return
        folded = cleaned.casefold()
        if folded in _ASCII_STOPWORDS:
            return
        if folded not in seen and len(keywords) < _MAX_TRIGGER_KEYWORDS:
            seen.add(folded)
            keywords.append(cleaned)

    clean_heading = " ".join(heading.strip().split())
    if 2 <= len(clean_heading) <= 36:
        _add(clean_heading)
    for token in _WORD_TOKEN_RE.findall(clean_heading.lower()):
        _add(token)

    for match in _BOLD_RE.findall(body):
        term = " ".join(match.strip().split())
        if 2 <= len(term) <= 36:
            _add(term)

    for match in _INLINE_CODE_RE.findall(body):
        term = match.strip()
        if 2 <= len(term) <= 36 and " " not in term and "\t" not in term:
            if re.search(r"[a-zA-Z0-9\u4e00-\u9fff]", term):
                _add(term)

    if not keywords:
        if clean_heading:
            keywords.append(clean_heading[:48])
        else:
            keywords.append(fallback_slug)

    return keywords


def _strip_trailing_orphan_heading(text: str) -> str:
    lines = text.rstrip().split("\n")
    while lines and re.match(r"^\s*#{1,6}\s+", lines[-1]):
        lines.pop()
    return "\n".join(lines).rstrip()


def _truncate_cleanly(text: str, limit: int) -> str:
    """Truncate ``text`` cleanly at paragraph, bullet, or sentence boundaries within ``limit``."""
    cleaned = text.strip()
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned

    window = cleaned[:limit]

    # 1. Prefer cutting at a line boundary (keeps whole bullets / paragraphs intact).
    last_nl = window.rfind("\n")
    if last_nl >= int(limit * 0.5):
        candidate = _strip_trailing_orphan_heading(window[:last_nl])
        if candidate and len(candidate) <= limit:
            return candidate

    # 2. Prefer cutting at a sentence boundary.
    sentence_end = -1
    for match in _SENTENCE_BREAK_RE.finditer(window):
        end_pos = match.end()
        if end_pos <= limit:
            sentence_end = end_pos
    if sentence_end >= int(limit * 0.45):
        candidate = _strip_trailing_orphan_heading(window[:sentence_end].rstrip())
        if candidate and len(candidate) <= limit:
            return candidate

    # 3. Cut cleanly at whitespace or hard limit with an ellipsis.
    if limit == 1:
        return cleaned[:1]
    hard = cleaned[: limit - 1]
    last_space = hard.rfind(" ")
    if last_space >= int(limit * 0.6):
        hard = hard[:last_space]
    candidate = _strip_trailing_orphan_heading(hard.rstrip(" \t\n-–—,:;，、：；"))
    if not candidate:
        candidate = cleaned[: limit - 1].rstrip()
    return (candidate + "…")[:limit]


def _classify_playbook_action(
    *,
    slug: str,
    title: str,
    trigger_keywords: Sequence[str],
    sop_markdown: str,
    required_tools: Sequence[str] = (),
    stakes_level: str = "medium",
    enabled: bool = True,
    existing_by_slug: Mapping[str, Mapping[str, Any]],
) -> str:
    existing = existing_by_slug.get(slug)
    if existing is None:
        return "create"
    if (
        str(existing.get("title") or "") == title
        and list(existing.get("trigger_keywords") or []) == list(trigger_keywords)
        and str(existing.get("sop_markdown") or "") == sop_markdown
        and list(existing.get("required_tools") or []) == list(required_tools)
        and str(existing.get("stakes_level") or "medium") == stakes_level
        and bool(existing.get("enabled", True)) is bool(enabled)
    ):
        return "unchanged"
    return "update"


def _compose_soul_prompt(
    core_blocks: Sequence[str],
    *,
    max_soul_chars: int,
    has_playbooks: bool,
    prefer_zh: bool,
) -> str:
    pointer = (_POINTER_ZH if prefer_zh else _POINTER_EN) if has_playbooks else ""
    body = "\n\n".join(block.strip() for block in core_blocks if block and block.strip()).strip()

    if not pointer:
        return _truncate_cleanly(body, max_soul_chars)

    if len(pointer) >= max_soul_chars:
        return _truncate_cleanly(pointer, max_soul_chars)

    if not body:
        return pointer

    separator = "\n\n"
    body_budget = max_soul_chars - len(pointer) - len(separator)
    if body_budget <= 0:
        return pointer

    trimmed_body = _truncate_cleanly(body, body_budget)
    if not trimmed_body:
        return pointer
    composed = f"{trimmed_body}{separator}{pointer}"
    return composed if len(composed) <= max_soul_chars else _truncate_cleanly(composed, max_soul_chars)


def analyze_system_prompt(
    system_prompt: str,
    *,
    manager_id: str,
    manager_name: str = "",
    max_soul_chars: int = DEFAULT_MAX_SOUL_CHARS,
    existing_playbooks: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Deterministically analyze and decompose a Manager's ``system_prompt`` into SOUL + Playbooks."""
    mid = _validate_manager_id(manager_id)
    limit = _validate_max_soul_chars(max_soul_chars)
    name = str(manager_name or "").strip()

    text = (system_prompt or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    before_chars = len(text)
    prefer_zh = _CJK_RE.search(text) is not None
    existing_by_slug = {
        str(pb["slug"]): pb for pb in existing_playbooks if isinstance(pb, Mapping) and pb.get("slug")
    }

    if not text:
        return {
            "manager_id": mid,
            "manager_name": name,
            "max_soul_chars": limit,
            "before_chars": 0,
            "after_soul_chars": 0,
            "saved_chars": 0,
            "saved_ratio": 0.0,
            "estimated_tokens_saved_per_turn": 0,
            "already_lean": True,
            "soul_prompt": "",
            "playbooks": [],
        }

    intro, raw_sections = _parse_markdown_sections(text, _H1_H2_RE)

    # Leading document H1 title with subsequent H2 sections behaves as the core identity header.
    if (
        not intro
        and len(raw_sections) >= 2
        and raw_sections[0][0] == 1
        and any(lvl == 2 for lvl, _, _ in raw_sections[1:])
    ):
        first_lvl, first_heading, first_body = raw_sections[0]
        intro = f"# {first_heading}\n{first_body}".strip() if first_body else f"# {first_heading}"
        raw_sections = raw_sections[1:]

    # Fallback for oversized prompts without H1/H2 headings: try H3 headings first.
    if not raw_sections and before_chars > limit:
        h3_intro, h3_sections = _parse_markdown_sections(text, _H3_RE)
        if h3_sections:
            intro = h3_intro
            raw_sections = h3_sections

    sections = [
        _Section(level=lvl, heading=heading, body=body, is_core=_is_core_heading(heading))
        for lvl, heading, body in raw_sections
    ]

    domain_sections = [sec for sec in sections if not sec.is_core and (sec.body or sec.heading)]
    large_domain_sections = [sec for sec in domain_sections if _is_large_domain_section(sec)]

    # Already lean: fits within max_soul_chars and has no large domain sections worth extracting.
    if before_chars <= limit and not large_domain_sections:
        return {
            "manager_id": mid,
            "manager_name": name,
            "max_soul_chars": limit,
            "before_chars": before_chars,
            "after_soul_chars": before_chars,
            "saved_chars": 0,
            "saved_ratio": 0.0,
            "estimated_tokens_saved_per_turn": 0,
            "already_lean": True,
            "soul_prompt": text,
            "playbooks": [],
        }

    core_blocks: list[str] = []
    if intro:
        core_blocks.append(intro)

    extracted_sections: list[_Section] = []
    if before_chars <= limit:
        # Only extract large domain sections; keep small sections alongside core blocks.
        for sec in sections:
            if not sec.is_core and _is_large_domain_section(sec):
                extracted_sections.append(sec)
            else:
                core_blocks.append(sec.markdown)
    else:
        for sec in sections:
            if sec.is_core:
                core_blocks.append(sec.markdown)
            else:
                extracted_sections.append(sec)

        # If every section was classified as core yet total size still exceeds max_soul_chars,
        # offload overflow trailing sections into on-demand Playbooks so no instructions are lost.
        if not extracted_sections and len(sections) >= 2:
            kept: list[str] = [intro] if intro else []
            running = len(intro)
            for idx, sec in enumerate(sections):
                sec_md = sec.markdown
                projected = running + (2 if kept else 0) + len(sec_md)
                if idx == 0 or projected <= limit - 120:
                    kept.append(sec_md)
                    running = projected
                else:
                    extracted_sections.append(sec)
            core_blocks = kept

        # Fallback for unstructured monolith prose (no headings at all) exceeding max_soul_chars.
        if not sections and not extracted_sections:
            paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
            fallback_title = "详细操作规程" if prefer_zh else "Detailed Procedures"
            if len(paragraphs) >= 2:
                kept_paras: list[str] = [paragraphs[0]]
                running = len(paragraphs[0])
                rest_idx = 1
                target_intro = max(120, min(limit - 140, limit // 2))
                while rest_idx < len(paragraphs) - 1:
                    nxt = paragraphs[rest_idx]
                    if running + 2 + len(nxt) <= target_intro:
                        kept_paras.append(nxt)
                        running += 2 + len(nxt)
                        rest_idx += 1
                    else:
                        break
                core_blocks = kept_paras
                extracted_sections.append(
                    _Section(
                        level=2,
                        heading=fallback_title,
                        body="\n\n".join(paragraphs[rest_idx:]),
                        is_core=False,
                    )
                )
            else:
                core_blocks = [text]
                extracted_sections.append(
                    _Section(level=2, heading=fallback_title, body=text, is_core=False)
                )

    used_slugs: set[str] = set()
    playbook_candidates: list[dict[str, Any]] = []
    for idx, sec in enumerate(extracted_sections):
        sop = (sec.body or sec.heading).strip()
        if not sop:
            continue
        title = sec.heading.strip()[:_PLAYBOOK_TITLE_MAX] or (
            f"章节 {idx + 1}" if prefer_zh else f"Section {idx + 1}"
        )
        slug = _diet_playbook_slug(title, used_slugs, idx)
        keywords = _extract_trigger_keywords(title, sop, slug)
        action = _classify_playbook_action(
            slug=slug,
            title=title,
            trigger_keywords=keywords,
            sop_markdown=sop,
            required_tools=(),
            stakes_level="medium",
            enabled=True,
            existing_by_slug=existing_by_slug,
        )
        playbook_candidates.append({
            "slug": slug,
            "title": title,
            "trigger_keywords": keywords,
            "sop_markdown": sop,
            "required_tools": [],
            "stakes_level": "medium",
            "enabled": True,
            "action": action,
        })

    soul_prompt = _compose_soul_prompt(
        core_blocks,
        max_soul_chars=limit,
        has_playbooks=bool(playbook_candidates),
        prefer_zh=prefer_zh,
    )
    after_soul_chars = len(soul_prompt)
    saved_chars = max(0, before_chars - after_soul_chars)
    saved_ratio = round(saved_chars / before_chars, 4) if before_chars > 0 else 0.0

    return {
        "manager_id": mid,
        "manager_name": name,
        "max_soul_chars": limit,
        "before_chars": before_chars,
        "after_soul_chars": after_soul_chars,
        "saved_chars": saved_chars,
        "saved_ratio": saved_ratio,
        "estimated_tokens_saved_per_turn": _estimate_tokens(saved_chars),
        "already_lean": False,
        "soul_prompt": soul_prompt,
        "playbooks": playbook_candidates,
    }


def _normalize_playbook_overrides(
    raw_playbooks: Sequence[Mapping[str, Any]],
    existing_by_slug: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if isinstance(raw_playbooks, (str, bytes)):
        raise ValueError("playbooks must be a list of playbook objects")
    normalized: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()

    for idx, item in enumerate(raw_playbooks):
        if not isinstance(item, Mapping):
            raise ValueError(f"playbooks[{idx}] must be an object")
        raw_slug = item.get("slug")
        if not isinstance(raw_slug, str) or not raw_slug.strip():
            raise ValueError(f"playbooks[{idx}].slug must be a non-empty string")
        slug = pb_mod.normalize_slug(raw_slug)
        if slug in seen_slugs:
            raise ValueError(f"duplicate playbook slug: {slug!r}")
        seen_slugs.add(slug)

        raw_title = item.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise ValueError(f"playbooks[{idx}].title must be a non-empty string")
        title = " ".join(raw_title.strip().split())
        if len(title) > _PLAYBOOK_TITLE_MAX:
            raise ValueError(f"playbooks[{idx}].title must be at most {_PLAYBOOK_TITLE_MAX} characters")

        raw_sop = item.get("sop_markdown", "")
        if not isinstance(raw_sop, str):
            raise ValueError(f"playbooks[{idx}].sop_markdown must be a string")
        sop_markdown = raw_sop.strip()
        if len(sop_markdown) > _PLAYBOOK_SOP_MAX:
            raise ValueError(f"playbooks[{idx}].sop_markdown must be at most {_PLAYBOOK_SOP_MAX} characters")

        raw_keywords = item.get("trigger_keywords") or ()
        if isinstance(raw_keywords, (str, bytes)):
            raise ValueError(f"playbooks[{idx}].trigger_keywords must be a list of strings")
        keywords: list[str] = []
        seen_kw: set[str] = set()
        for kw in raw_keywords:
            if not isinstance(kw, str):
                raise ValueError(f"playbooks[{idx}].trigger_keywords items must be strings")
            cleaned = kw.strip()
            if cleaned and cleaned.casefold() not in seen_kw and len(keywords) < _MAX_TRIGGER_KEYWORDS:
                seen_kw.add(cleaned.casefold())
                keywords.append(cleaned)

        raw_tools = item.get("required_tools") or ()
        if isinstance(raw_tools, (str, bytes)):
            raise ValueError(f"playbooks[{idx}].required_tools must be a list of strings")
        required_tools = [str(t).strip() for t in raw_tools if str(t).strip()]

        stakes_level = str(item.get("stakes_level") or "medium").strip()
        if stakes_level not in db_autonomy.VALID_STAKES_LEVELS:
            raise ValueError(f"playbooks[{idx}].stakes_level unsupported: {stakes_level!r}")

        enabled = bool(item.get("enabled", True))
        action = _classify_playbook_action(
            slug=slug,
            title=title,
            trigger_keywords=keywords,
            sop_markdown=sop_markdown,
            required_tools=required_tools,
            stakes_level=stakes_level,
            enabled=enabled,
            existing_by_slug=existing_by_slug,
        )
        normalized.append({
            "slug": slug,
            "title": title,
            "trigger_keywords": keywords,
            "sop_markdown": sop_markdown,
            "required_tools": required_tools,
            "stakes_level": stakes_level,
            "enabled": enabled,
            "action": action,
        })

    return normalized


def _decode_snapshots(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict) and item.get("snapshot_id")]


def _snapshot_summary(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    prev_prompt = snapshot.get("previous_system_prompt")
    prev_playbooks = snapshot.get("previous_playbooks") or []
    return {
        "snapshot_id": str(snapshot["snapshot_id"]),
        "created_at": str(snapshot.get("created_at") or ""),
        "manager_id": str(snapshot.get("manager_id") or ""),
        "before_chars": int(snapshot.get("before_chars", len(prev_prompt or ""))),
        "after_soul_chars": int(snapshot.get("after_soul_chars", 0)),
        "playbook_count": int(snapshot.get("playbook_count", 0)),
        "previous_playbook_count": len(prev_playbooks) if isinstance(prev_playbooks, list) else 0,
    }


def _snapshot_playbook_record(pb: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "playbook_id": str(pb.get("playbook_id") or ""),
        "slug": str(pb.get("slug") or ""),
        "title": str(pb.get("title") or ""),
        "trigger_keywords": [str(k) for k in (pb.get("trigger_keywords") or ())],
        "sop_markdown": str(pb.get("sop_markdown") or ""),
        "required_tools": [str(t) for t in (pb.get("required_tools") or ())],
        "stakes_level": str(pb.get("stakes_level") or "medium"),
        "enabled": bool(pb.get("enabled", True)),
    }


async def _read_snapshots_for_update(conn: asyncpg.Connection, setting_key: str) -> list[dict[str, Any]]:
    raw = await conn.fetchval(
        "SELECT value FROM system_settings WHERE key = $1 FOR UPDATE",
        setting_key,
    )
    return _decode_snapshots(raw)


async def _write_snapshots_in_tx(
    conn: asyncpg.Connection,
    setting_key: str,
    snapshots: list[dict[str, Any]],
) -> None:
    await conn.execute(
        "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        setting_key,
        json.dumps(snapshots[:MAX_SNAPSHOTS_PER_MANAGER], ensure_ascii=False),
    )


async def preview_prompt_diet(
    manager_id: str,
    *,
    max_soul_chars: int = DEFAULT_MAX_SOUL_CHARS,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Read-only deterministic preview of Prompt Diet decomposition for one Manager."""
    mid = _validate_manager_id(manager_id)
    limit = _validate_max_soul_chars(max_soul_chars)
    db = pool or db_connection.get_pool()

    manager_row = await db_managers.get_manager(mid, pool=db)
    if manager_row is None:
        raise LookupError(f"Manager not found: {mid!r}")

    existing_playbooks = await db_autonomy.list_playbooks(mid, pool=db)
    return analyze_system_prompt(
        str(manager_row.get("system_prompt") or ""),
        manager_id=mid,
        manager_name=str(manager_row.get("name") or mid),
        max_soul_chars=limit,
        existing_playbooks=existing_playbooks,
    )


async def _plan_and_optionally_apply(
    reader: asyncpg.Pool | asyncpg.Connection,
    *,
    manager_id: str,
    max_soul_chars: int,
    dry_run: bool,
    soul_prompt_override: str | None,
    playbooks_override: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], bool]:
    if not dry_run:
        await db_managers.lock_managers(reader)

    manager_row = await db_managers.get_manager(manager_id, pool=reader)
    if manager_row is None:
        raise LookupError(f"Manager not found: {manager_id!r}")

    previous_system_prompt = manager_row.get("system_prompt")
    current_prompt_text = str(previous_system_prompt or "")
    existing_playbooks = await db_autonomy.list_playbooks(manager_id, pool=reader)
    existing_by_slug = {pb["slug"]: pb for pb in existing_playbooks}

    analysis = analyze_system_prompt(
        current_prompt_text,
        manager_id=manager_id,
        manager_name=str(manager_row.get("name") or manager_id),
        max_soul_chars=max_soul_chars,
        existing_playbooks=existing_playbooks,
    )

    if soul_prompt_override is not None:
        if not isinstance(soul_prompt_override, str):
            raise ValueError("soul_prompt must be a string")
        target_soul = soul_prompt_override.strip()
        if not target_soul:
            raise ValueError("soul_prompt must not be empty")
        if len(target_soul) > managers_api.SYSTEM_PROMPT_MAX:
            raise ValueError(
                f"soul_prompt must be at most {managers_api.SYSTEM_PROMPT_MAX} characters"
            )
    else:
        target_soul = analysis["soul_prompt"]

    if playbooks_override is not None:
        target_playbooks = _normalize_playbook_overrides(playbooks_override, existing_by_slug)
    else:
        target_playbooks = analysis["playbooks"]

    before_chars = analysis["before_chars"]
    after_soul_chars = len(target_soul)
    saved_chars = max(0, before_chars - after_soul_chars)
    saved_ratio = round(saved_chars / before_chars, 4) if before_chars > 0 else 0.0

    soul_changed = target_soul != current_prompt_text.strip() and (
        bool(target_soul) or previous_system_prompt is not None
    )
    if soul_prompt_override is not None:
        soul_changed = target_soul != (previous_system_prompt or "")
    else:
        soul_changed = (not analysis["already_lean"]) and (target_soul != (previous_system_prompt or ""))

    playbooks_changed = any(pb["action"] in ("create", "update") for pb in target_playbooks)
    has_changes = soul_changed or playbooks_changed

    already_lean = (
        analysis["already_lean"]
        and soul_prompt_override is None
        and playbooks_override is None
    )

    result: dict[str, Any] = {
        "manager_id": manager_id,
        "manager_name": analysis["manager_name"],
        "max_soul_chars": max_soul_chars,
        "dry_run": dry_run,
        "applied": False,
        "changed": has_changes,
        "snapshot_id": None,
        "before_chars": before_chars,
        "after_soul_chars": after_soul_chars,
        "saved_chars": saved_chars,
        "saved_ratio": saved_ratio,
        "estimated_tokens_saved_per_turn": _estimate_tokens(saved_chars),
        "already_lean": already_lean,
        "soul_prompt": target_soul,
        "playbooks": target_playbooks,
    }

    if dry_run or not has_changes:
        return result, False

    conn = reader
    setting_key = snapshot_setting_key(manager_id)
    existing_snapshots = await _read_snapshots_for_update(conn, setting_key)
    snapshot_id = f"pd-{uuid.uuid4().hex[:12]}"
    snapshot_entry = {
        "snapshot_id": snapshot_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "manager_id": manager_id,
        "previous_system_prompt": previous_system_prompt,
        "previous_playbooks": [_snapshot_playbook_record(pb) for pb in existing_playbooks],
        "before_chars": before_chars,
        "after_soul_chars": after_soul_chars,
        "playbook_count": len(target_playbooks),
    }
    updated_snapshots = [snapshot_entry, *existing_snapshots][:MAX_SNAPSHOTS_PER_MANAGER]
    await _write_snapshots_in_tx(conn, setting_key, updated_snapshots)

    if soul_changed:
        updated_manager = await db_managers.update_manager(
            manager_id,
            {"system_prompt": target_soul},
            conn=conn,
            only_if_changed=True,
        )
        if updated_manager is None:
            raise LookupError(f"Manager not found: {manager_id!r}")

    for pb in target_playbooks:
        if pb["action"] in ("create", "update"):
            await db_autonomy.upsert_playbook(
                manager_id=manager_id,
                slug=pb["slug"],
                title=pb["title"],
                trigger_keywords=pb["trigger_keywords"],
                sop_markdown=pb["sop_markdown"],
                required_tools=pb.get("required_tools", ()),
                stakes_level=pb.get("stakes_level", "medium"),
                enabled=bool(pb.get("enabled", True)),
                pool=conn,
            )

    result["applied"] = True
    result["snapshot_id"] = snapshot_id
    return result, True


async def apply_prompt_diet(
    manager_id: str,
    *,
    max_soul_chars: int = DEFAULT_MAX_SOUL_CHARS,
    dry_run: bool = True,
    soul_prompt: str | None = None,
    playbooks: Sequence[Mapping[str, Any]] | None = None,
    fleet: Any | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Preview (``dry_run=True``) or atomically apply Prompt Diet decomposition with rollback snapshot."""
    mid = _validate_manager_id(manager_id)
    limit = _validate_max_soul_chars(max_soul_chars)
    db = pool or db_connection.get_pool()

    if dry_run:
        result, _ = await _plan_and_optionally_apply(
            db,
            manager_id=mid,
            max_soul_chars=limit,
            dry_run=True,
            soul_prompt_override=soul_prompt,
            playbooks_override=playbooks,
        )
        return result

    if hasattr(db, "acquire"):
        async with db.acquire() as conn, conn.transaction():
            result, mutated = await _plan_and_optionally_apply(
                conn,
                manager_id=mid,
                max_soul_chars=limit,
                dry_run=False,
                soul_prompt_override=soul_prompt,
                playbooks_override=playbooks,
            )
    else:
        async with db.transaction():
            result, mutated = await _plan_and_optionally_apply(
                db,
                manager_id=mid,
                max_soul_chars=limit,
                dry_run=False,
                soul_prompt_override=soul_prompt,
                playbooks_override=playbooks,
            )

    if mutated and fleet is not None:
        try:
            await fleet.apply(mid)
        except Exception:
            logger.exception("fleet.apply(%s) failed after prompt_diet apply commit", mid)

    return result


async def list_prompt_diet_snapshots(
    manager_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """List rollback snapshots stored for ``manager_id`` (newest first, capped at 5)."""
    mid = _validate_manager_id(manager_id)
    db = pool or db_connection.get_pool()

    manager_row = await db_managers.get_manager(mid, pool=db)
    if manager_row is None:
        raise LookupError(f"Manager not found: {mid!r}")

    setting_key = snapshot_setting_key(mid)
    stored = await db_system_settings.get_settings([setting_key], pool=db)
    snapshots = _decode_snapshots(stored.get(setting_key))
    return {
        "manager_id": mid,
        "snapshots": [_snapshot_summary(item) for item in snapshots],
    }


async def _rollback_in_tx(
    conn: asyncpg.Connection,
    *,
    manager_id: str,
    snapshot_id: str,
) -> dict[str, Any]:
    await db_managers.lock_managers(conn)
    manager_row = await db_managers.get_manager(manager_id, pool=conn)
    if manager_row is None:
        raise LookupError(f"Manager not found: {manager_id!r}")

    setting_key = snapshot_setting_key(manager_id)
    snapshots = await _read_snapshots_for_update(conn, setting_key)
    target = next((item for item in snapshots if item.get("snapshot_id") == snapshot_id), None)
    if target is None:
        raise LookupError(f"Prompt Diet snapshot not found: {snapshot_id!r}")

    previous_system_prompt = target.get("previous_system_prompt")
    previous_playbooks_raw = target.get("previous_playbooks") or []
    previous_playbooks = [
        _snapshot_playbook_record(pb)
        for pb in previous_playbooks_raw
        if isinstance(pb, Mapping) and pb.get("slug")
    ]
    target_by_slug = {pb["slug"]: pb for pb in previous_playbooks}

    updated_manager = await db_managers.update_manager(
        manager_id,
        {"system_prompt": previous_system_prompt},
        conn=conn,
        only_if_changed=True,
    )
    if updated_manager is None:
        raise LookupError(f"Manager not found: {manager_id!r}")

    current_playbooks = await db_autonomy.list_playbooks(manager_id, pool=conn)
    current_by_slug = {pb["slug"]: pb for pb in current_playbooks}

    deleted_slugs: list[str] = []
    for pb in current_playbooks:
        if pb["slug"] not in target_by_slug:
            await db_autonomy.delete_playbook(pb["playbook_id"], pool=conn)
            deleted_slugs.append(pb["slug"])

    restored_slugs: list[str] = []
    for pb in previous_playbooks:
        slug = pb["slug"]
        existing = current_by_slug.get(slug)
        needs_write = (
            existing is None
            or str(existing.get("title") or "") != pb["title"]
            or list(existing.get("trigger_keywords") or []) != pb["trigger_keywords"]
            or str(existing.get("sop_markdown") or "") != pb["sop_markdown"]
            or list(existing.get("required_tools") or []) != pb["required_tools"]
            or str(existing.get("stakes_level") or "medium") != pb["stakes_level"]
            or bool(existing.get("enabled", True)) is not pb["enabled"]
        )
        if needs_write:
            await db_autonomy.upsert_playbook(
                manager_id=manager_id,
                slug=slug,
                title=pb["title"],
                trigger_keywords=pb["trigger_keywords"],
                sop_markdown=pb["sop_markdown"],
                required_tools=pb["required_tools"],
                stakes_level=pb["stakes_level"],
                enabled=pb["enabled"],
                playbook_id=pb["playbook_id"] or None,
                pool=conn,
            )
        restored_slugs.append(slug)

    return {
        "manager_id": manager_id,
        "snapshot_id": snapshot_id,
        "restored": True,
        "restored_system_prompt_chars": len(previous_system_prompt or ""),
        "restored_playbooks": sorted(restored_slugs),
        "deleted_playbooks": sorted(deleted_slugs),
    }


async def rollback_prompt_diet(
    manager_id: str,
    snapshot_id: str,
    *,
    fleet: Any | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Atomically restore ``system_prompt`` and Playbooks to the exact state stored in ``snapshot_id``."""
    mid = _validate_manager_id(manager_id)
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise ValueError("snapshot_id must be a non-empty string")
    sid = snapshot_id.strip()
    db = pool or db_connection.get_pool()

    if hasattr(db, "acquire"):
        async with db.acquire() as conn, conn.transaction():
            result = await _rollback_in_tx(conn, manager_id=mid, snapshot_id=sid)
    else:
        async with db.transaction():
            result = await _rollback_in_tx(db, manager_id=mid, snapshot_id=sid)

    if fleet is not None:
        try:
            await fleet.apply(mid)
        except Exception:
            logger.exception("fleet.apply(%s) failed after prompt_diet rollback commit", mid)

    return result
