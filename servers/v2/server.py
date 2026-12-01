"""MCP server on the 2.x Python SDK (mcp==2.3.0).

One implementation serving both modern-SDK configurations:
  C -- legacy protocol 2025-11-25 negotiated by legacy clients against
       this SDK's (stateful) Streamable HTTP transport
       (MCP_V2_STATELESS unset).
  D -- modern protocol 2026-07-28 (the revision nicknamed "MCP 2.0"):
       stateless per-request envelope, no initialize handshake, no
       Mcp-Session-Id (MCP_V2_STATELESS=1).

The 2.3.0 transport classifies each request: requests carrying the
modern per-request envelope (protocolVersion + clientCapabilities in
params._meta) take the modern route; legacy requests take the legacy
route. Both eras are served by this same process.

Over-limit refunds use a Multi Round-Trip Request (SEP-2322): the
first tools/call returns resultType="input_required" plus a protected
opaque requestState; the caller retries the call carrying the
collected input. There are no server-initiated mid-call requests.

requestState protection is configured via MCP_V2_STATE_KEYS:
  shared    -- RequestStateSecurity(keys=[MCP_V2_STATE_KEY]): every
               instance sharing the key can verify continuations
               minted by the others (the multi-instance deployment).
  ephemeral -- omit request_state_security: the SDK default installs a
               process-local key; continuations minted by another
               process (or before a restart) are rejected.

List freshness hints (SEP-2549) are set via cache_hints; the TTL is
configurable via MCP_V2_CACHE_TTL_MS (default 300000) so the caching
scenario can observe expiry without waiting five minutes.

Run:  python server.py [port]
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_types import (
    CallToolResult,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
    TextContent,
)

from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity

from shared import domain

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18201
STATELESS = os.environ.get("MCP_V2_STATELESS") == "1"
CACHE_TTL_MS = int(os.environ.get("MCP_V2_CACHE_TTL_MS", "300000"))

_server_kwargs: dict = {
    "cache_hints": {
        "tools/list": CacheHint(ttl_ms=CACHE_TTL_MS, scope="public"),
        "resources/list": CacheHint(ttl_ms=CACHE_TTL_MS, scope="public"),
    }
}
if os.environ.get("MCP_V2_STATE_KEYS") == "shared":
    _server_kwargs["request_state_security"] = RequestStateSecurity(
        keys=[os.environ.get("MCP_V2_STATE_KEY", "demo-shared-secret").encode()]
    )

mcp = MCPServer("support-orders", **_server_kwargs)


@mcp.tool()
def get_order_status(order_id: str) -> dict:
    """Look up the status of an order by id, e.g. 'A-1024'."""
    return domain.get_order_status(order_id)


@mcp.tool()
def search_kb(query: str) -> dict:
    """Search the support knowledge base for articles matching a query."""
    return domain.search_kb(query)


def _result(payload: dict) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload,
    )


@mcp.tool()
async def request_refund(
    order_id: str, amount: float, ctx: Context
) -> CallToolResult | InputRequiredResult:
    """Request a refund for an order.

    Refunds above the auto-approval limit do not block on a
    server-initiated callback. The first call returns
    resultType="input_required" asking the caller to confirm; the
    caller retries the same call carrying the answer and the echoed
    requestState, and only then is anything issued. Refunds above the
    hard limit are refused outright in both rounds -- confirmation is
    not authorization. Issuance is idempotent on the intent id carried
    inside the protected requestState: replaying a completed
    continuation returns the original receipt.
    """
    order = domain.get_order_status(order_id)
    if not order["found"]:
        return _result({"issued": False, "order_id": order_id, "error": "unknown order id"})
    if refusal := domain.refund_hard_refusal(amount):
        return _result(
            {"issued": False, "order_id": order_id, "amount": amount, "error": refusal}
        )
    if not domain.refund_needs_confirmation(amount):
        return _result(domain.issue_refund(order_id, amount, f"modern-{uuid.uuid4().hex}"))

    responses = ctx.input_responses
    if not responses or "refund_confirmation" not in responses:
        # Round 1: ask for the extra input instead of issuing anything.
        intent_id = f"modern-{uuid.uuid4().hex}"
        return InputRequiredResult(
            input_requests={
                "refund_confirmation": ElicitRequest(
                    method="elicitation/create",
                    params=ElicitRequestFormParams(
                        message=(
                            f"Refund of ${amount:.2f} for order {order_id} exceeds the "
                            f"${domain.REFUND_AUTO_LIMIT:.0f} auto-approval limit. "
                            "Confirm this refund?"
                        ),
                        requested_schema={
                            "type": "object",
                            "properties": {
                                "confirm": {
                                    "type": "boolean",
                                    "description": "True to approve the refund, False to decline it.",
                                }
                            },
                            "required": ["confirm"],
                        },
                    ),
                )
            },
            request_state=json.dumps(
                {"intent_id": intent_id, "order_id": order_id, "amount": amount}
            ),
        )

    # Round 2: the caller retried with the collected input. The
    # request-state boundary has already verified the echoed state
    # (integrity, expiry, request binding) before this code runs.
    state = json.loads(ctx.request_state) if ctx.request_state else {}
    answer = responses["refund_confirmation"]
    confirmed = (
        getattr(answer, "action", None) == "accept"
        and bool((getattr(answer, "content", None) or {}).get("confirm"))
    )
    if not confirmed:
        return _result(
            {
                "issued": False,
                "order_id": order_id,
                "amount": amount,
                "reason": "caller did not confirm in the input_required round trip",
            }
        )
    receipt = domain.issue_refund(
        state.get("order_id", order_id),
        state.get("amount", amount),
        state.get("intent_id", f"modern-{uuid.uuid4().hex}"),
    )
    receipt["confirmed_via"] = "input_required"
    return _result(receipt)


@mcp.resource("support://refund-policy")
def refund_policy() -> str:
    """The store's refund policy document."""
    article = next(a for a in domain.KB_ARTICLES if a["id"] == "KB-01")
    return f"{article['title']}\n\n{article['body']}"


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=PORT, stateless_http=STATELESS)
