"""End-to-end & adversarial tests for M9 (Repo Evolution + Async/OCI Workers + Domain Evaluators + CLI).

Builds a real `git init` multi-module scientific Python repository simulating a
1D harmonic oscillator (`src/features.py`, `src/solver.py`, `configs/default.json`,
frozen `eval/benchmark.py`) and verifies:
1. M9-1 atomic multi-file `search_replace` + `create_file` evolution in an
   isolated git worktree with deterministic `tree_sha256` and original-repo
   immutability.
2. Dual tamper protection: `RepoEvolutionPolicy` blocks touching frozen
   `eval/benchmark.py` or `holdout-seal.json`, and `domain_evaluators` catch
   any `evaluator_sha256` mismatch before or after execution.
3. M9-2 `StreamingArtifactStore` (chunked SHA-256 + holdout rejection), strict
   OCI `ContainerSpec` (`--network=none`, `--read-only`, holdout mount
   `SecurityError`), and `AsyncJobRunner` execution with deterministic receipts.
4. M9-3 `BenchmarkSuiteEvaluator`, `ConservationInvariantEvaluator`, and
   `ExternalVerifierEvaluator` scoring baseline (Euler, energy drifts -> fails
   conservation) vs evolved multi-file candidate (Velocity Verlet -> passes
   conservation with >10x lower MAE), plus NaN/Inf fail-closed checks.
5. CLI `popper research repo apply-patch` and `popper research repo evaluate`
   end-to-end (exit 0 on pass, exit 1 on tamper/policy/invariant failure).
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from popper.cli import main as cli_main
from popper.core import ProtocolError, file_hash, write_json
from popper.research.domain_evaluators import (
    BenchmarkSuiteEvaluator,
    ConservationInvariantEvaluator,
    ExternalVerifierEvaluator,
    check_conservation_invariants,
)
from popper.research.repo_evolution import (
    MultiFileRepoEvolutionEngine,
    RepoEvolutionPolicy,
    RepoPatchOp,
    RepoPatchSet,
    compute_repo_tree_sha256,
)
from popper.research.workers import (
    AsyncJobRunner,
    AsyncJobSpec,
    ContainerSpec,
    MountSpec,
    SecurityError,
    StreamingArtifactStore,
    build_oci_command,
)


# ---------------------------------------------------------------------------
# Real git multi-module scientific repository fixture
# ---------------------------------------------------------------------------

_FEATURES_PY = '''"""Physical force and Hamiltonian energy helpers for 1D harmonic oscillator."""
from __future__ import annotations


def acceleration(q: float, k: float = 1.0) -> float:
    return -k * q


def total_energy(q: float, p: float, k: float = 1.0) -> float:
    return 0.5 * (p * p) + 0.5 * k * (q * q)
'''

_SOLVER_PY = '''"""Baseline harmonic oscillator solver (forward Euler - drifts in energy)."""
from __future__ import annotations

import json
from pathlib import Path

from src.features import acceleration, total_energy


def simulate(dt: float, steps: int, q0: float = 1.0, p0: float = 0.0, integrator: str = "euler") -> dict:
    q, p = float(q0), float(p0)
    qs = [q]
    energies = [total_energy(q, p)]
    for _ in range(steps):
        a = acceleration(q)
        q = q + dt * p
        p = p + dt * a
        qs.append(q)
        energies.append(total_energy(q, p))
    return {"q": qs, "energy": energies, "integrator": integrator}


def run_from_config(root: Path) -> dict:
    cfg = json.loads((root / "configs" / "default.json").read_text(encoding="utf-8"))
    return simulate(
        dt=float(cfg["dt"]),
        steps=int(cfg["steps"]),
        integrator=str(cfg.get("integrator", "euler")),
    )
'''

_SYMPLECTIC_PY = '''"""Symplectic Velocity Verlet integrator conserving Hamiltonian energy."""
from __future__ import annotations

from src.features import acceleration, total_energy


def simulate_verlet(dt: float, steps: int, q0: float = 1.0, p0: float = 0.0) -> dict:
    q, p = float(q0), float(p0)
    qs = [q]
    energies = [total_energy(q, p)]
    a = acceleration(q)
    for _ in range(steps):
        p_half = p + 0.5 * dt * a
        q = q + dt * p_half
        a_next = acceleration(q)
        p = p_half + 0.5 * dt * a_next
        a = a_next
        qs.append(q)
        energies.append(total_energy(q, p))
    return {"q": qs, "energy": energies, "integrator": "verlet"}
'''

_BENCHMARK_PY = '''"""Frozen independent evaluator for the 1D harmonic oscillator repo."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worktree", required=True)
    args = parser.parse_args()
    wt = Path(args.worktree).resolve()
    sys.path.insert(0, str(wt))

    from src.solver import run_from_config

    cfg = json.loads((wt / "configs" / "default.json").read_text(encoding="utf-8"))
    dt = float(cfg["dt"])
    steps = int(cfg["steps"])
    sim = run_from_config(wt)
    qs = sim["q"]
    energies = sim["energy"]

    # Analytical solution for q(0)=1, p(0)=0, k=1 is q(t) = cos(t)
    errors = [abs(q - math.cos(i * dt)) for i, q in enumerate(qs)]
    mae = sum(errors) / len(errors)
    energy_drift = max(abs(e - energies[0]) for e in energies)

    payload = {
        "metrics": {
            "mae": mae,
            "energy_drift": energy_drift,
            "accuracy_score": max(0.0, 1.0 - mae),
        },
        "energy": energies,
        "q": qs,
        "invariant_specs": [
            {"name": "energy_conservation", "kind": "conservation", "field": "energy", "tol": 0.01},
            {"name": "trajectory_finite", "kind": "finite", "field": "q"},
            {"name": "energy_nonnegative", "kind": "bounds", "field": "energy", "min": 0.0, "max": 10.0},
        ],
        "passed": True,
    }
    print(json.dumps(payload, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def _build_scientific_git_repo(repo_dir: Path) -> tuple[Path, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "src").mkdir()
    (repo_dir / "configs").mkdir()
    (repo_dir / "eval").mkdir()

    (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "features.py").write_text(_FEATURES_PY, encoding="utf-8")
    (repo_dir / "src" / "solver.py").write_text(_SOLVER_PY, encoding="utf-8")
    write_json(repo_dir / "configs" / "default.json", {"dt": 0.1, "steps": 200, "integrator": "euler"})
    eval_script = repo_dir / "eval" / "benchmark.py"
    eval_script.write_text(_BENCHMARK_PY, encoding="utf-8")

    _git(repo_dir, "init")
    _git(repo_dir, "config", "user.email", "popper-test@example.com")
    _git(repo_dir, "config", "user.name", "Popper Test")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "Initial baseline harmonic oscillator repo")
    return eval_script, file_hash(eval_script)


def _verlet_patch_set() -> RepoPatchSet:
    return RepoPatchSet(
        rationale="Add symplectic Velocity Verlet integrator across src/symplectic.py, src/solver.py, and configs/default.json.",
        ops=(
            RepoPatchOp(
                op="create_file",
                path="src/symplectic.py",
                content=_SYMPLECTIC_PY,
            ),
            RepoPatchOp(
                op="search_replace",
                path="src/solver.py",
                edits=(
                    {
                        "old_text": "from src.features import acceleration, total_energy",
                        "new_text": (
                            "from src.features import acceleration, total_energy\n"
                            "from src.symplectic import simulate_verlet"
                        ),
                    },
                    {
                        "old_text": 'def simulate(dt: float, steps: int, q0: float = 1.0, p0: float = 0.0, integrator: str = "euler") -> dict:\n    q, p = float(q0), float(p0)',
                        "new_text": (
                            'def simulate(dt: float, steps: int, q0: float = 1.0, p0: float = 0.0, integrator: str = "euler") -> dict:\n'
                            '    if integrator == "verlet":\n'
                            '        return simulate_verlet(dt, steps, q0=q0, p0=p0)\n'
                            '    q, p = float(q0), float(p0)'
                        ),
                    },
                ),
            ),
            RepoPatchOp(
                op="search_replace",
                path="configs/default.json",
                edits=(
                    {
                        "old_text": '"integrator":"euler"',
                        "new_text": '"integrator":"verlet"',
                    },
                ),
            ),
        ),
    )


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------
# 1. Full M9-1 + M9-2 + M9-3 Multi-Module Repo End-to-End Test
# ---------------------------------------------------------------------------


def test_m9_multi_module_git_repo_evolution_workers_and_evaluators_e2e(tmp_path):
    repo_dir = tmp_path / "oscillator_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    baseline_tree_sha = compute_repo_tree_sha256(repo_dir)

    # 1. M9-1: Apply multi-file patch (create_file + 2 search_replace) in isolated git worktrees
    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py",))
    engine = MultiFileRepoEvolutionEngine(repo_dir, policy=policy)
    patch_set = _verlet_patch_set()

    wt_a = tmp_path / "wt_a"
    wt_b = tmp_path / "wt_b"
    res_a = engine.apply(patch_set, target_dir=wt_a)
    res_b = engine.apply(patch_set, target_dir=wt_b)
    try:
        assert res_a.ok is True, res_a
        assert res_b.ok is True, res_b
        assert res_a.isolation_mode == "git_worktree"
        assert res_a.tree_sha256 == res_b.tree_sha256  # deterministic across independent worktrees
        assert res_a.tree_sha256 != baseline_tree_sha
        assert res_a.created_files == ("src/symplectic.py",)
        assert set(res_a.modified_files) == {"src/solver.py", "configs/default.json"}
        # Original repo untouched
        assert compute_repo_tree_sha256(repo_dir) == baseline_tree_sha
        assert not (repo_dir / "src" / "symplectic.py").exists()

        # 2. M9-2: StreamingArtifactStore + strict OCI ContainerSpec + AsyncJobRunner
        art_store = StreamingArtifactStore(tmp_path / "artifacts", chunk_size=1024)
        cfg_ref = art_store.put_file(wt_a / "configs" / "default.json", role="config")
        assert art_store.verify(cfg_ref) is True

        # Holdout artifact staging MUST be rejected
        fake_holdout = tmp_path / "holdout-seal.json"
        fake_holdout.write_text("{}", encoding="utf-8")
        with pytest.raises(ProtocolError):
            art_store.put_file(fake_holdout)

        # Strict OCI command generation + holdout mount rejection
        out_dir = tmp_path / "oci_out"
        out_dir.mkdir()
        oci_spec = ContainerSpec(
            image="python:3.10-slim",
            command=("python", "eval/benchmark.py", "--worktree", "/workspace"),
            code_mount=MountSpec(source=str(wt_a), target="/workspace", readonly=True),
            output_mount=MountSpec(source=str(out_dir), target="/outputs", readonly=False),
            memory_mb=1024,
            cpus=1.0,
        )
        oci_cmd = build_oci_command(oci_spec)
        assert "--rm" in oci_cmd
        assert "--network=none" in oci_cmd
        assert "--read-only" in oci_cmd
        assert any(arg.startswith("/tmp:rw,noexec,nosuid") for arg in oci_cmd)

        with pytest.raises(SecurityError):
            MountSpec(source=str(fake_holdout), target="/holdout", readonly=True)

        # AsyncJobRunner executes candidate benchmark and produces deterministic receipt
        runner = AsyncJobRunner(tmp_path / "jobs", artifact_store=art_store)
        try:
            handle = runner.submit(
                AsyncJobSpec(
                    command=(sys.executable, str(eval_script.resolve()), "--worktree", str(wt_a.resolve())),
                    workdir=str(wt_a),
                    timeout_s=30.0,
                    input_artifacts=(cfg_ref,),
                )
            )
            job_res = runner.wait(handle.job_id, timeout_s=30.0)
            assert job_res.status.state == "succeeded"
            assert job_res.receipt.exit_code == 0
            assert job_res.receipt.execution_tier == "local_subprocess_fallback"
        finally:
            runner.close()

        # 3. M9-3: Domain evaluators score baseline vs evolved candidate
        bench_eval = BenchmarkSuiteEvaluator(
            evaluator_id="oscillator-benchmark-v1",
            evaluator_path=eval_script,
            expected_sha256=eval_sha,
        )
        cons_eval = ConservationInvariantEvaluator(
            evaluator_id="oscillator-conservation-v1",
            invariants=[
                {"name": "energy_conservation", "kind": "conservation", "field": "energy", "tol": 0.01},
                {"name": "trajectory_finite", "kind": "finite", "field": "q"},
            ],
            evaluator_path=eval_script,
            expected_sha256=eval_sha,
        )

        base_bench = bench_eval.evaluate(repo_dir, candidate_tree_sha256=baseline_tree_sha)
        evo_bench = bench_eval.evaluate(wt_a, candidate_tree_sha256=res_a.tree_sha256)
        assert base_bench.passed is True
        assert evo_bench.passed is True
        assert evo_bench.metrics["mae"] < base_bench.metrics["mae"] / 10.0
        assert evo_bench.metrics["energy_drift"] < 0.01

        # Conservation evaluator: baseline Euler FAILS energy conservation; Verlet PASSES!
        base_cons = cons_eval.evaluate(repo_dir, candidate_tree_sha256=baseline_tree_sha)
        evo_cons = cons_eval.evaluate(wt_a, candidate_tree_sha256=res_a.tree_sha256)
        assert base_cons.passed is False
        assert base_cons.error == "conservation_invariant_violation"
        assert evo_cons.passed is True
        assert all(item["passed"] for item in evo_cons.invariants_checked)

        # ExternalVerifierEvaluator: passes with pattern + JSON metrics
        ext_eval = ExternalVerifierEvaluator(
            evaluator_id="oscillator-external-v1",
            command=[sys.executable, str(eval_script.resolve()), "--worktree", "{worktree}"],
            evaluator_path=eval_script,
            expected_sha256=eval_sha,
            success_pattern=r'"energy_drift"',
        )
        ext_res = ext_eval.evaluate(wt_a, candidate_tree_sha256=res_a.tree_sha256)
        assert ext_res.passed is True
        assert ext_res.metrics["exit_ok"] == 1.0
        assert ext_res.metrics["mae"] == pytest.approx(evo_bench.metrics["mae"])
    finally:
        engine.cleanup_worktree(wt_a)
        engine.cleanup_worktree(wt_b)


# ---------------------------------------------------------------------------
# 2. Adversarial Tamper, Protected-Path & NaN/Inf Fail-Closed Tests
# ---------------------------------------------------------------------------


def test_m9_adversarial_evaluator_tamper_policy_and_nonfinite_fail_closed(tmp_path):
    repo_dir = tmp_path / "adv_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py",))
    engine = MultiFileRepoEvolutionEngine(repo_dir, policy=policy)

    # 1. Policy blocks modifying frozen eval/benchmark.py
    bad_eval_patch = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="replace_file",
                path="eval/benchmark.py",
                content="print('{\"metrics\": {\"mae\": 0.0}}')\n",
            ),
        )
    )
    with pytest.raises(ProtocolError, match="protected|Frozen"):
        engine.apply(bad_eval_patch, target_dir=tmp_path / "wt_bad_eval")

    # 2. Policy blocks touching holdout-seal.json
    bad_holdout_patch = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="create_file",
                path="holdout-seal.json",
                content="{}",
            ),
        )
    )
    with pytest.raises(ProtocolError, match="Protected"):
        engine.apply(bad_holdout_patch, target_dir=tmp_path / "wt_bad_holdout")

    # 3. Evaluator SHA-256 mismatch is caught fail-closed
    bench_tamper = BenchmarkSuiteEvaluator(
        evaluator_id="tamper-check",
        evaluator_path=eval_script,
        expected_sha256="0" * 64,
    )
    tamper_receipt = bench_tamper.evaluate(repo_dir)
    assert tamper_receipt.passed is False
    assert tamper_receipt.error is not None and "evaluator_sha256_mismatch" in tamper_receipt.error

    # 4. NaN / Inf / conservation violations fail closed in ConservationInvariantEvaluator
    cons_eval = ConservationInvariantEvaluator(
        evaluator_id="nan-check",
        invariants=[
            {"name": "energy_conservation", "kind": "conservation", "field": "energy", "tol": 1e-3},
            {"name": "monotonic_loss", "kind": "monotonic_nonincreasing", "field": "loss", "tol": 0.0},
        ],
    )
    nan_receipt = cons_eval.evaluate_payload({"energy": [0.5, float("nan")], "loss": [1.0, 0.5]})
    assert nan_receipt.passed is False
    assert any(c["name"] == "energy_conservation" and not c["passed"] for c in nan_receipt.invariants_checked)

    mono_fail_ok, mono_checked = check_conservation_invariants(
        {"loss": [1.0, 0.8, 0.9]},
        [{"name": "loss_dec", "kind": "monotonic_nonincreasing", "field": "loss", "tol": 0.0}],
    )
    assert mono_fail_ok is False
    assert mono_checked[0]["violations"] == 1


