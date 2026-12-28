"""PostgreSQL integration tests for N2 Track A: Migration 2930 and browser evidence contract gate."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

from looper.agents import acceptance_evidence, contract_gates
from looper.agents.browser import browser_settings
from looper.agents.browser.driver import FakeBrowserDriver, FakePage
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.verifier import run_verification
from looper.agents.ops.clients import ClientOps
from looper.db import contract_gates as db_contract_gates
from looper.db import embedded_browser as db_embedded
from looper.db.migrations import browser_verification_evidence_gate
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def test_migration_2930_pending_idempotent_and_rollback() -> None:
    async def scenario(pool: asyncpg.Pool) -> None:
        async with pool.acquire() as conn:
            assert await browser_verification_evidence_gate.pending(conn) is False
            assert await browser_verification_evidence_gate.apply(conn, sql="", state="fresh") is False

            # Rollback removes the 4 columns, constraints, and index cleanly.
            await conn.execute(browser_verification_evidence_gate.rollback_ddl)
            assert await browser_verification_evidence_gate.pending(conn) is True

            # Re-apply restores schema cleanly and becomes non-pending again.
            applied = await browser_verification_evidence_gate.apply(conn, sql="", state="fresh")
            assert applied is True
            assert await browser_verification_evidence_gate.pending(conn) is False

    run_db(scenario)


def test_server_side_authoritative_backfill_prevents_spoofing_and_enforces_gate(tmp_path: Path) -> None:
    async def scenario(pool: asyncpg.Pool) -> None:
        # 1. Create an embedded tab and run a real FAILING verification persisted to DB.
        tab = await db_embedded.create_tab(
            worktree_key="wt/n2-track-a",
            current_url="http://127.0.0.1:3000/checkout",
            page_title="Checkout",
            pool=pool,
        )
        page = FakePage(
            url="http://127.0.0.1:3000/checkout",
            title="Checkout",
            elements=[ElementFacts(ref="e1", role="button", tag="button", name="Pay")],
        )
        driver = FakeBrowserDriver({"http://127.0.0.1:3000/checkout": page})
        nav = await driver.open_tab("sess", "http://127.0.0.1:3000/checkout")
        driver.emit_console(nav.tab_id, level="error", message_text="TypeError: failed to render")
        driver.emit_network(nav.tab_id, method="POST", url="http://127.0.0.1:3000/api/pay", status_code=502)

        fail_run = await run_verification(
            driver=driver,
            session_key="sess",
            tab_id=nav.tab_id,
            target_url="http://127.0.0.1:3000/checkout",
            runtime_root=tmp_path,
            worktree_key="wt/n2-track-a",
            allowed_hosts=("127.0.0.1",),
            assertions=[{"kind": "text_present", "value": "Checkout"}],
            persist_db=True,
            db_tab_id=tab["tab_id"],
            pool=pool,
        )
        assert fail_run["verdict"] == "fail"
        fetched = await db_embedded.get_verification_run(fail_run["run_id"], pool=pool)
        assert fetched is not None and fetched["run_id"] == fail_run["run_id"]

        # 2. Configure repo policy requiring browser verification for web/src/**.
        pol = await db_contract_gates.upsert_repo_merge_policy(
            "foolzzz/looper",
            policy="direct",
            require_browser_verification=True,
            browser_verification_paths=["web/src/**"],
            pool=pool,
        )
        assert pol["require_browser_verification"] is True
        assert pol["browser_verification_paths"] == ["web/src/**"]

        # 3. Attempt to spoof verdict='pass' while referencing the failing run_id.
        spoofed_pkg = await contract_gates.submit_change_package(
            repo="foolzzz/looper",
            branch="codex/n2-track-a-browser-evidence",
            head_sha="abcdef1234567",
            changed_paths=["web/src/checkout.tsx"],
            executed_ci_jobs_count=4,
            ci_green=True,
            review_clean=True,
            browser_verification_run_id=fail_run["run_id"],
            browser_verification_evidence={
                "schema_version": 1,
                "run_id": fail_run["run_id"],
                "verdict": "pass",
                "console_error_cnt": 0,
                "network_5xx_cnt": 0,
            },
            pool=pool,
        )
        # Server MUST overwrite spoofed payload with authoritative DB record.
        assert spoofed_pkg["browser_verification_evidence"]["verdict"] == "fail"
        assert spoofed_pkg["browser_verification_evidence"]["console_error_cnt"] == 1
        assert spoofed_pkg["browser_verification_evidence"]["network_5xx_cnt"] == 1

        res_blocked = await contract_gates.evaluate_merge_gate(spoofed_pkg["package_id"], pool=pool)
        assert res_blocked["gate_decision"] == "blocked"
        assert res_blocked["gate_reasons"] == ["browser_verification_failed"]

        # 4. Unknown run_id is rejected immediately.
        with pytest.raises(contract_gates.ContractGateError) as exc_info:
            await contract_gates.submit_change_package(
                repo="foolzzz/looper",
                branch="codex/n2-track-a-browser-evidence",
                head_sha="abcdef1234567",
                changed_paths=["web/src/checkout.tsx"],
                executed_ci_jobs_count=4,
                ci_green=True,
                review_clean=True,
                browser_verification_run_id="bvr_doesnotexist",
                pool=pool,
            )
        assert exc_info.value.code == "browser_verification_run_not_found"

        # 5. Run a clean passing verification and attach it -> gate passes.
        clean_driver = FakeBrowserDriver({"http://127.0.0.1:3000/checkout": page})
        clean_nav = await clean_driver.open_tab("sess2", "http://127.0.0.1:3000/checkout")
        pass_run = await run_verification(
            driver=clean_driver,
            session_key="sess2",
            tab_id=clean_nav.tab_id,
            target_url="http://127.0.0.1:3000/checkout",
            runtime_root=tmp_path,
            worktree_key="wt/n2-track-a",
            allowed_hosts=("127.0.0.1",),
            assertions=[
                {"kind": "text_present", "value": "Checkout"},
                {"kind": "role_name_present", "role": "button", "name": "Pay"},
            ],
            persist_db=True,
            db_tab_id=tab["tab_id"],
            pool=pool,
        )
        assert pass_run["verdict"] == "pass"

        updated_pkg = await db_contract_gates.attach_browser_verification_evidence(
            spoofed_pkg["package_id"],
            browser_verification_run_id=pass_run["run_id"],
            browser_verification_evidence=pass_run["browser_verification_evidence"],
            pool=pool,
        )
        assert updated_pkg is not None
        assert updated_pkg["browser_verification_run_id"] == pass_run["run_id"]

        res_ok = await contract_gates.evaluate_merge_gate(spoofed_pkg["package_id"], pool=pool)
        assert res_ok["gate_decision"] == "allowed"
        assert res_ok["allowed"] is True

    run_db(scenario)


def test_acceptance_evidence_collect_summary_respects_browser_switches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(pool: asyncpg.Pool) -> None:
        tab = await db_embedded.create_tab(
            worktree_key="wt/acc-ev",
            current_url="http://127.0.0.1:3000/app",
            pool=pool,
        )
        await db_embedded.create_verification_run(
            tab_id=tab["tab_id"],
            worktree_key="wt/acc-ev",
            target_url="http://127.0.0.1:3000/app",
            final_url="http://127.0.0.1:3000/app",
            verdict="pass",
            console_error_cnt=0,
            network_error_cnt=0,
            evidence_dir=str(tmp_path),
            screenshot_path=str(tmp_path / "fullpage.png"),
            summary_json={"network_5xx_cnt": 0, "assertions_total": 1, "assertions_passed": 1},
            pool=pool,
        )

        # Disabled -> None
        monkeypatch.setattr(browser_settings, "_enabled", False)
        monkeypatch.setattr(browser_settings, "_embedded", False)
        assert (
            await acceptance_evidence.collect_browser_verification_summary(
                worktree_key="wt/acc-ev", pool=pool
            )
            is None
        )

        # Enabled -> returns structured evidence
        monkeypatch.setattr(browser_settings, "_enabled", True)
        monkeypatch.setattr(browser_settings, "_embedded", True)
        ev = await acceptance_evidence.collect_browser_verification_summary(
            worktree_key="wt/acc-ev", pool=pool
        )
        assert ev is not None
        assert ev["verdict"] == "pass"
        assert ev["worktree_key"] == "wt/acc-ev"
        assert ev["assertions_passed"] == 1

    run_db(scenario)


def test_http_v1_contract_gates_and_verify_get_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(pool: asyncpg.Pool) -> None:
        monkeypatch.setattr(browser_settings, "_enabled", True)
        monkeypatch.setattr(browser_settings, "_embedded", True)

        tab = await db_embedded.create_tab(
            worktree_key="wt/http-v1",
            current_url="http://127.0.0.1:3000/v1",
            pool=pool,
        )
        run_row = await db_embedded.create_verification_run(
            tab_id=tab["tab_id"],
            worktree_key="wt/http-v1",
            target_url="http://127.0.0.1:3000/v1",
            final_url="http://127.0.0.1:3000/v1",
            verdict="pass",
            console_error_cnt=0,
            network_error_cnt=0,
            evidence_dir=str(tmp_path),
            screenshot_path=str(tmp_path / "fullpage.png"),
            summary_json={"network_5xx_cnt": 0, "assertions_total": 2, "assertions_passed": 2},
            pool=pool,
        )

        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            auth = _bearer(TOKEN)

            # 1. browser.verify_get returns run + structured evidence
            st, _, body = await _send(
                server,
                "POST /api/v1/browser/verify_get",
                auth,
                json.dumps({"run_id": run_row["run_id"]}),
            )
            assert st == 200, body
            assert body["result"]["run"]["run_id"] == run_row["run_id"]
            assert body["result"]["browser_verification_evidence"]["verdict"] == "pass"

            # 2. contract_gates.policy_set enables require_browser_verification
            st_pol, _, body_pol = await _send(
                server,
                "POST /api/v1/contract_gates/policy_set",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "policy": "direct",
                    "require_browser_verification": True,
                    "browser_verification_paths": ["web/src/**"],
                }),
            )
            assert st_pol == 200, body_pol
            assert body_pol["result"]["policy"]["require_browser_verification"] is True
            assert body_pol["result"]["policy"]["browser_verification_paths"] == ["web/src/**"]

            # 3. contract_gates.package_submit with unknown run_id -> 400 INVALID
            st_bad, _, body_bad = await _send(
                server,
                "POST /api/v1/contract_gates/package_submit",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "branch": "codex/n2-track-a-browser-evidence",
                    "head_sha": "abcdef1234567",
                    "changed_paths": ["web/src/app.tsx"],
                    "executed_ci_jobs_count": 3,
                    "ci_green": True,
                    "review_clean": True,
                    "browser_verification_run_id": "bvr_missing",
                }),
            )
            assert st_bad == 400, body_bad

            # 4. contract_gates.package_submit with valid run_id -> 200 with backfilled evidence
            st_ok, _, body_ok = await _send(
                server,
                "POST /api/v1/contract_gates/package_submit",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "branch": "codex/n2-track-a-browser-evidence",
                    "head_sha": "abcdef1234567",
                    "changed_paths": ["web/src/app.tsx"],
                    "executed_ci_jobs_count": 3,
                    "ci_green": True,
                    "review_clean": True,
                    "browser_verification_run_id": run_row["run_id"],
                }),
            )
            assert st_ok == 200, body_ok
            pkg = body_ok["result"]["package"]
            assert pkg["browser_verification_run_id"] == run_row["run_id"]
            assert pkg["browser_verification_evidence"]["verdict"] == "pass"

            # 5. contract_gates.evaluate_merge -> allowed
            st_ev, _, body_ev = await _send(
                server,
                "POST /api/v1/contract_gates/evaluate_merge",
                auth,
                json.dumps({"package_id": pkg["package_id"], "enforce": True}),
            )
            assert st_ev == 200, body_ev
            assert body_ev["result"]["gate_decision"] == "allowed"

    run_db(scenario, monkeypatch)
