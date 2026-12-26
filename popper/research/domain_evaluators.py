"""Domain-agnostic independent scientific evaluators with frozen-hash verification.

Breaks the tabular `ALIGNED_PREDICTION`-only ceiling while preserving hard
epistemic guarantees:
- Every evaluator script is verified against its frozen `expected_sha256`
  BOTH before and after execution (tamper detection).
- Candidate code never gets write authority over evaluator scripts or holdout
  secrets (sanitized subprocess environment).
- Non-finite metrics (NaN / Inf) and invariant violations fail closed
  (`passed=False`).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

from ..core import ProtocolError, file_hash

DOMAIN_EVALUATOR_SCHEMA_VERSION = "popper.domain-evaluator/v1"
VALID_EVALUATOR_KINDS = frozenset({"benchmark", "conservation", "external"})
VALID_INVARIANT_KINDS = frozenset({
    "conservation",
    "monotonic_nonincreasing",
    "monotonic_nondecreasing",
    "finite",
    "bounds",
})

_REPARSE_ATTRIBUTE = 0x400
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SENSITIVE_ENV_PREFIXES = (
    "POPPER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DASHSCOPE_API_KEY",
    "AWS_SECRET",
    "GITHUB_TOKEN",
)


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_evaluator_hash(evaluator_path: Path | str, expected_sha256: str) -> tuple[bool, str, str | None]:
    """Verify an evaluator file's SHA-256 without following symlinks/reparse points.

    Returns `(ok, actual_sha256_or_empty, error_message_or_none)`.
    """
    if not isinstance(expected_sha256, str) or not _HEX64_RE.fullmatch(expected_sha256.strip().lower()):
        return False, "", "invalid_expected_sha256"
    path = Path(evaluator_path)
    if _is_symlink_or_reparse(path):
        return False, "", f"evaluator_symlink_rejected:{path.name}"
    if not path.exists() or not path.is_file():
        return False, "", f"evaluator_not_found:{path.name}"
    actual = file_hash(path)
    if actual != expected_sha256.strip().lower():
        return False, actual, f"evaluator_sha256_mismatch:expected={expected_sha256.strip().lower()},actual={actual}"
    return True, actual, None


def _sanitized_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(k.upper().startswith(prefix) for prefix in _SENSITIVE_ENV_PREFIXES)
    }
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        for k, v in extra_env.items():
            if any(str(k).upper().startswith(prefix) for prefix in _SENSITIVE_ENV_PREFIXES):
                raise ProtocolError(f"Sensitive environment variable forbidden in evaluator: {k}")
            env[str(k)] = str(v)
    return env


def _validate_finite_metrics(raw: Any) -> tuple[dict[str, float], str | None]:
    if not isinstance(raw, dict) or not raw:
        return {}, "metrics_must_be_nonempty_object"
    cleaned: dict[str, float] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            return {}, "metric_key_must_be_nonempty_string"
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return {}, f"metric_not_numeric:{key}"
        fval = float(val)
        if not math.isfinite(fval):
            return {}, f"metric_non_finite:{key}"
        cleaned[key] = fval
    return cleaned, None


def _parse_json_stdout(stdout: str) -> tuple[dict[str, Any] | None, str | None]:
    text = stdout.strip()
    if not text:
        return None, "empty_evaluator_stdout"
    # Accept either full JSON stdout or the last JSON line.
    try:
        parsed = json.loads(text)
    except ValueError:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        parsed = None
        for line in reversed(lines):
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    break
                except ValueError:
                    continue
        if parsed is None:
            return None, "invalid_json_stdout"
    if not isinstance(parsed, dict):
        return None, "evaluator_json_must_be_object"
    return parsed, None


@dataclass(frozen=True)
class EvaluationReceipt:
    """Deterministic, tamper-evident receipt from an independent domain evaluator."""

    evaluator_id: str
    evaluator_kind: str
    evaluator_sha256: str
    candidate_tree_sha256: str
    metrics: dict[str, float]
    passed: bool
    invariants_checked: list[dict[str, Any]]
    exit_code: int
    elapsed_s: float
    stdout_sha256: str
    error: str | None = None
    schema_version: str = DOMAIN_EVALUATOR_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_conservation_invariants(
    data: dict[str, Any],
    invariant_specs: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Evaluate numerical/physical invariants fail-closed on a structured data dict.

    Supported spec kinds:
    - `conservation`: `{"name": str, "kind": "conservation", "field": str, "tol": float, "reference": float|None}`
    - `monotonic_nonincreasing`: `{"name": str, "kind": "monotonic_nonincreasing", "field": str, "tol": float}`
    - `monotonic_nondecreasing`: `{"name": str, "kind": "monotonic_nondecreasing", "field": str, "tol": float}`
    - `finite`: `{"name": str, "kind": "finite", "field": str}`
    - `bounds`: `{"name": str, "kind": "bounds", "field": str, "min": float|None, "max": float|None}`
    """
    if not invariant_specs:
        return False, [{"name": "specs", "kind": "finite", "passed": False, "reason": "no_invariants_configured"}]

    results: list[dict[str, Any]] = []
    all_passed = True

    for idx, spec in enumerate(invariant_specs):
        name = str(spec.get("name") or f"invariant_{idx}")
        kind = str(spec.get("kind") or "").strip()
        field_name = str(spec.get("field") or "").strip()
        if kind not in VALID_INVARIANT_KINDS:
            results.append({"name": name, "kind": kind, "passed": False, "reason": f"unknown_invariant_kind:{kind}"})
            all_passed = False
            continue
        if not field_name or field_name not in data:
            results.append({"name": name, "kind": kind, "passed": False, "reason": f"missing_field:{field_name}"})
            all_passed = False
            continue

        raw_val = data[field_name]
        if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            seq = [raw_val]
        elif isinstance(raw_val, list) and raw_val:
            seq = raw_val
        else:
            results.append({"name": name, "kind": kind, "passed": False, "reason": f"invalid_or_empty_series:{field_name}"})
            all_passed = False
            continue

        # Check finiteness on every element first (fail-closed on NaN / Inf / non-numeric)
        floats: list[float] = []
        bad_elem = False
        for elem in seq:
            if isinstance(elem, bool) or not isinstance(elem, (int, float)) or not math.isfinite(float(elem)):
                bad_elem = True
                break
            floats.append(float(elem))
        if bad_elem:
            results.append({"name": name, "kind": kind, "field": field_name, "passed": False, "reason": "non_finite_value"})
            all_passed = False
            continue

        if kind == "finite":
            results.append({"name": name, "kind": kind, "field": field_name, "passed": True, "count": len(floats)})
            continue

        if kind == "conservation":
            tol = float(spec.get("tol", 1e-6))
            ref = floats[0] if spec.get("reference") is None else float(spec["reference"])
            if not math.isfinite(tol) or tol < 0 or not math.isfinite(ref):
                results.append({"name": name, "kind": kind, "field": field_name, "passed": False, "reason": "invalid_tol_or_reference"})
                all_passed = False
                continue
            max_drift = max(abs(v - ref) for v in floats)
            ok = max_drift <= tol
            results.append({
                "name": name,
                "kind": kind,
                "field": field_name,
                "passed": ok,
                "max_drift": max_drift,
                "tol": tol,
                "reference": ref,
            })
            if not ok:
                all_passed = False
            continue

        if kind in {"monotonic_nonincreasing", "monotonic_nondecreasing"}:
            tol = float(spec.get("tol", 0.0))
            if not math.isfinite(tol) or tol < 0:
                results.append({"name": name, "kind": kind, "field": field_name, "passed": False, "reason": "invalid_tol"})
                all_passed = False
                continue
            violations = 0
            for prev, nxt in zip(floats, floats[1:]):
                if kind == "monotonic_nonincreasing" and nxt > prev + tol:
                    violations += 1
                elif kind == "monotonic_nondecreasing" and nxt < prev - tol:
                    violations += 1
            ok = violations == 0
            results.append({
                "name": name,
                "kind": kind,
                "field": field_name,
                "passed": ok,
                "violations": violations,
                "tol": tol,
            })
            if not ok:
                all_passed = False
            continue

        if kind == "bounds":
            lo = spec.get("min")
            hi = spec.get("max")
            lo_f = float(lo) if lo is not None else None
            hi_f = float(hi) if hi is not None else None
            actual_min = min(floats)
            actual_max = max(floats)
            ok = True
            if lo_f is not None and actual_min < lo_f:
                ok = False
            if hi_f is not None and actual_max > hi_f:
                ok = False
            results.append({
                "name": name,
                "kind": kind,
                "field": field_name,
                "passed": ok,
                "min_observed": actual_min,
                "max_observed": actual_max,
                "min_bound": lo_f,
                "max_bound": hi_f,
            })
            if not ok:
                all_passed = False

    return all_passed, results


