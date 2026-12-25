"""Transfer Pilot v3 (research-runtime/v3 + open-unit-ci/v1 + Proof Bundle v2).

Preserves evaluation/run_transfer_pilot.py (transfer-pilot/v2) untouched while
upgrading the 27-cell T01_v3/T02_v3/T03_v3 cohort to open code evolution,
DIAG-* attribution, dev_diag/dev_select isolation, tau_eff(M) multiplicity
abstention, and Proof Bundle v2 verification.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from popper.core import ProtocolError, canonical, digest, read_json, write_json
from popper.research.long_horizon_benchmark import (
    ARMS,
    COHORT_SCHEMA_V3,
    TIER2_TASKS,
    build_cell_schedule,
    parse_model_specs,
    run_long_horizon_benchmark,
)


def _parse_arms(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ARMS
    arms = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not arms:
        raise ProtocolError("--ablations cannot be empty")
    for arm in arms:
        if arm not in ARMS:
            raise ProtocolError(f"Unknown ablation arm {arm!r}; expected subset of {ARMS}")
    return arms


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run transfer-pilot/v3 (27-cell Tier-2 cohort) with dual ablation & Proof Bundle v2."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--offline-smoke", action="store_true", help="Run deterministic zero-network Tier-2 smoke.")
    mode_group.add_argument("--offline", action="store_true", help="Run full 27-cell deterministic zero-network Tier-2 cohort.")
    mode_group.add_argument("--live", action="store_true", help="Run live multi-model Tier-2 cohort.")
    mode_group.add_argument("--status", action="store_true", help="Inspect existing report status under --out.")

    parser.add_argument("--models", default=None, help="Comma-separated models or model@base_url entries.")
    parser.add_argument("--model-endpoints", default=None, help="JSON string or path mapping model -> endpoint config.")
    parser.add_argument("--base-url", default=None, help="Fallback OpenAI-compatible base URL for --live.")
    parser.add_argument("--ablations", default=",".join(ARMS), help="Comma-separated arms (fixed_queue,no_diagnostics,full_v3).")
    parser.add_argument("--baseline-report", type=Path, default=None, help="Optional archived v2/baseline report JSON path.")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Optional local cache dir containing winequality-red.csv.")
    parser.add_argument("--null-repeats", type=int, default=None, help="Optional null repeat override.")
    parser.add_argument("--require-strict-sandbox", action="store_true", help="Fail unless linux_bubblewrap_strict_v2 is active.")
    parser.add_argument("--allow-windows-lowil", action="store_true", help="Allow --live on Windows low-IL host.")
    parser.add_argument("--out", type=Path, default=ROOT / ".acceptance" / "transfer-pilot-v3", help="Output directory.")
    return parser


def run_cli(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    out = Path(args.out).resolve()

    if args.status:
        report_path = out / "long_horizon_report.json"
        if not report_path.is_file():
            report_path = out / "report.json"
        if not report_path.is_file():
            print(canonical({"status": "not_started", "out": str(out)}))
            return 0
        data = read_json(report_path)
        print(canonical({
            "schema": data.get("schema"),
            "cohort_schema": data.get("cohort_schema"),
            "mode": data.get("mode"),
            "gate_passed": data.get("gate_passed"),
            "total_cells": (data.get("execution_conditions") or {}).get("total_cells"),
            "sandbox_tier": data.get("sandbox_tier"),
        }))
        return 0

    mode = "live" if args.live else ("offline" if args.offline else "offline_smoke")
    arms = _parse_arms(args.ablations)
    out.mkdir(parents=True, exist_ok=True)

    # Freeze transfer-pilot/v3 cohort protocol descriptor
    parsed_models = parse_model_specs(args.models, base_url=args.base_url, model_endpoints=args.model_endpoints)
    schedule = build_cell_schedule(
        mode=mode,
        arms=arms,
        null_repeats=args.null_repeats,
        tier2_only=True,
        model_specs=parsed_models if mode == "live" else None,
    )
    protocol_doc: dict[str, Any] = {
        "schema": COHORT_SCHEMA_V3,
        "planning_protocol": "research-runtime/v3",
        "comparison_schema": "open-unit-ci/v1",
        "tasks": list(TIER2_TASKS),
        "arms": list(arms),
        "planned_cells": len(schedule),
        "cells": [
            {"cell_id": c["cell_id"], "task_id": c["task_id"], "arm": c["arm"], "seed": c["seed"]}
            for c in schedule
        ],
    }
    protocol_doc["protocol_sha256"] = digest(protocol_doc)
    write_json(out / "protocol.json", protocol_doc)

    report = run_long_horizon_benchmark(
        out,
        mode=mode,
        arms=arms,
        null_repeats=args.null_repeats,
        cache_dir=args.cache_dir,
        baseline_report=args.baseline_report,
        models=args.models,
        model_endpoints=args.model_endpoints,
        base_url=args.base_url,
        require_strict_sandbox=args.require_strict_sandbox,
        allow_windows_lowil=args.allow_windows_lowil,
        tier2_only=True,
    )
    write_json(out / "report.json", report)
    print(json.dumps({
        "schema": report["schema"],
        "cohort_schema": report["cohort_schema"],
        "mode": report["mode"],
        "sandbox_tier": report["sandbox_tier"],
        "total_cells": report["execution_conditions"]["total_cells"],
        "gate_passed": report["gate_passed"],
        "ablation_comparison": report["ablation_comparison"],
        "null_fdr_gate": report["null_fdr_gate"],
        "report_json": str(out / "long_horizon_report.json"),
        "summary_md": str(out / "long_horizon_summary.md"),
    }, ensure_ascii=False, indent=2))
    return 0 if report["gate_passed"] else 1


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
