"""One typed contract for model proposals, their schema and validation feedback.

These values are proposals, not execution authorizations or scientific facts.
Runtime identity, versions, budget and independently verified evidence remain
owned by the research controller. An invalid assessment does not invalidate a
separately parsed action.
"""
from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import (AfterValidator, BaseModel, ConfigDict, Field,
                      StringConstraints, TypeAdapter, ValidationError,
                      model_validator)

from ..core import ProtocolError


def _require_non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Value must contain at least one non-whitespace character")
    return value


NonBlankText = Annotated[
    str,
    StringConstraints(strict=True, min_length=1),
    AfterValidator(_require_non_blank),
]
EvidenceRefs = list[NonBlankText]


class RuntimeProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ExecuteCandidate(RuntimeProposal):
    """Propose one registered candidate; the controller authorizes execution."""

    kind: Literal["execute_candidate"]
    candidate_id: NonBlankText = Field(
        description="Registered execution candidate ID from the current context."
    )
    rationale: NonBlankText = Field(description="Reason for the proposed experiment.")
    evidence_refs: EvidenceRefs = Field(
        description="References to available evidence; an initial proposal may use an empty list."
    )


class ReviseHypothesis(RuntimeProposal):
    """Propose an appended hypothesis version, never an edit to evaluated facts."""

    kind: Literal["revise_hypothesis"]
    hypothesis_id: NonBlankText = Field(
        description="Registered hypothesis ID whose next version is proposed."
    )
    mechanism: NonBlankText = Field(description="Proposed explanatory mechanism.")
    applicability: NonBlankText = Field(
        description="Proposed applicability expressed using registered scope semantics."
    )
    predictions: Annotated[list[NonBlankText], Field(min_length=1)] = Field(
        description="Nonempty proposed predictions for the new hypothesis version."
    )
    rationale: NonBlankText = Field(description="Reason for revising the hypothesis.")
    evidence_refs: EvidenceRefs = Field(description="References justifying the revision proposal.")


class SearchReplaceEdit(RuntimeProposal):
    """One deterministic search-and-replace hunk applied sequentially to a Python file."""

    old_text: NonBlankText = Field(
        description="Exact existing code snippet to match uniquely in the target file."
    )
    new_text: Annotated[str, StringConstraints(strict=True)] = Field(
        description="Replacement code snippet (may be empty string to delete old_text)."
    )


class CodeEditProposal(RuntimeProposal):
    """Proposed code change for a single allowed Python file.

    Prefer `edits` (ordered search-and-replace hunks) over whole-file `replacement`.
    Provide exactly one of `edits` or `replacement`.
    """

    path: NonBlankText = Field(
        description="Relative Python file path within the allowed code files."
    )
    edits: Annotated[list[SearchReplaceEdit], Field(min_length=1)] | None = Field(
        default=None,
        description="Preferred: ordered list of exact search-and-replace hunks applied to the parent file.",
    )
    replacement: NonBlankText | None = Field(
        default=None,
        description="Alternative: complete replacement Python source code for this file.",
    )
    original_sha256: NonBlankText | None = Field(
        default=None,
        description="Optional SHA-256 hex digest of the parent file being modified.",
    )

    @model_validator(mode="after")
    def _require_edits_or_replacement(self) -> "CodeEditProposal":
        has_edits = self.edits is not None
        has_replacement = self.replacement is not None
        if has_edits == has_replacement:
            raise ValueError(
                "Provide exactly one of 'edits' (search-and-replace hunks) or 'replacement' (full file)."
            )
        return self


class EvolveHypothesis(RuntimeProposal):
    """Propose an evolved hypothesis with substantive Python code edits."""

    kind: Literal["evolve_hypothesis"]
    parent_hypothesis_id: NonBlankText = Field(
        description="Existing non-control hypothesis ID with dev evidence to evolve from."
    )
    mechanism: NonBlankText = Field(
        description="Proposed explanatory mechanism for the evolved hypothesis."
    )
    applicability: NonBlankText = Field(
        description="Proposed applicability expressed using registered scope semantics."
    )
    predictions: Annotated[list[NonBlankText], Field(min_length=1)] = Field(
        description="Nonempty proposed predictions for the evolved hypothesis."
    )
    code_edits: Annotated[list[CodeEditProposal], Field(min_length=1)] = Field(
        description=(
            "Nonempty Python code edits with changed_statement_lines > 0 "
            "(at most one entry per file path; combine multiple hunks for the same file into one edits list)."
        )
    )
    config_overrides: dict[str, Any] | None = Field(
        default=None,
        description="Optional non-empty JSON dict of allowed config overrides relative to parent.",
    )
    rationale: NonBlankText = Field(
        description="Reason for proposing this hypothesis evolution."
    )
    evidence_refs: Annotated[list[NonBlankText], Field(min_length=1)] = Field(
        description="Nonempty references to verified dev OBS-* evidence."
    )
    diagnostic_refs: list[NonBlankText] = Field(
        default_factory=list,
        description="DIAG-* diagnostic references (mandatory when parent has DIAG-* or failure/refuted state).",
    )


