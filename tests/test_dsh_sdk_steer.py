"""The sdk path's steer mailbox and its pull-only endpoint (looper/agents/runtimes/dsh_sdk/steer.py).

The token the model's process holds can fetch the session's own messages and name ids to hand back; it can never
enqueue. These tests pin that, the resend, the confirmation rule and the token's lifetime. The plugin that uses the
endpoint is tested against it in test_dsh_sdk_plugins_node.py."""

from __future__ import annotations

import json

import pytest

from looper.agents.runtimes.dsh_sdk import steer


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _service():
    service = steer.SteerService()
    service.listen("http://127.0.0.1:9")
    return service


def _call(service, mailbox, method, path, body=b"", token=None):
    return service.handle(method, path, f"Bearer {token or mailbox.token}", body)


def test_a_queued_message_is_offered_until_looper_confirms_it():
    clock = Clock()
    box = steer.SteerMailbox("s1", clock=clock, resend_after_s=5)
    assert box.offer("m1", "do the other thing")
    assert box.pull() == [{"id": "m1", "text": "do the other thing"}]
    assert box.pull() == []  # just pulled: not offered again at once
    clock.now += 5
    assert box.pull() == [{"id": "m1", "text": "do the other thing"}]  # nobody confirmed it: resend
    assert box.confirm("m1") is True and box.confirm("m1") is False
    clock.now += 60
    assert box.pull() == [] and box.unconfirmed() == []


def test_the_endpoint_pull_marks_nothing_delivered_only_looper_does():
    service = _service()
    box = service.open("s1")
    box.offer("m1", "x")
    status, answer = _call(service, box, "GET", steer.STEER_PATH)
    assert (status, answer) == (200, {"messages": [{"id": "m1", "text": "x"}]})
    assert box.state("m1") is steer.State.PULLED  # fetched is not delivered
    assert box.unconfirmed() == [("m1", "x")]


def test_a_token_reads_only_its_own_sessions_messages():
    service = _service()
    one, two = service.open("s1"), service.open("s2")
    one.offer("m1", "for one")
    two.offer("m2", "for two")
    assert _call(service, one, "GET", steer.STEER_PATH)[1] == {"messages": [{"id": "m1", "text": "for one"}]}
    assert _call(service, two, "GET", steer.STEER_PATH)[1] == {"messages": [{"id": "m2", "text": "for two"}]}


def test_the_endpoint_has_no_route_that_enqueues():
    service = _service()
    box = service.open("s1")
    attempts = [("POST", steer.STEER_PATH, json.dumps({"text": "injected", "id": "evil"}).encode()),
                ("PUT", steer.STEER_PATH, b'{"text":"injected"}'),
                ("POST", steer.RETURN_PATH, json.dumps({"text": "injected", "ids": []}).encode()),
                ("POST", "/api/agent/v1/ops/send_message", b'{"text":"injected"}'),
                ("POST", steer.STEER_PATH + "/offer", b'{"text":"injected"}'),
                ("GET", "/api/agent/v1/tools", b"")]
    for method, path, body in attempts:
        status, _ = _call(service, box, method, path, body)
        assert status in (200, 400, 404), (method, path)
    assert box.unconfirmed() == [] and box.pull() == []  # nothing got in
    assert box.state("evil") is None


def test_handing_back_names_ids_only_and_only_those_still_waiting():
    service = _service()
    box = service.open("s1")
    returned = []
    box.on_returned = lambda message_id, text: returned.append((message_id, text))
    box.offer("m1", "one")
    box.offer("m2", "two")
    box.pull()
    box.confirm("m2")
    status, answer = _call(service, box, "POST", steer.RETURN_PATH, json.dumps({"ids": ["m1", "m2", "nope"]}).encode())
    assert (status, answer) == (200, {"returned": ["m1"]})  # m2 was applied, "nope" was never offered
    assert returned == [("m1", "one")]
    assert box.pull() == [] and box.state("m1") is steer.State.RETURNED


@pytest.mark.parametrize("body", [b"", b"[]", b'{"ids": "m1"}', b'{"ids": [1]}', b'{"ids": [""]}', b"not json",
                                  json.dumps({"ids": ["m"] * (steer.MAX_IDS + 1)}).encode()])
def test_a_malformed_return_is_refused(body):
    service = _service()
    box = service.open("s1")
    assert _call(service, box, "POST", steer.RETURN_PATH, body)[0] == 400


def test_an_unknown_wrong_or_revoked_token_is_refused_and_never_falls_through():
    service = _service()
    box = service.open("s1")
    box.offer("m1", "x")
    assert service.claims(f"Bearer {steer.TOKEN_PREFIX}whatever") and not service.claims("Bearer lmr_other")
    assert service.claims(None) is False
    assert _call(service, box, "GET", steer.STEER_PATH, token=steer.TOKEN_PREFIX + "wrong")[0] == 401
    assert service.handle("GET", steer.STEER_PATH, None, b"")[0] == 401
    service.close(box)
    assert _call(service, box, "GET", steer.STEER_PATH)[0] == 401  # the token died with its session
    assert box.offer("m2", "late") is False  # a closed mailbox takes nothing


def test_offer_refuses_empty_and_repeated_ids():
    box = steer.SteerMailbox("s1")
    assert box.offer("m1", "x") and not box.offer("m1", "again") and not box.offer("", "x") and not box.offer("m2", " ")


def test_a_non_loopback_address_leaves_steering_off():
    service = steer.SteerService()
    assert service.listen("http://10.1.2.3:8765") is False and not service.ready
    assert service.listen("http://127.0.0.1:8765") is True and service.ready
    assert service.listen("https://127.0.0.1:8765") is False and not service.ready


def test_the_service_is_absent_until_enabled():
    assert steer.current() is None
    try:
        assert steer.enable() is steer.enable() and steer.current() is not None
    finally:
        steer.disable()
    assert steer.current() is None


@pytest.mark.parametrize("host,expected", [("127.0.0.1", True), ("localhost", True), ("::1", True),
                                           ("0.0.0.0", False), ("", False), ("::", False), ("192.0.2.7", False)])
def test_steering_is_only_offered_on_a_loopback_bind(host, expected):
    assert steer.loopback_bind(host) is expected


@pytest.mark.parametrize("host,expected", [("127.0.0.1", True), ("localhost", True), ("::1", True),
                                           ("0.0.0.0", False), ("::", False), ("", False), ("192.0.2.7", False)])
def test_the_server_starts_steering_only_on_a_loopback_bind(host, expected):
    # serve.py hands over its own local address, which is loopback even for a wildcard bind, so the bind check alone
    # keeps a wider listener from carrying the token endpoint.
    from looper.agents.serve import _local_url
    service = steer.enable()
    try:
        assert steer.listen_for_bind(host, _local_url(host, 8765)) is expected
        assert service.ready is expected
    finally:
        steer.disable()


def test_no_steering_starts_while_the_service_is_absent():
    assert steer.current() is None and steer.listen_for_bind("127.0.0.1", "http://127.0.0.1:8765") is False


def test_the_server_calls_the_loopback_gate():
    import inspect
    from looper.agents import serve
    assert "sdk_steer.listen_for_bind(host," in inspect.getsource(serve._run_agent_system_watched)