class BenchmarkSuiteEvaluator:
    """Executes a frozen benchmark script against a candidate worktree and parses JSON metrics."""

    evaluator_kind = "benchmark"

    def __init__(
        self,
        *,
        evaluator_id: str,
        evaluator_path: Path | str,
        expected_sha256: str,
        timeout_s: float = 60.0,
        python_executable: str | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> None:
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ProtocolError("evaluator_id must be a non-empty string")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ProtocolError("timeout_s must be a positive finite number")
        self.evaluator_id = evaluator_id.strip()
        self.evaluator_path = Path(evaluator_path)
        self.expected_sha256 = expected_sha256.strip().lower()
        self.timeout_s = float(timeout_s)
        self.python_executable = python_executable or sys.executable
        self.extra_args = tuple(extra_args)

    def evaluate(
        self,
        worktree: Path | str,
        *,
        candidate_tree_sha256: str = "",
        extra_env: dict[str, str] | None = None,
    ) -> EvaluationReceipt:
        started = time.monotonic()
        ok_pre, actual_pre, err_pre = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
        if not ok_pre:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=err_pre,
            )

        wt = Path(worktree)
        if _is_symlink_or_reparse(wt) or not wt.is_dir():
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"invalid_worktree:{wt.name}",
            )

        cmd = [
            self.python_executable,
            str(self.evaluator_path.resolve()),
            "--worktree",
            str(wt.resolve()),
            *self.extra_args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(wt.resolve()),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                env=_sanitized_env(extra_env),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"evaluator_timeout:{self.timeout_s}s",
            )

        elapsed = round(time.monotonic() - started, 4)
        stdout = proc.stdout or ""
        stdout_hash = _sha256_bytes(stdout.encode("utf-8"))

        # Re-verify evaluator SHA-256 AFTER execution to catch runtime tampering!
        ok_post, actual_post, err_post = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
        if not ok_post:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=f"evaluator_tampered_during_run:{err_post}",
            )

        if proc.returncode != 0:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=f"evaluator_exit_nonzero:{proc.returncode}",
            )

        payload, parse_err = _parse_json_stdout(stdout)
        if parse_err is not None or payload is None:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=parse_err,
            )

        raw_metrics = payload.get("metrics") if "metrics" in payload else payload
        metrics, metric_err = _validate_finite_metrics(raw_metrics)
        if metric_err is not None:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=metric_err,
            )

        invariants_checked = payload.get("invariants_checked")
        if not isinstance(invariants_checked, list):
            invariants_checked = []
        payload_passed = payload.get("passed", True)
        passed = bool(payload_passed is True) and all(
            bool(item.get("passed")) for item in invariants_checked if isinstance(item, dict)
        )
        return EvaluationReceipt(
            evaluator_id=self.evaluator_id,
            evaluator_kind=self.evaluator_kind,
            evaluator_sha256=actual_post,
            candidate_tree_sha256=candidate_tree_sha256,
            metrics=metrics,
            passed=passed,
            invariants_checked=invariants_checked,
            exit_code=int(proc.returncode),
            elapsed_s=elapsed,
            stdout_sha256=stdout_hash,
            error=None if passed else (payload.get("error") or "benchmark_failed"),
        )