class StopPlanning(RuntimeProposal):
    """Stop proposing experiments; deterministic rules select any final candidate."""

    kind: Literal["stop_planning"]
    rationale: NonBlankText = Field(description="Reason to stop proposing further experiments.")
    evidence_refs: EvidenceRefs = Field(description="References informing the stopping proposal.")


RuntimeAction = Annotated[
    ExecuteCandidate | ReviseHypothesis | StopPlanning,
    Field(discriminator="kind"),
]
OpenRuntimeAction = Annotated[
    ExecuteCandidate | EvolveHypothesis | ReviseHypothesis | StopPlanning,
    Field(discriminator="kind"),
]


class AgentAssessment(RuntimeProposal):
    """Unverified model interpretation; it never overwrites evaluator judgments."""

    subject_hypothesis_id: NonBlankText = Field(
        description="Registered hypothesis being interpreted, independently of the action target."
    )
    hypothesis_version: Annotated[int, Field(strict=True, gt=0)] = Field(
        description="Positive integer version of the hypothesis being interpreted."
    )
    scope_id: NonBlankText = Field(description="Registered evidence scope being interpreted.")
    judgment: Literal["supported", "refuted", "inconclusive", "not_evaluated"] = Field(
        description="Unverified model assessment; the independent evaluator owns the scientific judgment."
    )
    rationale: NonBlankText = Field(description="Interpretation of the available verified evidence.")
    evidence_refs: EvidenceRefs = Field(description="References supporting this interpretation.")


class DecisionEnvelope(RuntimeProposal):
    """Return a proposal and, optionally, a separate unverified interpretation."""

    action: RuntimeAction
    assessment: AgentAssessment | None = Field(
        default=None,
        description="Optional unverified interpretation. It is separate from any execution or stopping proposal.",
    )


class ExecuteCandidateEnvelope(RuntimeProposal):
    """Tool envelope for execute_candidate."""

    action: ExecuteCandidate
    assessment: AgentAssessment | None = Field(
        default=None,
        description="Optional unverified interpretation. It is separate from any execution or stopping proposal.",
    )


class ReviseHypothesisEnvelope(RuntimeProposal):
    """Tool envelope for revise_hypothesis."""

    action: ReviseHypothesis
    assessment: AgentAssessment | None = Field(
        default=None,
        description="Optional unverified interpretation. It is separate from any execution or stopping proposal.",
    )


class EvolveHypothesisEnvelope(RuntimeProposal):
    """Tool envelope for evolve_hypothesis."""

    action: EvolveHypothesis
    assessment: AgentAssessment | None = Field(
        default=None,
        description="Optional unverified interpretation. It is separate from any execution or stopping proposal.",
    )


class StopPlanningEnvelope(RuntimeProposal):
    """Tool envelope for stop_planning."""

    action: StopPlanning
    assessment: AgentAssessment | None = Field(
        default=None,
        description="Optional unverified interpretation. It is separate from any execution or stopping proposal.",
    )


