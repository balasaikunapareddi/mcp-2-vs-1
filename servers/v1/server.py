"""MCP server on the 1.x Python SDK (mcp==1.30.0), protocol 2025-11-25.

One implementation, two configurations (selected by argv):
  stateful  -- legacy Streamable HTTP with server-managed sessions:
               initialize handshake, Mcp-Session-Id issued at initialize
               and required on every later request (configuration A).
  stateless -- the same SDK's stateless HTTP mode (stateless_http=True):
               no server-side session state (configuration B). Legacy
               statefulness was always optional in the transport; this
               mode existed in the 2025-11-25 line itself.

Over-limit refunds are confirmed through a server-initiated elicitation
request sent *during* the tools/call (a mid-request callback). What
happens to that flow in stateless mode is part of what the benchmark
measures -- the error, if any, is reported in the tool result rather
than hidden.

Run:  python server.py [port] [stateful|stateless]
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pydantic import BaseModel, Field

from mcp.server.fastmcp import Context, FastMCP

from shared import domain

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18101
MODE = sys.argv[2] if len(sys.argv) > 2 else "stateful"
STATELESS = MODE == "stateless"

mcp = FastMCP("support-orders", host="127.0.0.1", port=PORT, stateless_http=STATELESS)


class RefundConfirmation(BaseModel):
    """Schema for the elicitation form sent to the client mid-call."""

    confirm: bool = Field(description="True to approve the refund, False to decline it.")


@mcp.tool()
def get_order_status(order_id: str) -> dict:
    """Look up the status of an order by id, e.g. 'A-1024'."""
    return domain.get_order_status(order_id)


@mcp.tool()
def search_kb(query: str) -> dict:
    """Search the support knowledge base for articles matching a query."""
    return domain.search_kb(query)


@mcp.tool()
async def request_refund(order_id: str, amount: float, ctx: Context) -> dict:
    """Request a refund for an order.

    Refunds above the auto-approval limit pause mid-call and ask the
    client (via elicitation) to confirm before anything is issued.
    Refunds above the hard limit are refused outright -- elicitation is
    never even attempted, because confirmation is not authorization.
    """
    order = domain.get_order_status(order_id)
    if not order["found"]:
        return {"issued": False, "order_id": order_id, "error": "unknown order id"}
    if refusal := domain.refund_hard_refusal(amount):
        return {"issued": False, "order_id": order_id, "amount": amount, "error": refusal}
    intent_id = f"legacy-{uuid.uuid4().hex}"
    if not domain.refund_needs_confirmation(amount):
        return domain.issue_refund(order_id, amount, intent_id)

    # Legacy flow: the server initiates a request back to the client in
    # the middle of this tools/call and blocks until the client answers.
    try:
        result = await ctx.elicit(
            message=(
                f"Refund of ${amount:.2f} for order {order_id} exceeds the "
                f"${domain.REFUND_AUTO_LIMIT:.0f} auto-approval limit. Confirm this refund?"
            ),
            schema=RefundConfirmation,
        )
    except Exception as exc:  # measured behavior, e.g. stateless mode
        return {
            "issued": False,
            "order_id": order_id,
            "amount": amount,
            "elicitation_error": f"{type(exc).__name__}: {exc}",
        }
    if result.action == "accept" and result.data is not None and result.data.confirm:
        receipt = domain.issue_refund(order_id, amount, intent_id)
        receipt["confirmed_via"] = "elicitation"
        return receipt
    return {
        "issued": False,
        "order_id": order_id,
        "amount": amount,
        "reason": f"caller did not confirm (elicitation action: {result.action})",
    }


@mcp.resource("support://refund-policy")
def refund_policy() -> str:
    """The store's refund policy document."""
    article = next(a for a in domain.KB_ARTICLES if a["id"] == "KB-01")
    return f"{article['title']}\n\n{article['body']}"


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
