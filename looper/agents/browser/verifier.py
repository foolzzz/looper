"""Full-stack browser self-verification loop and 0o600 evidence persistence."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import secrets
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .driver import BrowserDriver, BrowserDriverError
from .policy import validate_url
from .snapshot import (
    PageSnapshot,
    build_snapshot,
    fence_console_entries,
    fence_network_entries,
    is_sensitive_element,
)

logger = logging.getLogger(__name__)

BROWSER_EVIDENCE_SCHEMA_VERSION = 1
SUPPORTED_ASSERTION_KINDS = frozenset({
    "text_present",
    "text_absent",
    "role_name_present",
    "url_matches",
    "element_count_gte",
})


def _collect_searchable_texts(snap: PageSnapshot) -> list[str]:
    """Return non-sensitive visible text strings from a snapshot for deterministic assertions."""
    texts: list[str] = []
    if snap.title:
        texts.append(snap.title)
    for element in snap.elements:
        if element.name:
            texts.append(element.name)
        if element.value and not is_sensitive_element(element):
            texts.append(element.value)
    return texts


def evaluate_assertions(
    snap: PageSnapshot,
    assertions: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Run zero-side-effect declarative DOM/AX assertions against ``snap`` in memory."""
    if not assertions:
        return []
    searchable = _collect_searchable_texts(snap)
    searchable_lower = [t.lower() for t in searchable]
    results: list[dict[str, Any]] = []

    for raw in assertions:
        if not isinstance(raw, Mapping):
            results.append({
                "kind": "invalid",
                "passed": False,
                "detail": "assertion entry must be an object",
            })
            continue
        kind = str(raw.get("kind") or "").strip()
        case_sensitive = bool(raw.get("case_sensitive", False))

        if kind == "text_present":
            needle = str(raw.get("value") or "")
            if not needle:
                results.append({"kind": kind, "passed": False, "detail": "missing non-empty value"})
                continue
            haystack = searchable if case_sensitive else searchable_lower
            target = needle if case_sensitive else needle.lower()
            passed = any(target in text for text in haystack)
            detail = (
                f"text {needle!r} found" if passed else f"expected text {needle!r} not found in snapshot"
            )
            results.append({"kind": kind, "passed": passed, "detail": detail})
            continue

        if kind == "text_absent":
            needle = str(raw.get("value") or "")
            if not needle:
                results.append({"kind": kind, "passed": False, "detail": "missing non-empty value"})
                continue
            haystack = searchable if case_sensitive else searchable_lower
            target = needle if case_sensitive else needle.lower()
            found = any(target in text for text in haystack)
            passed = not found
            detail = (
                f"text {needle!r} absent" if passed else f"forbidden text {needle!r} found in snapshot"
            )
            results.append({"kind": kind, "passed": passed, "detail": detail})
            continue

        if kind == "role_name_present":
            role = str(raw.get("role") or "").strip().lower()
            name = str(raw.get("name") or "")
            if not role or not name:
                results.append({
                    "kind": kind,
                    "passed": False,
                    "detail": "role_name_present requires non-empty role and name",
                })
                continue
            target_name = name if case_sensitive else name.lower()
            passed = False
            for el in snap.elements:
                if (el.role or "").strip().lower() != role:
                    continue
                el_name = el.name if case_sensitive else el.name.lower()
                if target_name in el_name:
                    passed = True
                    break
            detail = (
                f"role={role!r} name={name!r} found"
                if passed
                else f"no element with role={role!r} matching name={name!r}"
            )
            results.append({"kind": kind, "passed": passed, "detail": detail})
            continue

        if kind == "url_matches":
            pattern = str(raw.get("value") or "").strip()
            if not pattern:
                results.append({"kind": kind, "passed": False, "detail": "missing non-empty url pattern"})
                continue
            final_url = snap.url or ""
            passed = final_url.startswith(pattern) or fnmatch.fnmatchcase(final_url, pattern)
            detail = (
                f"url {final_url!r} matches {pattern!r}"
                if passed
                else f"url {final_url!r} does not match {pattern!r}"
            )
            results.append({"kind": kind, "passed": passed, "detail": detail})
            continue

        if kind == "element_count_gte":
            role = str(raw.get("role") or "").strip().lower()
            raw_min = raw.get("min_count", 1)
            try:
                min_count = int(raw_min)
            except (TypeError, ValueError):
                results.append({"kind": kind, "passed": False, "detail": f"invalid min_count: {raw_min!r}"})
                continue
            if not role or min_count < 0:
                results.append({
                    "kind": kind,
                    "passed": False,
                    "detail": "element_count_gte requires non-empty role and min_count >= 0",
                })
                continue
            actual = sum(1 for el in snap.elements if (el.role or "").strip().lower() == role)
            passed = actual >= min_count
            detail = f"role={role!r} count={actual} (min={min_count})"
            results.append({"kind": kind, "passed": passed, "detail": detail})
            continue

        results.append({
            "kind": kind or "unknown",
            "passed": False,
            "detail": f"unsupported assertion kind: {kind!r}",
        })

    return results


