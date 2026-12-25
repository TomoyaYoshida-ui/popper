"""Unified Tier-2 (transfer-pilot/v3) & Tier-3 (long-horizon/v1) evaluation runner.

Supports deterministic zero-network offline execution (`--offline-smoke`, `--offline`)
and live multi-model execution (`--live`) with dual ablations (`fixed_queue`,
`no_diagnostics`, `full_v3`), per-arm null-hypothesis FDR gating (<= 0.05),
and per-cell Proof Bundle v2 compilation & verification.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from popper.core import ProtocolError
from popper.research.long_horizon_benchmark import ARMS, run_long_horizon_benchmark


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
        description="Run M7 Tier-2 + Tier-3 long-horizon evaluation & dual-ablation benchmark."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--offline-smoke", action="store_true", help="Run fast deterministic offline smoke (N=5 null cells/arm).")
    mode_group.add_argument("--offline", action="store_true", help="Run full deterministic offline evaluation (N>=20 null cells/arm).")
    mode_group.add_argument("--live", action="store_true", help="Run live multi-model evaluation against OpenAI-compatible APIs.")

    parser.add_argument("--models", default=None, help="Comma-separated models or model@base_url entries.")
    parser.add_argument("--model-endpoints", default=None, help="JSON string or path mapping model -> endpoint config.")
    parser.add_argument("--base-url", default=None, help="Fallback OpenAI-compatible base URL for --live.")
    parser.add_argument("--ablations", default=",".join(ARMS), help="Comma-separated arms (fixed_queue,no_diagnostics,full_v3).")
    parser.add_argument("--baseline-report", type=Path, default=None, help="Optional archived v2/baseline report JSON path.")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Optional local cache dir containing winequality-red.csv.")
    parser.add_argument("--null-repeats", type=int, default=None, help="Number of null cells per arm (default: 5 smoke, 20 offline/live).")
    parser.add_argument("--require-strict-sandbox", action="store_true", help="Fail unless linux_bubblewrap_strict_v2 is active.")
    parser.add_argument("--allow-windows-lowil", action="store_true", help="Allow --live on Windows low-IL host.")
    parser.add_argument("--out", type=Path, default=ROOT / ".acceptance" / "m7-long-horizon-smoke", help="Output directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    mode = "live" if args.live else ("offline" if args.offline else "offline_smoke")
    arms = _parse_arms(args.ablations)

    report = run_long_horizon_benchmark(
        args.out,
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
        tier2_only=False,
    )
    out = Path(args.out).resolve()
    print(json.dumps({
        "schema": report["schema"],
        "mode": report["mode"],
        "sandbox_tier": report["sandbox_tier"],
        "total_cells": report["execution_conditions"]["total_cells"],
        "gate_passed": report["gate_passed"],
        "ablation_comparison": report["ablation_comparison"],
        "null_fdr_gate": report["null_fdr_gate"],
        "proof_bundle_v2_audit": report["proof_bundle_v2_audit"],
        "report_json": str(out / "long_horizon_report.json"),
        "summary_md": str(out / "long_horizon_summary.md"),
    }, ensure_ascii=False, indent=2))
    return 0 if report["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
