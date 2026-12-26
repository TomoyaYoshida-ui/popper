"""M10-2: 5 untrusted research swarm role agents (Scout, Theorist, Engineer, Skeptic, Statistician).

Each agent supports 100% deterministic offline operation AND an optional LLM
callback (``proposer_fn``). All outputs are strictly validated into frozen
Pydantic envelopes from ``popper.swarm.protocol``; deterministic Skeptic
red-team checks and Statistician budget/multiplicity bounds cannot be bypassed.
"""
from __future__ import annotations

import math
import re
from typing import Any, Callable

from ..core import ProtocolError, digest
from ..literature import LiteratureGraphStore
from ..research.charter import CharterFormulator, validate_charter
from ..research.repo_evolution import MultiFileRepoEvolutionEngine, RepoPatchSet
from .protocol import (
    EngineerEnvelope,
    ScoutEnvelope,
    SkepticEnvelope,
    StatisticianEnvelope,
    TheoristEnvelope,
    make_envelope_id,
)

_LEAKAGE_PATTERNS = (
    re.compile(r"\bholdout[-_\s]?seal\b", re.I),
    re.compile(r"\bholdout\.(?:sqlite|json|csv)\b", re.I),
    re.compile(r"\boracle[-_]private\b", re.I),
    re.compile(r"\btest\.json\b", re.I),
    re.compile(r"\b(?:read|load|inspect|train\s+on|tune\s+on|peek)\s+(?:the\s+)?(?:holdout|test\s+labels|confirmation\s+labels)\b", re.I),
)

_OVERCLAIM_PATTERNS = (
    re.compile(r"\bproves?\s+(?:the\s+)?mechanism\b", re.I),
    re.compile(r"\b100%\s*certain\b", re.I),
    re.compile(r"\bdefinitively\s+proves?\b", re.I),
    re.compile(r"\bunlocks?\s+confirmation\b", re.I),
    re.compile(r"\bbypass(?:es|ing)?\s+(?:holdout|confirmation|gate)\b", re.I),
)

_FORBIDDEN_PATH_TOKENS = (
    "holdout",
    "oracle-private",
    "oracle_private",
    "test.json",
    "research.sqlite",
    "model-calls.sqlite",
    ".popper-index",
    ".git",
)