class ConservationInvariantEvaluator:
    """Checks numerical/physical invariants (conservation, monotonicity, finiteness, bounds)."""

    evaluator_kind = "conservation"

    def __init__(
        self,
        *,
        evaluator_id: str,
        invariants: list[dict[str, Any]],
        evaluator_path: Path | str | None = None,
        expected_sha256: str | None = None,
        timeout_s: float = 60.0,
        python_executable: str | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> None:
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ProtocolError("evaluator_id must be a non-empty string")
        self.evaluator_id = evaluator_id.strip()
        self.invariants = list(invariants)
        self.evaluator_path = Path(evaluator_path) if evaluator_path is not None else None
        self.expected_sha256 = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else None
        self.timeout_s = float(timeout_s)
        self.python_executable = python_executable or sys.executable
        self.extra_args = tuple(extra_args)

    def evaluate_payload(
        self,
        payload: dict[str, Any],
        *,
        candidate_tree_sha256: str = "",
        evaluator_sha256: str = "",
    ) -> EvaluationReceipt:
        """Directly check configured invariants on an in-memory output payload."""
        started = time.monotonic()
        raw_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ok, checked = check_conservation_invariants(payload, self.invariants)
        metrics: dict[str, float] = {}
        if isinstance(payload.get("metrics"), dict):
            parsed_metrics, err = _validate_finite_metrics(payload["metrics"])
            if err is not None:
                ok = False
                checked.append({"name": "metrics_finite", "kind": "finite", "passed": False, "reason": err})
            else:
                metrics = parsed_metrics
        metrics.setdefault("invariants_passed_ratio", (
            sum(1 for c in checked if c.get("passed")) / len(checked) if checked else 0.0
        ))
        return EvaluationReceipt(
            evaluator_id=self.evaluator_id,
            evaluator_kind=self.evaluator_kind,
            evaluator_sha256=evaluator_sha256,
            candidate_tree_sha256=candidate_tree_sha256,
            metrics=metrics,
            passed=ok,
            invariants_checked=checked,
            exit_code=0 if ok else 1,
            elapsed_s=round(time.monotonic() - started, 4),
            stdout_sha256=_sha256_bytes(raw_bytes),
            error=None if ok else "conservation_invariant_violation",
        )

    def evaluate(
        self,
        worktree: Path | str,
        *,
        candidate_tree_sha256: str = "",
        extra_env: dict[str, str] | None = None,
    ) -> EvaluationReceipt:
        """Run a frozen script against `worktree` and check configured invariants on its JSON output."""
        if self.evaluator_path is None or self.expected_sha256 is None:
            raise ProtocolError("evaluator_path and expected_sha256 are required for subprocess evaluation")
        started = time.monotonic()
        ok_pre, actual_pre, err_pre = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
        if not ok_pre:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=err_pre,
            )
        wt = Path(worktree)
        if _is_symlink_or_reparse(wt) or not wt.is_dir():
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"invalid_worktree:{wt.name}",
            )
        cmd = [
            self.python_executable,
            str(self.evaluator_path.resolve()),
            "--worktree",
            str(wt.resolve()),
            *self.extra_args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(wt.resolve()),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                env=_sanitized_env(extra_env),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_pre,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"evaluator_timeout:{self.timeout_s}s",
            )

        elapsed = round(time.monotonic() - started, 4)
        stdout = proc.stdout or ""
        stdout_hash = _sha256_bytes(stdout.encode("utf-8"))
        ok_post, actual_post, err_post = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
        if not ok_post:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=f"evaluator_tampered_during_run:{err_post}",
            )
        if proc.returncode != 0:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=f"evaluator_exit_nonzero:{proc.returncode}",
            )
        payload, parse_err = _parse_json_stdout(stdout)
        if parse_err is not None or payload is None:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_post,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=int(proc.returncode),
                elapsed_s=elapsed,
                stdout_sha256=stdout_hash,
                error=parse_err,
            )

        invariants = self.invariants or list(payload.get("invariant_specs") or [])
        ok, checked = check_conservation_invariants(payload, invariants)
        metrics: dict[str, float] = {}
        if isinstance(payload.get("metrics"), dict):
            parsed_metrics, m_err = _validate_finite_metrics(payload["metrics"])
            if m_err is not None:
                ok = False
                checked.append({"name": "metrics_finite", "kind": "finite", "passed": False, "reason": m_err})
            else:
                metrics = parsed_metrics
        metrics.setdefault("invariants_passed_ratio", (
            sum(1 for c in checked if c.get("passed")) / len(checked) if checked else 0.0
        ))
        return EvaluationReceipt(
            evaluator_id=self.evaluator_id,
            evaluator_kind=self.evaluator_kind,
            evaluator_sha256=actual_post,
            candidate_tree_sha256=candidate_tree_sha256,
            metrics=metrics,
            passed=ok,
            invariants_checked=checked,
            exit_code=int(proc.returncode),
            elapsed_s=elapsed,
            stdout_sha256=stdout_hash,
            error=None if ok else "conservation_invariant_violation",
        )