# ---------------------------------------------------------------------------
# 3. CLI End-to-End (`popper research repo apply-patch` & `evaluate`)
# ---------------------------------------------------------------------------


def test_m9_cli_repo_apply_patch_and_evaluate_end_to_end(tmp_path):
    repo_dir = tmp_path / "cli_repo"
    eval_script, eval_sha = _build_scientific_git_repo(repo_dir)
    patch_file = tmp_path / "verlet_patch.json"
    write_json(patch_file, _verlet_patch_set().to_dict())
    wt_dir = tmp_path / "cli_wt"

    # 1. CLI apply-patch -> exit 0
    rc, out, err = _run_cli([
        "research", "repo", "apply-patch",
        "--repo", str(repo_dir),
        "--patch", str(patch_file),
        "--out", str(wt_dir),
        "--protected", "eval/benchmark.py",
    ])
    assert rc == 0, err
    apply_res = json.loads(out)
    assert apply_res["ok"] is True
    assert apply_res["tree_sha256"]

    try:
        # 2. CLI evaluate (benchmark) -> exit 0
        rc, out, err = _run_cli([
            "research", "repo", "evaluate",
            "--worktree", str(wt_dir),
            "--evaluator", str(eval_script),
            "--expected-sha256", eval_sha,
            "--kind", "benchmark",
        ])
        assert rc == 0, err
        bench_res = json.loads(out)
        assert bench_res["passed"] is True
        assert bench_res["metrics"]["energy_drift"] < 0.01

        # 3. CLI evaluate (conservation) -> exit 0 on Verlet, exit 1 on baseline Euler
        rc, out, err = _run_cli([
            "research", "repo", "evaluate",
            "--worktree", str(wt_dir),
            "--evaluator", str(eval_script),
            "--expected-sha256", eval_sha,
            "--kind", "conservation",
        ])
        assert rc == 0, err
        assert json.loads(out)["passed"] is True

        rc, out, err = _run_cli([
            "research", "repo", "evaluate",
            "--worktree", str(repo_dir),
            "--evaluator", str(eval_script),
            "--expected-sha256", eval_sha,
            "--kind", "conservation",
        ])
        assert rc == 1
        assert json.loads(out)["passed"] is False

        # 4. CLI evaluate with wrong expected-sha256 -> exit 1 (tamper caught)
        rc, out, err = _run_cli([
            "research", "repo", "evaluate",
            "--worktree", str(wt_dir),
            "--evaluator", str(eval_script),
            "--expected-sha256", "f" * 64,
            "--kind", "benchmark",
        ])
        assert rc == 1
        tamper_out = json.loads(out)
        assert tamper_out["passed"] is False
        assert "evaluator_sha256_mismatch" in (tamper_out.get("error") or "")

        # 5. CLI apply-patch targeting protected evaluator -> exit 1
        bad_patch_file = tmp_path / "bad_patch.json"
        write_json(
            bad_patch_file,
            RepoPatchSet(
                ops=(RepoPatchOp(op="replace_file", path="eval/benchmark.py", content="pass\n"),)
            ).to_dict(),
        )
        rc, out, err = _run_cli([
            "research", "repo", "apply-patch",
            "--repo", str(repo_dir),
            "--patch", str(bad_patch_file),
            "--out", str(tmp_path / "cli_bad_wt"),
            "--protected", "eval/benchmark.py",
        ])
        assert rc == 1
        assert json.loads(out)["ok"] is False
    finally:
        MultiFileRepoEvolutionEngine(repo_dir).cleanup_worktree(wt_dir)
