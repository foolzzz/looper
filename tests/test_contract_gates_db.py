"""PostgreSQL integration tests for M1 Track C Contract Gates and DecisionLedger."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import contract_gates
from looper.agents.broadcast import Broadcaster
from looper.agents.ops.clients import ClientOps
from looper.db import contract_gates as db_contract_gates
from looper.db import digital_employee_autonomy as db_autonomy
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def test_default_off_guard_switch_defaults_false():
    async def check(pool):
        assert await contract_gates.is_enabled(pool=pool) is False
        assert await contract_gates.set_enabled(True, pool=pool) is True
        assert await contract_gates.is_enabled(pool=pool) is True
        assert await contract_gates.set_enabled(None, pool=pool) is False
        assert await contract_gates.is_enabled(pool=pool) is False

    run_db(check)


def test_merge_gate_end_to_end_fake_green_override_and_preapproval_lifecycle():
    async def check(pool):
        broadcaster = Broadcaster()
        sub = broadcaster.subscribe_events("*")
        hook_calls: list[dict] = []

        async def _hook(payload: dict) -> str:
            hook_calls.append(payload)
            return "wi_test12345678"

        # 1. Unconfigured repo defaults to confirm_each.
        default_policy = await contract_gates.get_effective_repo_policy("Foolzzz/Looper", pool=pool)
        assert default_policy["policy"] == "confirm_each"
        assert default_policy["is_default"] is True

        # 2. Fake-green CI (0 executed jobs) is blocked even under direct policy.
        await db_contract_gates.upsert_repo_merge_policy(
            "foolzzz/looper", policy="direct", pool=pool
        )
        fake_green_pkg = await db_contract_gates.submit_change_package(
            repo="foolzzz/looper",
            branch="codex/m1-track-c-contract-gates",
            head_sha="abcdef1234567",
            changed_paths=["looper/agents/contract_gates.py"],
            executed_ci_jobs_count=0,
            ci_green=True,
            review_clean=True,
            pool=pool,
        )
        with pytest.raises(contract_gates.ContractGateBlockedError) as exc_info:
            await contract_gates.assert_merge_allowed(
                fake_green_pkg["package_id"], broadcaster=broadcaster, pool=pool
            )
        assert exc_info.value.details["gate_decision"] == "blocked"
        assert "no_ci_jobs_executed" in exc_info.value.details["gate_reasons"]

        # Verify SSE event contract_gate.blocked was published.
        _, _, sse_ev = sub.get_nowait()
        assert sse_ev["type"] == "contract_gate.blocked"
        assert sse_ev["package_id"] == fake_green_pkg["package_id"]
        assert sse_ev["gate_decision"] == "blocked"

        # 3. security_relevant overrides direct policy -> needs_you + hook + SSE.
        sec_pkg = await db_contract_gates.submit_change_package(
            repo="foolzzz/looper",
            branch="codex/m1-track-c-contract-gates",
            head_sha="1234567abcdef",
            changed_paths=["looper/agents/contract_gates.py"],
            executed_ci_jobs_count=5,
            ci_green=True,
            review_clean=True,
            security_relevant=True,
            pool=pool,
        )
        sec_res = await contract_gates.evaluate_merge_gate(
            sec_pkg["package_id"],
            broadcaster=broadcaster,
            on_needs_you=_hook,
            pool=pool,
        )
        assert sec_res["gate_decision"] == "needs_you"
        assert sec_res["gate_reasons"] == ["security_relevant_change"]
        assert sec_res["package"]["work_item_id"] == "wi_test12345678"
        assert len(hook_calls) == 1
        _, _, sse_sec = sub.get_nowait()
        assert sse_sec["type"] == "contract_gate.blocked"
        assert sse_sec["work_item_id"] == "wi_test12345678"

        # 4. preapproved policy: out-of-scope path marks preapproval exceeded.
        await db_contract_gates.upsert_repo_merge_policy(
            "foolzzz/looper", policy="preapproved", pool=pool
        )
        pre1 = await db_contract_gates.create_merge_preapproval(
            "foolzzz/looper",
            allowed_paths=["looper/agents/**", "tests/**"],
            branch_pattern="codex/*",
            acceptance_criteria="All contract gate tests pass",
            pool=pool,
        )
        out_pkg = await db_contract_gates.submit_change_package(
            repo="foolzzz/looper",
            branch="codex/m1-track-c-contract-gates",
            head_sha="fedcba9876543",
            changed_paths=["looper/agents/contract_gates.py", "web/src/App.tsx"],
            executed_ci_jobs_count=6,
            ci_green=True,
            review_clean=True,
            pool=pool,
        )
        out_res = await contract_gates.evaluate_merge_gate(
            out_pkg["package_id"], broadcaster=broadcaster, pool=pool
        )
        assert out_res["gate_decision"] == "needs_you"
        assert out_res["gate_reasons"] == ["preapproval_paths_exceeded"]
        assert out_res["exceeded_preapproval_id"] == pre1["preapproval_id"]
        reloaded_pre1 = await db_contract_gates.get_merge_preapproval(pre1["preapproval_id"], pool=pool)
        assert reloaded_pre1 is not None and reloaded_pre1["status"] == "exceeded"

        # 5. preapproved policy: in-scope package is allowed, then consumed on merge.
        pre2 = await db_contract_gates.create_merge_preapproval(
            "foolzzz/looper",
            allowed_paths=["looper/agents/**", "tests/**"],
            branch_pattern="codex/*",
            pool=pool,
        )
        in_pkg = await db_contract_gates.submit_change_package(
            repo="foolzzz/looper",
            branch="codex/m1-track-c-contract-gates",
            head_sha="0123456789abc",
            changed_paths=["looper/agents/contract_gates.py", "tests/test_contract_gates.py"],
            executed_ci_jobs_count=6,
            ci_green=True,
            review_clean=True,
            pool=pool,
        )
        in_res = await contract_gates.evaluate_merge_gate(
            in_pkg["package_id"], broadcaster=broadcaster, pool=pool
        )
        assert in_res["gate_decision"] == "allowed"
        assert in_res["allowed"] is True
        assert in_res["preapproval"]["preapproval_id"] == pre2["preapproval_id"]

        merged_pkg = await contract_gates.mark_package_merged(in_pkg["package_id"], pool=pool)
        assert merged_pkg["gate_decision"] == "merged"
        reloaded_pre2 = await db_contract_gates.get_merge_preapproval(pre2["preapproval_id"], pool=pool)
        assert reloaded_pre2 is not None
        assert reloaded_pre2["status"] == "consumed"
        assert reloaded_pre2["consumed_by_pkg_id"] == in_pkg["package_id"]

    run_db(check)


def test_decision_ledger_auto_demotion_persists_and_filters():
    async def check(pool):
        # Seed a manager trust policy at L2_act_notify for pr.merge.
        await db_autonomy.upsert_trust_policy(
            manager_id="manager",
            action_class="pr.merge",
            autonomy_level="L2_act_notify",
            stakes_level="high",
            pool=pool,
        )

        # Without basis ('none'), L2_act_notify must auto-demote to L1_confirm -> escalated_needs_you.
        demoted = await contract_gates.record_and_enforce_decision(
            action_class="pr.merge",
            basis_kind="none",
            manager_id="manager",
            payload_summary={"repo": "foolzzz/looper", "pr": 42},
            pool=pool,
        )
        assert demoted["allowed"] is False
        assert demoted["escalated_needs_you"] is True
        dec = demoted["decision"]
        assert dec["requested_level"] == "L2_act_notify"
        assert dec["level_applied"] == "L1_confirm"
        assert dec["demoted"] is True
        assert dec["demote_reason"] == "no_basis_auto_demote"
        assert dec["outcome"] == "escalated_needs_you"

        # With explicit 'grant' basis, L2_act_notify executes without demotion.
        granted = await contract_gates.record_and_enforce_decision(
            action_class="pr.merge",
            basis_kind="grant",
            basis_ref="mpre_001122334455",
            manager_id="manager",
            pool=pool,
        )
        assert granted["allowed"] is True
        assert granted["decision"]["level_applied"] == "L2_act_notify"
        assert granted["decision"]["demoted"] is False
        assert granted["decision"]["outcome"] == "executed"

        demoted_rows = await db_contract_gates.list_decision_ledger(demoted_only=True, pool=pool)
        assert len(demoted_rows) == 1
        assert demoted_rows[0]["decision_id"] == dec["decision_id"]

    run_db(check)


def test_http_v1_contract_gates_endpoints(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    async def check(pool):
        del pool
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            auth = _bearer(TOKEN)

            # 1. policy_get returns default confirm_each.
            st, _, body = await _send(
                server,
                "POST /api/v1/contract_gates/policy_get",
                auth,
                json.dumps({"repo": "foolzzz/looper"}),
            )
            assert st == 200, body
            assert body["result"]["policy"]["policy"] == "confirm_each"
            assert body["result"]["policy"]["is_default"] is True

            # 2. policy_set (operator-only high-risk write) updates repo policy to preapproved.
            st, _, body = await _send(
                server,
                "POST /api/v1/contract_gates/policy_set",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "policy": "preapproved",
                    "protected_paths": ["looper/db/migrations/**"],
                }),
            )
            assert st == 200, body
            assert body["result"]["policy"]["policy"] == "preapproved"
            assert body["result"]["policy"]["protected_paths"] == ["looper/db/migrations/**"]

            # 3. preapproval_create + preapproval_list.
            st, _, created = await _send(
                server,
                "POST /api/v1/contract_gates/preapproval_create",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "allowed_paths": ["looper/agents/**"],
                    "branch_pattern": "codex/*",
                    "ttl_hours": 48,
                }),
            )
            assert st == 200, created
            pre_id = created["result"]["preapproval"]["preapproval_id"]

            st, _, listed = await _send(
                server,
                "POST /api/v1/contract_gates/preapproval_list",
                auth,
                json.dumps({"repo": "foolzzz/looper", "status": "active"}),
            )
            assert st == 200, listed
            assert any(p["preapproval_id"] == pre_id for p in listed["result"]["preapprovals"])

            # 4. package_submit + evaluate_merge (enforce=True -> 403 blocked when 0 CI jobs).
            st, _, submitted = await _send(
                server,
                "POST /api/v1/contract_gates/package_submit",
                auth,
                json.dumps({
                    "repo": "foolzzz/looper",
                    "branch": "codex/m1-track-c-contract-gates",
                    "head_sha": "abcdef1234567",
                    "changed_paths": ["looper/agents/contract_gates.py"],
                    "executed_ci_jobs_count": 0,
                    "ci_green": True,
                    "review_clean": True,
                }),
            )
            assert st == 200, submitted
            pkg_id = submitted["result"]["package"]["package_id"]

            st, _, blocked = await _send(
                server,
                "POST /api/v1/contract_gates/evaluate_merge",
                auth,
                json.dumps({"package_id": pkg_id, "enforce": True}),
            )
            assert st == 403, blocked
            assert blocked["error"]["code"] == "blocked"

            # 5. preapproval_revoke + decisions_list.
            st, _, revoked = await _send(
                server,
                "POST /api/v1/contract_gates/preapproval_revoke",
                auth,
                json.dumps({"preapproval_id": pre_id}),
            )
            assert st == 200, revoked
            assert revoked["result"]["preapproval"]["status"] == "revoked"

            st, _, decisions = await _send(
                server,
                "POST /api/v1/contract_gates/decisions_list",
                auth,
                json.dumps({"limit": 10}),
            )
            assert st == 200, decisions
            assert isinstance(decisions["result"]["decisions"], list)

    run_db(check, monkeypatch)
