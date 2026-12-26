"""M8-2: Literature-grounded autonomous problem formulation & Research Charter compiler.

A ResearchCharter is a read-only, proposal-only scientific artifact grounded in
cryptographically span-verified claims and contradictions from
``popper.literature.LiteratureGraphStore``.

Hard epistemic invariants:
- Every charter MUST have ``status == "proposed_unregistered"`` and
  ``execution_ready is False``.
- Every ``prior_art_gaps`` entry MUST bind to grounded, fulltext-backed claims
  (and contradictions, when referenced) verified against ``LiteratureGraphStore``
  with matching ``ft_id`` and ``span_sha256``.
- Predictions are validated against ``popper.research.prediction`` contracts.
- ``compile_charter_to_preregistration_draft`` produces a deterministic,
  read-only pre-registration draft with ``authority_required == "pre_registration"``
  and ``execution_ready is False``; it NEVER writes to ``ResearchStore`` or
  reads holdout artifacts.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from ..core import ProtocolError, digest, evaluator_pack, read_json, write_json
from ..literature import KnowledgeGap, LiteratureGraphStore
from .prediction import (
    build_prediction,
    render_prediction,
    validate_prediction,
    validate_prediction_text,
)

CHARTER_SCHEMA_VERSION = "popper.research-charter/v1"
PREREGISTRATION_DRAFT_SCHEMA_VERSION = "popper.preregistration-draft/v1"
VALID_DIRECTIONS = frozenset({"min", "max"})


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Value must contain at least one non-whitespace character")
    return value


NonBlankText = Annotated[
    str,
    StringConstraints(strict=True, min_length=1),
    AfterValidator(_require_non_blank),
]


class _CharterModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class GroundedGap(_CharterModel):
    """A literature-grounded knowledge gap or contradiction."""

    gap_id: NonBlankText
    gap_kind: NonBlankText
    summary: NonBlankText
    claim_ids: Annotated[list[NonBlankText], Field(min_length=1)]
    contradiction_id: NonBlankText | None = None
    ft_ids: Annotated[list[NonBlankText], Field(min_length=1)]
    span_sha256s: Annotated[list[NonBlankText], Field(min_length=1)]
    paper_ids: list[NonBlankText] = Field(default_factory=list)
    claim_span_bindings: dict[str, str] = Field(default_factory=dict)


class CharterHypothesis(_CharterModel):
    """A falsifiable scientific hypothesis proposed in a ResearchCharter."""

    hypothesis_id: NonBlankText
    statement: NonBlankText
    mechanism_sketch: NonBlankText
    falsification_criteria: Annotated[list[NonBlankText], Field(min_length=1)]


class CharterPrediction(_CharterModel):
    """An explicit, falsifiable prediction aligned with popper.research.prediction."""

    prediction_id: NonBlankText
    hypothesis_id: NonBlankText
    evaluator_id: NonBlankText
    metric: NonBlankText
    direction: Literal["min", "max"]
    threshold: float
    scope: NonBlankText
    statement: NonBlankText
    operator: Literal["gte", "lt"] = "gte"


class ResearchCharter(_CharterModel):
    """Proposal-only, literature-grounded scientific research charter."""

    charter_id: NonBlankText
    schema_version: Literal["popper.research-charter/v1"] = CHARTER_SCHEMA_VERSION
    title: NonBlankText
    research_question: NonBlankText
    prior_art_gaps: Annotated[list[GroundedGap], Field(min_length=1)]
    hypotheses: Annotated[list[CharterHypothesis], Field(min_length=1)]
    predictions: Annotated[list[CharterPrediction], Field(min_length=1)]
    discriminating_baselines: Annotated[list[NonBlankText], Field(min_length=1)]
    null_control_plan: NonBlankText
    status: Literal["proposed_unregistered"] = "proposed_unregistered"
    execution_ready: Literal[False] = False
    source_mode: Literal["deterministic", "llm_assisted"] = "deterministic"


class CharterValidationIssue(_CharterModel):
    """Single machine-readable validation failure for a ResearchCharter."""

    code: str
    path: str
    message: str


class CharterValidationResult(_CharterModel):
    """Result of validating a ResearchCharter against a LiteratureGraphStore."""

    ok: bool
    charter_id: str | None = None
    issues: list[CharterValidationIssue] = Field(default_factory=list)
    verified_claim_ids: list[str] = Field(default_factory=list)
    verified_contradiction_ids: list[str] = Field(default_factory=list)
    verified_ft_ids: list[str] = Field(default_factory=list)


def _issue(code: str, path: str, message: str) -> CharterValidationIssue:
    return CharterValidationIssue(code=code, path=path, message=message)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _coerce_charter(
    charter: ResearchCharter | dict[str, Any],
) -> tuple[ResearchCharter | None, str | None, list[CharterValidationIssue]]:
    """Validate structural/authority invariants and coerce dict -> ResearchCharter."""
    if isinstance(charter, ResearchCharter):
        return charter, charter.charter_id, []
    if not isinstance(charter, dict):
        return (
            None,
            None,
            [_issue("invalid_type", "$", "Charter must be a ResearchCharter or JSON object.")],
        )

    raw_id = charter.get("charter_id") if isinstance(charter.get("charter_id"), str) else None
    pre_issues: list[CharterValidationIssue] = []

    if charter.get("schema_version") != CHARTER_SCHEMA_VERSION:
        pre_issues.append(
            _issue(
                "invalid_schema_version",
                "schema_version",
                f"schema_version must be {CHARTER_SCHEMA_VERSION!r}.",
            )
        )
    if charter.get("status") != "proposed_unregistered":
        pre_issues.append(
            _issue(
                "invalid_status",
                "status",
                "Charter status must remain 'proposed_unregistered'; charters cannot self-register.",
            )
        )
    if charter.get("execution_ready") is not False:
        pre_issues.append(
            _issue(
                "execution_ready_forbidden",
                "execution_ready",
                "Charter execution_ready must be strictly False until independently pre-registered.",
            )
        )
    if pre_issues:
        return None, raw_id, pre_issues

    try:
        parsed = ResearchCharter.model_validate(charter)
    except ValidationError as exc:
        issues = [
            _issue(
                str(err.get("type") or "schema_error"),
                ".".join(str(p) for p in err.get("loc", ())) or "$",
                str(err.get("msg") or "Schema validation failed"),
            )
            for err in exc.errors(include_url=False, include_context=False, include_input=False)
        ]
        return None, raw_id, issues
    return parsed, parsed.charter_id, []


def validate_charter(
    charter: ResearchCharter | dict[str, Any],
    graph_store: LiteratureGraphStore,
) -> CharterValidationResult:
    """Hard epistemic gate verifying literature grounding, falsifiability, and authority lock."""
    parsed, charter_id, schema_issues = _coerce_charter(charter)
    if parsed is None:
        return CharterValidationResult(ok=False, charter_id=charter_id, issues=schema_issues)

    issues: list[CharterValidationIssue] = []
    verified_claims: set[str] = set()
    verified_contradictions: set[str] = set()
    verified_ft_ids: set[str] = set()

    # 1. Authority lock (defense in depth even on constructed objects)
    if parsed.status != "proposed_unregistered":
        issues.append(
            _issue("invalid_status", "status", "Charter status must be 'proposed_unregistered'.")
        )
    if parsed.execution_ready is not False:
        issues.append(
            _issue(
                "execution_ready_forbidden",
                "execution_ready",
                "Charter execution_ready must be strictly False.",
            )
        )

    # 2. Hypotheses & baselines & null control
    hyp_ids: set[str] = set()
    for idx, hyp in enumerate(parsed.hypotheses):
        if hyp.hypothesis_id in hyp_ids:
            issues.append(
                _issue(
                    "duplicate_hypothesis_id",
                    f"hypotheses[{idx}].hypothesis_id",
                    f"Duplicate hypothesis_id: {hyp.hypothesis_id!r}.",
                )
            )
        hyp_ids.add(hyp.hypothesis_id)

    norm_baselines = [b.strip().casefold() for b in parsed.discriminating_baselines]
    if len(set(norm_baselines)) != len(norm_baselines):
        issues.append(
            _issue(
                "duplicate_baseline",
                "discriminating_baselines",
                "discriminating_baselines must not contain duplicates.",
            )
        )

    # 3. Predictions validated against popper.research.prediction
    pred_ids: set[str] = set()
    for idx, pred in enumerate(parsed.predictions):
        p_path = f"predictions[{idx}]"
        if pred.prediction_id in pred_ids:
            issues.append(
                _issue(
                    "duplicate_prediction_id",
                    f"{p_path}.prediction_id",
                    f"Duplicate prediction_id: {pred.prediction_id!r}.",
                )
            )
        pred_ids.add(pred.prediction_id)

        if pred.hypothesis_id not in hyp_ids:
            issues.append(
                _issue(
                    "unknown_hypothesis_id",
                    f"{p_path}.hypothesis_id",
                    f"Prediction references unknown hypothesis_id {pred.hypothesis_id!r}.",
                )
            )
        if isinstance(pred.threshold, bool) or not math.isfinite(pred.threshold) or pred.threshold < 0:
            issues.append(
                _issue(
                    "invalid_threshold",
                    f"{p_path}.threshold",
                    "Prediction threshold must be a finite non-negative number.",
                )
            )
            continue
        try:
            contract = build_prediction(
                pred.evaluator_id,
                pred.threshold,
                scope=pred.scope,
                operator=pred.operator,
            )
            validate_prediction(
                contract,
                evaluator_id=pred.evaluator_id,
                threshold=pred.threshold,
                scope=pred.scope,
            )
        except Exception as exc:
            issues.append(
                _issue(
                    "invalid_prediction_contract",
                    p_path,
                    f"Prediction contract failed evaluator validation: {exc}",
                )
            )
            continue
        if pred.metric != contract["metric"]:
            issues.append(
                _issue(
                    "prediction_metric_mismatch",
                    f"{p_path}.metric",
                    f"Metric {pred.metric!r} does not match evaluator {pred.evaluator_id!r} ({contract['metric']!r}).",
                )
            )
        if pred.direction != contract["direction"]:
            issues.append(
                _issue(
                    "prediction_direction_mismatch",
                    f"{p_path}.direction",
                    f"Direction {pred.direction!r} does not match evaluator {pred.evaluator_id!r} ({contract['direction']!r}).",
                )
            )
        try:
            validate_prediction_text(pred.statement, pred.evaluator_id)
        except ProtocolError as exc:
            issues.append(
                _issue(
                    "prediction_text_mismatch",
                    f"{p_path}.statement",
                    str(exc),
                )
            )

    # 4. Cryptographic literature grounding gate
    for g_idx, gap in enumerate(parsed.prior_art_gaps):
        g_path = f"prior_art_gaps[{g_idx}]"
        gap_claim_set = set(gap.claim_ids)
        gap_span_set = set(gap.span_sha256s)
        gap_ft_set = set(gap.ft_ids)

        if gap.contradiction_id is not None:
            c_res = graph_store.verify_contradiction_reference(gap.contradiction_id)
            if not c_res.get("ok"):
                issues.append(
                    _issue(
                        "unverified_contradiction",
                        f"{g_path}.contradiction_id",
                        f"Contradiction {gap.contradiction_id!r} failed verification: {c_res.get('reason')}.",
                    )
                )
            else:
                edge = c_res["contradiction"]
                claim_a_id = _field(edge, "claim_a_id")
                claim_b_id = _field(edge, "claim_b_id")
                if claim_a_id not in gap_claim_set or claim_b_id not in gap_claim_set:
                    issues.append(
                        _issue(
                            "contradiction_claims_missing",
                            f"{g_path}.claim_ids",
                            f"Gap referencing contradiction {gap.contradiction_id!r} must include both "
                            f"{claim_a_id!r} and {claim_b_id!r} in claim_ids.",
                        )
                    )
                else:
                    verified_contradictions.add(gap.contradiction_id)

        for bound_cid in gap.claim_span_bindings:
            if bound_cid not in gap_claim_set:
                issues.append(
                    _issue(
                        "unbound_claim_span_binding",
                        f"{g_path}.claim_span_bindings",
                        f"claim_span_bindings references claim_id {bound_cid!r} not in gap.claim_ids.",
                    )
                )

        matched_spans: set[str] = set()
        matched_fts: set[str] = set()
        for c_idx, cid in enumerate(gap.claim_ids):
            expected_sha = gap.claim_span_bindings.get(cid)
            ref = graph_store.verify_claim_reference(cid, expected_span_sha256=expected_sha)
            if not ref.get("ok"):
                issues.append(
                    _issue(
                        "unverified_claim",
                        f"{g_path}.claim_ids[{c_idx}]",
                        f"Claim {cid!r} failed verification: {ref.get('reason')}.",
                    )
                )
                continue
            claim = ref["claim"]
            claim_paper_id = _field(claim, "paper_id")
            claim_span = _field(claim, "span_sha256")
            claim_ft = _field(claim, "ft_id")
            paper = graph_store.get_paper(claim_paper_id) if isinstance(claim_paper_id, str) else None
            if paper is None or paper.access_tier != "fulltext":
                issues.append(
                    _issue(
                        "non_fulltext_claim",
                        f"{g_path}.claim_ids[{c_idx}]",
                        f"Claim {cid!r} is not backed by a fulltext-tier paper.",
                    )
                )
                continue
            if not claim_span or claim_span not in gap_span_set:
                issues.append(
                    _issue(
                        "span_sha256_mismatch",
                        f"{g_path}.span_sha256s",
                        f"Claim {cid!r} span_sha256 is missing from gap.span_sha256s.",
                    )
                )
                continue
            if not claim_ft or claim_ft not in gap_ft_set:
                issues.append(
                    _issue(
                        "ft_id_mismatch",
                        f"{g_path}.ft_ids",
                        f"Claim {cid!r} ft_id is missing from gap.ft_ids.",
                    )
                )
                continue
            matched_spans.add(claim_span)
            matched_fts.add(claim_ft)
            verified_claims.add(cid)
            verified_ft_ids.add(claim_ft)

        unmatched_spans = sorted(gap_span_set - matched_spans)
        if unmatched_spans:
            issues.append(
                _issue(
                    "unmatched_span_sha256",
                    f"{g_path}.span_sha256s",
                    f"gap.span_sha256s contains unverified or tampered digest(s): {unmatched_spans}.",
                )
            )
        unmatched_fts = sorted(gap_ft_set - matched_fts)
        if unmatched_fts:
            issues.append(
                _issue(
                    "unmatched_ft_id",
                    f"{g_path}.ft_ids",
                    f"gap.ft_ids contains unverified fulltext reference(s): {unmatched_fts}.",
                )
            )

    if not verified_claims:
        issues.append(
            _issue(
                "no_verified_claims",
                "prior_art_gaps",
                "Charter must reference at least one cryptographically verified fulltext claim.",
            )
        )

    return CharterValidationResult(
        ok=len(issues) == 0,
        charter_id=parsed.charter_id,
        issues=issues,
        verified_claim_ids=sorted(verified_claims),
        verified_contradiction_ids=sorted(verified_contradictions),
        verified_ft_ids=sorted(verified_ft_ids),
    )


def _grounded_gap_from_knowledge_gap(
    kg: KnowledgeGap,
    graph_store: LiteratureGraphStore,
) -> GroundedGap | None:
    """Convert a LiteratureGraphStore KnowledgeGap into a strictly verified GroundedGap."""
    claim_ids: list[str] = []
    ft_ids: list[str] = []
    span_sha256s: list[str] = []
    paper_ids: list[str] = []
    bindings: dict[str, str] = {}

    contradiction_id = kg.contradiction_id
    if contradiction_id is not None:
        c_res = graph_store.verify_contradiction_reference(contradiction_id)
        if not c_res.get("ok"):
            return None

    for cid in kg.claim_ids:
        ref = graph_store.verify_claim_reference(cid)
        if not ref.get("ok"):
            continue
        claim = ref["claim"]
        claim_paper_id = _field(claim, "paper_id")
        claim_ft = _field(claim, "ft_id")
        claim_span = _field(claim, "span_sha256")
        paper = graph_store.get_paper(claim_paper_id) if isinstance(claim_paper_id, str) else None
        if paper is None or paper.access_tier != "fulltext":
            continue
        if not claim_ft or not claim_span:
            continue
        if cid not in bindings:
            claim_ids.append(cid)
            bindings[cid] = claim_span
        if claim_ft not in ft_ids:
            ft_ids.append(claim_ft)
        if claim_span not in span_sha256s:
            span_sha256s.append(claim_span)
        if claim_paper_id and claim_paper_id not in paper_ids:
            paper_ids.append(claim_paper_id)

    if not claim_ids or not ft_ids or not span_sha256s:
        return None
    if contradiction_id is not None:
        edge = graph_store.get_contradiction(contradiction_id)
        if edge is None or edge.claim_a_id not in bindings or edge.claim_b_id not in bindings:
            return None

    return GroundedGap(
        gap_id=kg.gap_id,
        gap_kind=kg.gap_kind,
        summary=kg.summary,
        claim_ids=claim_ids,
        contradiction_id=contradiction_id,
        ft_ids=ft_ids,
        span_sha256s=span_sha256s,
        paper_ids=paper_ids,
        claim_span_bindings=bindings,
    )


class CharterFormulator:
    """Deterministic + optional LLM-assisted literature-grounded ResearchCharter formulator."""

    def __init__(
        self,
        *,
        evaluator_id: str = "mae-v1",
        threshold: float = 0.05,
        scope: str = "registered_dev_scope",
        proposer_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            raise ProtocolError("evaluator_id must be a non-empty string")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or threshold < 0:
            raise ProtocolError("threshold must be a finite non-negative number")
        if not isinstance(scope, str) or not scope.strip():
            raise ProtocolError("scope must be a non-empty string")
        # Validate evaluator_id eagerly via popper.research.prediction
        self._contract = build_prediction(evaluator_id, float(threshold), scope=scope.strip())
        self.evaluator_id = evaluator_id.strip()
        self.threshold = float(threshold)
        self.scope = scope.strip()
        self._proposer_fn = proposer_fn

    def _collect_verified_gaps(
        self,
        graph_store: LiteratureGraphStore,
        *,
        topic: str | None = None,
        max_gaps: int = 3,
    ) -> list[GroundedGap]:
        if type(max_gaps) is not int or max_gaps < 1:
            raise ProtocolError("max_gaps must be a positive integer")
        raw_gaps = graph_store.find_knowledge_gaps(limit=max(max_gaps * 3, 10), topic=topic)
        verified: list[GroundedGap] = []
        for kg in raw_gaps:
            gg = _grounded_gap_from_knowledge_gap(kg, graph_store)
            if gg is not None:
                verified.append(gg)
                if len(verified) >= max_gaps:
                    break
        return verified

    def _extract_baselines(
        self,
        graph_store: LiteratureGraphStore,
        gaps: list[GroundedGap],
    ) -> list[str]:
        baselines: list[str] = ["Frozen control baseline (registered null/default reference)"]
        seen = {baselines[0].casefold()}
        cited_papers = {pid for gap in gaps for pid in gap.paper_ids}
        for claim in graph_store.list_claims(grounded_only=True):
            if claim.claim_type in {"baseline", "method"} and (
                not cited_papers or claim.paper_id in cited_papers
            ):
                label = f"{claim.paper_id}: {claim.statement}"
                if len(label) > 160:
                    label = label[:157] + "..."
                if label.casefold() not in seen:
                    seen.add(label.casefold())
                    baselines.append(label)
                if len(baselines) >= 4:
                    break
        if len(baselines) == 1:
            baselines.append("Prior-art published method baseline reproduced under identical split")
        return baselines

    def _deterministic_charter(
        self,
        graph_store: LiteratureGraphStore,
        gaps: list[GroundedGap],
        *,
        topic: str | None = None,
    ) -> ResearchCharter:
        lead = gaps[0]
        metric_name = self._contract["metric"]
        direction = self._contract["direction"]
        unit = self._contract["unit"]
        topic_prefix = f"[{topic.strip()}] " if isinstance(topic, str) and topic.strip() else ""

        if lead.contradiction_id is not None:
            title = f"{topic_prefix}Resolving Verified Literature Contradiction ({lead.gap_id})"
            question = (
                f"Under a frozen pre-registered evaluation ({metric_name}, direction={direction}), "
                f"which mechanism resolves the verified literature conflict in {lead.gap_id}: "
                f"{lead.summary}?"
            )
            h1_stmt = (
                f"Targeted intervention resolving the conflict in {lead.gap_id} achieves "
                f"direction-normalized {metric_name} improvement >= {self.threshold:.8g} {unit} "
                f"over the frozen control baseline in scope {self.scope}."
            )
            h2_stmt = (
                f"The reported conflict in {lead.gap_id} is explained by regime/scope sensitivity "
                f"or baseline mismatch; the intervention does not exceed {self.threshold:.8g} {unit} "
                f"on {metric_name} in scope {self.scope}."
            )
        else:
            title = f"{topic_prefix}Testing Literature Knowledge Gap ({lead.gap_id})"
            question = (
                f"Under a frozen pre-registered evaluation ({metric_name}, direction={direction}), "
                f"does addressing the verified literature gap in {lead.gap_id} ({lead.summary}) "
                f"improve performance by at least {self.threshold:.8g} {unit}?"
            )
            h1_stmt = (
                f"Addressing the gap in {lead.gap_id} yields a direction-normalized {metric_name} "
                f"improvement >= {self.threshold:.8g} {unit} over the frozen control baseline."
            )
            h2_stmt = (
                f"Addressing the gap in {lead.gap_id} fails to exceed {self.threshold:.8g} {unit} "
                f"on {metric_name} due to scope limits or confounds."
            )

        h1_id = "H-charter-" + digest({"gap_id": lead.gap_id, "role": "primary"})[:12]
        h2_id = "H-charter-" + digest({"gap_id": lead.gap_id, "role": "alternative"})[:12]
        hypotheses = [
            CharterHypothesis(
                hypothesis_id=h1_id,
                statement=h1_stmt,
                mechanism_sketch=(
                    f"Construct a controlled intervention directly targeting {lead.gap_kind} "
                    f"evidenced by claims {lead.claim_ids} (fulltext refs {lead.ft_ids})."
                ),
                falsification_criteria=[
                    f"Direction-normalized {metric_name} effect on independent confirmation is < {self.threshold:.8g} {unit}.",
                    "Effect disappears under the pre-registered null control or fails multiplicity-adjusted gating.",
                ],
            ),
            CharterHypothesis(
                hypothesis_id=h2_id,
                statement=h2_stmt,
                mechanism_sketch=(
                    f"Alternative scope-boundary/null explanation for {lead.gap_kind} "
                    f"across papers {lead.paper_ids or lead.ft_ids}."
                ),
                falsification_criteria=[
                    f"Direction-normalized {metric_name} effect on independent confirmation is >= {self.threshold:.8g} {unit} "
                    "with multiplicity-adjusted confidence interval above zero.",
                ],
            ),
        ]

        c_pos = build_prediction(
            self.evaluator_id, self.threshold, scope=self.scope, operator="gte"
        )
        c_alt = build_prediction(
            self.evaluator_id, self.threshold, scope=self.scope, operator="lt"
        )
        predictions = [
            CharterPrediction(
                prediction_id="PRED-" + digest({"hid": h1_id, "op": "gte"})[:12],
                hypothesis_id=h1_id,
                evaluator_id=self.evaluator_id,
                metric=metric_name,
                direction=direction,
                threshold=self.threshold,
                scope=self.scope,
                statement=render_prediction(c_pos),
                operator="gte",
            ),
            CharterPrediction(
                prediction_id="PRED-" + digest({"hid": h2_id, "op": "lt"})[:12],
                hypothesis_id=h2_id,
                evaluator_id=self.evaluator_id,
                metric=metric_name,
                direction=direction,
                threshold=self.threshold,
                scope=self.scope,
                statement=render_prediction(c_alt),
                operator="lt",
            ),
        ]

        baselines = self._extract_baselines(graph_store, gaps)
        null_control_plan = (
            f"Include a pre-registered pure-noise / label-permuted negative control arm evaluated "
            f"under the same {self.evaluator_id} ({metric_name}) evaluator with multiplicity penalty "
            f"tau_eff(M) and holdout isolation, requiring null false discovery rate <= 0.05."
        )

        charter_id = "CHARTER-" + digest({
            "schema_version": CHARTER_SCHEMA_VERSION,
            "gaps": [g.to_dict() for g in gaps],
            "evaluator_id": self.evaluator_id,
            "threshold": self.threshold,
            "scope": self.scope,
            "topic": topic or "",
        })[:16]

        return ResearchCharter(
            charter_id=charter_id,
            schema_version=CHARTER_SCHEMA_VERSION,
            title=title,
            research_question=question,
            prior_art_gaps=gaps,
            hypotheses=hypotheses,
            predictions=predictions,
            discriminating_baselines=baselines,
            null_control_plan=null_control_plan,
            status="proposed_unregistered",
            execution_ready=False,
            source_mode="deterministic",
        )

    def propose(
        self,
        graph_store: LiteratureGraphStore,
        *,
        topic: str | None = None,
        max_gaps: int = 3,
    ) -> ResearchCharter:
        """Formulate and validate a literature-grounded ResearchCharter."""
        gaps = self._collect_verified_gaps(graph_store, topic=topic, max_gaps=max_gaps)
        if not gaps:
            raise ProtocolError(
                "No verified fulltext-grounded knowledge gaps available to formulate a ResearchCharter."
            )

        if self._proposer_fn is None:
            charter = self._deterministic_charter(graph_store, gaps, topic=topic)
            validation = validate_charter(charter, graph_store)
            if not validation.ok:
                err = ProtocolError(
                    "Deterministic charter failed epistemic validation: "
                    + "; ".join(f"{i.path}: {i.code}" for i in validation.issues)
                )
                err.details = [i.to_dict() for i in validation.issues]
                raise err
            return charter

        contradictions = graph_store.find_contradictions(topic=topic, verified_only=True)
        prompt_bundle = {
            "schema_version": CHARTER_SCHEMA_VERSION,
            "topic": topic,
            "evaluator_id": self.evaluator_id,
            "metric": self._contract["metric"],
            "direction": self._contract["direction"],
            "unit": self._contract["unit"],
            "threshold": self.threshold,
            "scope": self.scope,
            "verified_gaps": [g.to_dict() for g in gaps],
            "verified_contradictions": contradictions[:max_gaps],
            "discriminating_baselines_suggested": self._extract_baselines(graph_store, gaps),
            "required_status": "proposed_unregistered",
            "required_execution_ready": False,
        }
        raw_reply = self._proposer_fn(prompt_bundle)
        if not isinstance(raw_reply, dict):
            err = ProtocolError("LLM charter proposer must return a JSON object.")
            err.details = [{"code": "invalid_type", "path": "$", "message": "Expected dict"}]
            raise err
        candidate = dict(raw_reply)
        candidate.setdefault("schema_version", CHARTER_SCHEMA_VERSION)
        candidate.setdefault("source_mode", "llm_assisted")
        validation = validate_charter(candidate, graph_store)
        if not validation.ok:
            err = ProtocolError(
                "LLM-proposed charter rejected by epistemic gate: "
                + "; ".join(f"{i.path}: {i.code}" for i in validation.issues)
            )
            err.details = [i.to_dict() for i in validation.issues]
            raise err
        return ResearchCharter.model_validate(candidate)


def compile_charter_to_preregistration_draft(
    charter: ResearchCharter | dict[str, Any],
    graph_store: LiteratureGraphStore,
) -> dict[str, Any]:
    """Compile a validated ResearchCharter into a read-only pre-registration draft.

    Never writes to ResearchStore, never opens or touches holdout artifacts,
    and always preserves ``execution_ready=False`` and
    ``authority_required="pre_registration"``.
    """
    validation = validate_charter(charter, graph_store)
    if not validation.ok:
        err = ProtocolError(
            "Cannot compile unvalidated charter to pre-registration draft: "
            + "; ".join(f"{i.path}: {i.code}" for i in validation.issues)
        )
        err.details = [i.to_dict() for i in validation.issues]
        raise err

    parsed = (
        charter
        if isinstance(charter, ResearchCharter)
        else ResearchCharter.model_validate(charter)
    )
    charter_dict = parsed.to_dict()
    charter_sha = digest(charter_dict)

    lead_pred = parsed.predictions[0]
    metric_contract = build_prediction(
        lead_pred.evaluator_id,
        lead_pred.threshold,
        scope=lead_pred.scope,
        operator=lead_pred.operator,
    )
    preds_by_hyp: dict[str, list[dict[str, Any]]] = {}
    for pred in parsed.predictions:
        preds_by_hyp.setdefault(pred.hypothesis_id, []).append(pred.to_dict())

    draft_hypotheses = []
    for hyp in parsed.hypotheses:
        hyp_preds = preds_by_hyp.get(hyp.hypothesis_id, [])
        draft_hypotheses.append({
            "hypothesis_id": hyp.hypothesis_id,
            "mechanism": hyp.statement,
            "mechanism_sketch": hyp.mechanism_sketch,
            "applicability": hyp_preds[0]["scope"] if hyp_preds else lead_pred.scope,
            "predictions": [p["statement"] for p in hyp_preds] or [lead_pred.statement],
            "falsification": list(hyp.falsification_criteria),
        })

    draft_core = {
        "schema_version": PREREGISTRATION_DRAFT_SCHEMA_VERSION,
        "charter_id": parsed.charter_id,
        "charter_sha256": charter_sha,
        "status": "proposed_unregistered",
        "execution_ready": False,
        "authority_required": "pre_registration",
        "title": parsed.title,
        "research_question": parsed.research_question,
        "prediction_contract": metric_contract,
        "hypotheses": draft_hypotheses,
        "discriminating_baselines": list(parsed.discriminating_baselines),
        "null_control_plan": parsed.null_control_plan,
        "literature_grounding": {
            "verified_claim_ids": list(validation.verified_claim_ids),
            "verified_contradiction_ids": list(validation.verified_contradiction_ids),
            "verified_ft_ids": list(validation.verified_ft_ids),
            "prior_art_gaps": [g.to_dict() for g in parsed.prior_art_gaps],
        },
    }
    draft_id = "DRAFT-" + digest(draft_core)[:16]
    return {"draft_id": draft_id, **draft_core}


def save_charter(charter: ResearchCharter, path: str | Path) -> Path:
    """Persist a ResearchCharter JSON artifact deterministically."""
    target = Path(path)
    write_json(target, charter.to_dict())
    return target


def load_charter(path: str | Path) -> dict[str, Any]:
    """Load a raw charter JSON dict for validation via validate_charter()."""
    raw = read_json(Path(path))
    if not isinstance(raw, dict):
        raise ProtocolError("Charter file must contain a JSON object.")
    return raw


__all__ = [
    "CHARTER_SCHEMA_VERSION",
    "PREREGISTRATION_DRAFT_SCHEMA_VERSION",
    "VALID_DIRECTIONS",
    "CharterFormulator",
    "CharterHypothesis",
    "CharterPrediction",
    "CharterValidationIssue",
    "CharterValidationResult",
    "GroundedGap",
    "ResearchCharter",
    "compile_charter_to_preregistration_draft",
    "load_charter",
    "save_charter",
    "validate_charter",
]
