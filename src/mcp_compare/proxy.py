"""A tiny header-aware HTTP relay proxy.

Two jobs in the benchmark:
  1. Counting: sit between an official SDK client and a server and
     record every request (routing headers, status, bytes) so SDK
     behavior -- discovery probes, cache hits, round trips -- can be
     measured on the wire instead of inferred.
  2. Gateway routing: choose the upstream from the Mcp-Method /
     Mcp-Name request headers alone, without parsing the JSON-RPC
     body -- the deployment pattern the modern routing headers exist
     for (read-only traffic to one backend, a transactional tool to
     another).

It relays raw bytes in both directions (streaming-safe: SSE responses
and long-lived calls pass through), rewriting only the Connection
header toward the upstream.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field


@dataclass
class ProxyEvent:
    http_method: str
    path: str
    mcp_method: str | None
    mcp_name: str | None
    upstream: str
    status: int | None = None
    request_bytes: int = 0
    response_bytes: int = 0
    ts: float = field(default_factory=time.time)


def _parse_head(head: bytes) -> tuple[str, str, dict[str, str]]:
    lines = head.decode("iso-8859-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    method = parts[0] if parts else ""
    path = parts[1] if len(parts) > 1 else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, path, headers


class RelayProxy:
    """routes: callable(mcp_method, mcp_name) -> upstream name.
    upstreams: {name: (host, port)}."""

    def __init__(self, upstreams: dict[str, tuple[str, int]], routes):
        self.upstreams = upstreams
        self.routes = routes
        self.events: list[ProxyEvent] = []
        self._server: asyncio.Server | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.port: int | None = None

    # -- lifecycle ----------------------------------------------------
    def start(self) -> int:
        ready = threading.Event()

        def serve() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            async def main() -> None:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
                self.port = self._server.sockets[0].getsockname()[1]
                ready.set()
                await self._server.serve_forever()

            self._loop.run_until_complete(main())

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        ready.wait(timeout=10)
        assert self.port is not None
        return self.port

    def stop(self) -> None:
        if self._loop and self._server:
            self._loop.call_soon_threadsafe(self._server.close)

    # -- per-connection handling --------------------------------------
    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError):
            writer.close()
            return
        http_method, path, headers = _parse_head(head)
        mcp_method = headers.get("mcp-method")
        mcp_name = headers.get("mcp-name")
        upstream_name = self.routes(mcp_method, mcp_name)
        host, port = self.upstreams[upstream_name]
        event = ProxyEvent(
            http_method=http_method,
            path=path,
            mcp_method=mcp_method,
            mcp_name=mcp_name,
            upstream=upstream_name,
            request_bytes=len(head),
        )
        self.events.append(event)
        try:
            up_reader, up_writer = await asyncio.open_connection(host, port)
        except OSError:
            event.status = 502
            writer.close()
            return

        # Rewrite Connection toward upstream so the response is
        # delimited simply; keep every other header byte-identical.
        head_lines = head.decode("iso-8859-1").split("\r\n")
        head_lines = [
            ln for ln in head_lines if not ln.lower().startswith("connection:")
        ]
        head_lines.insert(1, "Connection: close")
        up_writer.write("\r\n".join(head_lines).encode("iso-8859-1"))
        await up_writer.drain()

        async def pump(
            src: asyncio.StreamReader,
            dst: asyncio.StreamWriter,
            counter: str,
            capture_status: bool = False,
        ) -> None:
            buf = b""
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    if counter == "request":
                        event.request_bytes += len(chunk)
                    else:
                        event.response_bytes += len(chunk)
                        if capture_status and event.status is None:
                            buf += chunk
                            if b"\r\n" in buf:
                                first = buf.split(b"\r\n", 1)[0].decode("iso-8859-1")
                                parts = first.split(" ")
                                if len(parts) > 1 and parts[1].isdigit():
                                    event.status = int(parts[1])
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionResetError, BrokenPipeError):
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass

        await asyncio.gather(
            pump(reader, up_writer, "request"),
            pump(up_reader, writer, "response", capture_status=True),
            return_exceptions=True,
        )
        try:
            writer.close()
        except Exception:
            pass

    # -- reporting ------------------------------------------------------
    def summary(self) -> list[dict]:
        return [
            {
                "http_method": e.http_method,
                "path": e.path,
                "mcp_method": e.mcp_method,
                "mcp_name": e.mcp_name,
                "upstream": e.upstream,
                "status": e.status,
                "request_bytes": e.request_bytes,
                "response_bytes": e.response_bytes,
            }
            for e in self.events
        ]


def single_upstream_routes(name: str):
    return lambda mcp_method, mcp_name: name


def gateway_routes(mcp_method: str | None, mcp_name: str | None) -> str:
    """Read-only traffic to 'reader'; the transactional refund tool to
    'tx'; everything else to 'reader'. Decided from headers alone."""
    if mcp_method == "tools/call" and mcp_name == "request_refund":
        return "tx"
    return "reader"


def event_to_json(event: ProxyEvent) -> str:
    return json.dumps(
        {
            "mcp_method": event.mcp_method,
            "mcp_name": event.mcp_name,
            "upstream": event.upstream,
            "status": event.status,
            "request_bytes": event.request_bytes,
            "response_bytes": event.response_bytes,
        }
    )