_ACTION_ENVELOPES = {
    "execute_candidate": ExecuteCandidateEnvelope,
    "revise_hypothesis": ReviseHypothesisEnvelope,
    "stop_planning": StopPlanningEnvelope,
}
_V3_ACTION_ENVELOPES = {
    "execute_candidate": ExecuteCandidateEnvelope,
    "evolve_hypothesis": EvolveHypothesisEnvelope,
    "stop_planning": StopPlanningEnvelope,
}
_REGISTERED_TOOL_NAMES = frozenset(_ACTION_ENVELOPES)
_V3_TOOL_NAMES = frozenset(_V3_ACTION_ENVELOPES)
_ALL_TOOL_NAMES = _REGISTERED_TOOL_NAMES | _V3_TOOL_NAMES
_ACTION_FIELD_CONTRACT = {
    "execute_candidate": {
        "allowed_fields": ["kind", "candidate_id", "rationale", "evidence_refs"],
        "forbidden_fields": ["hypothesis_id", "revision"],
    },
    "revise_hypothesis": {
        "allowed_fields": [
            "kind", "hypothesis_id", "mechanism", "applicability",
            "predictions", "rationale", "evidence_refs",
        ],
        "forbidden_fields": ["candidate_id"],
    },
    "evolve_hypothesis": {
        "allowed_fields": [
            "kind", "parent_hypothesis_id", "mechanism", "applicability",
            "predictions", "code_edits", "config_overrides", "rationale",
            "evidence_refs", "diagnostic_refs",
        ],
        "forbidden_fields": ["candidate_id", "hypothesis_id", "_revision_id"],
    },
    "stop_planning": {
        "allowed_fields": ["kind", "rationale", "evidence_refs"],
        "forbidden_fields": ["candidate_id", "hypothesis_id", "revision"],
    },
}

_ACTION_ADAPTER = TypeAdapter(RuntimeAction)
_OPEN_ACTION_ADAPTER = TypeAdapter(OpenRuntimeAction)
_SAFE_PATH_COMPONENTS = frozenset(
    {"action", "assessment", "execute_candidate", "revise_hypothesis",
     "evolve_hypothesis", "stop_planning"}
    | {name for model in (ExecuteCandidate, ReviseHypothesis, SearchReplaceEdit,
                          CodeEditProposal, EvolveHypothesis, StopPlanning,
                          AgentAssessment, DecisionEnvelope, EvolveHypothesisEnvelope)
       for name in model.model_fields}
)
_SAFE_FEEDBACK_SEGMENTS = _SAFE_PATH_COMPONENTS | frozenset({
    "$", "tool", "fulltext", "fulltext_ids", "scoop", "scoop_ids", "literature", "literature_ids", "<unknown>",
})
_SAFE_RULE_RE = re.compile(r"^[a-z0-9_]{1,80}$")


def _protocol_error(details: list[dict[str, str]]) -> ProtocolError:
    """Expose field paths and machine-readable rules, without echoing input."""
    exc = ProtocolError("Runtime protocol validation failed: " + "; ".join(
        f"{item['path']}: {item['rule']}" for item in details
    ))
    exc.details = details
    return exc


def _safe_path(location: tuple[Any, ...]) -> str:
    components = []
    for part in location:
        if type(part) is int:
            components.append(f"[{part}]")
        elif isinstance(part, str) and part in _SAFE_PATH_COMPONENTS:
            components.append(("." if components else "") + part)
        else:
            # A forbidden field name can itself contain a secret or arbitrary text.
            components.append(("." if components else "") + "<unknown>")
    return "".join(components) or "$"


def _validation_error(exc: ValidationError) -> ProtocolError:
    return _protocol_error([
        {"path": _safe_path(tuple(error["loc"])), "rule": error["type"]}
        for error in exc.errors(include_url=False, include_context=False, include_input=False)
    ])


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise _protocol_error([{"path": "$", "rule": "duplicate_field"}])
        result[key] = value
    return result


def _payload(payload: Any) -> Any:
    if isinstance(payload, (str, bytes, bytearray)):
        try:
            return json.loads(payload, object_pairs_hook=_object_pairs)
        except (ValueError, UnicodeDecodeError) as exc:
            if isinstance(exc, ProtocolError):
                raise
            raise _protocol_error([{"path": "$", "rule": "json_invalid"}]) from None
    return payload


def parse_action(
    payload: Any, *, allow_evolve: bool = False
) -> ExecuteCandidate | EvolveHypothesis | ReviseHypothesis | StopPlanning:
    """Parse an independent action object (or JSON), without reading assessment."""
    adapter = _OPEN_ACTION_ADAPTER if allow_evolve else _ACTION_ADAPTER
    try:
        return adapter.validate_python(_payload(payload))
    except ValidationError as exc:
        raise _validation_error(exc) from None


def parse_assessment(payload: Any) -> AgentAssessment | None:
    """Parse an independent optional assessment; no scores or CIs are accepted."""
    payload = _payload(payload)
    if payload is None:
        return None
    try:
        return AgentAssessment.model_validate(payload)
    except ValidationError as exc:
        raise _validation_error(exc) from None


