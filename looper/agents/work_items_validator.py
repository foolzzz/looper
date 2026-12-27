"""Deterministic human-readable Needs You ask validator (RFC M1 §3.4).

Validates structured ``asks[]`` and ``answers[]`` for Work Items before persistence:
- Enforces closed schema bounds (1..5 asks, question <= 140 chars, 0..5 options,
  label <= 40 chars, description <= 120 chars, valid recommended_index, unique IDs).
- Deterministically blocks machine identifiers from leaking into user-facing decision
  cards: internal IDs (``task_*``, ``dispatch_*``, ``L-0012``, ...), UUIDs, git commit
  SHAs, internal workflow tags (``MR-1``, ``ADR-2``, ``B1``, ``S2``), and local paths.
- Zero LLM calls (RFC 0001).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

MAX_ASKS = 5
MAX_OPTIONS = 5
MAX_QUESTION_CHARS = 140
MAX_OPTION_LABEL_CHARS = 40
MAX_OPTION_DESCRIPTION_CHARS = 120
MAX_FREE_TEXT_CHARS = 4000

_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

# Machine-leak detection rules (checked in deterministic order).
_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "leaks_internal_id",
        re.compile(r"\b(?:task|dispatch|ctx|sess|wi|whd|aut|run|pkg|dec)_[a-zA-Z0-9]{6,}\b|\bL-\d{4,}\b"),
    ),
    (
        "leaks_uuid",
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    ),
    (
        "leaks_commit_sha",
        re.compile(r"\b(?=[0-9a-f]{7,40}\b)(?=.*\d)(?=.*[a-f])[0-9a-f]{7,40}\b"),
    ),
    (
        "leaks_internal_tag",
        re.compile(r"\b(?:MR|ADR|PR)-\d+\b|\b[BS]\d{1,2}\b"),
    ),
    (
        "leaks_local_path",
        re.compile(r"(?:^|[\s(\['\"])(?:/Users/|/home/|/var/folders/|C:\\Users\\)"),
    ),
)

_ALLOWED_ASK_KEYS = frozenset({
    "id",
    "question",
    "options",
    "recommended_index",
    "multi_select",
    "allow_free_text",
})
_ALLOWED_OPTION_KEYS = frozenset({"key", "label", "description"})


class NeedsYouValidationError(ValueError):
    """Raised when ``asks[]`` or ``answers[]`` fail deterministic human-readability checks."""

    def __init__(self, message: str, *, violations: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.violations: list[dict[str, Any]] = list(violations or [])


def _scan_leaks(text: str, *, ask_id: str, field: str, violations: list[dict[str, Any]]) -> None:
    for code, pattern in _LEAK_RULES:
        match = pattern.search(text)
        if match is not None:
            violations.append({
                "ask_id": ask_id,
                "field": field,
                "code": code,
                "sample": match.group(0).strip()[:80],
            })


def validate_needs_you_asks(asks: Any) -> list[dict[str, Any]]:
    """Validate and normalize ``asks[]`` for a ``needs_you`` Work Item.

    Returns a clean normalized list of ask dicts. Raises ``NeedsYouValidationError``
    with structured ``violations`` on any schema or machine-leak violation.
    """
    if not isinstance(asks, Sequence) or isinstance(asks, (str, bytes, bytearray)):
        raise NeedsYouValidationError(
            "asks must be a non-empty list of decision questions",
            violations=[{"ask_id": "", "field": "asks", "code": "invalid_asks_type", "sample": ""}],
        )
    if len(asks) < 1 or len(asks) > MAX_ASKS:
        raise NeedsYouValidationError(
            f"asks must contain between 1 and {MAX_ASKS} questions",
            violations=[{
                "ask_id": "",
                "field": "asks",
                "code": "asks_count_out_of_range",
                "sample": str(len(asks)),
            }],
        )

    violations: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, raw in enumerate(asks):
        fallback_id = f"ask[{idx}]"
        if not isinstance(raw, Mapping):
            violations.append({
                "ask_id": fallback_id,
                "field": "ask",
                "code": "invalid_ask_object",
                "sample": type(raw).__name__,
            })
            continue

        extra_keys = sorted(set(raw.keys()) - _ALLOWED_ASK_KEYS)
        if extra_keys:
            violations.append({
                "ask_id": str(raw.get("id") or fallback_id),
                "field": "ask",
                "code": "unexpected_ask_fields",
                "sample": ",".join(extra_keys)[:80],
            })

        ask_id = raw.get("id")
        if not isinstance(ask_id, str) or not _ID_RE.match(ask_id):
            violations.append({
                "ask_id": str(ask_id or fallback_id),
                "field": "id",
                "code": "invalid_ask_id",
                "sample": str(ask_id or "")[:80],
            })
            ask_id_str = fallback_id
        else:
            ask_id_str = ask_id
            if ask_id_str in seen_ids:
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "id",
                    "code": "duplicate_ask_id",
                    "sample": ask_id_str,
                })
            seen_ids.add(ask_id_str)

        raw_question = raw.get("question")
        if not isinstance(raw_question, str) or not raw_question.strip():
            violations.append({
                "ask_id": ask_id_str,
                "field": "question",
                "code": "question_empty",
                "sample": "",
            })
            question = ""
        else:
            question = raw_question.strip()
            if len(question) > MAX_QUESTION_CHARS:
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "question",
                    "code": "question_too_long",
                    "sample": question[:80],
                })
            _scan_leaks(question, ask_id=ask_id_str, field="question", violations=violations)

        multi_select = raw.get("multi_select", False)
        if not isinstance(multi_select, bool):
            violations.append({
                "ask_id": ask_id_str,
                "field": "multi_select",
                "code": "invalid_multi_select",
                "sample": str(multi_select)[:80],
            })
            multi_select = False

        allow_free_text = raw.get("allow_free_text", True)
        if not isinstance(allow_free_text, bool):
            violations.append({
                "ask_id": ask_id_str,
                "field": "allow_free_text",
                "code": "invalid_allow_free_text",
                "sample": str(allow_free_text)[:80],
            })
            allow_free_text = True

        raw_options = raw.get("options", [])
        norm_options: list[dict[str, Any]] = []
        if not isinstance(raw_options, Sequence) or isinstance(raw_options, (str, bytes, bytearray)):
            violations.append({
                "ask_id": ask_id_str,
                "field": "options",
                "code": "invalid_options_type",
                "sample": type(raw_options).__name__,
            })
        else:
            if len(raw_options) > MAX_OPTIONS:
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "options",
                    "code": "too_many_options",
                    "sample": str(len(raw_options)),
                })
            if len(raw_options) == 0 and not allow_free_text:
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "options",
                    "code": "options_required_when_free_text_disabled",
                    "sample": "0",
                })
            seen_opt_keys: set[str] = set()
            for opt_idx, opt in enumerate(raw_options):
                opt_field = f"options[{opt_idx}]"
                if not isinstance(opt, Mapping):
                    violations.append({
                        "ask_id": ask_id_str,
                        "field": opt_field,
                        "code": "invalid_option_object",
                        "sample": type(opt).__name__,
                    })
                    continue
                extra_opt = sorted(set(opt.keys()) - _ALLOWED_OPTION_KEYS)
                if extra_opt:
                    violations.append({
                        "ask_id": ask_id_str,
                        "field": opt_field,
                        "code": "unexpected_option_fields",
                        "sample": ",".join(extra_opt)[:80],
                    })
                opt_key = opt.get("key")
                if not isinstance(opt_key, str) or not _ID_RE.match(opt_key):
                    violations.append({
                        "ask_id": ask_id_str,
                        "field": f"{opt_field}.key",
                        "code": "invalid_option_key",
                        "sample": str(opt_key or "")[:80],
                    })
                    opt_key_str = f"opt_{opt_idx}"
                else:
                    opt_key_str = opt_key
                    if opt_key_str in seen_opt_keys:
                        violations.append({
                            "ask_id": ask_id_str,
                            "field": f"{opt_field}.key",
                            "code": "duplicate_option_key",
                            "sample": opt_key_str,
                        })
                    seen_opt_keys.add(opt_key_str)

                raw_label = opt.get("label")
                if not isinstance(raw_label, str) or not raw_label.strip():
                    violations.append({
                        "ask_id": ask_id_str,
                        "field": f"{opt_field}.label",
                        "code": "option_label_empty",
                        "sample": "",
                    })
                    label = ""
                else:
                    label = raw_label.strip()
                    if len(label) > MAX_OPTION_LABEL_CHARS:
                        violations.append({
                            "ask_id": ask_id_str,
                            "field": f"{opt_field}.label",
                            "code": "option_label_too_long",
                            "sample": label[:80],
                        })
                    _scan_leaks(label, ask_id=ask_id_str, field=f"{opt_field}.label", violations=violations)

                entry: dict[str, Any] = {"key": opt_key_str, "label": label}
                if "description" in opt and opt["description"] is not None:
                    raw_desc = opt["description"]
                    if not isinstance(raw_desc, str):
                        violations.append({
                            "ask_id": ask_id_str,
                            "field": f"{opt_field}.description",
                            "code": "invalid_option_description",
                            "sample": type(raw_desc).__name__,
                        })
                    else:
                        desc = raw_desc.strip()
                        if len(desc) > MAX_OPTION_DESCRIPTION_CHARS:
                            violations.append({
                                "ask_id": ask_id_str,
                                "field": f"{opt_field}.description",
                                "code": "option_description_too_long",
                                "sample": desc[:80],
                            })
                        if desc:
                            _scan_leaks(
                                desc,
                                ask_id=ask_id_str,
                                field=f"{opt_field}.description",
                                violations=violations,
                            )
                            entry["description"] = desc
                norm_options.append(entry)

        rec_idx = raw.get("recommended_index", None)
        if rec_idx is not None:
            if isinstance(rec_idx, bool) or not isinstance(rec_idx, int):
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "recommended_index",
                    "code": "invalid_recommended_index",
                    "sample": str(rec_idx)[:80],
                })
                rec_idx = None
            elif rec_idx < 0 or rec_idx >= len(norm_options):
                violations.append({
                    "ask_id": ask_id_str,
                    "field": "recommended_index",
                    "code": "recommended_index_out_of_range",
                    "sample": str(rec_idx),
                })

        normalized.append({
            "id": ask_id_str,
            "question": question,
            "options": norm_options,
            "recommended_index": rec_idx,
            "multi_select": multi_select,
            "allow_free_text": allow_free_text,
        })

    if violations:
        codes = ", ".join(dict.fromkeys(v["code"] for v in violations))
        raise NeedsYouValidationError(
            f"needs_you asks failed human-readability validation ({codes})",
            violations=violations,
        )
    return normalized


def validate_needs_you_answers(
    asks: Sequence[Mapping[str, Any]],
    answers: Any,
) -> list[dict[str, Any]]:
    """Validate submitted ``answers[]`` against a Work Item's ``asks[]``.

    Each answer must reference a valid ``ask_id`` and provide either ``selected``
    (option key(s)) or ``free_text`` (if ``allow_free_text`` is true). Every ask
    in ``asks`` must be answered.
    """
    if not isinstance(answers, Sequence) or isinstance(answers, (str, bytes, bytearray)):
        raise NeedsYouValidationError(
            "answers must be a list",
            violations=[{"ask_id": "", "field": "answers", "code": "invalid_answers_type", "sample": ""}],
        )

    asks_by_id = {str(ask["id"]): ask for ask in asks if isinstance(ask, Mapping) and "id" in ask}
    violations: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    answered_ids: set[str] = set()

    for idx, raw in enumerate(answers):
        if not isinstance(raw, Mapping):
            violations.append({
                "ask_id": f"answer[{idx}]",
                "field": "answer",
                "code": "invalid_answer_object",
                "sample": type(raw).__name__,
            })
            continue
        ask_id = str(raw.get("ask_id") or "").strip()
        if ask_id not in asks_by_id:
            violations.append({
                "ask_id": ask_id or f"answer[{idx}]",
                "field": "ask_id",
                "code": "unknown_ask_id",
                "sample": ask_id[:80],
            })
            continue
        if ask_id in answered_ids:
            violations.append({
                "ask_id": ask_id,
                "field": "ask_id",
                "code": "duplicate_answer",
                "sample": ask_id,
            })
            continue
        answered_ids.add(ask_id)

        ask = asks_by_id[ask_id]
        option_keys = {str(opt["key"]) for opt in (ask.get("options") or []) if isinstance(opt, Mapping)}
        multi_select = bool(ask.get("multi_select", False))
        allow_free_text = bool(ask.get("allow_free_text", True))

        raw_selected = raw.get("selected")
        selected: list[str] = []
        if raw_selected is not None:
            if isinstance(raw_selected, str):
                selected = [raw_selected.strip()] if raw_selected.strip() else []
            elif isinstance(raw_selected, Sequence) and not isinstance(raw_selected, (bytes, bytearray)):
                selected = [str(s).strip() for s in raw_selected if isinstance(s, str) and s.strip()]
            else:
                violations.append({
                    "ask_id": ask_id,
                    "field": "selected",
                    "code": "invalid_selected_type",
                    "sample": type(raw_selected).__name__,
                })

        raw_free_text = raw.get("free_text")
        free_text = ""
        if raw_free_text is not None:
            if not isinstance(raw_free_text, str):
                violations.append({
                    "ask_id": ask_id,
                    "field": "free_text",
                    "code": "invalid_free_text_type",
                    "sample": type(raw_free_text).__name__,
                })
            else:
                free_text = raw_free_text.strip()
                if len(free_text) > MAX_FREE_TEXT_CHARS:
                    violations.append({
                        "ask_id": ask_id,
                        "field": "free_text",
                        "code": "free_text_too_long",
                        "sample": str(len(free_text)),
                    })

        if free_text and not allow_free_text:
            violations.append({
                "ask_id": ask_id,
                "field": "free_text",
                "code": "free_text_not_allowed",
                "sample": free_text[:80],
            })

        if not selected and not free_text:
            violations.append({
                "ask_id": ask_id,
                "field": "answer",
                "code": "answer_empty",
                "sample": "",
            })

        if selected:
            if not multi_select and len(selected) > 1:
                violations.append({
                    "ask_id": ask_id,
                    "field": "selected",
                    "code": "multiple_options_not_allowed",
                    "sample": ",".join(selected)[:80],
                })
            unknown = [k for k in selected if k not in option_keys]
            if unknown:
                violations.append({
                    "ask_id": ask_id,
                    "field": "selected",
                    "code": "unknown_option_key",
                    "sample": ",".join(unknown)[:80],
                })

        entry: dict[str, Any] = {"ask_id": ask_id, "selected": selected}
        if free_text:
            entry["free_text"] = free_text
        normalized.append(entry)

    missing = [aid for aid in asks_by_id if aid not in answered_ids]
    for aid in missing:
        violations.append({
            "ask_id": aid,
            "field": "answers",
            "code": "missing_answer",
            "sample": aid,
        })

    if violations:
        codes = ", ".join(dict.fromkeys(v["code"] for v in violations))
        raise NeedsYouValidationError(
            f"answers failed validation ({codes})",
            violations=violations,
        )
    return normalized


def sanitize_human_question(text: str, *, fallback: str = "请确认如何继续处理此事项？") -> str:
    """Strip machine identifiers and clamp length so bridged legacy prompts pass validation."""
    cleaned = " ".join(str(text or "").split())
    for _, pattern in _LEAK_RULES:
        cleaned = pattern.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -:;,.，。：；")
    if not cleaned:
        return fallback
    if len(cleaned) > MAX_QUESTION_CHARS:
        cleaned = cleaned[: MAX_QUESTION_CHARS - 1].rstrip() + "…"
    return cleaned
