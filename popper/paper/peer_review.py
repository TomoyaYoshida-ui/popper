"""M12-1: Adversarial peer-review loop and proposal-only follow-up experiment generator."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..core import ProtocolError, digest, read_json
from ..literature import LiteratureGraphStore
from .ast_nodes import PaperDocument
from .compiler import verify_compiled_paper

_CORROBORATED_STATUS = "mechanistically_corroborated_within_tested_interventions"
_ABLATION_RE = re.compile(r"\b(?:ablat|intervention|counterfactual|knockout)\b", re.I)
_NEG_CTRL_RE = re.compile(r"\b(?:negative\s+control|null\s+control|pure[- ]noise|fdr|permutation\s+control)\b", re.I)


class _ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ReviewCritique(_ReviewModel):
    """A single structured adversarial peer-review critique."""

    critique_id: str = Field(min_length=1)
    severity: Literal["minor", "major", "blocking"]
    category: Literal[
        "missing_ablation",
        "overclaimed_scope",
        "citation_mismatch",
        "unverified_mechanism_overclaim",
        "missing_limitations",
        "negative_control_gap",
        "reproducibility_gap",
    ]
    message: str = Field(min_length=1)
    suggested_action: str = Field(min_length=1)


class FollowUpDesignRequest(_ReviewModel):
    """Read-only, proposal-only follow-up experiment request generated from a review critique."""

    request_id: str = Field(min_length=1)
    source_critique_id: str = Field(min_length=1)
    target_kind: Literal["ablation", "negative_control", "citation_grounding", "scope_revision"]
    specification: str = Field(min_length=1)
    status: Literal["proposed_unregistered"] = "proposed_unregistered"
    execution_ready: Literal[False] = False


class PeerReviewReport(_ReviewModel):
    """Structured adversarial peer-review report for a compiled proof-carrying paper."""

    review_id: str = Field(min_length=1)
    paper_id: str = Field(min_length=1)
    decision: Literal["accept_verified", "major_revision", "reject"]
    critiques: list[ReviewCritique] = Field(default_factory=list)
    follow_up_requests: list[FollowUpDesignRequest] = Field(default_factory=list)
    verification_ok: bool


def _make_critique_id(paper_id: str, category: str, message: str) -> str:
    return "CRIT-" + digest({"paper_id": paper_id, "category": category, "message": message})[:12]


def _make_request_id(critique_id: str, target_kind: str) -> str:
    return "FREQ-" + digest({"critique_id": critique_id, "target_kind": target_kind})[:12]


def _target_kind_for_category(category: str) -> Literal["ablation", "negative_control", "citation_grounding", "scope_revision"]:
    if category in {"missing_ablation", "unverified_mechanism_overclaim"}:
        return "ablation"
    if category == "negative_control_gap":
        return "negative_control"
    if category == "citation_mismatch":
        return "citation_grounding"
    return "scope_revision"


class AdversarialPeerReviewer:
    """Audits compiled papers offline and routes major/blocking critiques into FollowUpDesignRequests."""

    def review(
        self,
        paper_dir: str | Path,
        *,
        literature_store: LiteratureGraphStore | None = None,
        reviewer_fn: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    ) -> PeerReviewReport:
        root = Path(paper_dir).resolve()
        verification = verify_compiled_paper(root, literature_store=literature_store)
        paper_id = verification.paper_id or "UNKNOWN-PAPER"

        critiques: list[ReviewCritique] = []
        if not verification.ok:
            for issue in verification.issues:
                category: Literal[
                    "missing_ablation",
                    "overclaimed_scope",
                    "citation_mismatch",
                    "unverified_mechanism_overclaim",
                    "missing_limitations",
                    "negative_control_gap",
                    "reproducibility_gap",
                ] = (
                    "citation_mismatch"
                    if "citation" in issue.code
                    else "unverified_mechanism_overclaim"
                    if "mechanism" in issue.code
                    else "missing_limitations"
                    if "limitations" in issue.code
                    else "reproducibility_gap"
                )
                cid = _make_critique_id(paper_id, category, issue.message)
                critiques.append(
                    ReviewCritique(
                        critique_id=cid,
                        severity="blocking",
                        category=category,
                        message=f"Offline verification failed ({issue.code}): {issue.message}",
                        suggested_action=f"Fix {issue.path} and recompile the proof-carrying paper.",
                    )
                )

        ast_path = root / "paper_ast.json"
        doc: PaperDocument | None = None
        if ast_path.is_file() and not ast_path.is_symlink():
            try:
                doc = PaperDocument.model_validate(read_json(ast_path))
                paper_id = doc.paper_id
            except Exception:
                doc = None

        if doc is not None:
            combined_prose = "\n".join(sec.prose for sec in doc.sections)
            all_citations = [c for sec in doc.sections for c in sec.citations]
            lim_sections = [sec for sec in doc.sections if sec.kind == "limitations"]

            # 1. Mechanism corroboration audit
            if doc.mechanism_verdict is None:
                msg = "Manuscript lacks a bound M11 MechanismVerdict; causal mechanism remains unverified."
                critiques.append(
                    ReviewCritique(
                        critique_id=_make_critique_id(paper_id, "missing_ablation", msg),
                        severity="major",
                        category="missing_ablation",
                        message=msg,
                        suggested_action=(
                            "Compile and execute an M11 DiscriminatingTestBattery (ablation + negative control + "
                            "invariance + formal check) and bind the resulting MechanismVerdict."
                        ),
                    )
                )
            elif doc.mechanism_verdict.mechanism_status != _CORROBORATED_STATUS:
                msg = (
                    f"Bound MechanismVerdict status is {doc.mechanism_verdict.mechanism_status!r} "
                    f"(not {_CORROBORATED_STATUS!r})."
                )
                critiques.append(
                    ReviewCritique(
                        critique_id=_make_critique_id(paper_id, "unverified_mechanism_overclaim", msg),
                        severity="major",
                        category="unverified_mechanism_overclaim",
                        message=msg,
                        suggested_action="Resolve failing or missing discriminating intervention tests and narrow causal claims.",
                    )
                )

            # 2. Negative control coverage audit
            if not _NEG_CTRL_RE.search(combined_prose) and (
                doc.mechanism_verdict is None
                or doc.mechanism_verdict.mechanism_status != _CORROBORATED_STATUS
            ):
                msg = "Manuscript does not report a pre-registered negative/null control evaluation."
                critiques.append(
                    ReviewCritique(
                        critique_id=_make_critique_id(paper_id, "negative_control_gap", msg),
                        severity="major",
                        category="negative_control_gap",
                        message=msg,
                        suggested_action="Run a pure-noise / label-permuted negative control and bind its null-FDR receipt.",
                    )
                )

            # 3. Citation grounding audit
            if not all_citations:
                msg = "Manuscript contains zero cryptographically bound literature citations (BoundCitation)."
                critiques.append(
                    ReviewCritique(
                        critique_id=_make_critique_id(paper_id, "citation_mismatch", msg),
                        severity="major",
                        category="citation_mismatch",
                        message=msg,
                        suggested_action="Bind related-work claims to M8 fulltext FT-* span_sha256 citations.",
                    )
                )

            # 4. Limitations depth audit
            if lim_sections and sum(len(s.prose.strip()) for s in lim_sections) < 30:
                msg = "Limitations section is overly brief (< 30 chars) and may understate scope boundaries."
                critiques.append(
                    ReviewCritique(
                        critique_id=_make_critique_id(paper_id, "missing_limitations", msg),
                        severity="minor",
                        category="missing_limitations",
                        message=msg,
                        suggested_action="Expand the limitations section with explicit scope boundaries and failure regimes.",
                    )
                )

            # Optional external reviewer callback (can only add critiques)
            if reviewer_fn is not None:
                extra = reviewer_fn({
                    "paper_id": paper_id,
                    "verification_ok": verification.ok,
                    "doc": doc.to_dict(),
                })
                if not isinstance(extra, list):
                    raise ProtocolError("reviewer_fn must return a list of ReviewCritique dicts")
                for item in extra:
                    critiques.append(ReviewCritique.model_validate(item))

        follow_ups: list[FollowUpDesignRequest] = []
        for crit in critiques:
            if crit.severity in {"major", "blocking"}:
                tkind = _target_kind_for_category(crit.category)
                follow_ups.append(
                    FollowUpDesignRequest(
                        request_id=_make_request_id(crit.critique_id, tkind),
                        source_critique_id=crit.critique_id,
                        target_kind=tkind,
                        specification=f"[{crit.category}] {crit.suggested_action}",
                        status="proposed_unregistered",
                        execution_ready=False,
                    )
                )

        if not verification.ok or any(c.severity == "blocking" for c in critiques):
            decision: Literal["accept_verified", "major_revision", "reject"] = "reject"
        elif any(c.severity == "major" for c in critiques):
            decision = "major_revision"
        else:
            decision = "accept_verified"

        review_id = "REVW-" + digest({
            "paper_id": paper_id,
            "decision": decision,
            "critiques": [c.critique_id for c in critiques],
        })[:14]

        return PeerReviewReport(
            review_id=review_id,
            paper_id=paper_id,
            decision=decision,
            critiques=critiques,
            follow_up_requests=follow_ups,
            verification_ok=verification.ok,
        )


__all__ = [
    "AdversarialPeerReviewer",
    "FollowUpDesignRequest",
    "PeerReviewReport",
    "ReviewCritique",
]
