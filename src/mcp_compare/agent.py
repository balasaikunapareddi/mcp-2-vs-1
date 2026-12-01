"""Demo support agent, run once per protocol era.

The agent answers the same question through the legacy server
(configuration A) and through the modern server (configuration D),
printing a trace of the protocol steps each time so the difference is
visible: handshake + session + mid-call elicitation on one side,
stateless calls + an input_required round trip on the other.

Default mode is a deterministic scripted planner (no API key needed).
--live swaps the planner for a real LLM via LiteLLM (model from
MCP_COMPARE_MODEL, default gemini/gemini-3.5-flash-lite); the tool
execution layer -- and therefore everything the benchmark measures --
is identical in both modes.

Scope lock: questions outside the demo dataset are refused before any
model or tool call (see _in_scope). Tool inputs are typed schemas
(OrderId / RefundRequest below); the planner cannot emit a tool call
that fails validation.
"""

from __future__ import annotations

import json
import os
import re

from pydantic import BaseModel, Field

from .prompts import SYSTEM_PROMPT
from .wire import LegacyWire, ModernWire, result_payload

ORDER_ID_RE = re.compile(r"\b[A-Z]-\d{4}\b")
AMOUNT_RE = re.compile(r"\$\s?(\d+(?:\.\d{1,2})?)")
SCOPE_KEYWORDS = ("order", "refund", "knowledge", "kb", "shipping", "damaged", "policy", "track")


class OrderId(BaseModel):
    order_id: str = Field(pattern=r"^[A-Z]-\d{4}$")


class RefundRequest(BaseModel):
    order_id: str = Field(pattern=r"^[A-Z]-\d{4}$")
    amount: float = Field(gt=0, le=10_000)


def _in_scope(question: str) -> bool:
    q = question.lower()
    return bool(ORDER_ID_RE.search(question)) or any(k in q for k in SCOPE_KEYWORDS)


class _EraTools:
    """Executes tool calls over one era's wire protocol, tracing steps."""

    def __init__(self, era: str, base_url: str, trace: list[str]):
        self.era = era
        self.trace = trace
        if era == "legacy":
            self.wire = LegacyWire(base_url)
            self.wire.handshake()
            if self.wire.session_id:
                trace.append(
                    f"initialize -> 2025-11-25 negotiated; Mcp-Session-Id captured "
                    f"({self.wire.session_id[:8]}...)"
                )
            else:
                trace.append(
                    "initialize -> 2025-11-25 negotiated; no session id issued (stateless mode)"
                )
            trace.append("notifications/initialized sent")
        else:
            self.wire = ModernWire(base_url)

    def list_tools(self) -> list[dict]:
        if self.era == "legacy":
            _, _, payload = self.wire.rpc("tools/list")
        else:
            _, _, payload = self.wire.rpc("tools/list")
        tools = (payload or {}).get("result", {}).get("tools", [])
        self.trace.append(f"tools/list -> {[t['name'] for t in tools]}")
        return tools

    def call(self, name: str, arguments: dict) -> dict:
        if name == "get_order_status":
            arguments = OrderId(**arguments).model_dump()
        elif name == "request_refund":
            arguments = RefundRequest(**arguments).model_dump()
        if self.era == "legacy":
            return self._call_legacy(name, arguments)
        return self._call_modern(name, arguments)

    def _call_legacy(self, name: str, arguments: dict) -> dict:
        if name == "request_refund":
            flow = self.wire.call_tool_with_elicitation(name, arguments, confirm=True)
            if flow["elicitation_seen"]:
                if flow["final_missing"]:
                    self.trace.append(
                        "tools/call request_refund -> server sent elicitation/create mid-call; "
                        "demo user confirmed, but the call result was never delivered (the "
                        "request stream closed) — measured stateless legacy behavior"
                    )
                    return {
                        "issued": False,
                        "error": "tool result never delivered after elicitation",
                    }
                self.trace.append(
                    "tools/call request_refund -> server sent elicitation/create mid-call; "
                    "demo user confirmed; call completed on the same request"
                )
            else:
                self.trace.append("tools/call request_refund -> completed, no elicitation")
            return result_payload(flow["final"]) or {}
        _, _, payload = self.wire.call_tool(name, arguments)
        where = (
            f"session {self.wire.session_id[:8]}..."
            if self.wire.session_id
            else "no session (stateless)"
        )
        self.trace.append(f"tools/call {name} -> result on {where}")
        return result_payload(payload) or {}

    def _call_modern(self, name: str, arguments: dict) -> dict:
        _, _, payload = self.wire.call_tool(name, arguments)
        result = (payload or {}).get("result", {})
        if result.get("resultType") == "input_required":
            self.trace.append(
                "tools/call request_refund -> resultType=input_required "
                f"(requestState {len(result.get('requestState', ''))} chars); "
                "demo user confirmed; retrying the call with inputResponses"
            )
            _, _, payload = self.wire.call_tool(
                name,
                arguments,
                input_responses={
                    "refund_confirmation": {"action": "accept", "content": {"confirm": True}}
                },
                request_state=result["requestState"],
            )
            self.trace.append("tools/call request_refund (retry) -> completed")
            return result_payload(payload) or {}
        self.trace.append(f"tools/call {name} -> result (no handshake, no session)")
        return result_payload(payload) or {}

    @property
    def request_count(self) -> int:
        return self.wire.request_count()

    def close(self) -> None:
        self.wire.close()


