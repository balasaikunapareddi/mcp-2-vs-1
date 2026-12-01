"""Benchmark harness: runs identical scenarios against all four
configurations and records what actually happens on the wire.

Configurations (see servers_mgmt.CONFIGS):
  A legacy stateful (1.30.0 / 2025-11-25 / sessions)
  B legacy stateless (1.30.0 / 2025-11-25 / stateless_http)
  C modern SDK, legacy protocol (2.3.0 / 2025-11-25 / sessions)
  D modern protocol (2.3.0 / 2026-07-28 / stateless, shared state keys)

Facts are recorded, not assumed: every scenario stores statuses, error
codes, request counts, and payloads, and the report renders exactly
those. No LLM is involved anywhere in the benchmark.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

import httpx

from .proxy import RelayProxy, gateway_routes, single_upstream_routes
from .servers_mgmt import CONFIGS, ServerManager, base_url
from .wire import LegacyWire, ModernWire, result_payload

LEGACY_CONFIGS = ("A", "B", "C")
ALL_CONFIGS = ("A", "B", "C", "D")


def _err(payload: dict | None) -> dict | None:
    if not payload:
        return None
    return payload.get("error")


def _ledger_count(mgr: ServerManager) -> int:
    try:
        return len(json.loads(mgr.ledger_path.read_text()))
    except Exception:
        return 0


# ----------------------------------------------------------------------
# Scenario 1: handshake overhead, three paths
# ----------------------------------------------------------------------

def sc_handshake_raw(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    for cfg in ALL_CONFIGS:
        port = mgr.start(cfg, 0)
        url = base_url(port)
        entry: dict = {}
        if cfg in LEGACY_CONFIGS:
            wire = LegacyWire(url)
            # Direct call attempt before any handshake.
            status, _, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
            entry["direct_call_before_handshake"] = {
                "status": status,
                "error": _err(payload),
            }
            before = wire.request_count()
            status, headers, payload = wire.initialize()
            entry["initialize"] = {
                "status": status,
                "session_header_present": "mcp-session-id" in headers,
                "negotiated": (payload or {}).get("result", {}).get("protocolVersion"),
            }
            wire.notify("notifications/initialized")
            status, _, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
            entry["first_call_after_handshake"] = {
                "status": status,
                "ok": bool(result_payload(payload)),
            }
            entry["requests_before_first_success"] = wire.request_count() - 1
            entry["protocol_required_before_first_call"] = 2  # initialize + initialized
            wire.close()
        else:
            wire = ModernWire(url)
            status, headers, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
            entry["direct_call_no_handshake"] = {
                "status": status,
                "ok": bool(result_payload(payload)),
                "session_header_present": "mcp-session-id" in headers,
            }
            entry["requests_before_first_success"] = 0
            entry["protocol_required_before_first_call"] = 0
            # Optional discovery probe, measured separately.
            status, _, payload = wire.discover()
            result = (payload or {}).get("result", {})
            entry["server_discover"] = {
                "status": status,
                "supported_versions": result.get("supportedVersions"),
                "result_type": result.get("resultType"),
            }
            wire.close()
        out[cfg] = entry
    facts["handshake_raw"] = out


def sc_handshake_sdk(mgr: ServerManager, facts: dict) -> None:
    """Cold official-SDK connection through the counting proxy: how
    many HTTP requests does each SDK emit from connect to first
    successful tool call (including the 2.x client's discover probe)?"""
    out: dict = {}
    plan = {
        "A": ("v1", "basic", []),
        "B": ("v1", "basic", []),
        "C": ("v2", "basic", ["--connect-mode", "legacy"]),
        "D": ("v2", "basic", ["--connect-mode", "auto"]),
    }
    for cfg, (kind, mode, extra) in plan.items():
        port = mgr.start(cfg, 0)
        proxy = RelayProxy({"srv": ("127.0.0.1", port)}, single_upstream_routes("srv"))
        proxy_port = proxy.start()
        try:
            trace = mgr.run_client(kind, mode, base_url(proxy_port), *extra)
        finally:
            proxy.stop()
        methods = [e.mcp_method or e.http_method for e in proxy.events]
        out[cfg] = {
            "client": trace,
            "http_requests_total": len(proxy.events),
            "request_methods": methods,
            "statuses": [e.status for e in proxy.events],
        }
    facts["handshake_sdk"] = out


def sc_agent_path(mgr: ServerManager, facts: dict) -> None:
    """The demo agent (mock planner) through the counting proxy:
    tool discovery + status + two refunds, counted on the wire."""
    from .agent import run_agent

    out: dict = {}
    question = "Where is order A-1024, and can I refund $25 and $320 on it?"
    for cfg, era in (("A", "legacy"), ("B", "legacy"), ("D", "modern")):
        port = mgr.start(cfg, 0)
        proxy = RelayProxy({"srv": ("127.0.0.1", port)}, single_upstream_routes("srv"))
        proxy_port = proxy.start()
        try:
            result = run_agent(era, base_url(proxy_port), question)
            out[cfg] = {
                "http_requests_total": len(proxy.events),
                "answer": result["answer"],
                "trace": result["trace"],
            }
        except Exception as exc:
            out[cfg] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            proxy.stop()
    facts["agent_path"] = out


# ----------------------------------------------------------------------
# Scenario 2+3: session lifecycle and cross-instance behavior
# ----------------------------------------------------------------------

def sc_cross_instance(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    for cfg in ALL_CONFIGS:
        port1 = mgr.start(cfg, 0)
        port2 = mgr.start(cfg, 1)
        entry: dict = {}
        if cfg in LEGACY_CONFIGS:
            w1 = LegacyWire(base_url(port1))
            _, headers, _ = w1.initialize()
            sid = w1.session_id
            entry["session_issued"] = sid is not None
            w1.notify("notifications/initialized")
            # Carry the session id to instance 2.
            w2 = LegacyWire(base_url(port2))
            if sid:
                w2.session_id = sid
            status, _, payload = w2.call_tool("get_order_status", {"order_id": "A-1024"})
            entry["cross_instance_call"] = {
                "status": status,
                "ok": bool(result_payload(payload)),
                "error": _err(payload),
            }
            w1.close()
            w2.close()
        else:
            wire = ModernWire(base_url(port2))
            status, _, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
            entry["cross_instance_call"] = {
                "status": status,
                "ok": bool(result_payload(payload)),
                "carried_state": "none exists to carry",
            }
            wire.close()
        out[cfg] = entry
    facts["cross_instance"] = out


def sc_restart_survival(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    for cfg in ("A", "C"):
        port = mgr.start(cfg, 0)
        wire = LegacyWire(base_url(port))
        wire.initialize()
        wire.notify("notifications/initialized")
        sid = wire.session_id
        mgr.restart(cfg, 0)
        wire2 = LegacyWire(base_url(port))
        wire2.session_id = sid
        status, _, payload = wire2.call_tool("get_order_status", {"order_id": "A-1024"})
        out[cfg] = {
            "session_reuse_after_restart": {
                "status": status,
                "ok": bool(result_payload(payload)),
                "error": _err(payload),
            }
        }
        wire.close()
        wire2.close()
    facts["restart_survival"] = out


# ----------------------------------------------------------------------
# Scenario 4: refund flows, incl. the MRTR flagship suite
# ----------------------------------------------------------------------

def _legacy_task_raw(mgr: ServerManager, cfg: str) -> dict:
    """Standard task over the raw legacy wire: list, status, $25
    refund, $320 refund with elicitation. Returns request count and
    per-step facts."""
    port = mgr.start(cfg, 0)
    wire = LegacyWire(base_url(port))
    wire.handshake()
    steps: dict = {}
    _, _, payload = wire.rpc("tools/list")
    steps["tools_listed"] = len((payload or {}).get("result", {}).get("tools", []))
    _, _, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
    steps["status_ok"] = bool(result_payload(payload))
    _, _, payload = wire.call_tool("request_refund", {"order_id": "A-1024", "amount": 25})
    steps["refund_25"] = result_payload(payload)
    try:
        flow = wire.call_tool_with_elicitation(
            "request_refund", {"order_id": "A-1024", "amount": 320}, confirm=True
        )
        steps["refund_320"] = {
            "elicitation_seen": flow["elicitation_seen"],
            "elicitation_response_status": flow["elicitation_response_status"],
            "final_missing": flow["final_missing"],
            "result": result_payload(flow["final"]),
            "status": flow["status"],
        }
    except Exception as exc:  # e.g. stateless mode: the mid-call request never completes
        steps["refund_320"] = {
            "elicitation_seen": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    total = wire.request_count()
    wire.close()
    return {"total_requests": total, "steps": steps}


def _modern_task_raw(mgr: ServerManager, cfg: str = "D") -> dict:
    port = mgr.start(cfg, 0)
    wire = ModernWire(base_url(port))
    steps: dict = {}
    _, _, payload = wire.rpc("tools/list")
    steps["tools_listed"] = len((payload or {}).get("result", {}).get("tools", []))
    _, _, payload = wire.call_tool("get_order_status", {"order_id": "A-1024"})
    steps["status_ok"] = bool(result_payload(payload))
    _, _, payload = wire.call_tool("request_refund", {"order_id": "A-1024", "amount": 25})
    steps["refund_25"] = result_payload(payload)
    _, _, payload = wire.call_tool("request_refund", {"order_id": "A-1024", "amount": 320})
    result = (payload or {}).get("result", {})
    if result.get("resultType") == "input_required":
        _, _, payload = wire.call_tool(
            "request_refund",
            {"order_id": "A-1024", "amount": 320},
            input_responses={
                "refund_confirmation": {"action": "accept", "content": {"confirm": True}}
            },
            request_state=result["requestState"],
        )
        steps["refund_320"] = {"input_required_rounds": 1, "result": result_payload(payload)}
    else:
        steps["refund_320"] = {"input_required_rounds": 0, "result": result_payload(payload)}
    total = wire.request_count()
    wire.close()
    return {"total_requests": total, "steps": steps}


def sc_refund_flows(mgr: ServerManager, facts: dict) -> None:
    out: dict = {"raw_standard_task": {}, "sdk_over_limit": {}}
    for cfg in LEGACY_CONFIGS:
        out["raw_standard_task"][cfg] = _legacy_task_raw(mgr, cfg)
    out["raw_standard_task"]["D"] = _modern_task_raw(mgr, "D")

    # Over-limit refund through the official SDK clients.
    sdk_plan = {
        "A": ("v1", base_url(mgr.start("A", 0)), []),
        "B": ("v1", base_url(mgr.start("B", 0)), []),
        "C": ("v1", base_url(mgr.start("C", 0)), []),
        "C-modernclient-legacy": (
            "v2",
            base_url(mgr.start("C", 0)),
            ["--connect-mode", "legacy"],
        ),
        "D": ("v2", base_url(mgr.start("D", 0)), ["--connect-mode", "auto"]),
    }
    for label, (kind, url, extra) in sdk_plan.items():
        trace = mgr.run_client(kind, "refund", url, "--amount", "320", "--answer", "accept", *extra)
        out["sdk_over_limit"][label] = trace
    facts["refund_flows"] = out


def _mrtr_round1(wire: ModernWire, amount: float = 320.0) -> tuple[dict, str | None]:
    _, _, payload = wire.call_tool("request_refund", {"order_id": "A-1024", "amount": amount})
    result = (payload or {}).get("result", {})
    return result, result.get("requestState")


def _mrtr_round2(
    wire: ModernWire,
    state: str,
    *,
    amount: float = 320.0,
    confirm: bool = True,
    action: str = "accept",
) -> tuple[int, dict | None]:
    content = {"confirm": confirm} if action == "accept" else {}
    status, _, payload = wire.call_tool(
        "request_refund",
        {"order_id": "A-1024", "amount": amount},
        input_responses={"refund_confirmation": {"action": action, "content": content}},
        request_state=state,
    )
    return status, payload


def sc_mrtr_flagship(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    accept = {"action": "accept", "content": {"confirm": True}}

    # (a) shared keys: start on D instance 1, continue on instance 2.
    w1 = ModernWire(base_url(mgr.start("D", 0)))
    w2 = ModernWire(base_url(mgr.start("D", 1)))
    before = _ledger_count(mgr)
    result, state = _mrtr_round1(w1)
    status, payload = _mrtr_round2(w2, state or "")
    out["shared_keys_cross_instance"] = {
        "round1_result_type": result.get("resultType"),
        "round2_status": status,
        "round2_result": result_payload(payload),
        "ledger_delta": _ledger_count(mgr) - before,
    }
    # (e) exact replay of the successful continuation.
    before = _ledger_count(mgr)
    status, payload = _mrtr_round2(w2, state or "")
    replay = result_payload(payload)
    out["replay_exact_continuation"] = {
        "status": status,
        "duplicate_suppressed": bool(replay and replay.get("duplicate_suppressed")),
        "same_refund_id": bool(
            replay
            and out["shared_keys_cross_instance"]["round2_result"]
            and replay.get("refund_id")
            == out["shared_keys_cross_instance"]["round2_result"].get("refund_id")
        ),
        "ledger_delta": _ledger_count(mgr) - before,
    }
    # (f) replay with an altered amount.
    status, payload = _mrtr_round2(w2, state or "", amount=321.0)
    out["replay_altered_amount"] = {
        "status": status,
        "error": _err(payload),
        "result": result_payload(payload),
    }
    # (d) user declines.
    result, state = _mrtr_round1(w1)
    before = _ledger_count(mgr)
    status, payload = _mrtr_round2(w2, state or "", action="decline")
    out["user_declines"] = {
        "status": status,
        "result": result_payload(payload),
        "ledger_delta": _ledger_count(mgr) - before,
    }
    # (g) hard limit: $600 must be refused before any input is asked,
    # and a confirmation cannot override the refusal.
    _, _, payload = w1.call_tool("request_refund", {"order_id": "A-1024", "amount": 600})
    result = (payload or {}).get("result", {})
    out["hard_limit_600"] = {
        "result_type": result.get("resultType"),
        "result": result_payload(payload),
    }
    w1.close()
    w2.close()

    # (b) process-local keys: continuation on the other instance fails;
    # the same instance succeeds (control).
    l1 = ModernWire(base_url(mgr.start("D-local", 0)))
    l2 = ModernWire(base_url(mgr.start("D-local", 1)))
    result, state = _mrtr_round1(l1)
    status, payload = _mrtr_round2(l2, state or "")
    out["ephemeral_keys_cross_instance"] = {
        "round2_status": status,
        "error": _err(payload),
        "result": result_payload(payload),
    }
    status, payload = _mrtr_round2(l1, state or "")
    out["ephemeral_keys_same_instance_control"] = {
        "round2_status": status,
        "result": result_payload(payload),
    }
    l1.close()
    l2.close()

    # (c) tampered continuation token on shared-key config.
    t1 = ModernWire(base_url(mgr.start("D", 0)))
    result, state = _mrtr_round1(t1)
    tampered = (state or "")[:-4] + "AAAA"
    status, payload = _mrtr_round2(t1, tampered)
    out["tampered_state"] = {"status": status, "error": _err(payload)}
    t1.close()

    # (h) restart survival with shared keys: mint on D1, restart D1,
    # continue on the restarted process.
    r1 = ModernWire(base_url(mgr.start("D", 0)))
    result, state = _mrtr_round1(r1)
    mgr.restart("D", 0)
    r2 = ModernWire(base_url(mgr.start("D", 0)))
    status, payload = _mrtr_round2(r2, state or "")
    out["shared_keys_restart_survival"] = {
        "round2_status": status,
        "result": result_payload(payload),
        "error": _err(payload),
    }
    r1.close()
    r2.close()
    facts["mrtr_flagship"] = out


# ----------------------------------------------------------------------
# Scenario 5: caching behavior
# ----------------------------------------------------------------------

def sc_caching(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    # Field presence on list results, per config (raw wire).
    for cfg in ALL_CONFIGS:
        port = mgr.start(cfg, 0)
        if cfg in LEGACY_CONFIGS:
            wire = LegacyWire(base_url(port))
            wire.handshake()
            _, _, payload = wire.rpc("tools/list")
            wire.close()
        else:
            wire = ModernWire(base_url(port))
            _, _, payload = wire.rpc("tools/list")
            wire.close()
        result = (payload or {}).get("result", {})
        out.setdefault("list_result_fields", {})[cfg] = {
            "ttlMs": result.get("ttlMs"),
            "cacheScope": result.get("cacheScope"),
            "result_keys": sorted(result.keys()),
        }
    # Client behavior with a long TTL: 3 list_tools calls, count HTTP.
    port = mgr.start("D", 0)
    proxy = RelayProxy({"srv": ("127.0.0.1", port)}, single_upstream_routes("srv"))
    proxy_port = proxy.start()
    try:
        trace = mgr.run_client("v2", "cache", base_url(proxy_port))
    finally:
        proxy.stop()
    list_reqs = [e for e in proxy.events if e.mcp_method == "tools/list"]
    out["client_long_ttl"] = {
        "list_tools_calls": 3,
        "http_requests_for_lists": len(list_reqs),
        "http_requests_total": len(proxy.events),
        "client": trace,
    }
    # Client behavior past a short TTL: list, wait 2s (> 1.5s TTL), list, list.
    port = mgr.start("D-cache", 0)
    proxy = RelayProxy({"srv": ("127.0.0.1", port)}, single_upstream_routes("srv"))
    proxy_port = proxy.start()
    try:
        trace = mgr.run_client("v2", "cache", base_url(proxy_port), "--pause", "2")
    finally:
        proxy.stop()
    list_reqs = [e for e in proxy.events if e.mcp_method == "tools/list"]
    out["client_short_ttl"] = {
        "server_ttl_ms": 1500,
        "list_tools_calls": 3,
        "pause_seconds": 2,
        "http_requests_for_lists": len(list_reqs),
        "client": trace,
    }
    facts["caching"] = out


# ----------------------------------------------------------------------
# Scenario 6: latency (secondary)
# ----------------------------------------------------------------------

def sc_latency(mgr: ServerManager, facts: dict, runs: int = 25) -> None:
    out: dict = {}
    for cfg in ALL_CONFIGS:
        port = mgr.start(cfg, 0)
        samples: list[float] = []
        sizes: list[int] = []
        if cfg in LEGACY_CONFIGS:
            wire = LegacyWire(base_url(port))
            wire.handshake()
            wire.call_tool("get_order_status", {"order_id": "A-1024"})  # warm-up
            for _ in range(runs):
                t0 = time.perf_counter()
                wire.call_tool("get_order_status", {"order_id": "A-1024"})
                samples.append((time.perf_counter() - t0) * 1000)
                sizes.append(wire.log[-1].response_bytes)
            wire.close()
        else:
            wire = ModernWire(base_url(port))
            wire.call_tool("get_order_status", {"order_id": "A-1024"})
            for _ in range(runs):
                t0 = time.perf_counter()
                wire.call_tool("get_order_status", {"order_id": "A-1024"})
                samples.append((time.perf_counter() - t0) * 1000)
                sizes.append(wire.log[-1].response_bytes)
            wire.close()
        samples.sort()
        out[cfg] = {
            "runs": runs,
            "p50_ms": round(statistics.median(samples), 2),
            "p95_ms": round(samples[int(len(samples) * 0.95) - 1], 2),
            "mean_response_bytes": round(statistics.mean(sizes)),
        }
    facts["latency"] = out


# ----------------------------------------------------------------------
# Scenario 7: gateway header routing + mismatch rejection
# ----------------------------------------------------------------------

def sc_gateway(mgr: ServerManager, facts: dict) -> None:
    reader_port = mgr.start("D", 0)
    tx_port = mgr.start("D", 1)
    proxy = RelayProxy(
        {"reader": ("127.0.0.1", reader_port), "tx": ("127.0.0.1", tx_port)},
        gateway_routes,
    )
    proxy_port = proxy.start()
    wire = ModernWire(base_url(proxy_port))
    try:
        wire.rpc("tools/list")
        wire.call_tool("get_order_status", {"order_id": "A-1024"})
        wire.call_tool("search_kb", {"query": "refund"})
        wire.call_tool("request_refund", {"order_id": "A-1024", "amount": 25})
    finally:
        wire.close()
        proxy.stop()
    routing = [
        {"method": e.mcp_method, "name": e.mcp_name, "upstream": e.upstream, "status": e.status}
        for e in proxy.events
    ]
    # Mismatch probes go directly at the real server.
    direct = ModernWire(base_url(reader_port))
    s1, _, p1 = direct.call_tool(
        "get_order_status",
        {"order_id": "A-1024"},
        headers_override={"Mcp-Method": "tools/list"},
    )
    s2, _, p2 = direct.call_tool(
        "get_order_status",
        {"order_id": "A-1024"},
        headers_override={"Mcp-Name": "search_kb"},
    )
    s3, _, p3 = direct.rpc("tools/call", {"name": "get_order_status", "arguments": {"order_id": "A-1024"}}, with_meta=False)
    direct.close()
    facts["gateway"] = {
        "routing": routing,
        "method_mismatch": {"status": s1, "error": _err(p1)},
        "name_mismatch": {"status": s2, "error": _err(p2)},
        "missing_envelope": {"status": s3, "error": _err(p3)},
    }


# ----------------------------------------------------------------------
# Scenario 8: mixed-version compatibility on one 2.3.0 server
# ----------------------------------------------------------------------

def sc_mixed_version(mgr: ServerManager, facts: dict) -> None:
    url = base_url(mgr.start("C", 0))
    legacy_client = mgr.run_client("v1", "basic", url)
    modern_client = mgr.run_client("v2", "basic", url, "--connect-mode", "auto")
    legacy_mode_client = mgr.run_client("v2", "basic", url, "--connect-mode", "legacy")
    d_url = base_url(mgr.start("D", 0))
    legacy_on_stateless = mgr.run_client("v1", "basic", d_url)
    facts["mixed_version"] = {
        "server": "mcp 2.3.0, one process (config C transport)",
        "legacy_client_1x": legacy_client,
        "modern_client_2x_auto": modern_client,
        "modern_client_2x_legacy_mode": legacy_mode_client,
        "legacy_client_on_stateless_transport": legacy_on_stateless,
        "business_results_identical": (
            legacy_client.get("call_result")
            == modern_client.get("call_result")
            == legacy_mode_client.get("call_result")
            and legacy_client.get("call_result") is not None
        ),
    }


# ----------------------------------------------------------------------
# Scenario 9: protocol probes (ping, tasks, subscriptions/listen)
# ----------------------------------------------------------------------

def sc_probes(mgr: ServerManager, facts: dict) -> None:
    out: dict = {}
    # Legacy ping on A.
    wire = LegacyWire(base_url(mgr.start("A", 0)))
    wire.handshake()
    status, _, payload = wire.rpc("ping")
    out["legacy_ping_on_A"] = {"status": status, "result": (payload or {}).get("result"), "error": _err(payload)}
    wire.close()
    # Modern probes on D.
    mw = ModernWire(base_url(mgr.start("D", 0)))
    status, _, payload = mw.rpc("ping")
    out["modern_ping_on_D"] = {"status": status, "error": _err(payload)}
    status, _, payload = mw.rpc("tasks/list")
    out["modern_tasks_list_on_D"] = {"status": status, "error": _err(payload)}
    mw.close()
    # subscriptions/listen: accept-or-error probe with a short timeout.
    url = base_url(mgr.start("D", 0))
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "subscriptions/listen",
        "params": {
            "notifications": {"toolsListChanged": True},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "0"},
            },
        },
    }
    try:
        with httpx.Client(timeout=3, trust_env=False) as client:
            with client.stream(
                "POST",
                url,
                json=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "subscriptions/listen",
                },
            ) as resp:
                first = next(resp.iter_lines(), None)
                out["subscriptions_listen_on_D"] = {
                    "status": resp.status_code,
                    "held_open_or_first_event": (first or "")[:200],
                }
    except httpx.TimeoutException:
        out["subscriptions_listen_on_D"] = {
            "status": None,
            "held_open_or_first_event": "stream still open after 3s (accepted, no immediate error)",
        }
    except Exception as exc:
        out["subscriptions_listen_on_D"] = {"error": f"{type(exc).__name__}: {exc}"}
    facts["probes"] = out


# ----------------------------------------------------------------------

SCENARIOS = [
    ("handshake_raw", sc_handshake_raw),
    ("handshake_sdk", sc_handshake_sdk),
    ("agent_path", sc_agent_path),
    ("cross_instance", sc_cross_instance),
    ("restart_survival", sc_restart_survival),
    ("refund_flows", sc_refund_flows),
    ("mrtr_flagship", sc_mrtr_flagship),
    ("caching", sc_caching),
    ("latency", sc_latency),
    ("gateway", sc_gateway),
    ("mixed_version", sc_mixed_version),
    ("probes", sc_probes),
]


def run_all(ledger_path: Path) -> dict:
    if ledger_path.exists():
        ledger_path.unlink()
    mgr = ServerManager(ledger_path)
    facts: dict = {"configs": {k: {"ports": v["ports"]} for k, v in CONFIGS.items()}}
    try:
        for name, fn in SCENARIOS:
            started = time.time()
            try:
                fn(mgr, facts)
                facts.setdefault("scenario_status", {})[name] = {
                    "ok": True,
                    "seconds": round(time.time() - started, 1),
                }
            except Exception as exc:
                facts.setdefault("scenario_status", {})[name] = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    finally:
        mgr.stop_all()
    return facts
