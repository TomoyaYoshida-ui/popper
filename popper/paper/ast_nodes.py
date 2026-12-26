"""M12-1: Cryptographically bound AST models for Proof-Carrying Paper Studio."""
from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

PAPER_SCHEMA_VERSION = "popper.proof-carrying-paper/v1"

SECTION_KINDS = (
    "abstract",
    "introduction",
    "related_work",
    "methodology",
    "experiments",
    "limitations",
)


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Value must contain at least one non-whitespace character")
    return value


NonBlankText = Annotated[
    str,
    StringConstraints(strict=True, min_length=1),
    AfterValidator(_require_non_blank),
]


class _PaperModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class BoundMetricValue(_PaperModel):
    """A quantitative result bound to a verified claim, observation, and receipt SHA-256."""

    metric_id: NonBlankText
    label: NonBlankText
    value: float
    unit: NonBlankText
    claim_id: NonBlankText
    observation_id: NonBlankText
    receipt_sha256: NonBlankText

    @field_validator("value")
    @classmethod
    def _validate_finite_value(cls, v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError("BoundMetricValue.value must be a finite number (no NaN/Inf/bool)")
        return float(v)


class BoundTable(_PaperModel):
    """A manuscript table whose quantitative cells are BoundMetricValue instances."""

    table_id: NonBlankText
    caption: NonBlankText
    headers: Annotated[list[NonBlankText], Field(min_length=1)]
    rows: Annotated[list[list[str | BoundMetricValue]], Field(min_length=1)]


class BoundCitation(_PaperModel):
    """A literature citation bound to an M8 fulltext FT-* ID, claim_id, and verbatim span_sha256."""

    cite_key: NonBlankText
    ft_id: NonBlankText
    claim_id: NonBlankText
    span_sha256: NonBlankText
    verbatim_excerpt: NonBlankText


class BoundFigureSpec(_PaperModel):
    """A figure specification bound to verified observation IDs and hashed series data."""

    figure_id: NonBlankText
    caption: NonBlankText
    observation_ids: Annotated[list[NonBlankText], Field(min_length=1)]
    series_data_sha256: NonBlankText
    script_ref: NonBlankText


class BoundMechanismVerdict(_PaperModel):
    """Reference to an M11 MechanismVerdict bound by verdict_sha256."""

    program_id: NonBlankText
    battery_id: NonBlankText
    mechanism_status: NonBlankText
    verdict_sha256: NonBlankText

    @classmethod
    def from_verdict(cls, verdict: Any) -> "BoundMechanismVerdict":
        data = verdict.to_dict() if hasattr(verdict, "to_dict") else dict(verdict)
        return cls(
            program_id=data["program_id"],
            battery_id=data["battery_id"],
            mechanism_status=data["mechanism_status"],
            verdict_sha256=data["verdict_sha256"],
        )


class PaperSection(_PaperModel):
    """A single structured section of a Proof-Carrying Paper."""

    section_id: NonBlankText
    heading: NonBlankText
    kind: Literal[
        "abstract",
        "introduction",
        "related_work",
        "methodology",
        "experiments",
        "limitations",
    ]
    prose: NonBlankText
    metrics: list[BoundMetricValue] = Field(default_factory=list)
    tables: list[BoundTable] = Field(default_factory=list)
    citations: list[BoundCitation] = Field(default_factory=list)
    figures: list[BoundFigureSpec] = Field(default_factory=list)


class PaperDocument(_PaperModel):
    """Top-level Proof-Carrying Paper AST."""

    paper_id: NonBlankText
    title: NonBlankText
    authors: Annotated[list[NonBlankText], Field(min_length=1)]
    sections: Annotated[list[PaperSection], Field(min_length=1)]
    mechanism_verdict: BoundMechanismVerdict | None = None
    proof_bundle_sha256: NonBlankText | None = None
    schema_version: Literal["popper.proof-carrying-paper/v1"] = PAPER_SCHEMA_VERSION


__all__ = [
    "PAPER_SCHEMA_VERSION",
    "SECTION_KINDS",
    "BoundCitation",
    "BoundFigureSpec",
    "BoundMechanismVerdict",
    "BoundMetricValue",
    "BoundTable",
    "NonBlankText",
    "PaperDocument",
    "PaperSection",
]
