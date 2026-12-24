"""Small-sample live LLM smoke runner for hardened tool-planner verification.

Runs two frozen T02 cells (`T02-evidence_driven-r0` and `T02-generic_iteration-r0`)
with `use_tool_planner=True` against an OpenAI-compatible endpoint configured via
environment variables:

- POPPER_API_KEY (required)
- POPPER_CHAT_BASE_URL (optional, defaults to evaluation.run_transfer_pilot.BASE)
- POPPER_CHAT_MODEL (optional, defaults to evaluation.run_transfer_pilot.MODEL)

Usage:
    .\\.venv-reliability\\Scripts\\python.exe scripts/run_live_t02_smoke.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 2-cell live T02 smoke test with hardened tool planner.")
    parser.add_argument("--out", type=Path, default=ROOT / ".acceptance" / "live-t02-tool-planner-smoke")
    parser.add_argument("--base-url", default=os.environ.get("POPPER_CHAT_BASE_URL") or None)
    parser.add_argument("--model", default=os.environ.get("POPPER_CHAT_MODEL") or None)
    parser.add_argument(
        "--cells",
        nargs="+",
        default=["T02-evidence_driven-r0", "T02-generic_iteration-r0"],
        help="Cell IDs to execute from the frozen T02 cohort.",
    )
    args = parser.parse_args(argv)

    if not os.environ.get("POPPER_API_KEY"):
        print(json.dumps({"ok": False, "error": "POPPER_API_KEY environment variable is not set."}, ensure_ascii=False))
        return 2

    import evaluation.run_transfer_pilot as rtp

    if args.base_url:
        rtp.BASE = args.base_url
    if args.model:
        rtp.MODEL = args.model

    out = args.out.resolve()
    protocol = rtp.prepare_cohort(out)
    target_set = set(args.cells)
    targets = [c for c in protocol["cells"] if c["id"] in target_set]
    if not targets:
        print(json.dumps({"ok": False, "error": f"No matching cells found: {sorted(target_set)}"}, ensure_ascii=False))
        return 2

    summary = []
    for cell in targets:
        res = rtp.run_cell(out, protocol, cell, offline=False, use_tool_planner=True)
        rt = res.get("runtime") or {}
        summary.append({
            "id": cell["id"],
            "strategy": cell["strategy"],
            "status": res.get("status"),
            "failure_category": res.get("failure_category"),
            "planner": rt.get("planner"),
            "model_called": res.get("model_called"),
            "executions": len(res.get("executions", [])),
            "revisions": len(rt.get("revisions", [])),
            "decisions": len(res.get("decisions", [])),
            "finalist": res.get("finalist"),
            "final_agent_assessment": res.get("final_agent_assessment"),
            "elapsed_seconds": res.get("elapsed_seconds"),
            "usage_scope": (res.get("usage") or {}).get("scope"),
        })

    report = {
        "ok": all(item["status"] == "development_completed" for item in summary),
        "base_url": rtp.BASE,
        "model": rtp.MODEL,
        "out_dir": str(out),
        "cells": summary,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
