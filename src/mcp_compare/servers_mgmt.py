"""Server lifecycle management for the four benchmark configurations.

  A -- legacy stateful : mcp 1.30.0, protocol 2025-11-25, stateful HTTP
  B -- legacy stateless: mcp 1.30.0, protocol 2025-11-25, stateless HTTP
  C -- modern SDK, legacy protocol: mcp 2.3.0 serving 2025-11-25
       sessions over its stateful transport (stateless_http=False)
  D -- modern protocol : mcp 2.3.0, protocol 2026-07-28, stateless
       (stateless_http=True), shared requestState keys across instances

Auxiliary D variants used by specific scenarios:
  D-local -- like D but requestState keys are process-local (SDK
             default ephemeral): continuations cannot cross instances.
  D-cache -- like D (shared keys) but with a 1.5s list-cache TTL so
             expiry is observable without a five-minute wait.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
SHARED_STATE_KEY = "mcp-compare-shared-secret-0123456789abcdef"  # >= 32 bytes

CONFIGS: dict[str, dict] = {
    "A": {"kind": "v1", "args": ["stateful"], "ports": (18101, 18102), "env": {}},
    "B": {"kind": "v1", "args": ["stateless"], "ports": (18111, 18112), "env": {}},
    "C": {"kind": "v2", "args": [], "ports": (18211, 18212), "env": {}},
    "D": {
        "kind": "v2",
        "args": [],
        "ports": (18201, 18202),
        "env": {
            "MCP_V2_STATELESS": "1",
            "MCP_V2_STATE_KEYS": "shared",
            "MCP_V2_STATE_KEY": SHARED_STATE_KEY,
        },
    },
    "D-local": {
        "kind": "v2",
        "args": [],
        "ports": (18221, 18222),
        "env": {"MCP_V2_STATELESS": "1"},
    },
    "D-cache": {
        "kind": "v2",
        "args": [],
        "ports": (18231,),
        "env": {
            "MCP_V2_STATELESS": "1",
            "MCP_V2_STATE_KEYS": "shared",
            "MCP_V2_STATE_KEY": SHARED_STATE_KEY,
            "MCP_V2_CACHE_TTL_MS": "1500",
        },
    },
}


def server_python(kind: str) -> Path:
    return ROOT / "servers" / kind / ".venv" / "bin" / "python"


def server_script(kind: str) -> Path:
    return ROOT / "servers" / kind / "server.py"


def client_script(kind: str) -> Path:
    return ROOT / "servers" / kind / "client_check.py"


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/mcp"


class ServerManager:
    def __init__(self, ledger_path: Path):
        self.ledger_path = ledger_path
        self.procs: dict[tuple[str, int], subprocess.Popen] = {}

    def _env(self, config: str) -> dict:
        env = dict(os.environ)
        # The sandbox NO_PROXY contains bracketed IPv6 entries that the
        # SDKs' httpx stack misparses; localhost entries are all we need.
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        env["MCP_COMPARE_LEDGER_PATH"] = str(self.ledger_path)
        env.update(CONFIGS[config]["env"])
        return env

    def start(self, config: str, instance: int = 0) -> int:
        cfg = CONFIGS[config]
        port = cfg["ports"][instance]
        if (config, instance) in self.procs:
            return port
        cmd = [
            str(server_python(cfg["kind"])),
            str(server_script(cfg["kind"])),
            str(port),
            *cfg["args"],
        ]
        proc = subprocess.Popen(
            cmd,
            env=self._env(config),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs[(config, instance)] = proc
        self._wait_ready(port)
        return port

    def _wait_ready(self, port: int, timeout: float = 25.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                httpx.post(base_url(port), json={}, timeout=2, trust_env=False)
                return
            except httpx.TransportError:
                time.sleep(0.25)
        raise RuntimeError(f"server on port {port} did not become ready")

    def stop(self, config: str, instance: int = 0) -> None:
        proc = self.procs.pop((config, instance), None)
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def restart(self, config: str, instance: int = 0) -> int:
        self.stop(config, instance)
        return self.start(config, instance)

    def stop_all(self) -> None:
        for key in list(self.procs):
            self.stop(*key)

    def run_client(
        self, kind: str, mode: str, url: str, *extra: str, timeout: float = 90
    ) -> dict:
        """Run one of the SDK client-check scripts and parse its JSON."""
        import json

        cmd = [
            str(server_python(kind)),
            str(client_script(kind)),
            mode,
            "--url",
            url,
            *extra,
        ]
        env = dict(os.environ)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        env["MCP_COMPARE_LEDGER_PATH"] = str(self.ledger_path)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        line = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else "{}"
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {"error": f"unparseable client output: {out.stdout[-300:]} {out.stderr[-300:]}"}