def build_browser_verification_evidence(run_record: Mapping[str, Any]) -> dict[str, Any]:
    """Build frozen schema v1 machine-readable ``browser_verification_evidence`` from a run record.

    Contains only counts, verdict, assertion totals, failed reasons, and controlled local paths;
    never embeds raw HTML, cookies, request headers, or unfenced page body text.
    """
    summary = run_record.get("summary_json")
    if not isinstance(summary, Mapping):
        summary = run_record.get("summary")
    if not isinstance(summary, Mapping):
        summary = {}

    console_error_cnt = int(
        run_record.get("console_error_cnt")
        if run_record.get("console_error_cnt") is not None
        else summary.get("console_error_cnt", 0)
    )
    network_error_cnt = int(
        run_record.get("network_error_cnt")
        if run_record.get("network_error_cnt") is not None
        else summary.get("network_error_cnt", 0)
    )
    network_5xx_raw = run_record.get("network_5xx_cnt")
    if network_5xx_raw is None:
        network_5xx_raw = summary.get("network_5xx_cnt", 0)
    network_5xx_cnt = int(network_5xx_raw or 0)

    assertions_total_raw = run_record.get("assertions_total")
    if assertions_total_raw is None:
        assertions_total_raw = summary.get("assertions_total", 0)
    assertions_total = max(0, int(assertions_total_raw or 0))

    assertions_passed_raw = run_record.get("assertions_passed")
    if assertions_passed_raw is None:
        assertions_passed_raw = summary.get("assertions_passed", 0)
    assertions_passed = max(0, int(assertions_passed_raw or 0))

    raw_reasons = run_record.get("failed_reasons")
    if raw_reasons is None:
        raw_reasons = summary.get("failed_reasons", ())
    failed_reasons = [str(r) for r in raw_reasons] if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, str) else []

    duration_raw = run_record.get("duration_ms")
    duration_ms = max(0, int(duration_raw)) if duration_raw is not None else None

    verified_at_raw = (
        run_record.get("verified_at")
        or run_record.get("created_at")
        or summary.get("verified_at")
    )
    if isinstance(verified_at_raw, datetime):
        dt = verified_at_raw if verified_at_raw.tzinfo is not None else verified_at_raw.replace(tzinfo=timezone.utc)
        verified_at = dt.isoformat()
    elif isinstance(verified_at_raw, str) and verified_at_raw.strip():
        verified_at = verified_at_raw.strip()
    else:
        verified_at = datetime.now(timezone.utc).isoformat()

    return {
        "schema_version": BROWSER_EVIDENCE_SCHEMA_VERSION,
        "run_id": str(run_record.get("run_id") or ""),
        "tab_id": str(run_record.get("tab_id") or ""),
        "worktree_key": str(run_record.get("worktree_key") or ""),
        "target_url": str(run_record.get("target_url") or ""),
        "final_url": str(run_record.get("final_url") or ""),
        "verdict": str(run_record.get("verdict") or "error"),
        "console_error_cnt": max(0, console_error_cnt),
        "network_error_cnt": max(0, network_error_cnt),
        "network_5xx_cnt": max(0, network_5xx_cnt),
        "assertions_total": assertions_total,
        "assertions_passed": assertions_passed,
        "failed_reasons": failed_reasons,
        "screenshot_path": str(run_record.get("screenshot_path") or ""),
        "evidence_dir": str(run_record.get("evidence_dir") or ""),
        "duration_ms": duration_ms,
        "verified_at": verified_at,
    }


