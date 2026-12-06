"""The sdk path's admission gateway: who is admitted, when, with what, and what is metered.

A local synthetic Messages endpoint stands in for the provider; no model is called. The installed-dsh version (the
real process, ``ps -E`` in the model's shell) is tests/test_dsh_sdk_gateway_installed.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import httpx
import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk.gateway import SdkGateway, UsageSniffer
from looper.agents.runtimes.dsh_sdk.process import SdkProcess, ResourceClass
from tests.dsh_installed_stand_in import MessagesServer, Reply

REAL_KEY = "provider-key-that-must-stay-here"
MODEL = "deepseek-flash"
TOOLS = ("bash", "read")


@pytest.fixture
def gateway():
    server = SdkGateway()
    yield server
    server.close()


def _register(gateway, upstream, session="s1", *, open_turn=lambda: True, **extra):
    return gateway.register(session, upstream=upstream.url, api_key=REAL_KEY, model=MODEL, tools=TOOLS,
                            turn_open=open_turn, **extra)


def _post(grant, *, token=None, path="/v1/messages", body=None, headers=None, base=None):
    payload = {"model": MODEL, "messages": [], "tools": [{"name": "read"}]} if body is None else body
    url = (base or grant.base_url) + path
    sent = {"x-api-key": grant.token if token is None else token, **(headers or {})}
    with httpx.Client(timeout=10, trust_env=False) as client:
        return client.post(url, content=json.dumps(payload), headers=sent)


def _reason(response):
    return response.json()["error"]["reason"]


def test_an_admitted_request_is_forwarded_with_the_provider_key_and_never_the_token(gateway):
    with MessagesServer([["hello"]]) as upstream:
        grant = _register(gateway, upstream)
        response = _post(grant)
    assert response.status_code == 200 and "hello" in response.text
    [seen] = upstream.requests
    assert seen["api_key"] == REAL_KEY and seen["path"] == "/v1/messages"
    assert grant.token not in json.dumps(seen)
    assert REAL_KEY not in response.text and REAL_KEY not in str(dict(response.headers))


@pytest.mark.parametrize("session, token", [("s1", "wrong"), ("s1", ""), ("nobody", "x")])
def test_a_missing_or_wrong_token_is_refused_and_the_upstream_sees_nothing(gateway, session, token):
    with MessagesServer([["hello"]]) as upstream:
        grant = _register(gateway, upstream)
        base = grant.base_url.replace("/s/s1", f"/s/{session}")
        response = _post(grant, token=token, base=base, headers=None if token else {"x-api-key": ""})
    assert response.status_code == 401 and _reason(response) == "unauthorized"
    assert upstream.requests == []


def test_another_sessions_token_is_refused_and_does_not_spend_the_owners_requests(gateway):
    with MessagesServer([["a"], ["b"]]) as upstream:
        first = _register(gateway, upstream, "s1", max_requests=1)
        second = _register(gateway, upstream, "s2")
        crossed = _post(first, token=second.token)
        assert crossed.status_code == 401 and _reason(crossed) == "unauthorized"
        assert gateway.usage("s1")["requests"] == 0
        assert _post(first).status_code == 200
    assert len(upstream.requests) == 1


def test_a_bearer_token_is_checked_like_the_api_key_header(gateway):
    with MessagesServer([["x"]]) as upstream:
        grant = _register(gateway, upstream)
        refused = _post(grant, token="", headers={"x-api-key": "", "authorization": "Bearer wrong"})
        admitted = httpx.post(grant.base_url + "/v1/messages", headers={"authorization": f"Bearer {grant.token}"},
                              content=json.dumps({"model": MODEL, "messages": []}), timeout=10, trust_env=False)
    assert refused.status_code == 401 and admitted.status_code == 200


def test_a_request_with_no_turn_in_progress_is_refused_and_nothing_leaves(gateway):
    turn = {"open": False}
    with MessagesServer([["x"], ["y"]]) as upstream:
        grant = _register(gateway, upstream, open_turn=lambda: turn["open"])
        refused = _post(grant)
        assert refused.status_code == 403 and _reason(refused) == "no_turn"
        assert upstream.requests == []
        turn["open"] = True
        assert _post(grant).status_code == 200
        turn["open"] = False  # the turn ended: a process that opens one of its own gets nothing
        assert _reason(_post(grant)) == "no_turn"
    assert len(upstream.requests) == 1
    meter = gateway.usage("s1")
    assert meter["requests"] == 1 and meter["refused"] == {"no_turn": 2}


def test_a_question_about_the_turn_that_fails_is_a_refusal(gateway):
    def broken():
        raise RuntimeError("manager gone")

    with MessagesServer([["x"]]) as upstream:
        grant = _register(gateway, upstream, open_turn=broken)
        assert _reason(_post(grant)) == "no_turn"
    assert upstream.requests == []


def test_a_refusal_is_a_status_dsh_does_not_retry(gateway):
    """DSH retries 408, 409, 425, 429 and 5xx; every refusal reason maps outside that set."""
    from looper.agents.runtimes.dsh_sdk.gateway import REFUSALS

    retried = {408, 409, 425, 429, 500, 502, 503, 504, 529}
    assert {reason for reason, (status, _) in REFUSALS.items() if status in retried} == set()
    assert all(isinstance(message, str) and message for _, message in REFUSALS.values())


def test_a_revoked_session_is_refused_at_once(gateway):
    with MessagesServer([["x"]]) as upstream:
        grant = _register(gateway, upstream)
        gateway.revoke("s1")
        refused = _post(grant)
    assert refused.status_code == 403 and _reason(refused) == "revoked"
    assert upstream.requests == []


def test_a_session_past_its_lifetime_is_refused(gateway):
    now = [100.0]
    clocked = SdkGateway(clock=lambda: now[0])
    try:
        with MessagesServer([["x"]]) as upstream:
            grant = _register(clocked, upstream, ttl_s=10)
            now[0] = 111.0
            assert _reason(_post(grant)) == "revoked"
    finally:
        clocked.close()


def test_the_request_limit_is_enforced_here_too(gateway):
    with MessagesServer([["a"], ["b"], ["c"]]) as upstream:
        grant = _register(gateway, upstream, max_requests=2)
        assert [_post(grant).status_code for _ in range(2)] == [200, 200]
        refused = _post(grant)
    assert refused.status_code == 402 and _reason(refused) == "request_limit"
    assert len(upstream.requests) == 2


def test_the_request_must_be_the_sessions_model_path_and_tools(gateway):
    with MessagesServer([["a"]]) as upstream:
        grant = _register(gateway, upstream)
        assert _reason(_post(grant, body={"model": "other", "messages": []})) == "model"
        assert _reason(_post(grant, body={"model": MODEL, "tools": [{"name": "schedule_create"}]})) == "tool"
        assert _reason(_post(grant, body={"model": MODEL, "tools": ["bash"]})) == "tool"
        assert _post(grant, path="/v1/models").status_code == 404
        assert _reason(_post(grant, body=[1])) == "body"
        with httpx.Client(trust_env=False, timeout=10) as client:
            assert client.get(grant.base_url + "/v1/messages", headers={"x-api-key": grant.token}).status_code == 403
        assert upstream.requests == []
        assert _post(grant, body={"model": MODEL, "messages": []}).status_code == 200  # no tools at all is fine


def test_a_browser_request_and_a_wrong_host_are_refused(gateway):
    with MessagesServer([["a"]]) as upstream:
        grant = _register(gateway, upstream)
        assert _post(grant, headers={"origin": "http://evil.example"}).status_code == 403
        assert _post(grant, headers={"host": "evil.example"}).status_code == 403
    assert upstream.requests == []


def test_usage_is_attributed_to_the_session_that_made_the_request(gateway, monkeypatch):
    # The client can read the full response before the gateway settles its usage.
    settled = threading.Semaphore(0)
    settle = gateway._settle

    def settle_and_signal(grant, sniffer, response):
        settle(grant, sniffer, response)
        settled.release()

    monkeypatch.setattr(gateway, "_settle", settle_and_signal)
    with MessagesServer([Reply(["a"], usage={"input": 100, "output": 7, "cache_read": 3, "cache_write": 1}),
                         Reply(["b"], usage={"input": 40, "output": 9}),
                         Reply(["c"], usage={"input": 5, "output": 2})]) as upstream:
        first = _register(gateway, upstream, "s1")
        second = _register(gateway, upstream, "s2")
        for grant in (first, second, first):
            assert _post(grant).status_code == 200
    for _ in range(3):
        assert settled.acquire(timeout=5), "gateway did not settle an accepted request"
    one, two = gateway.usage("s1"), gateway.usage("s2")
    assert (one["requests"], one["completed"], one["input_tokens"], one["output_tokens"]) == (2, 2, 105, 9)
    assert (one["cache_read_tokens"], one["cache_write_tokens"]) == (3, 1)
    assert (two["requests"], two["input_tokens"], two["output_tokens"]) == (1, 40, 9)
    assert gateway.usage("nobody") is None


def test_a_cut_response_leaves_its_usage_incomplete(gateway):
    with MessagesServer([Reply(["a"], usage={"input": 100, "output": 7}, cut=True)]) as upstream:
        grant = _register(gateway, upstream)
        try:
            _post(grant)
        except httpx.HTTPError:
            pass
    meter = gateway.usage("s1")
    assert meter["incomplete"] == 1 and meter["completed"] == 0 and meter["input_tokens"] == 0


def test_a_provider_error_passes_through_and_is_counted(gateway):
    with MessagesServer([Reply([], status=429)]) as upstream:
        grant = _register(gateway, upstream)
        response = _post(grant)
    assert response.status_code == 429 and gateway.usage("s1")["upstream_errors"] == 1


def test_a_provider_error_and_a_retry_after_it_both_count_toward_the_request_limit(gateway):
    with MessagesServer([Reply([], status=429), Reply([], status=503), ["fine"]]) as upstream:
        grant = _register(gateway, upstream, max_requests=2)
        assert [_post(grant).status_code for _ in range(2)] == [429, 503]
        refused = _post(grant)
    assert refused.status_code == 402 and _reason(refused) == "request_limit"
    assert len(upstream.requests) == 2 and gateway.usage("s1")["requests"] == 2


def test_an_unreachable_provider_is_a_bad_gateway_and_never_a_direct_connection(gateway):
    grant = gateway.register("s1", upstream="http://127.0.0.1:9", api_key=REAL_KEY, model=MODEL, tools=TOOLS,
                             turn_open=lambda: True)
    response = _post(grant)
    assert response.status_code == 502 and REAL_KEY not in response.text


def test_the_key_and_the_token_are_not_in_a_grants_repr(gateway):
    with MessagesServer([["a"]]) as upstream:
        grant = _register(gateway, upstream)
        text = repr(grant)
    assert REAL_KEY not in text and grant.token not in text


def test_a_session_id_is_registered_once_and_ids_cannot_break_the_path(gateway):
    with MessagesServer([["a"]]) as upstream:
        _register(gateway, upstream)
        with pytest.raises(ValueError):
            _register(gateway, upstream)
        with pytest.raises(ValueError):
            _register(gateway, upstream, "a/b")
        with pytest.raises(ValueError):
            gateway.register("s9", upstream="file:///etc/passwd", api_key=REAL_KEY, model=MODEL, tools=TOOLS,
                             turn_open=lambda: True)


def test_each_registration_has_its_own_token_and_the_base_url_names_the_session(gateway):
    with MessagesServer([]) as upstream:
        a, b = _register(gateway, upstream, "s1"), _register(gateway, upstream, "s2")
    assert a.token != b.token and a.token.startswith("sdkgw_")
    assert a.base_url.endswith("/s/s1") and a.base_url.startswith("http://127.0.0.1:")


# --- usage reading ----------------------------------------------------------------------------------------------


def test_the_sniffer_reads_a_stream_in_arbitrary_chunks_and_a_json_body():
    wire = ("event: message_start\ndata: " + json.dumps({"type": "message_start", "message": {"usage": {
        "input_tokens": 11, "output_tokens": 0, "cache_read_input_tokens": 2}}}) + "\n\n"
            "event: message_delta\ndata: " + json.dumps({"type": "message_delta", "usage": {"output_tokens": 5}})
            + "\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n").encode()
    sniffer = UsageSniffer(True)
    for index in range(0, len(wire), 7):
        sniffer.feed(wire[index:index + 7])
    assert sniffer.finish() == {"input_tokens": 11, "output_tokens": 5, "cache_read_input_tokens": 2}
    cut = UsageSniffer(True)
    cut.feed(wire[:wire.index(b"event: message_stop")])
    assert cut.finish() is None
    body = UsageSniffer(False)
    body.feed(json.dumps({"usage": {"input_tokens": 3, "output_tokens": 4}}).encode())
    assert body.finish() == {"input_tokens": 3, "output_tokens": 4}
    junk = UsageSniffer(False)
    junk.feed(b"not json")
    assert junk.finish() is None


# --- the token channel ------------------------------------------------------------------------------------------

_CHILD = (
    "import json, os, sys\n"
    "fd = int(os.environ.pop('LOOPER_GATEWAY_FD', '-1'))\n"
    "data = b''\n"
    "while True:\n"
    "    chunk = os.read(fd, 100)\n"
    "    if not chunk: break\n"
    "    data += chunk\n"
    "os.close(fd)\n"
    "try:\n"
    "    os.fstat(fd); still = True\n"
    "except OSError:\n"
    "    still = False\n"
    "open(sys.argv[1], 'w').write(json.dumps({'token': data.decode(), 'open': still, 'env': dict(os.environ)}))\n"
)


def test_the_token_reaches_the_child_over_an_inherited_pipe_and_not_in_its_environment(tmp_path):
    report = tmp_path / "report.json"
    secret = b"sdkgw_" + b"t" * 40
    process = SdkProcess(session_id="s1", argv=[sys.executable, "-c", _CHILD, str(report)], cwd=tmp_path,
                         env={"PATH": os.defpath}, stderr_path=tmp_path / "stderr.log", runtime_root=tmp_path,
                         resource_class=ResourceClass.WORKER, secret=secret)
    process.proc.wait(20)
    seen = json.loads(report.read_text())
    assert seen["token"] == secret.decode()
    assert secret.decode() not in json.dumps(seen["env"])
    assert seen["open"] is False
    assert "LOOPER_GATEWAY_FD" not in seen["env"]  # the child removed it; the parent only ever set the number
    process.close()


def test_a_secret_must_fit_the_pipe_and_a_launch_without_one_has_no_channel(tmp_path):
    with pytest.raises(ValueError):
        SdkProcess(session_id="s2", argv=[sys.executable, "-c", "pass"], cwd=tmp_path, env={"PATH": os.defpath},
                   stderr_path=tmp_path / "e.log", runtime_root=tmp_path, resource_class=ResourceClass.WORKER,
                   secret=b"x" * 5000)
    report = tmp_path / "plain.json"
    process = SdkProcess(session_id="s3", argv=[sys.executable, "-c",
                         "import os,sys,json; open(sys.argv[1],'w').write(json.dumps(sorted(os.environ)))", str(report)],
                         cwd=tmp_path, env={"PATH": os.defpath}, stderr_path=tmp_path / "e2.log",
                         runtime_root=tmp_path, resource_class=ResourceClass.WORKER)
    process.proc.wait(20)
    assert "LOOPER_GATEWAY_FD" not in json.loads(report.read_text())
    process.close()


# --- composition ------------------------------------------------------------------------------------------------


def _compose(tmp_path, **extra):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    return sdk.compose(root=tmp_path / "proc", role="worker", route="deepseek-official", model=MODEL,
                       base_url="http://127.0.0.1:1/s/s1", workspace=work,
                       inherited={"PATH": os.defpath}, **extra)


def test_a_gateway_launch_has_no_key_in_its_environment_and_refuses_one(tmp_path):
    composition = _compose(tmp_path, gateway=True)
    assert composition.gateway and sdk.KEY_ENV not in composition.env
    rows = {row["insert"][0]["id"]: row["insert"][0] for row in composition.patch if "insert" in row}
    assert rows[sdk.LOOPER_PLUGIN_IDS["gateway"]]["config"] == {"keyEnv": sdk.KEY_ENV}
    assert "sdkgw_" not in json.dumps(composition.patch) and REAL_KEY not in json.dumps(composition.patch)
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path / "again", gateway=True, binding={sdk.KEY_ENV: REAL_KEY})


def test_a_launch_without_a_gateway_is_the_launch_it_was(tmp_path):
    plain = _compose(tmp_path, binding={sdk.KEY_ENV: REAL_KEY})
    assert not plain.gateway and plain.env[sdk.KEY_ENV] == REAL_KEY
    assert sdk.LOOPER_PLUGIN_IDS["gateway"] not in json.dumps(plain.patch)


def test_a_gateway_notice_on_stderr_is_the_inactive_entry_refusal():
    composition = sdk.SdkComposition.__new__(sdk.SdkComposition)
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="LOOPER_GATEWAY_DENY_ALL: the gateway channel is not inherited")


def test_concurrent_registration_and_requests_keep_sessions_apart(gateway):
    with MessagesServer([Reply(["x"], usage={"input": 1, "output": 1})] * 8) as upstream:
        grants = [_register(gateway, upstream, f"c{i}") for i in range(4)]
        results = []

        def go(grant):
            results.append(_post(grant).status_code)

        threads = [threading.Thread(target=go, args=(g,)) for g in grants for _ in range(2)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
    assert results == [200] * 8
    assert [gateway.usage(f"c{i}")["requests"] for i in range(4)] == [2, 2, 2, 2]