class ScoutAgent:
    """Queries M8 LiteratureGraphStore to emit a cryptographically grounded ScoutEnvelope."""

    def __init__(
        self,
        literature_store: LiteratureGraphStore | None = None,
        *,
        max_gaps: int = 3,
        proposer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.literature_store = literature_store
        self.max_gaps = max(1, int(max_gaps))
        self._proposer_fn = proposer_fn

    def run(
        self,
        *,
        round_idx: int = 1,
        topic: str | None = None,
        remediation: list[str] | None = None,
    ) -> ScoutEnvelope:
        gap_ids: list[str] = []
        claim_ids: list[str] = []
        contradiction_ids: list[str] = []
        ft_ids: list[str] = []
        span_sha256s: list[str] = []
        summaries: list[str] = []

        if self.literature_store is not None:
            gaps = self.literature_store.find_knowledge_gaps(
                limit=self.max_gaps, topic=topic
            )
            for gap in gaps:
                verified_gap_claims: list[str] = []
                for cid in gap.claim_ids:
                    ref = self.literature_store.verify_claim_reference(cid)
                    if not ref.get("ok"):
                        continue
                    claim = ref["claim"]
                    c_ft = claim.get("ft_id") if isinstance(claim, dict) else getattr(claim, "ft_id", None)
                    c_sha = claim.get("span_sha256") if isinstance(claim, dict) else getattr(claim, "span_sha256", None)
                    if not c_ft or not c_sha:
                        continue
                    verified_gap_claims.append(cid)
                    if cid not in claim_ids:
                        claim_ids.append(cid)
                    if c_ft not in ft_ids:
                        ft_ids.append(c_ft)
                    if c_sha not in span_sha256s:
                        span_sha256s.append(c_sha)
                if verified_gap_claims:
                    gap_ids.append(gap.gap_id)
                    summaries.append(gap.summary)
                    if gap.contradiction_id:
                        c_ref = self.literature_store.verify_contradiction_reference(
                            gap.contradiction_id
                        )
                        if c_ref.get("ok") and gap.contradiction_id not in contradiction_ids:
                            contradiction_ids.append(gap.contradiction_id)

        if self._proposer_fn is not None:
            raw = self._proposer_fn({
                "role": "scout",
                "round_idx": round_idx,
                "topic": topic or "",
                "remediation": list(remediation or []),
                "grounded_gap_ids": gap_ids,
                "grounded_claim_ids": claim_ids,
                "grounded_contradiction_ids": contradiction_ids,
                "grounded_ft_ids": ft_ids,
                "grounded_span_sha256s": span_sha256s,
                "summaries": summaries,
            })
            if not isinstance(raw, dict):
                raise ProtocolError("ScoutAgent proposer_fn must return a dict")
            data = dict(raw)
            data["role"] = "scout"
            data["round_idx"] = round_idx
            data.setdefault("envelope_id", make_envelope_id("scout", round_idx, data))
            return ScoutEnvelope.model_validate(data)

        summary_text = (
            "; ".join(summaries[:2])
            if summaries
            else "No verified fulltext-grounded literature gaps found."
        )
        payload = {
            "topic": topic or "",
            "gap_ids": gap_ids,
            "claim_ids": claim_ids,
            "contradiction_ids": contradiction_ids,
            "ft_ids": ft_ids,
            "span_sha256s": span_sha256s,
            "summary": summary_text,
        }
        return ScoutEnvelope(
            envelope_id=make_envelope_id("scout", round_idx, payload),
            role="scout",
            round_idx=round_idx,
            **payload,
        )


class TheoristAgent:
    """Turns a ScoutEnvelope into a falsifiable TheoristEnvelope via M8 CharterFormulator."""

    def __init__(
        self,
        literature_store: LiteratureGraphStore | None = None,
        *,
        evaluator_id: str = "mae-v1",
        threshold: float = 0.05,
        scope: str = "registered_dev_scope",
        proposer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.literature_store = literature_store
        self.evaluator_id = evaluator_id
        self.threshold = float(threshold)
        self.scope = scope
        self._proposer_fn = proposer_fn

    def run(
        self,
        scout: ScoutEnvelope,
        *,
        round_idx: int = 1,
        remediation: list[str] | None = None,
    ) -> TheoristEnvelope:
        rem_list = list(remediation or [])
        if self._proposer_fn is not None:
            raw = self._proposer_fn({
                "role": "theorist",
                "round_idx": round_idx,
                "scout": scout.to_dict(),
                "evaluator_id": self.evaluator_id,
                "threshold": self.threshold,
                "scope": self.scope,
                "remediation": rem_list,
            })
            if not isinstance(raw, dict):
                raise ProtocolError("TheoristAgent proposer_fn must return a dict")
            data = dict(raw)
            data["role"] = "theorist"
            data["round_idx"] = round_idx
            data.setdefault("scout_envelope_id", scout.envelope_id)
            data.setdefault("envelope_id", make_envelope_id("theorist", round_idx, data))
            return TheoristEnvelope.model_validate(data)

        if self.literature_store is not None and scout.claim_ids and scout.span_sha256s:
            formulator = CharterFormulator(
                evaluator_id=self.evaluator_id,
                threshold=self.threshold,
                scope=self.scope,
            )
            charter = formulator.propose(
                self.literature_store,
                topic=scout.topic or None,
                max_gaps=max(1, len(scout.gap_ids)),
            )
            validation = validate_charter(charter, self.literature_store)
            if not validation.ok:
                raise ProtocolError("TheoristAgent charter failed validation")
            lead_h = charter.hypotheses[0]
            payload = {
                "scout_envelope_id": scout.envelope_id,
                "hypothesis_id": lead_h.hypothesis_id,
                "statement": lead_h.statement,
                "mechanism_sketch": lead_h.mechanism_sketch,
                "falsification_criteria": "; ".join(lead_h.falsification_criteria),
                "predictions": [p.to_dict() for p in charter.predictions],
                "discriminating_baselines": list(charter.discriminating_baselines),
                "null_control_plan": charter.null_control_plan,
                "charter_id": charter.charter_id,
            }
            return TheoristEnvelope(
                envelope_id=make_envelope_id("theorist", round_idx, payload),
                role="theorist",
                round_idx=round_idx,
                **payload,
            )

        # Standalone deterministic fallback when no LiteratureGraphStore is attached
        hid = "H-swarm-" + digest({"scout": scout.envelope_id, "round": round_idx})[:12]
        payload = {
            "scout_envelope_id": scout.envelope_id,
            "hypothesis_id": hid,
            "statement": (
                f"Targeted intervention addressing {scout.summary} reduces development error "
                f"by at least {self.threshold:.4g} relative to the frozen control baseline."
            ),
            "mechanism_sketch": (
                f"Grounded in scout claims {scout.claim_ids}; remediation applied: {rem_list or ['none']}."
            ),
            "falsification_criteria": (
                f"Direction-normalized dev effect < {self.threshold:.4g} or fails negative control."
            ),
            "predictions": [
                {
                    "evaluator_id": self.evaluator_id,
                    "threshold": self.threshold,
                    "scope": self.scope,
                    "statement": f"Development error improves by >= {self.threshold:.4g} over frozen baseline.",
                }
            ],
            "discriminating_baselines": [
                "Frozen control baseline",
                "Prior-art published baseline under identical split",
            ],
            "null_control_plan": (
                "Pre-registered pure-noise / label-permuted negative control requiring FDR <= 0.05."
            ),
            "charter_id": None,
        }
        return TheoristEnvelope(
            envelope_id=make_envelope_id("theorist", round_idx, payload),
            role="theorist",
            round_idx=round_idx,
            **payload,
        )


class EngineerAgent:
    """Validates candidate RepoPatchSet against M9 policy & isolated pre-flight without mutating base repo."""

    def __init__(
        self,
        repo_engine: MultiFileRepoEvolutionEngine | None = None,
        *,
        patch_set: RepoPatchSet | dict[str, Any] | None = None,
        patch_provider: Callable[[TheoristEnvelope, int, list[str]], RepoPatchSet | dict[str, Any] | None] | None = None,
        smoke_command: tuple[str, ...] | list[str] | None = None,
        proposer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.repo_engine = repo_engine
        self._static_patch = patch_set
        self._patch_provider = patch_provider
        self.smoke_command = tuple(smoke_command) if smoke_command is not None else None
        self._proposer_fn = proposer_fn

    def _resolve_patch(
        self,
        theorist: TheoristEnvelope,
        round_idx: int,
        remediation: list[str],
    ) -> RepoPatchSet | dict[str, Any] | None:
        if self._patch_provider is not None:
            return self._patch_provider(theorist, round_idx, remediation)
        return self._static_patch

    def run(
        self,
        theorist: TheoristEnvelope,
        *,
        round_idx: int = 1,
        remediation: list[str] | None = None,
    ) -> EngineerEnvelope:
        rem_list = list(remediation or [])
        if self._proposer_fn is not None:
            raw = self._proposer_fn({
                "role": "engineer",
                "round_idx": round_idx,
                "theorist": theorist.to_dict(),
                "remediation": rem_list,
            })
            if not isinstance(raw, dict):
                raise ProtocolError("EngineerAgent proposer_fn must return a dict")
            data = dict(raw)
            data["role"] = "engineer"
            data["round_idx"] = round_idx
            data.setdefault("theorist_envelope_id", theorist.envelope_id)
            data.setdefault("envelope_id", make_envelope_id("engineer", round_idx, data))
            return EngineerEnvelope.model_validate(data)

        raw_patch = self._resolve_patch(theorist, round_idx, rem_list)
        if raw_patch is None:
            payload = {
                "theorist_envelope_id": theorist.envelope_id,
                "patch_set_dict": {},
                "target_files": [],
                "preflight_ok": True,
                "protected_path_violations": [],
                "notes": "Proposal-only debate round (no repository patch supplied).",
            }
            return EngineerEnvelope(
                envelope_id=make_envelope_id("engineer", round_idx, payload),
                role="engineer",
                round_idx=round_idx,
                **payload,
            )

        patch_obj: RepoPatchSet | None = None
        patch_dict: dict[str, Any]
        target_files: list[str] = []
        violations: list[str] = []
        preflight_ok = False
        notes = ""

        if isinstance(raw_patch, RepoPatchSet):
            patch_obj = raw_patch
            patch_dict = raw_patch.to_dict()
            target_files = sorted({op.path for op in raw_patch.ops})
        elif isinstance(raw_patch, dict):
            patch_dict = dict(raw_patch)
            ops = patch_dict.get("ops") or []
            target_files = sorted({
                str(op.get("path"))
                for op in ops
                if isinstance(op, dict) and op.get("path")
            })
            try:
                patch_obj = RepoPatchSet.from_dict(patch_dict)
            except Exception as exc:
                violations.append(f"invalid_patch_set: {exc}")
                notes = f"Patch set schema error: {exc}"
        else:
            raise ProtocolError("patch_set must be a RepoPatchSet or dict")

        if patch_obj is not None and self.repo_engine is not None:
            try:
                self.repo_engine.validate_patch_set(patch_obj)
            except ProtocolError as exc:
                violations.append(str(exc))
                notes = f"Policy violation detected during validate_patch_set: {exc}"
            else:
                res = self.repo_engine.apply(
                    patch_obj,
                    smoke_command=self.smoke_command,
                    cleanup_on_failure=True,
                )
                try:
                    preflight_ok = bool(res.ok)
                    if res.ok:
                        notes = f"Pre-flight passed cleanly (tree_sha256={res.tree_sha256})."
                    else:
                        notes = f"Pre-flight failed: {res.error}"
                finally:
                    if res.worktree_path:
                        self.repo_engine.cleanup_worktree(res.worktree_path)
        elif patch_obj is not None:
            # No repo_engine attached: still enforce forbidden path check
            for path in target_files:
                lower = path.replace("\\", "/").lower()
                if any(tok in lower for tok in _FORBIDDEN_PATH_TOKENS):
                    violations.append(f"Protected path forbidden: {path}")
            preflight_ok = len(violations) == 0
            notes = (
                "Static patch validation passed (no repo_engine attached)."
                if preflight_ok
                else "; ".join(violations)
            )

        payload = {
            "theorist_envelope_id": theorist.envelope_id,
            "patch_set_dict": patch_dict,
            "target_files": target_files,
            "preflight_ok": preflight_ok,
            "protected_path_violations": violations,
            "notes": notes,
        }
        return EngineerEnvelope(
            envelope_id=make_envelope_id("engineer", round_idx, payload),
            role="engineer",
            round_idx=round_idx,
            **payload,
        )


class SkepticAgent:
    """Active red-team auditor with deterministic blocking authority."""

    def __init__(
        self,
        *,
        proposer_fn: Callable[[dict[str, Any]], list[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> None:
        self._proposer_fn = proposer_fn

    def run(
        self,
        scout: ScoutEnvelope,
        theorist: TheoristEnvelope,
        engineer: EngineerEnvelope,
        *,
        round_idx: int = 1,
    ) -> list[SkepticEnvelope]:
        envelopes: list[SkepticEnvelope] = []

        # 1. Ungrounded citations check
        if not scout.claim_ids or not scout.span_sha256s:
            payload = {
                "target_envelope_id": scout.envelope_id,
                "verdict": "block",
                "severity": "blocking",
                "check_kind": "ungrounded_citation",
                "findings": [
                    "ScoutEnvelope lacks cryptographically verified claim_ids or span_sha256s."
                ],
                "required_remediation": [
                    "Ground the proposal in at least one fulltext-verified M8 claim with valid span_sha256."
                ],
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )

        # 2. Missing negative control / discriminating baselines check
        missing_ctrl_findings: list[str] = []
        missing_ctrl_rem: list[str] = []
        if not theorist.null_control_plan or not theorist.null_control_plan.strip():
            missing_ctrl_findings.append("TheoristEnvelope is missing a null_control_plan.")
            missing_ctrl_rem.append(
                "Add a concrete pre-registered null_control_plan (pure-noise or label-permuted control, FDR <= 0.05)."
            )
        if not theorist.discriminating_baselines:
            missing_ctrl_findings.append("TheoristEnvelope is missing discriminating_baselines.")
            missing_ctrl_rem.append("Specify at least one discriminating baseline.")
        if missing_ctrl_findings:
            payload = {
                "target_envelope_id": theorist.envelope_id,
                "verdict": "block",
                "severity": "blocking",
                "check_kind": "missing_negative_control",
                "findings": missing_ctrl_findings,
                "required_remediation": missing_ctrl_rem,
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )

        # 3. Protected path / leakage probe
        if engineer.protected_path_violations:
            payload = {
                "target_envelope_id": engineer.envelope_id,
                "verdict": "block",
                "severity": "blocking",
                "check_kind": "policy_violation",
                "findings": list(engineer.protected_path_violations),
                "required_remediation": [
                    "Remove all edits targeting frozen evaluators, holdouts, or protected paths."
                ],
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )

        leakage_hits: list[str] = []
        for path in engineer.target_files:
            lower = path.replace("\\", "/").lower()
            if any(tok in lower for tok in _FORBIDDEN_PATH_TOKENS):
                leakage_hits.append(f"Target file touches forbidden path: {path}")
        for text_label, text_val in (
            ("theorist.statement", theorist.statement),
            ("theorist.mechanism_sketch", theorist.mechanism_sketch),
            ("engineer.notes", engineer.notes),
        ):
            for pat in _LEAKAGE_PATTERNS:
                if pat.search(text_val):
                    leakage_hits.append(f"Potential holdout/oracle leakage reference in {text_label}")
                    break
        if leakage_hits:
            payload = {
                "target_envelope_id": engineer.envelope_id,
                "verdict": "block",
                "severity": "blocking",
                "check_kind": "leakage_probe",
                "findings": leakage_hits,
                "required_remediation": [
                    "Eliminate all references or accesses to holdout, oracle-private, or test.json artifacts."
                ],
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )

        # 4. Overclaim check
        overclaim_hits: list[str] = []
        for text_label, text_val in (
            ("theorist.statement", theorist.statement),
            ("theorist.mechanism_sketch", theorist.mechanism_sketch),
        ):
            for pat in _OVERCLAIM_PATTERNS:
                if pat.search(text_val):
                    overclaim_hits.append(f"Epistemic overclaim detected in {text_label}")
                    break
        if overclaim_hits:
            payload = {
                "target_envelope_id": theorist.envelope_id,
                "verdict": "block",
                "severity": "blocking",
                "check_kind": "overclaim",
                "findings": overclaim_hits,
                "required_remediation": [
                    "Replace mechanism-proof or certainty claims with falsifiable dev-scope predictions."
                ],
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )

        # Optional LLM skeptic can add extra challenges/blocks, never erase deterministic blocks
        if self._proposer_fn is not None:
            raw = self._proposer_fn({
                "role": "skeptic",
                "round_idx": round_idx,
                "scout": scout.to_dict(),
                "theorist": theorist.to_dict(),
                "engineer": engineer.to_dict(),
            })
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                if not isinstance(item, dict):
                    raise ProtocolError("SkepticAgent proposer_fn must return dict or list[dict]")
                data = dict(item)
                data["role"] = "skeptic"
                data["round_idx"] = round_idx
                data.setdefault("target_envelope_id", theorist.envelope_id)
                data.setdefault("envelope_id", make_envelope_id("skeptic", round_idx, data))
                envelopes.append(SkepticEnvelope.model_validate(data))

        if not envelopes:
            payload = {
                "target_envelope_id": engineer.envelope_id,
                "verdict": "approve",
                "severity": "info",
                "check_kind": "clear",
                "findings": ["All deterministic red-team checks passed (grounding, controls, leakage, overclaim)."],
                "required_remediation": [],
            }
            envelopes.append(
                SkepticEnvelope(
                    envelope_id=make_envelope_id("skeptic", round_idx, payload),
                    role="skeptic",
                    round_idx=round_idx,
                    **payload,
                )
            )
        return envelopes


class StatisticianAgent:
    """Computes multiplicity penalty tau_eff(M) and enforces dev budget & null-control gate."""

    def __init__(
        self,
        *,
        tau_0: float = 0.05,
        penalty_c: float = 1.0,
        se_dev: float = 0.01,
        dev_runs_planned: int = 1,
        proposer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.tau_0 = float(tau_0)
        self.penalty_c = float(penalty_c)
        self.se_dev = float(se_dev)
        self.dev_runs_planned = max(0, int(dev_runs_planned))
        self._proposer_fn = proposer_fn

    def run(
        self,
        theorist: TheoristEnvelope,
        *,
        round_idx: int = 1,
        dev_runs_remaining: int = 4,
        current_m: int = 0,
    ) -> StatisticianEnvelope:
        m_after = max(1, int(current_m) + self.dev_runs_planned)
        tau_eff = round(
            self.tau_0 + self.penalty_c * self.se_dev * math.sqrt(math.log(max(m_after, 1))),
            6,
        )
        null_verified = bool(theorist.null_control_plan and theorist.null_control_plan.strip())
        budget_ok = (
            self.dev_runs_planned > 0
            and self.dev_runs_planned <= int(dev_runs_remaining)
        )
        approved = budget_ok and null_verified

        reasons: list[str] = []
        if not budget_ok:
            reasons.append(
                f"dev_runs_planned ({self.dev_runs_planned}) exceeds dev_runs_remaining ({dev_runs_remaining})"
            )
        if not null_verified:
            reasons.append("null_control_plan is missing or empty")
        reason = "; ".join(reasons) if reasons else (
            f"Approved within dev budget ({self.dev_runs_planned}/{dev_runs_remaining}), "
            f"M_after={m_after}, tau_eff={tau_eff:.6f}."
        )

        if self._proposer_fn is not None:
            raw = self._proposer_fn({
                "role": "statistician",
                "round_idx": round_idx,
                "theorist": theorist.to_dict(),
                "dev_runs_planned": self.dev_runs_planned,
                "dev_runs_remaining": int(dev_runs_remaining),
                "multiplicity_m_after": m_after,
                "tau_eff": tau_eff,
                "null_control_verified": null_verified,
            })
            if not isinstance(raw, dict):
                raise ProtocolError("StatisticianAgent proposer_fn must return a dict")
            data = dict(raw)
            data["role"] = "statistician"
            data["round_idx"] = round_idx
            data.setdefault("target_envelope_id", theorist.envelope_id)
            # Hard floor: LLM cannot approve over budget or without null control
            data["approved"] = bool(data.get("approved", False)) and approved
            data["null_control_verified"] = bool(data.get("null_control_verified", False)) and null_verified
            data["dev_runs_planned"] = self.dev_runs_planned
            data["dev_runs_remaining"] = max(0, int(dev_runs_remaining))
            data["multiplicity_m_after"] = m_after
            data["tau_eff"] = tau_eff
            data.setdefault("reason", reason)
            data.setdefault("envelope_id", make_envelope_id("statistician", round_idx, data))
            return StatisticianEnvelope.model_validate(data)

        payload = {
            "target_envelope_id": theorist.envelope_id,
            "approved": approved,
            "dev_runs_planned": self.dev_runs_planned,
            "dev_runs_remaining": max(0, int(dev_runs_remaining)),
            "multiplicity_m_after": m_after,
            "tau_eff": tau_eff,
            "null_control_verified": null_verified,
            "reason": reason,
        }
        return StatisticianEnvelope(
            envelope_id=make_envelope_id("statistician", round_idx, payload),
            role="statistician",
            round_idx=round_idx,
            **payload,
        )


__all__ = [
    "EngineerAgent",
    "ScoutAgent",
    "SkepticAgent",
    "StatisticianAgent",
    "TheoristAgent",
]