def parse_decision(payload: Any) -> DecisionEnvelope:
    """Strict envelope parsing when both parts must be valid together."""
    try:
        return DecisionEnvelope.model_validate(_payload(payload))
    except ValidationError as exc:
        raise _validation_error(exc) from None


def decision_schema() -> dict[str, Any]:
    """Generate the exact wire schema from the models used for parsing."""
    return DecisionEnvelope.model_json_schema(mode="validation")


def v3_action_tool_schemas() -> dict[str, dict[str, Any]]:
    """Generate strict per-action JSON schemas for research-runtime/v3."""
    return {
        name: model.model_json_schema(mode="validation")
        for name, model in _V3_ACTION_ENVELOPES.items()
    }


def action_tool_schemas(*, protocol: str = "research-runtime/v1") -> dict[str, dict[str, Any]]:
    """Generate strict per-action JSON schemas keyed by registered tool name."""
    if protocol == "research-runtime/v1":
        envelopes = _ACTION_ENVELOPES
    elif protocol == "research-runtime/v3":
        envelopes = _V3_ACTION_ENVELOPES
    else:
        raise _protocol_error([{"path": "$", "rule": "unsupported_protocol"}])
    return {
        name: model.model_json_schema(mode="validation")
        for name, model in envelopes.items()
    }


def _normalize_json_list_fields(action: dict[str, Any]) -> None:
    """Decode double-encoded JSON list strings (e.g. '[\"OBS-1\"]') for ref list fields."""
    for field in ("evidence_refs", "diagnostic_refs"):
        val = action.get(field)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                try:
                    decoded = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(decoded, list) and all(isinstance(item, str) for item in decoded):
                    action[field] = decoded