def _mock_plan(question: str) -> list[tuple[str, dict]]:
    order_match = ORDER_ID_RE.search(question)
    order_id = order_match.group(0) if order_match else "A-1024"
    plan: list[tuple[str, dict]] = [("get_order_status", {"order_id": order_id})]
    for amount in AMOUNT_RE.findall(question):
        plan.append(("request_refund", {"order_id": order_id, "amount": float(amount)}))
    return plan


def _summarize(results: list[tuple[str, dict]]) -> str:
    lines = []
    for name, payload in results:
        if name == "get_order_status" and payload.get("found"):
            lines.append(
                f"Order {payload['order_id']} ({payload['item']}) is {payload['status']}; "
                f"total ${payload['total']:.2f}, ETA {payload['eta']}."
            )
        elif name == "request_refund":
            if payload.get("issued"):
                lines.append(
                    f"Refund {payload['refund_id']} of ${payload['amount']:.2f} issued for "
                    f"{payload['order_id']} ({payload['eta']})."
                )
            else:
                reason = payload.get("error") or payload.get("reason") or "not issued"
                lines.append(f"Refund for {payload.get('order_id')} not issued: {reason}.")
    return " ".join(lines)


def _live_plan(tools_api: _EraTools, question: str, trace: list[str]) -> list[tuple[str, dict]]:
    """LLM planner via LiteLLM function calling. Tools execute through
    the same _EraTools layer as the mock planner."""
    import litellm

    model = os.environ.get("MCP_COMPARE_MODEL", "gemini/gemini-3.5-flash-lite")
    tool_schemas = [
        {
            "type": "function",
            "function": {
                "name": "get_order_status",
                "description": "Look up the status of an order by id, e.g. 'A-1024'.",
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_kb",
                "description": "Search the support knowledge base.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "request_refund",
                "description": "Request a refund for an order.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "amount": {"type": "number"},
                    },
                    "required": ["order_id", "amount"],
                },
            },
        },
    ]
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]
    results: list[tuple[str, dict]] = []
    for _ in range(6):
        resp = litellm.completion(model=model, messages=messages, tools=tool_schemas)
        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if not msg.tool_calls:
            trace.append(f"live model final answer: {msg.content}")
            break
        for call in msg.tool_calls:
            name = call.function.name
            args = json.loads(call.function.arguments)
            payload = tools_api.call(name, args)
            results.append((name, payload))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(payload),
                }
            )
    return results


def run_agent(
    era: str,
    base_url: str,
    question: str,
    *,
    live: bool = False,
) -> dict:
    """Run the demo agent over one era. Returns {trace, answer, requests}."""
    trace: list[str] = [f"era={era} url={base_url}"]
    if not _in_scope(question):
        trace.append("scope lock: question is outside the demo dataset; refused with no tool calls")
        return {
            "trace": trace,
            "answer": "I can only help with the demo dataset: order status, the support "
            "knowledge base, and refunds for orders A-1024, A-2048, and A-3072.",
            "requests": 0,
        }
    tools_api = _EraTools(era, base_url, trace)
    try:
        tools_api.list_tools()
        if live:
            results = _live_plan(tools_api, question, trace)
            answer = _summarize(results)
        else:
            results = []
            for name, args in _mock_plan(question):
                results.append((name, tools_api.call(name, args)))
            answer = _summarize(results)
    except Exception as exc:  # measured behavior, e.g. stateless elicitation hangs
        trace.append(f"tool execution failed: {type(exc).__name__}: {exc}")
        answer = f"Agent could not complete the task over the {era} protocol: {type(exc).__name__}."
    finally:
        count = tools_api.request_count
        tools_api.close()
    return {"trace": trace, "answer": answer, "requests": count}
