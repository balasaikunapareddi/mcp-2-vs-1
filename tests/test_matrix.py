"""Headline-fact tests for the four-configuration MCP comparison.

Every assertion encodes behavior measured against the pinned SDKs
(mcp==1.30.0 and mcp==2.3.0) while building this project. Where the
measured behavior contradicted the obvious expectation, the test
asserts the measured truth and says so in a comment.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcp_compare.agent import run_agent
from mcp_compare.servers_mgmt import ServerManager, base_url
from mcp_compare.wire import LegacyWire, ModernWire, result_payload

ORDER = {"order_id": "A-1024"}


@pytest.fixture(scope="module")
def mgr(tmp_path_factory) -> ServerManager:
    ledger = tmp_path_factory.mktemp("ledger") / "refund-ledger.json"
    manager = ServerManager(ledger)
    for cfg, idx in (
        ("A", 0), ("A", 1),
        ("B", 0), ("B", 1),
        ("D", 0), ("D", 1),
        ("D-local", 0), ("D-local", 1),
    ):
        manager.start(cfg, idx)
    yield manager
    manager.stop_all()


@pytest.fixture(scope="module")
def ledger_path(mgr: ServerManager) -> Path:
    return mgr.ledger_path


def ledger_count(path: Path) -> int:
    if not path.exists():
        return 0
    return len(json.loads(path.read_text()))


def legacy(port: int, handshake: bool = True) -> LegacyWire:
    wire = LegacyWire(base_url(port))
    if handshake:
        wire.handshake()
    return wire


def modern(port: int) -> ModernWire:
    return ModernWire(base_url(port))


def mrtr_start(wire: ModernWire, amount: float) -> tuple[int, dict]:
    status, _, payload = wire.call_tool(
        "request_refund", {"order_id": "A-1024", "amount": amount}
    )
    return status, (payload or {}).get("result", {})


def mrtr_continue(
    wire: ModernWire, amount: float, state: str, action: str = "accept"
) -> tuple[int, dict | None]:
    response: dict = {"action": action}
    if action == "accept":
        response["content"] = {"confirm": True}
    return wire.call_tool(
        "request_refund",
        {"order_id": "A-1024", "amount": amount},
        input_responses={"refund_confirmation": response},
        request_state=state,
    )


# ---------------------------------------------------------------------------
# Handshake and session behavior
# ---------------------------------------------------------------------------


def test_legacy_stateful_requires_handshake_and_issues_session(mgr):
    wire = legacy(mgr.start("A", 0), handshake=False)
    try:
        status, _, _ = wire.call_tool("get_order_status", ORDER)
        assert status == 400  # no session: the call is rejected outright
        wire.handshake()
        assert wire.session_id  # initialize issued an Mcp-Session-Id
        status, _, payload = wire.call_tool("get_order_status", ORDER)
        assert status == 200
        assert result_payload(payload)["status"] == "shipped"
    finally:
        wire.close()


def test_legacy_stateless_handshakes_but_issues_no_session(mgr):
    # Measured truth: stateless mode removes the session, not the
    # initialize handshake — the 1.x client still performs it.
    wire = legacy(mgr.start("B", 0), handshake=False)
    try:
        wire.handshake()
        assert not wire.session_id
        status, _, payload = wire.call_tool("get_order_status", ORDER)
        assert status == 200
        assert result_payload(payload)["status"] == "shipped"
    finally:
        wire.close()


def test_modern_answers_with_no_handshake_and_no_session_header(mgr):
    wire = modern(mgr.start("D", 0))
    try:
        status, headers, payload = wire.call_tool("get_order_status", ORDER)
        assert status == 200
        assert "mcp-session-id" not in headers
        assert result_payload(payload)["status"] == "shipped"
    finally:
        wire.close()


def test_business_results_identical_across_eras(mgr):
    seen = {}
    for cfg, make in (
        ("A", lambda p: legacy(p)),
        ("B", lambda p: legacy(p)),
        ("D", lambda p: modern(p)),
    ):
        wire = make(mgr.start(cfg, 0))
        try:
            _, _, payload = wire.call_tool("get_order_status", ORDER)
            seen[cfg] = result_payload(payload)
        finally:
            wire.close()
    assert seen["A"] == seen["B"] == seen["D"]


# ---------------------------------------------------------------------------
# Cross-instance behavior
# ---------------------------------------------------------------------------


def test_cross_instance_stateful_session_not_portable(mgr):
    first = legacy(mgr.start("A", 0))
    try:
        session = first.session_id
        assert session
    finally:
        first.close()
    second = legacy(mgr.start("A", 1), handshake=False)
    try:
        second.session_id = session
        status, _, _ = second.call_tool("get_order_status", ORDER)
        assert status != 200  # the other instance does not know this session
    finally:
        second.close()


def test_cross_instance_stateless_configs_succeed(mgr):
    wire_b = legacy(mgr.start("B", 1))
    try:
        status, _, payload = wire_b.call_tool("get_order_status", ORDER)
        assert status == 200
        assert result_payload(payload)["order_id"] == "A-1024"
    finally:
        wire_b.close()
    wire_d = modern(mgr.start("D", 1))
    try:
        status, _, payload = wire_d.call_tool("get_order_status", ORDER)
        assert status == 200
        assert result_payload(payload)["order_id"] == "A-1024"
    finally:
        wire_d.close()


# ---------------------------------------------------------------------------
# Flagship: MRTR continuation across instances (configuration D)
# ---------------------------------------------------------------------------


def test_mrtr_continuation_across_instances_shared_keys(mgr, ledger_path):
    before = ledger_count(ledger_path)
    start_wire = modern(mgr.start("D", 0))
    try:
        status, result = mrtr_start(start_wire, 320)
        assert status == 200
        assert result.get("resultType") == "input_required"
        state = result["requestState"]
    finally:
        start_wire.close()
    other = modern(mgr.start("D", 1))
    try:
        status, _, payload = mrtr_continue(other, 320, state)
        assert status == 200
        issued = result_payload(payload)
        assert issued["issued"] is True
        assert issued["amount"] == 320.0
    finally:
        other.close()
    assert ledger_count(ledger_path) == before + 1


def test_mrtr_continuation_process_local_keys_rejected_across_instances(
    mgr, ledger_path
):
    before = ledger_count(ledger_path)
    start_wire = modern(mgr.start("D-local", 0))
    try:
        _, result = mrtr_start(start_wire, 320)
        state = result["requestState"]
        # Same instance can unseal its own state: the continuation works.
        status, _, payload = mrtr_continue(start_wire, 320, state)
        assert status == 200
        assert result_payload(payload)["issued"] is True
    finally:
        start_wire.close()
    # A fresh mint continued on the OTHER instance (different ephemeral
    # key) must be rejected.
    start_wire = modern(mgr.start("D-local", 0))
    try:
        _, result = mrtr_start(start_wire, 320)
        state = result["requestState"]
    finally:
        start_wire.close()
    other = modern(mgr.start("D-local", 1))
    try:
        status, _, payload = mrtr_continue(other, 320, state)
        assert status == 400
        assert (payload or {})["error"]["code"] == -32602
    finally:
        other.close()
    assert ledger_count(ledger_path) == before + 1  # only the control issued


def test_mrtr_tampered_state_rejected(mgr):
    wire = modern(mgr.start("D", 0))
    try:
        _, result = mrtr_start(wire, 320)
        state = result["requestState"]
        tampered = state[:-4] + ("AAAA" if not state.endswith("AAAA") else "BBBB")
        status, _, payload = mrtr_continue(wire, 320, tampered)
        assert status == 400
        assert (payload or {})["error"]["code"] == -32602
    finally:
        wire.close()


def test_mrtr_replay_is_idempotent(mgr, ledger_path):
    start_wire = modern(mgr.start("D", 0))
    try:
        _, result = mrtr_start(start_wire, 320)
        state = result["requestState"]
    finally:
        start_wire.close()
    other = modern(mgr.start("D", 1))
    try:
        before = ledger_count(ledger_path)
        status, _, payload = mrtr_continue(other, 320, state)
        first = result_payload(payload)
        assert status == 200 and first["issued"] is True
        status, _, payload = mrtr_continue(other, 320, state)
        replay = result_payload(payload)
        assert status == 200
        assert replay["duplicate_suppressed"] is True
        assert replay["refund_id"] == first["refund_id"]
        assert ledger_count(ledger_path) == before + 1
    finally:
        other.close()


def test_mrtr_decline_issues_no_refund(mgr, ledger_path):
    wire = modern(mgr.start("D", 0))
    try:
        _, result = mrtr_start(wire, 320)
        before = ledger_count(ledger_path)
        status, _, payload = mrtr_continue(wire, 320, result["requestState"], "decline")
        assert status == 200
        assert result_payload(payload)["issued"] is False
        assert ledger_count(ledger_path) == before
    finally:
        wire.close()


def test_hard_limit_refused_despite_confirmation(mgr, ledger_path):
    # Modern: $600 is refused in round 1 — no input_required is ever
    # issued, so there is nothing to confirm.
    wire = modern(mgr.start("D", 0))
    try:
        before = ledger_count(ledger_path)
        status, result = mrtr_start(wire, 600)
        assert status == 200
        assert result.get("resultType") != "input_required"
        body = result_payload({"result": result})
        assert body["issued"] is False
        assert "hard refund limit" in body["error"]
        assert ledger_count(ledger_path) == before
    finally:
        wire.close()
    # Legacy: the server refuses before eliciting — the caller's
    # willingness to confirm is never even asked.
    wire = legacy(mgr.start("A", 0))
    try:
        before = ledger_count(ledger_path)
        flow = wire.call_tool_with_elicitation(
            "request_refund", {"order_id": "A-1024", "amount": 600}, confirm=True
        )
        assert flow["elicitation_seen"] is False
        body = result_payload(flow["final"])
        assert body["issued"] is False
        assert "hard refund limit" in body["error"]
        assert ledger_count(ledger_path) == before
    finally:
        wire.close()


# ---------------------------------------------------------------------------
# List metadata, headers, removed methods
# ---------------------------------------------------------------------------


def test_list_metadata_modern_only(mgr):
    wire = modern(mgr.start("D", 0))
    try:
        _, _, payload = wire.rpc("tools/list")
        result = (payload or {})["result"]
        assert result["ttlMs"] == 300000
        assert result["cacheScope"] == "public"
    finally:
        wire.close()
    wire = legacy(mgr.start("A", 0))
    try:
        _, _, payload = wire.rpc("tools/list")
        result = (payload or {})["result"]
        assert "ttlMs" not in result
        assert "cacheScope" not in result
    finally:
        wire.close()


def test_gateway_header_mismatch_rejected(mgr):
    wire = modern(mgr.start("D", 0))
    try:
        status, _, payload = wire.call_tool(
            "get_order_status",
            ORDER,
            headers_override={"Mcp-Method": "tools/list"},
        )
        assert status == 400
        assert (payload or {})["error"]["code"] == -32020
        status, _, payload = wire.call_tool(
            "get_order_status",
            ORDER,
            headers_override={"Mcp-Name": "search_kb"},
        )
        assert status == 400
        assert (payload or {})["error"]["code"] == -32020
    finally:
        wire.close()


def test_ping_removed_in_modern_revision(mgr):
    wire = modern(mgr.start("D", 0))
    try:
        status, _, payload = wire.rpc("ping")
        assert status == 404
        assert (payload or {})["error"]["code"] == -32601
    finally:
        wire.close()
    wire = legacy(mgr.start("A", 0))
    try:
        status, _, payload = wire.rpc("ping")
        assert status == 200
        assert (payload or {})["result"] == {}
    finally:
        wire.close()


# ---------------------------------------------------------------------------
# Agent behavior
# ---------------------------------------------------------------------------


def test_agent_scope_lock_refuses_without_any_request():
    result = run_agent("modern", "http://127.0.0.1:1/mcp", "What is the weather today?")
    assert result["requests"] == 0
    assert "demo dataset" in result["answer"]


def test_agent_mock_completes_on_both_eras(mgr):
    question = "Where is order A-1024, and can I refund $25 and $320 on it?"
    for cfg, era in (("A", "legacy"), ("D", "modern")):
        result = run_agent(era, base_url(mgr.start(cfg, 0)), question)
        assert "shipped" in result["answer"]
        assert "RF-" in result["answer"]  # at least one refund was issued
        assert result["requests"] > 0