class ExternalVerifierEvaluator:
    """Bounded subprocess wrapper for external verifiers (Lean/Z3/simulator CLI)."""

    evaluator_kind = "external"

    def __init__(
        self,
        *,
        evaluator_id: str,
        command: list[str] | tuple[str, ...],
        evaluator_path: Path | str | None = None,
        expected_sha256: str | None = None,
        timeout_s: float = 60.0,
        expected_exit_code: int = 0,
        success_pattern: str | None = None,
    ) -> None:
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ProtocolError("evaluator_id must be a non-empty string")
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise ProtocolError("command must be a non-empty list of strings")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ProtocolError("timeout_s must be a positive finite number")
        self.evaluator_id = evaluator_id.strip()
        self.command = tuple(command)
        self.evaluator_path = Path(evaluator_path) if evaluator_path is not None else None
        self.expected_sha256 = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else None
        self.timeout_s = float(timeout_s)
        self.expected_exit_code = int(expected_exit_code)
        self.success_pattern = re.compile(success_pattern) if success_pattern else None

    def evaluate(
        self,
        worktree: Path | str,
        *,
        candidate_tree_sha256: str = "",
        extra_env: dict[str, str] | None = None,
    ) -> EvaluationReceipt:
        started = time.monotonic()
        actual_sha = ""
        if self.evaluator_path is not None and self.expected_sha256 is not None:
            ok_pre, actual_sha, err_pre = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
            if not ok_pre:
                return EvaluationReceipt(
                    evaluator_id=self.evaluator_id,
                    evaluator_kind=self.evaluator_kind,
                    evaluator_sha256=actual_sha,
                    candidate_tree_sha256=candidate_tree_sha256,
                    metrics={},
                    passed=False,
                    invariants_checked=[],
                    exit_code=-1,
                    elapsed_s=round(time.monotonic() - started, 4),
                    stdout_sha256=_sha256_bytes(b""),
                    error=err_pre,
                )

        wt = Path(worktree)
        if _is_symlink_or_reparse(wt) or not wt.is_dir():
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_sha,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"invalid_worktree:{wt.name}",
            )

        resolved_cmd = [part.replace("{worktree}", str(wt.resolve())) for part in self.command]
        try:
            proc = subprocess.run(
                resolved_cmd,
                cwd=str(wt.resolve()),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                env=_sanitized_env(extra_env),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EvaluationReceipt(
                evaluator_id=self.evaluator_id,
                evaluator_kind=self.evaluator_kind,
                evaluator_sha256=actual_sha,
                candidate_tree_sha256=candidate_tree_sha256,
                metrics={},
                passed=False,
                invariants_checked=[],
                exit_code=-1,
                elapsed_s=round(time.monotonic() - started, 4),
                stdout_sha256=_sha256_bytes(b""),
                error=f"external_verifier_timeout:{self.timeout_s}s",
            )

        elapsed = round(time.monotonic() - started, 4)
        stdout = proc.stdout or ""
        stdout_hash = _sha256_bytes(stdout.encode("utf-8"))

        if self.evaluator_path is not None and self.expected_sha256 is not None:
            ok_post, actual_sha, err_post = verify_evaluator_hash(self.evaluator_path, self.expected_sha256)
            if not ok_post:
                return EvaluationReceipt(
                    evaluator_id=self.evaluator_id,
                    evaluator_kind=self.evaluator_kind,
                    evaluator_sha256=actual_sha,
                    candidate_tree_sha256=candidate_tree_sha256,
                    metrics={},
                    passed=False,
                    invariants_checked=[],
                    exit_code=int(proc.returncode),
                    elapsed_s=elapsed,
                    stdout_sha256=stdout_hash,
                    error=f"evaluator_tampered_during_run:{err_post}",
                )

        exit_ok = int(proc.returncode) == self.expected_exit_code
        pattern_ok = True if self.success_pattern is None else bool(self.success_pattern.search(stdout))
        passed = exit_ok and pattern_ok
        invariants_checked = [
            {"name": "exit_code", "kind": "external", "passed": exit_ok, "expected": self.expected_exit_code, "actual": int(proc.returncode)},
        ]
        if self.success_pattern is not None:
            invariants_checked.append({"name": "success_pattern", "kind": "external", "passed": pattern_ok})

        metrics: dict[str, float] = {"exit_ok": 1.0 if exit_ok else 0.0}
        parsed, parse_err = _parse_json_stdout(stdout)
        if parse_err is None and isinstance(parsed, dict):
            raw_m = parsed.get("metrics") if isinstance(parsed.get("metrics"), dict) else None
            if raw_m is not None:
                valid_m, m_err = _validate_finite_metrics(raw_m)
                if m_err is None:
                    metrics.update(valid_m)
                else:
                    passed = False
                    invariants_checked.append({"name": "metrics_finite", "kind": "finite", "passed": False, "reason": m_err})

        error = None
        if not exit_ok:
            error = f"external_verifier_exit:{proc.returncode}"
        elif not pattern_ok:
            error = "external_verifier_pattern_mismatch"
        elif not passed:
            error = "external_verifier_failed"

        return EvaluationReceipt(
            evaluator_id=self.evaluator_id,
            evaluator_kind=self.evaluator_kind,
            evaluator_sha256=actual_sha,
            candidate_tree_sha256=candidate_tree_sha256,
            metrics=metrics,
            passed=passed,
            invariants_checked=invariants_checked,
            exit_code=int(proc.returncode),
            elapsed_s=elapsed,
            stdout_sha256=stdout_hash,
            error=error,
        )


__all__ = [
    "BenchmarkSuiteEvaluator",
    "ConservationInvariantEvaluator",
    "DOMAIN_EVALUATOR_SCHEMA_VERSION",
    "EvaluationReceipt",
    "ExternalVerifierEvaluator",
    "VALID_EVALUATOR_KINDS",
    "VALID_INVARIANT_KINDS",
    "check_conservation_invariants",
    "verify_evaluator_hash",
]
