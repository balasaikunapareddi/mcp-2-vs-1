"""SDK client checks for the 1.x server configurations (mcp==1.30.0).

Run with servers/v1/.venv python. Prints one JSON object describing
what the official 1.x client actually did on the wire's behalf:
negotiated protocol version, session id presence, elicitation
callback invocations. The harness counts raw HTTP requests through
its proxy when it needs wire-level numbers.

Usage:
  python client_check.py basic  --url http://127.0.0.1:18101/mcp
  python client_check.py refund --url ... --amount 320 --answer accept
"""

from __future__ import annotations

import argparse
import asyncio
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import ElicitResult


def _content_json(result) -> dict | None:
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None
    )
    if structured:
        return structured
    for block in result.content or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return None


async def run(mode: str, url: str, amount: float, answer: str) -> dict:
    trace: dict = {"client_sdk": "mcp 1.x", "mode": mode}
    elicitation_calls: list[dict] = []

    async def elicitation_callback(context, params) -> ElicitResult:
        elicitation_calls.append({"message": getattr(params, "message", str(params))})
        if answer == "accept":
            return ElicitResult(action="accept", content={"confirm": True})
        return ElicitResult(action="decline")

    async with streamablehttp_client(url) as (read, write, get_session_id):
        async with ClientSession(read, write, elicitation_callback=elicitation_callback) as session:
            init = await session.initialize()
            trace["negotiated_protocol"] = getattr(init, "protocol_version", None) or getattr(
                init, "protocolVersion", None
            )
            trace["session_id_present"] = get_session_id() is not None
            if mode == "basic":
                tools = await session.list_tools()
                trace["tools"] = [t.name for t in tools.tools]
                result = await session.call_tool("get_order_status", {"order_id": "A-1024"})
                trace["call_result"] = _content_json(result)
            elif mode == "refund":
                result = await session.call_tool(
                    "request_refund", {"order_id": "A-1024", "amount": amount}
                )
                trace["call_result"] = _content_json(result)
                trace["is_error"] = bool(
                    getattr(result, "is_error", None) or getattr(result, "isError", False)
                )
    trace["elicitation_calls"] = elicitation_calls
    return trace


def _describe(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["basic", "refund"])
    parser.add_argument("--url", required=True)
    parser.add_argument("--amount", type=float, default=320.0)
    parser.add_argument("--answer", choices=["accept", "decline"], default="accept")
    args = parser.parse_args()
    try:
        trace = asyncio.run(asyncio.wait_for(run(args.mode, args.url, args.amount, args.answer), timeout=40))
    except TimeoutError:
        trace = {
            "client_sdk": "mcp 1.x",
            "mode": args.mode,
            "error": "TimeoutError: client flow did not complete within 40s",
            "timed_out": True,
        }
    except Exception as exc:
        trace = {"client_sdk": "mcp 1.x", "mode": args.mode, "error": _describe(exc)}
    print(json.dumps(trace))


if __name__ == "__main__":
    main()