def _write_evidence_files(
    runtime_root: Path,
    run_id: str,
    *,
    snapshot_text: str,
    console_records: Sequence[Mapping[str, Any]],
    network_records: Sequence[Mapping[str, Any]],
    screenshot_bytes: bytes | None,
) -> tuple[str, str]:
    """Write ``0o600`` verification evidence files under ``<runtime_root>/browser/evidence/<run_id>/``."""
    base_dir = Path(runtime_root) / "browser" / "evidence" / run_id
    base_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(base_dir, 0o700)

    def _write_private(path: Path, data: bytes) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    _write_private(base_dir / "snapshot.txt", snapshot_text.encode("utf-8"))
    _write_private(
        base_dir / "console.json",
        json.dumps(list(console_records), indent=2, ensure_ascii=False).encode("utf-8"),
    )
    _write_private(
        base_dir / "network.json",
        json.dumps(list(network_records), indent=2, ensure_ascii=False).encode("utf-8"),
    )
    screenshot_path = ""
    if screenshot_bytes is not None:
        shot_file = base_dir / "fullpage.png"
        _write_private(shot_file, screenshot_bytes)
        screenshot_path = str(shot_file)
    return str(base_dir), screenshot_path


async def run_verification(
    *,
    driver: BrowserDriver,
    session_key: str,
    tab_id: str,
    target_url: str,
    runtime_root: Path,
    worktree_key: str = "default",
    task_id: str | None = None,
    allowed_hosts: Sequence[str] = (),
    external_web: bool = False,
    expect_no_console_errors: bool = True,
    expect_no_5xx: bool = True,
    assertions: Sequence[Mapping[str, Any]] = (),
    full_page: bool = True,
    persist_db: bool = False,
    db_tab_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Navigate/inspect ``target_url``, collect AX + Console + Network + screenshot, and persist evidence."""
    started = time.monotonic()
    run_id = f"bvr_{secrets.token_hex(6)}"

    url_check = validate_url(target_url, allowed_hosts=allowed_hosts, external_web=external_web)
    if not url_check.allowed:
        return {
            "ok": False,
            "run_id": run_id,
            "verdict": "error",
            "code": url_check.code,
            "message": url_check.message,
        }

    final_url = url_check.normalized_url
    screenshot_bytes: bytes | None = None
    try:
        nav = await driver.navigate(session_key, tab_id, url_check.normalized_url)
        final_url = nav.url
        raw_snap = await driver.snapshot(session_key, tab_id)
        final_url = raw_snap.url
        snap = build_snapshot(url=raw_snap.url, title=raw_snap.title, raw_elements=raw_snap.elements)
        console_entries = await driver.get_console_entries(session_key, tab_id, level="all", since_seq=0, limit=500)
        network_entries = await driver.get_network_entries(session_key, tab_id, since_seq=0, limit=500)
        try:
            screenshot_bytes = await driver.screenshot(session_key, tab_id, full_page=full_page)
        except BrowserDriverError as exc:
            logger.warning("Verification screenshot failed for %s: %s", run_id, exc.message)
    except BrowserDriverError as exc:
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        return {
            "ok": False,
            "run_id": run_id,
            "verdict": "error",
            "code": exc.code,
            "message": exc.message,
            "target_url": target_url,
            "final_url": final_url,
            "duration_ms": duration_ms,
        }

    console_errors = [e for e in console_entries if e.level in ("error", "pageerror")]
    network_errors = [
        e for e in network_entries
        if bool(e.error_text) or (e.status_code is not None and e.status_code >= 400)
    ]
    network_5xx = [
        e for e in network_entries
        if bool(e.error_text) or (e.status_code is not None and e.status_code >= 500)
    ]

    assertion_results = evaluate_assertions(snap, assertions)
    assertions_total = len(assertion_results)
    assertions_passed = sum(1 for item in assertion_results if item["passed"])

    failed_reasons: list[str] = []
    if expect_no_console_errors and console_errors:
        failed_reasons.append(f"{len(console_errors)} console error(s)")
    if expect_no_5xx and network_5xx:
        failed_reasons.append(f"{len(network_5xx)} network 5xx/failed request(s)")
    for item in assertion_results:
        if not item["passed"]:
            failed_reasons.append(f"assertion {item['kind']}: {item['detail']}")

    verdict = "fail" if failed_reasons else "pass"

    fenced_console, _ = fence_console_entries(console_entries, url=final_url)
    fenced_network, _ = fence_network_entries(network_errors, url=final_url)

    evidence_dir, screenshot_path = await asyncio.to_thread(
        _write_evidence_files,
        runtime_root,
        run_id,
        snapshot_text=snap.fenced_text,
        console_records=[e.to_dict() for e in console_entries],
        network_records=[e.to_dict() for e in network_entries],
        screenshot_bytes=screenshot_bytes,
    )

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    verified_at = datetime.now(timezone.utc).isoformat()
    summary = {
        "failed_reasons": failed_reasons,
        "element_count": len(snap.elements),
        "console_total": len(console_entries),
        "console_error_cnt": len(console_errors),
        "network_total": len(network_entries),
        "network_error_cnt": len(network_errors),
        "network_5xx_cnt": len(network_5xx),
        "assertions_total": assertions_total,
        "assertions_passed": assertions_passed,
        "assertions": assertion_results,
        "verified_at": verified_at,
    }

    db_row: dict[str, Any] | None = None
    if persist_db:
        from ...db import embedded_browser as db_embedded

        db_row = await db_embedded.create_verification_run(
            run_id=run_id,
            tab_id=db_tab_id or tab_id,
            worktree_key=worktree_key,
            task_id=task_id,
            target_url=target_url,
            final_url=final_url,
            verdict=verdict,
            console_error_cnt=len(console_errors),
            network_error_cnt=len(network_errors),
            expect_no_console=expect_no_console_errors,
            expect_no_5xx=expect_no_5xx,
            evidence_dir=evidence_dir,
            screenshot_path=screenshot_path,
            summary_json=summary,
            duration_ms=duration_ms,
            pool=pool,
        )

    evidence_source: Mapping[str, Any] = db_row if db_row is not None else {
        "run_id": run_id,
        "tab_id": db_tab_id or tab_id,
        "worktree_key": worktree_key,
        "target_url": target_url,
        "final_url": final_url,
        "verdict": verdict,
        "console_error_cnt": len(console_errors),
        "network_error_cnt": len(network_errors),
        "network_5xx_cnt": len(network_5xx),
        "assertions_total": assertions_total,
        "assertions_passed": assertions_passed,
        "failed_reasons": failed_reasons,
        "evidence_dir": evidence_dir,
        "screenshot_path": screenshot_path,
        "duration_ms": duration_ms,
        "verified_at": verified_at,
        "summary": summary,
    }
    browser_verification_evidence = build_browser_verification_evidence(evidence_source)

    return {
        "ok": True,
        "run_id": run_id,
        "tab_id": db_tab_id or tab_id,
        "worktree_key": worktree_key,
        "target_url": target_url,
        "final_url": final_url,
        "verdict": verdict,
        "failed_reasons": failed_reasons,
        "console_error_cnt": len(console_errors),
        "network_error_cnt": len(network_errors),
        "network_5xx_cnt": len(network_5xx),
        "assertions_total": assertions_total,
        "assertions_passed": assertions_passed,
        "assertions": assertion_results,
        "evidence_dir": evidence_dir,
        "screenshot_path": screenshot_path,
        "duration_ms": duration_ms,
        "verified_at": browser_verification_evidence["verified_at"],
        "fenced_snapshot": snap.fenced_text,
        "fenced_console": fenced_console,
        "fenced_network": fenced_network,
        "summary": summary,
        "browser_verification_evidence": browser_verification_evidence,
    }
