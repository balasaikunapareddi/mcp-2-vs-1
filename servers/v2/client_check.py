"""SDK client checks for the 2.x server configurations (mcp==2.3.0).

Run with servers/v2/.venv python. Prints one JSON object describing
what the official 2.x Client did: negotiated protocol version
(server/discover probe in auto mode, initialize handshake in legacy
mode), elicitation callback invocations (the Client drives the
input_required round trips itself), and tool results.

Usage:
  python client_check.py basic  --url http://127.0.0.1:18201/mcp [--connect-mode auto|legacy]
  python client_check.py refund --url ... --amount 320 --answer accept
  python client_check.py cache  --url ...   (list_tools x3; the harness counts HTTP requests)
"""

from __future__ import annotations

import argparse
import asyncio
import json

from mcp import Client
from mcp_types import ElicitResult


def _content_json(result) -> dict | None:
    if getattr(result, "structured_content", None):
        return result.structured_content
    for block in result.content or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return None


async def run(mode: str, url: str, amount: float, answer: str, connect_mode: str, pause: float = 0.0) -> dict:
    trace: dict = {"client_sdk": "mcp 2.x", "mode": mode, "connect_mode": connect_mode}
    elicitation_calls: list[dict] = []

    async def elicitation_callback(context, params) -> ElicitResult:
        elicitation_calls.append({"message": getattr(params, "message", str(params))})
        if answer == "accept":
            return ElicitResult(action="accept", content={"confirm": True})
        return ElicitResult(action="decline")

    async with Client(url, elicitation_callback=elicitation_callback, mode=connect_mode) as client:
        trace["negotiated_protocol"] = client.protocol_version
        if mode == "basic":
            tools = await client.list_tools()
            trace["tools"] = [t.name for t in tools.tools]
            result = await client.call_tool("get_order_status", {"order_id": "A-1024"})
            trace["call_result"] = _content_json(result)
        elif mode == "refund":
            result = await client.call_tool(
                "request_refund", {"order_id": "A-1024", "amount": amount}
            )
            trace["call_result"] = _content_json(result)
            trace["is_error"] = bool(result.is_error)
        elif mode == "cache":
            counts = []
            for i in range(3):
                if i == 1 and pause:
                    await asyncio.sleep(pause)
                tools = await client.list_tools()
                counts.append(len(tools.tools))
            trace["list_tools_counts"] = counts
    trace["elicitation_calls"] = elicitation_calls
    return trace


def _describe(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["basic", "refund", "cache"])
    parser.add_argument("--url", required=True)
    parser.add_argument("--amount", type=float, default=320.0)
    parser.add_argument("--answer", choices=["accept", "decline"], default="accept")
    parser.add_argument("--connect-mode", default="auto")
    parser.add_argument("--pause", type=float, default=0.0)
    args = parser.parse_args()
    try:
        trace = asyncio.run(
            asyncio.wait_for(
                run(args.mode, args.url, args.amount, args.answer, args.connect_mode, args.pause),
                timeout=60,
            )
        )
    except TimeoutError:
        trace = {
            "client_sdk": "mcp 2.x",
            "mode": args.mode,
            "error": "TimeoutError: client flow did not complete within 40s",
            "timed_out": True,
        }
    except Exception as exc:
        trace = {
            "client_sdk": "mcp 2.x",
            "mode": args.mode,
            "error": _describe(exc),
        }
    print(json.dumps(trace))


if __name__ == "__main__":
    main()
