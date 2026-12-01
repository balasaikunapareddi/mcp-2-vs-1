"""Raw HTTP wire clients for both protocol eras.

The harness uses these (not an SDK) so it can observe exactly what
crosses the wire: request counts, headers, session ids, error codes.
Every request is appended to a log with byte counts.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import httpx

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-11-25"

MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
    "io.modelcontextprotocol/clientInfo": {"name": "mcp-compare-harness", "version": "1.0"},
}


@dataclass
class WireEvent:
    method: str
    status: int | None
    request_bytes: int
    response_bytes: int
    response_headers: dict = field(default_factory=dict)
    note: str = ""


def _parse_payload(text: str) -> dict | None:
    payload = None
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                payload = json.loads(line[5:])
            except json.JSONDecodeError:
                pass
    if payload is None and text.strip():
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"raw": text[:400]}
    return payload


class _BaseWire:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.client = httpx.Client(timeout=30, trust_env=False)
        self.log: list[WireEvent] = []
        self._rid = 0

    def _next_id(self) -> int:
        self._rid += 1
        return self._rid

    def request_count(self) -> int:
        return len(self.log)

    def close(self) -> None:
        self.client.close()


class LegacyWire(_BaseWire):
    """2025-11-25 Streamable HTTP: initialize handshake + session id."""

    def __init__(self, base_url: str):
        super().__init__(base_url)
        self.session_id: str | None = None

    def post(
        self,
        body: dict,
        *,
        session: bool = True,
        extra_headers: dict | None = None,
    ) -> tuple[int, dict, dict | None]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if extra_headers:
            headers.update(extra_headers)
        raw = json.dumps(body).encode()
        resp = self.client.post(self.base_url, content=raw, headers=headers)
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        if "mcp-session-id" in resp_headers:
            self.session_id = resp_headers["mcp-session-id"]
        self.log.append(
            WireEvent(
                method=body.get("method", "<response>"),
                status=resp.status_code,
                request_bytes=len(raw),
                response_bytes=len(resp.content),
                response_headers=resp_headers,
            )
        )
        return resp.status_code, resp_headers, _parse_payload(resp.text)

    def rpc(self, method: str, params: dict | None = None, **kw) -> tuple[int, dict, dict | None]:
        body: dict = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        if params is not None:
            body["params"] = params
        return self.post(body, **kw)

    def notify(self, method: str, params: dict | None = None) -> tuple[int, dict, dict | None]:
        body: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        return self.post(body)

    def initialize(self, capabilities: dict | None = None) -> tuple[int, dict, dict | None]:
        return self.rpc(
            "initialize",
            {
                "protocolVersion": LEGACY_VERSION,
                "capabilities": capabilities if capabilities is not None else {"elicitation": {}},
                "clientInfo": {"name": "mcp-compare-harness", "version": "1.0"},
            },
            session=False,
        )

    def handshake(self) -> None:
        self.initialize()
        self.notify("notifications/initialized")

    def call_tool(self, name: str, arguments: dict) -> tuple[int, dict, dict | None]:
        return self.rpc("tools/call", {"name": name, "arguments": arguments})

    def call_tool_with_elicitation(
        self, name: str, arguments: dict, *, confirm: bool = True, timeout: float = 20.0
    ) -> dict:
        """Call a tool, answering any elicitation/create request the
        server sends mid-call over the POST response stream.

        Returns a dict describing the flow: requests sent, whether an
        elicitation arrived, and the final result payload.
        """
        call_id = self._next_id()
        body = {
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        flow: dict = {
            "elicitation_seen": False,
            "elicitation_message": None,
            "elicitation_response_status": None,
            "final": None,
            "status": None,
        }
        raw = json.dumps(body).encode()
        started = time.time()
        with self.client.stream("POST", self.base_url, content=raw, headers=headers) as resp:
            flow["status"] = resp.status_code
            self.log.append(
                WireEvent("tools/call", resp.status_code, len(raw), 0,
                          {k.lower(): v for k, v in resp.headers.items()})
            )
            for line in resp.iter_lines():
                if time.time() - started > timeout:
                    flow["timed_out"] = True
                    break
                if not line.startswith("data:"):
                    continue
                try:
                    msg = json.loads(line[5:])
                except json.JSONDecodeError:
                    continue
                if msg.get("method") == "elicitation/create":
                    flow["elicitation_seen"] = True
                    flow["elicitation_message"] = msg.get("params", {}).get("message")
                    answer = {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {
                            "action": "accept" if confirm else "decline",
                            "content": {"confirm": confirm},
                        },
                    }
                    ans_raw = json.dumps(answer).encode()
                    ans = self.client.post(self.base_url, content=ans_raw, headers=headers)
                    flow["elicitation_response_status"] = ans.status_code
                    self.log.append(
                        WireEvent("elicitation/response", ans.status_code, len(ans_raw), len(ans.content))
                    )
                elif msg.get("id") == call_id:
                    flow["final"] = msg
        flow["final_missing"] = flow["final"] is None
        return flow


class ModernWire(_BaseWire):
    """2026-07-28: per-request envelope in _meta + routing headers."""

    def post(
        self,
        body: dict,
        *,
        headers_override: dict | None = None,
        drop_headers: tuple[str, ...] = (),
    ) -> tuple[int, dict, dict | None]:
        method = body.get("method", "")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MODERN_VERSION,
            "Mcp-Method": method,
        }
        if method in ("tools/call", "prompts/get"):
            name = (body.get("params") or {}).get("name")
            if name:
                headers["Mcp-Name"] = name
        if headers_override:
            headers.update(headers_override)
        for h in drop_headers:
            headers.pop(h, None)
        raw = json.dumps(body).encode()
        resp = self.client.post(self.base_url, content=raw, headers=headers)
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        self.log.append(
            WireEvent(
                method=method,
                status=resp.status_code,
                request_bytes=len(raw),
                response_bytes=len(resp.content),
                response_headers=resp_headers,
            )
        )
        return resp.status_code, resp_headers, _parse_payload(resp.text)

    def rpc(
        self,
        method: str,
        params: dict | None = None,
        *,
        with_meta: bool = True,
        **kw,
    ) -> tuple[int, dict, dict | None]:
        body: dict = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        params = dict(params or {})
        if with_meta:
            params["_meta"] = MODERN_META
        if params:
            body["params"] = params
        return self.post(body, **kw)

    def discover(self) -> tuple[int, dict, dict | None]:
        return self.rpc("server/discover")

    def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        input_responses: dict | None = None,
        request_state: str | None = None,
        **kw,
    ) -> tuple[int, dict, dict | None]:
        params: dict = {"name": name, "arguments": arguments}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state
        return self.rpc("tools/call", params, **kw)


def result_payload(payload: dict | None) -> dict | None:
    """Extract the business payload from a tools/call JSON-RPC response."""
    if not payload:
        return None
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    for block in result.get("content", []):
        text = block.get("text")
        if text:
            try:
                return json.loads(text)
            except (json.JSONDecodeError, TypeError):
                return {"text": text}
    return result
