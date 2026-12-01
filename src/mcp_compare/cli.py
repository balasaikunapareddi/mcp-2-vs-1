"""Command line entry points.

  python -m mcp_compare setup    create the three virtualenvs and
                                 install the pinned SDKs (idempotent)
  python -m mcp_compare compare  run the benchmark harness, write
                                 results/comparison.md + .json, and
                                 print the headline table
  python -m mcp_compare agent    run the demo agent (mock planner, no
                                 API key) against configs A and D
  python -m mcp_compare agent --live
                                 same, with a real LLM via LiteLLM
                                 (MCP_COMPARE_MODEL, default
                                 gemini/gemini-3.5-flash-lite)
  python -m mcp_compare all      setup + compare + agent
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PINS = {
    "v1": "mcp==1.30.0",
    "v2": "mcp==2.3.0",
}


def cmd_setup() -> int:
    for kind, pin in PINS.items():
        venv = ROOT / "servers" / kind / ".venv"
        python = venv / "bin" / "python"
        if not python.exists():
            print(f"creating venv for {kind} ...")
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        print(f"installing {pin} into servers/{kind}/.venv ...")
        subprocess.run(
            [str(venv / "bin" / "pip"), "install", "-q", pin],
            check=True,
        )
    harness_reqs = ["httpx", "pytest", "pydantic", "litellm"]
    venv = ROOT / ".venv"
    python = venv / "bin" / "python"
    if not python.exists():
        print("creating harness venv ...")
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    print("installing harness dependencies (httpx, pytest, pydantic, litellm) ...")
    subprocess.run([str(venv / "bin" / "pip"), "install", "-q", *harness_reqs], check=True)
    subprocess.run(
        [str(venv / "bin" / "pip"), "install", "-q", "-e", str(ROOT)], check=True
    )
    print("setup complete")
    return 0


def cmd_compare() -> int:
    from .harness import run_all
    from .report import write_report

    ledger = ROOT / "results" / "refund-ledger.json"
    facts = run_all(ledger)
    out = ROOT / "results" / "comparison.md"
    write_report(facts, out)
    print(out.read_text())
    print(f"\n(full facts: {ROOT / 'results' / 'comparison.json'})")
    failed = [k for k, v in facts.get("scenario_status", {}).items() if not v["ok"]]
    if failed:
        print(f"WARNING: scenarios failed: {failed}", file=sys.stderr)
        return 1
    return 0


def cmd_agent(live: bool) -> int:
    from .agent import run_agent
    from .servers_mgmt import ServerManager, base_url

    question = "Where is order A-1024, and can I refund $25 and $320 on it?"
    ledger = ROOT / "results" / "refund-ledger.json"
    mgr = ServerManager(ledger)
    try:
        for cfg, era in (("A", "legacy"), ("D", "modern")):
            port = mgr.start(cfg, 0)
            print(f"\n=== agent via configuration {cfg} ({era}) ===")
            result = run_agent(era, base_url(port), question, live=live)
            for step in result["trace"]:
                print(f"  [{era}] {step}")
            print(f"  answer: {result['answer']}")
            print(f"  wire requests used: {result['requests']}")
    finally:
        mgr.stop_all()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp_compare")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup")
    sub.add_parser("compare")
    agent_parser = sub.add_parser("agent")
    agent_parser.add_argument("--live", action="store_true")
    sub.add_parser("all")
    args = parser.parse_args(argv)
    if args.command == "setup":
        return cmd_setup()
    if args.command == "compare":
        return cmd_compare()
    if args.command == "agent":
        return cmd_agent(args.live)
    if args.command == "all":
        rc = cmd_setup()
        if rc:
            return rc
        rc = cmd_compare()
        return rc or cmd_agent(False)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
