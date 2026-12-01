"""Shared tool domain for the MCP comparison servers.

Every server configuration imports this module so the tool semantics are
identical across all four configurations; only the protocol layer differs.

Dataset: a tiny support/orders world.
Tools built on top of this module:
  - get_order_status(order_id)
  - search_kb(query)
  - request_refund(order_id, amount)  -- amounts above REFUND_AUTO_LIMIT
    require extra caller input/confirmation; amounts above
    REFUND_HARD_LIMIT are refused outright, and a caller's confirmation
    can never override the hard limit (confirmation != authorization).

The refund ledger is a JSON file shared by every server process (path
from MCP_COMPARE_LEDGER_PATH, default ./results/refund-ledger.json).
Refunds are idempotent on `intent_id`: re-submitting the same intent --
a retried request, or a replayed protocol continuation -- returns the
original receipt instead of issuing a second refund. Exactly-once is an
application responsibility; no protocol revision provides it.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

# Refunds at or below this amount are issued immediately. Above it, the
# caller must supply extra input (a confirmation) first. How that extra
# input is obtained is exactly what differs between MCP generations:
# 2025-11-25 uses a server-initiated elicitation request mid-call;
# 2026-07-28 returns resultType="input_required" and the caller retries.
REFUND_AUTO_LIMIT = 50.0

# Refunds above this amount are refused outright. Confirmation is an
# authentication-of-intent signal, not an authorization grant: a caller
# confirming a $600 refund must still be refused.
REFUND_HARD_LIMIT = 500.0

ORDERS: dict[str, dict] = {
    "A-1024": {
        "order_id": "A-1024",
        "customer": "Priya Nair",
        "item": "Wireless headphones",
        "total": 340.0,
        "status": "shipped",
        "carrier": "UPS",
        "tracking": "1Z-8842-1024",
        "eta": "2026-12-03",
    },
    "A-2048": {
        "order_id": "A-2048",
        "customer": "Marcus Lee",
        "item": "Standing desk",
        "total": 620.0,
        "status": "delivered",
        "carrier": "FedEx",
        "tracking": "FX-5520-2048",
        "eta": "delivered 2026-11-24",
    },
    "A-3072": {
        "order_id": "A-3072",
        "customer": "Ana Ruiz",
        "item": "Mechanical keyboard",
        "total": 129.0,
        "status": "processing",
        "carrier": None,
        "tracking": None,
        "eta": "ships in 1-2 business days",
    },
}

KB_ARTICLES: list[dict] = [
    {
        "id": "KB-01",
        "title": "Refund policy",
        "body": (
            "Refunds up to $50 are issued immediately. Refunds above $50 "
            "require explicit customer confirmation before they are issued. "
            "Refunds above $500 are never issued through this tool. "
            "Refunds land on the original payment method within 5 business days."
        ),
    },
    {
        "id": "KB-02",
        "title": "Shipping times",
        "body": (
            "Standard shipping takes 3-5 business days. Orders in 'processing' "
            "ship within 1-2 business days and receive a tracking number by email."
        ),
    },
    {
        "id": "KB-03",
        "title": "Damaged items",
        "body": (
            "If an item arrives damaged, contact support within 30 days with a "
            "photo of the damage for a free replacement or a full refund."
        ),
    },
]


def _ledger_path() -> Path:
    default = Path(__file__).resolve().parents[1] / "results" / "refund-ledger.json"
    return Path(os.environ.get("MCP_COMPARE_LEDGER_PATH", str(default)))


def _read_ledger() -> list[dict]:
    path = _ledger_path()
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def ledger_entries() -> list[dict]:
    return _read_ledger()


def get_order_status(order_id: str) -> dict:
    order = ORDERS.get(order_id)
    if order is None:
        return {"found": False, "order_id": order_id, "error": "unknown order id"}
    return {"found": True, **order}


def search_kb(query: str) -> dict:
    q = query.lower()
    hits = [
        {"id": a["id"], "title": a["title"], "body": a["body"]}
        for a in KB_ARTICLES
        if q in a["title"].lower() or q in a["body"].lower()
        or any(word in a["body"].lower() for word in q.split() if len(word) > 3)
    ]
    return {"query": query, "results": hits[:3]}


def refund_needs_confirmation(amount: float) -> bool:
    return amount > REFUND_AUTO_LIMIT


def refund_hard_refusal(amount: float) -> str | None:
    """Reason string if the amount can never be refunded via this tool."""
    if amount > REFUND_HARD_LIMIT:
        return (
            f"amount ${amount:.2f} exceeds the hard refund limit of "
            f"${REFUND_HARD_LIMIT:.0f}; refused regardless of confirmation"
        )
    return None


def issue_refund(order_id: str, amount: float, intent_id: str) -> dict:
    """Record a refund in the shared ledger and return the receipt.

    Idempotent on intent_id: if this intent was already issued, the
    original receipt is returned with duplicate_suppressed=True and no
    second ledger entry is written.
    """
    if order_id not in ORDERS:
        return {"issued": False, "order_id": order_id, "error": "unknown order id"}
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        raw = fh.read()
        entries: list[dict] = json.loads(raw) if raw.strip() else []
        for entry in entries:
            if entry["intent_id"] == intent_id:
                return {"issued": True, "duplicate_suppressed": True, **entry}
        entry = {
            "refund_id": f"RF-{len(entries) + 1:04d}",
            "intent_id": intent_id,
            "order_id": order_id,
            "amount": amount,
            "status": "issued",
            "eta": "5 business days to the original payment method",
        }
        entries.append(entry)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(entries, indent=2))
        fh.flush()
        return {"issued": True, **entry}