def normalize_tool_payload(
    tool_name: str,
    raw_args: Any,
    *,
    allowed_tools: frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Normalize wrapped or flat tool arguments into {'action': ..., 'assessment': ...}."""
    data = _payload(raw_args)
    if not isinstance(data, dict):
        raise _protocol_error([{"path": "$", "rule": "dict_type"}])
    permitted = _REGISTERED_TOOL_NAMES if allowed_tools is None else frozenset(allowed_tools)
    if not isinstance(tool_name, str) or tool_name not in permitted:
        raise _protocol_error([{"path": "action.kind", "rule": "tool_name_mismatch"}])
    if "action" in data:
        if set(data) - {"action", "assessment"}:
            raise _protocol_error([{"path": "<unknown>", "rule": "extra_forbidden"}])
        raw_action = data["action"]
        if not isinstance(raw_action, dict):
            raise _protocol_error([{"path": "action", "rule": "dict_type"}])
        action = dict(raw_action)
        if "kind" in action and action["kind"] != tool_name:
            raise _protocol_error([{"path": "action.kind", "rule": "tool_name_mismatch"}])
        action.setdefault("kind", tool_name)
        _normalize_json_list_fields(action)
        return {"action": action, "assessment": data.get("assessment")}
    assessment = data.get("assessment")
    flat_action = {k: v for k, v in data.items() if k != "assessment"}
    if not flat_action:
        raise _protocol_error([{"path": "action", "rule": "missing"}])
    if "kind" in flat_action and flat_action["kind"] != tool_name:
        raise _protocol_error([{"path": "action.kind", "rule": "tool_name_mismatch"}])
    flat_action["kind"] = tool_name
    _normalize_json_list_fields(flat_action)
    return {"action": flat_action, "assessment": assessment}


def _sanitize_feedback_path(path: Any) -> str:
    if not isinstance(path, str) or not path:
        return "action"
    if path == "$":
        return "$"
    parts = path.split(".")
    safe_parts = []
    for part in parts:
        base = re.sub(r"(\[\d+\])+$", "", part)
        suffix = part[len(base):]
        if base in _SAFE_FEEDBACK_SEGMENTS:
            safe_parts.append(base + suffix)
        else:
            safe_parts.append("<unknown>" + suffix)
    return ".".join(safe_parts) or "action"


def _sanitize_validation_errors(error: ProtocolError) -> list[dict[str, str]]:
    raw_details = getattr(error, "details", None)
    if not isinstance(raw_details, list) or not raw_details:
        details = [{"path": "action", "rule": "registered_action_or_evidence"}]
    else:
        details = []
        for item in raw_details:
            if not isinstance(item, dict):
                continue
            path = _sanitize_feedback_path(item.get("path"))
            raw_rule = item.get("rule")
            rule = raw_rule if isinstance(raw_rule, str) and _SAFE_RULE_RE.fullmatch(raw_rule) else "invalid_value"
            details.append({"path": path, "rule": rule})
        if not details:
            details = [{"path": "action", "rule": "registered_action_or_evidence"}]
    if any(item["rule"] == "union_tag_not_found" for item in details) and not any(
        item["path"] == "action.kind" for item in details
    ):
        details.append({"path": "action.kind", "rule": "required"})
    return details


_REPAIR_HINTS_BY_RULE = {
    "duplicate_code_path": (
        "Include at most one entry per file path in code_edits; combine multiple hunks "
        "for the same file into that single entry's edits list."
    ),
    "original_sha256_mismatch": (
        "Use the exact sha256 of the chosen parent's file (from editable_code_files or "
        "evolved_parent_file_hashes[parent_hypothesis_id]), or omit original_sha256."
    ),
    "search_replace_not_found": (
        "old_text was not found verbatim in the parent file. Copy exact lines and indentation "
        "from the parent file's current source."
    ),
    "search_replace_ambiguous": (
        "old_text matched multiple locations in the parent file. Include more surrounding lines "
        "so old_text matches uniquely."
    ),
    "disallowed_config_key": (
        "Use only registered config keys (allowed_config_keys) in config_overrides."
    ),
    "forbidden_config_key": (
        "Do not include private or underscore-prefixed keys (such as _revision_id) in config_overrides."
    ),
    "list_type": (
        "Pass list fields (evidence_refs, diagnostic_refs, predictions, code_edits, edits) "
        "as JSON arrays (e.g. [\"OBS-...\"]), not JSON-encoded strings or scalars."
    ),
    "unknown_evidence": (
        "Cite only verified OBS-* identifiers present in available_evidence_refs."
    ),
    "prediction_metric_mismatch": (
        "Express predictions in terms of the frozen evaluator metric (avoid unrelated metric "
        "names like Accuracy or F1-score)."
    ),
    "diagnostic_ref_required": (
        "Evolution from a diagnosed or failed/refuted parent must cite at least one DIAG-* ID "
        "from available_diagnostic_refs."
    ),
    "json_invalid": (
        "Emit valid JSON. Prefer targeted search_replace edits=[{old_text, new_text}] over "
        "whole-file replacement strings."
    ),
    "union_tag_not_found": (
        "Include action.kind matching the called tool name."
    ),
}


def _repair_hints_for_errors(validation_errors: list[dict[str, str]]) -> list[str]:
    hints: list[str] = []
    seen: set[str] = set()
    for item in validation_errors:
        rule = item.get("rule")
        hint = _REPAIR_HINTS_BY_RULE.get(rule or "")
        if hint and hint not in seen:
            seen.add(hint)
            hints.append(hint)
    return hints


def format_repair_feedback(
    error: ProtocolError,
    *,
    action_kind: str | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return secret-free, structured contract-repair guidance for a single retry."""
    surface = context.get("action_surface") if isinstance(context, dict) else None
    is_v3_surface = isinstance(surface, dict) and "evolve_hypothesis" in surface
    is_v3 = is_v3_surface or (
        isinstance(context, dict) and context.get("planning_protocol") == "research-runtime/v3"
    )
    safe_kind = action_kind if isinstance(action_kind, str) and action_kind in _ACTION_FIELD_CONTRACT else None
    if safe_kind is not None:
        allowed_fields: Any = list(_ACTION_FIELD_CONTRACT[safe_kind]["allowed_fields"])
        forbidden_fields: Any = list(_ACTION_FIELD_CONTRACT[safe_kind]["forbidden_fields"])
    else:
        visible_kinds = _V3_TOOL_NAMES if is_v3 else _REGISTERED_TOOL_NAMES
        allowed_fields = {
            k: list(v["allowed_fields"])
            for k, v in _ACTION_FIELD_CONTRACT.items()
            if k in visible_kinds
        }
        forbidden_fields = {
            k: list(v["forbidden_fields"])
            for k, v in _ACTION_FIELD_CONTRACT.items()
            if k in visible_kinds
        }

    eligible_execute: list[str] = []
    eligible_revise: list[str] = []
    eligible_evolve_parents: list[str] = []
    available_refs: list[str] = []
    available_diag_refs: list[str] = []
    allowed_code_files: list[str] = []
    stop_allowed = True

    if isinstance(context, dict):
        if isinstance(surface, dict):
            exec_surface = surface.get("execute_candidate") or {}
            rev_surface = surface.get("revise_hypothesis") or {}
            evo_surface = surface.get("evolve_hypothesis") or {}
            stop_surface = surface.get("stop_planning") or {}
            eligible_execute = [
                x for x in (exec_surface.get("eligible_candidate_ids") or [])
                if isinstance(x, str)
            ]
            eligible_revise = [
                x for x in (rev_surface.get("eligible_hypothesis_ids") or [])
                if isinstance(x, str)
            ]
            eligible_evolve_parents = [
                x for x in (evo_surface.get("eligible_parent_hypothesis_ids") or [])
                if isinstance(x, str)
            ]
            available_refs = sorted({
                x for x in (
                    list(rev_surface.get("available_evidence_refs") or [])
                    + list(evo_surface.get("available_evidence_refs") or [])
                )
                if isinstance(x, str)
            })
            available_diag_refs = [
                x for x in (evo_surface.get("available_diagnostic_refs") or [])
                if isinstance(x, str)
            ]
            allowed_code_files = [
                x for x in (evo_surface.get("allowed_code_files") or [])
                if isinstance(x, str)
            ]
            stop_allowed = bool(stop_surface.get("allowed", True))
        else:
            candidates = context.get("candidates") or []
            unexecuted = [
                c["hypothesis_id"]
                for c in candidates
                if isinstance(c, dict) and isinstance(c.get("hypothesis_id"), str) and not c.get("executed")
            ]
            remaining = context.get("remaining_experiments")
            eligible_execute = (
                list(unexecuted)
                if (remaining is None or (type(remaining) is int and remaining > 0))
                else []
            )
            eligible_revise = list(unexecuted)
            available_refs = sorted({
                ref
                for item in (context.get("raw_evidence") or [])
                if isinstance(item, dict)
                for ref in (item.get("evidence_refs") or [])
                if isinstance(ref, str)
            })
            stop_allowed = True

    validation_errors = _sanitize_validation_errors(error)
    feedback = {
        "validation_errors": validation_errors,
        "action_kind": safe_kind,
        "allowed_fields": allowed_fields,
        "forbidden_fields": forbidden_fields,
        "eligible_execute_candidate_ids": eligible_execute,
        "eligible_revise_hypothesis_ids": eligible_revise,
        "available_evidence_refs": available_refs,
        "stop_allowed": stop_allowed,
    }
    repair_hints = _repair_hints_for_errors(validation_errors)
    if repair_hints:
        feedback["repair_hints"] = repair_hints
    if safe_kind == "evolve_hypothesis" or is_v3:
        feedback["eligible_evolve_parent_hypothesis_ids"] = eligible_evolve_parents
        feedback["available_diagnostic_refs"] = available_diag_refs
        feedback["allowed_code_files"] = allowed_code_files
    return feedback


def decision_instructions() -> str:
    """Use the same typed schema and descriptions as validation, not a second contract."""
    return (
        "Return one JSON object conforming to the following schema. "
        "The field descriptions define action and assessment semantics. "
        "Use registered IDs and evidence references from the provided context. "
        "Per-action field rules: stop_planning omits candidate_id, hypothesis_id, and revision; "
        "revise_hypothesis omits candidate_id and requires nonempty evidence_refs; "
        "execute_candidate omits hypothesis_id and revision.\n"
        + json.dumps(decision_schema(), ensure_ascii=False, sort_keys=True)
    )


__all__ = [
    "AgentAssessment", "CodeEditProposal", "DecisionEnvelope", "EvolveHypothesis",
    "EvolveHypothesisEnvelope", "ExecuteCandidate", "ExecuteCandidateEnvelope",
    "OpenRuntimeAction", "ReviseHypothesis", "ReviseHypothesisEnvelope",
    "RuntimeAction", "SearchReplaceEdit", "StopPlanning", "StopPlanningEnvelope",
    "action_tool_schemas", "decision_instructions", "decision_schema",
    "format_repair_feedback", "normalize_tool_payload", "parse_action",
    "parse_assessment", "parse_decision", "v3_action_tool_schemas",
]
