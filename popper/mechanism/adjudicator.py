"""Fail-closed mechanism adjudicator (M11).

Never claims absolute proof: the strongest positive verdict is strictly
`mechanistically_corroborated_within_tested_interventions` and requires 100%
of required tests across all 4 mandatory classes to pass.
"""
from __future__ import annotations

from typing import Any, Literal, Sequence

from pydantic import Field

from ..core import ProtocolError, digest
from .compiler import MANDATORY_TEST_CLASSES, DiscriminatingTestBattery
from .program import _MechanismBaseModel

MECHANISM_VERDICTS = (
    "unverified",
    "mechanistically_corroborated_within_tested_interventions",
    "confounded",
    "refuted",
    "inconclusive",
)


class InterventionTestResult(_MechanismBaseModel):
    test_id: str = Field(min_length=1)
    kind: Literal[
        "negative_control",
        "targeted_ablation",
        "invariance_perturbation",
        "formal_invariant_check",
    ]
    passed: bool
    metric_delta: float | None = None
    evaluator_receipt_sha256: str | None = None
    notes: str = ""


class MechanismVerdict(_MechanismBaseModel):
    verdict_id: str = Field(min_length=1)
    program_id: str = Field(min_length=1)
    battery_id: str = Field(min_length=1)
    battery_sha256: str = Field(min_length=64, max_length=64)
    mechanism_status: Literal[
        "unverified",
        "mechanistically_corroborated_within_tested_interventions",
        "confounded",
        "refuted",
        "inconclusive",
    ]
    passed_tests: list[str] = Field(default_factory=list)
    failed_tests: list[str] = Field(default_factory=list)
    missing_tests: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    verdict_sha256: str = Field(min_length=64, max_length=64)


class MechanismAdjudicator:
    """Fail-closed adjudicator mapping battery specs + test results to a `MechanismVerdict`."""

    def adjudicate(
        self,
        battery: DiscriminatingTestBattery | dict[str, Any],
        results: Sequence[InterventionTestResult | dict[str, Any]],
    ) -> MechanismVerdict:
        bat = (
            battery
            if isinstance(battery, DiscriminatingTestBattery)
            else DiscriminatingTestBattery.model_validate(battery)
        )
        expected_sha = digest({
            "program_id": bat.program_id,
            "schema_version": bat.schema_version,
            "tests": [t.to_dict() for t in bat.tests],
        })
        if bat.battery_sha256 != expected_sha:
            raise ProtocolError("DiscriminatingTestBattery battery_sha256 mismatch (tampered battery)")

        parsed_results: dict[str, InterventionTestResult] = {}
        for item in results:
            res = item if isinstance(item, InterventionTestResult) else InterventionTestResult.model_validate(item)
            if res.test_id in parsed_results:
                raise ProtocolError(f"Duplicate InterventionTestResult for test_id={res.test_id!r}")
            parsed_results[res.test_id] = res

        spec_by_id = {t.test_id: t for t in bat.tests}
        for tid, res in parsed_results.items():
            if tid not in spec_by_id:
                raise ProtocolError(f"InterventionTestResult references unknown test_id={tid!r}")
            if spec_by_id[tid].kind != res.kind:
                raise ProtocolError(
                    f"InterventionTestResult kind mismatch for {tid!r}: "
                    f"expected {spec_by_id[tid].kind!r}, got {res.kind!r}"
                )

        passed_tests: list[str] = []
        failed_tests: list[str] = []
        missing_tests: list[str] = []
        neg_ctrl_failed: list[str] = []
        other_required_failed: list[str] = []
        passed_kinds: set[str] = set()

        for spec in bat.tests:
            res = parsed_results.get(spec.test_id)
            if res is None:
                if spec.required:
                    missing_tests.append(spec.test_id)
                continue
            if res.passed:
                passed_tests.append(spec.test_id)
                if spec.required:
                    passed_kinds.add(spec.kind)
            else:
                failed_tests.append(spec.test_id)
                if spec.kind == "negative_control":
                    neg_ctrl_failed.append(spec.test_id)
                elif spec.required:
                    other_required_failed.append(spec.test_id)

        reasons: list[str] = []
        if neg_ctrl_failed:
            status: Literal[
                "unverified",
                "mechanistically_corroborated_within_tested_interventions",
                "confounded",
                "refuted",
                "inconclusive",
            ] = "confounded"
            reasons.append(
                f"Negative control failed ({', '.join(neg_ctrl_failed)}); "
                "observed effect is confounded or spurious."
            )
        elif other_required_failed:
            status = "refuted"
            reasons.append(
                f"Required discriminating test(s) failed ({', '.join(other_required_failed)}); "
                "proposed mechanism is refuted."
            )
        elif missing_tests or not set(MANDATORY_TEST_CLASSES) <= passed_kinds:
            status = "inconclusive"
            if missing_tests:
                reasons.append(f"Missing required test result(s): {', '.join(missing_tests)}.")
            missing_classes = sorted(set(MANDATORY_TEST_CLASSES) - passed_kinds)
            if missing_classes:
                reasons.append(f"Uncovered mandatory test class(es): {', '.join(missing_classes)}.")
        else:
            status = "mechanistically_corroborated_within_tested_interventions"
            reasons.append(
                f"All {len(passed_tests)} required discriminating tests passed across all 4 mandatory classes "
                "(negative_control, targeted_ablation, invariance_perturbation, formal_invariant_check); "
                "corroborated within tested interventions only."
            )

        verdict_body = {
            "program_id": bat.program_id,
            "battery_id": bat.battery_id,
            "battery_sha256": bat.battery_sha256,
            "mechanism_status": status,
            "passed_tests": sorted(passed_tests),
            "failed_tests": sorted(failed_tests),
            "missing_tests": sorted(missing_tests),
            "reasons": reasons,
        }
        verdict_sha = digest(verdict_body)
        return MechanismVerdict(
            verdict_id="MVR-" + verdict_sha[:16],
            verdict_sha256=verdict_sha,
            **verdict_body,
        )


__all__ = [
    "MECHANISM_VERDICTS",
    "InterventionTestResult",
    "MechanismAdjudicator",
    "MechanismVerdict",
]
