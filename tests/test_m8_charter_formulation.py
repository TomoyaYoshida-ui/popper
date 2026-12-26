"""M8-2 tests: Literature-grounded ResearchCharter formulation, epistemic gate, and pre-registration draft compiler."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from popper.core import ProtocolError
from popper.literature import (
    LiteratureGraphStore,
    ingest_corpus_bundle,
    sha256_text,
)
from popper.research.charter import (
    CHARTER_SCHEMA_VERSION,
    PREREGISTRATION_DRAFT_SCHEMA_VERSION,
    CharterFormulator,
    ResearchCharter,
    compile_charter_to_preregistration_draft,
    load_charter,
    save_charter,
    validate_charter,
)


def _sample_corpus_bundle() -> dict:
    ft_a = (
        "Section 1. Introduction. We study nonlinear interaction terms in tabular regression.\n"
        "Section 3. Results. Adding the pairwise interaction feature f0 * f1 reduces MAE by 18% "
        "compared to additive ridge regression on shifted transport benchmarks.\n"
        "Section 4. Baselines. Standard L2 ridge regression without interaction terms serves as baseline.\n"
    )
    ft_b = (
        "Section 1. Overview. We re-evaluate nonlinear feature interactions under covariate shift.\n"
        "Section 3. Findings. Pairwise interaction features f0 * f1 fail to improve MAE over "
        "additive ridge regression when regularization lambda exceeds 1.0 on high-noise splits.\n"
        "Section 5. Limitations. Our study did not test adaptive regularization schedules.\n"
    )
    ft_c_abstract_only = (
        "Abstract: We claim universal 40% error reduction without releasing fulltext."
    )
    quote_a_finding = (
        "Adding the pairwise interaction feature f0 * f1 reduces MAE by 18% "
        "compared to additive ridge regression on shifted transport benchmarks."
    )
    quote_a_baseline = (
        "Standard L2 ridge regression without interaction terms serves as baseline."
    )
    quote_b_finding = (
        "Pairwise interaction features f0 * f1 fail to improve MAE over "
        "additive ridge regression when regularization lambda exceeds 1.0 on high-noise splits."
    )
    quote_b_limitation = (
        "Our study did not test adaptive regularization schedules."
    )
    return {
        "papers": [
            {
                "paper_id": "P-alpha-2025",
                "title": "Nonlinear Interactions Under Covariate Shift",
                "year": 2025,
                "access_tier": "fulltext",
                "fulltext": ft_a,
            },
            {
                "paper_id": "P-beta-2025",
                "title": "When Pairwise Interactions Fail Under Regularization",
                "year": 2025,
                "access_tier": "fulltext",
                "fulltext": ft_b,
            },
            {
                "paper_id": "P-gamma-abstract",
                "title": "Abstract-Only Unverified Claim Paper",
                "year": 2025,
                "access_tier": "abstract_only",
                "fulltext": ft_c_abstract_only,
            },
        ],
        "claims": [
            {
                "claim_id": "CLM-alpha-finding-1",
                "paper_id": "P-alpha-2025",
                "claim_type": "finding",
                "statement": "Pairwise interaction f0 * f1 reduces MAE by 18% vs additive ridge on shifted splits.",
                "quote": quote_a_finding,
            },
            {
                "claim_id": "CLM-alpha-baseline-1",
                "paper_id": "P-alpha-2025",
                "claim_type": "baseline",
                "statement": "Standard L2 additive ridge regression without interaction terms.",
                "quote": quote_a_baseline,
            },
            {
                "claim_id": "CLM-alpha-poison-1",
                "paper_id": "P-alpha-2025",
                "claim_type": "finding",
                "statement": "Fabricated claim with nonexistent quote.",
                "quote": "This exact sentence does not exist anywhere in paper alpha.",
            },
            {
                "claim_id": "CLM-beta-finding-1",
                "paper_id": "P-beta-2025",
                "claim_type": "finding",
                "statement": "Pairwise interaction f0 * f1 fails to improve MAE over additive ridge when lambda > 1.0.",
                "quote": quote_b_finding,
            },
            {
                "claim_id": "CLM-beta-limit-1",
                "paper_id": "P-beta-2025",
                "claim_type": "limitation",
                "statement": "Adaptive regularization schedules remain untested.",
                "quote": quote_b_limitation,
            },
            {
                "claim_id": "CLM-gamma-abstract-1",
                "paper_id": "P-gamma-abstract",
                "claim_type": "finding",
                "statement": "Universal 40% error reduction.",
                "quote": "We claim universal 40% error reduction without releasing fulltext.",
            },
        ],
        "citations": [
            {
                "citing_paper_id": "P-beta-2025",
                "cited_paper_id": "P-alpha-2025",
                "relation": "refutes",
                "quote": quote_b_finding,
            }
        ],
        "contradictions": [
            {
                "claim_a_id": "CLM-alpha-finding-1",
                "claim_b_id": "CLM-beta-finding-1",
                "contradiction_type": "empirical_conflict",
                "summary": "P-alpha reports 18% MAE reduction from f0 * f1 while P-beta reports failure when lambda > 1.0.",
            }
        ],
    }


@pytest.fixture
def graph_store(tmp_path: Path):
    db_path = tmp_path / "literature_graph.sqlite"
    store = LiteratureGraphStore(db_path)
    ingest_corpus_bundle(store, _sample_corpus_bundle())
    yield store, db_path
    store.close()


def test_deterministic_charter_formulation_and_roundtrip(graph_store, tmp_path: Path):
    store, db_path = graph_store
    formulator = CharterFormulator(evaluator_id="mae-v1", threshold=0.05, scope="dev:transport")
    charter1 = formulator.propose(store, topic="MAE", max_gaps=3)
    charter2 = formulator.propose(store, topic="MAE", max_gaps=3)

    assert isinstance(charter1, ResearchCharter)
    assert charter1.schema_version == CHARTER_SCHEMA_VERSION
    assert charter1.status == "proposed_unregistered"
    assert charter1.execution_ready is False
    assert charter1.source_mode == "deterministic"
    assert charter1.charter_id == charter2.charter_id
    assert charter1.to_dict() == charter2.to_dict()

    # Must prioritize verified empirical contradiction and NEVER include quarantined/abstract-only claims
    assert len(charter1.prior_art_gaps) >= 1
    assert charter1.prior_art_gaps[0].contradiction_id is not None
    all_paper_ids = {pid for g in charter1.prior_art_gaps for pid in g.paper_ids}
    assert "P-gamma-abstract" not in all_paper_ids

    # Save -> load -> validate on readonly LiteratureGraphStore
    out_path = save_charter(charter1, tmp_path / "charter.json")
    raw = load_charter(out_path)
    with LiteratureGraphStore(db_path, readonly=True) as ro_store:
        res = validate_charter(raw, ro_store)
        assert res.ok is True
        assert res.charter_id == charter1.charter_id
        assert len(res.verified_claim_ids) >= 2
        assert len(res.verified_contradiction_ids) >= 1
        assert len(res.verified_ft_ids) >= 2


def test_validate_charter_rejects_authority_tampering_and_missing_fields(graph_store):
    store, _ = graph_store
    charter = CharterFormulator(evaluator_id="mae-v1").propose(store)
    base = charter.to_dict()

    # 1. Tampered status
    bad_status = copy.deepcopy(base)
    bad_status["status"] = "registered"
    res = validate_charter(bad_status, store)
    assert res.ok is False
    assert any(i.code == "invalid_status" for i in res.issues)

    # 2. Tampered execution_ready
    bad_exec = copy.deepcopy(base)
    bad_exec["execution_ready"] = True
    res = validate_charter(bad_exec, store)
    assert res.ok is False
    assert any(i.code == "execution_ready_forbidden" for i in res.issues)

    # 3. Missing null_control_plan
    no_null = copy.deepcopy(base)
    no_null["null_control_plan"] = "   "
    res = validate_charter(no_null, store)
    assert res.ok is False

    # 4. Empty discriminating_baselines
    no_base = copy.deepcopy(base)
    no_base["discriminating_baselines"] = []
    res = validate_charter(no_base, store)
    assert res.ok is False

    # 5. Empty prior_art_gaps
    no_gaps = copy.deepcopy(base)
    no_gaps["prior_art_gaps"] = []
    res = validate_charter(no_gaps, store)
    assert res.ok is False

    # 6. Empty predictions
    no_preds = copy.deepcopy(base)
    no_preds["predictions"] = []
    res = validate_charter(no_preds, store)
    assert res.ok is False


def test_validate_charter_rejects_span_tampering_and_ungrounded_claims(graph_store):
    store, _ = graph_store
    charter = CharterFormulator(evaluator_id="mae-v1").propose(store)
    base = charter.to_dict()

    # 1. Tampered span_sha256 in span_sha256s
    tampered_span = copy.deepcopy(base)
    tampered_span["prior_art_gaps"][0]["span_sha256s"][0] = "0" * 64
    res = validate_charter(tampered_span, store)
    assert res.ok is False
    assert any(i.code in {"span_sha256_mismatch", "unmatched_span_sha256"} for i in res.issues)

    # 2. Tampered claim_span_bindings
    tampered_bind = copy.deepcopy(base)
    first_cid = tampered_bind["prior_art_gaps"][0]["claim_ids"][0]
    tampered_bind["prior_art_gaps"][0]["claim_span_bindings"][first_cid] = "f" * 64
    res = validate_charter(tampered_bind, store)
    assert res.ok is False
    assert any(i.code == "unverified_claim" for i in res.issues)

    # 3. Nonexistent claim_id
    fake_claim = copy.deepcopy(base)
    fake_claim["prior_art_gaps"][0]["claim_ids"].append("CLM-nonexistent0000")
    res = validate_charter(fake_claim, store)
    assert res.ok is False
    assert any(i.code == "unverified_claim" for i in res.issues)

    # 4. Nonexistent contradiction_id
    fake_contra = copy.deepcopy(base)
    fake_contra["prior_art_gaps"][0]["contradiction_id"] = "CTR-nonexistent0000"
    res = validate_charter(fake_contra, store)
    assert res.ok is False
    assert any(i.code == "unverified_contradiction" for i in res.issues)

    # 5. Quarantined / ungrounded claim injected into prior_art_gaps
    ungrounded = [c for c in store.list_claims(grounded_only=False) if not c.grounded]
    assert len(ungrounded) >= 1
    bad_ungrounded = copy.deepcopy(base)
    bad_ungrounded["prior_art_gaps"] = [
        {
            "gap_id": "GAP-poison",
            "gap_kind": "unchallenged_limitation",
            "summary": "Poisoned gap using fabricated claim",
            "claim_ids": [ungrounded[0].claim_id],
            "contradiction_id": None,
            "ft_ids": [ungrounded[0].ft_id or "FT-fake"],
            "span_sha256s": [ungrounded[0].span_sha256 or sha256_text("fake")],
            "paper_ids": [ungrounded[0].paper_id],
            "claim_span_bindings": {},
        }
    ]
    res = validate_charter(bad_ungrounded, store)
    assert res.ok is False
    assert any(i.code == "unverified_claim" for i in res.issues)


def test_validate_charter_enforces_prediction_contract_rules(graph_store):
    store, _ = graph_store
    charter = CharterFormulator(evaluator_id="mae-v1").propose(store)
    base = charter.to_dict()

    # Metric mismatch (saying mse when evaluator is mae-v1)
    bad_metric = copy.deepcopy(base)
    bad_metric["predictions"][0]["metric"] = "mse"
    res = validate_charter(bad_metric, store)
    assert res.ok is False
    assert any(i.code == "prediction_metric_mismatch" for i in res.issues)

    # Direction mismatch (saying max when mae-v1 is min)
    bad_dir = copy.deepcopy(base)
    bad_dir["predictions"][0]["direction"] = "max"
    res = validate_charter(bad_dir, store)
    assert res.ok is False
    assert any(i.code == "prediction_direction_mismatch" for i in res.issues)

    # Statement mentions F1-score on an mae-v1 study
    bad_text = copy.deepcopy(base)
    bad_text["predictions"][0]["statement"] = "Candidate improves macro F1 score by 0.10"
    res = validate_charter(bad_text, store)
    assert res.ok is False
    assert any(i.code == "prediction_text_mismatch" for i in res.issues)


def test_llm_assisted_charter_formulator_accepts_valid_and_rejects_ungrounded(graph_store):
    store, _ = graph_store
    # Build a valid reference template from the deterministic formulator
    det = CharterFormulator(evaluator_id="mae-v1").propose(store).to_dict()

    def good_llm(bundle: dict) -> dict:
        assert bundle["required_status"] == "proposed_unregistered"
        assert bundle["required_execution_ready"] is False
        assert len(bundle["verified_gaps"]) >= 1
        out = copy.deepcopy(det)
        out["title"] = "LLM-Synthesized Adaptive Interaction Charter"
        out["source_mode"] = "llm_assisted"
        return out

    llm_charter = CharterFormulator(evaluator_id="mae-v1", proposer_fn=good_llm).propose(store)
    assert llm_charter.source_mode == "llm_assisted"
    assert llm_charter.status == "proposed_unregistered"
    assert llm_charter.execution_ready is False
    assert validate_charter(llm_charter, store).ok is True

    # Malicious LLM tries to self-register or hallucinate a claim
    def malicious_llm(_bundle: dict) -> dict:
        out = copy.deepcopy(det)
        out["execution_ready"] = True
        return out

    with pytest.raises(ProtocolError) as exc:
        CharterFormulator(evaluator_id="mae-v1", proposer_fn=malicious_llm).propose(store)
    assert any(d.get("code") == "execution_ready_forbidden" for d in getattr(exc.value, "details", []))


def test_compile_charter_to_preregistration_draft_readonly_and_strict(graph_store):
    store, db_path = graph_store
    charter = CharterFormulator(evaluator_id="mae-v1", threshold=0.05).propose(store)

    with LiteratureGraphStore(db_path, readonly=True) as ro_store:
        draft1 = compile_charter_to_preregistration_draft(charter, ro_store)
        draft2 = compile_charter_to_preregistration_draft(charter.to_dict(), ro_store)
        assert draft1 == draft2
        assert draft1["schema_version"] == PREREGISTRATION_DRAFT_SCHEMA_VERSION
        assert draft1["draft_id"].startswith("DRAFT-")
        assert draft1["charter_id"] == charter.charter_id
        assert draft1["status"] == "proposed_unregistered"
        assert draft1["execution_ready"] is False
        assert draft1["authority_required"] == "pre_registration"
        assert draft1["prediction_contract"]["evaluator_id"] == "mae-v1"
        assert len(draft1["hypotheses"]) == len(charter.hypotheses)
        assert len(draft1["literature_grounding"]["verified_claim_ids"]) >= 2

        # Tampered charter must be refused by compiler
        tampered = charter.to_dict()
        tampered["prior_art_gaps"][0]["span_sha256s"][0] = "a" * 64
        with pytest.raises(ProtocolError):
            compile_charter_to_preregistration_draft(tampered, ro_store)


def test_empty_graph_store_raises_protocol_error(tmp_path: Path):
    with LiteratureGraphStore(tmp_path / "empty.sqlite") as empty_store:
        with pytest.raises(ProtocolError):
            CharterFormulator(evaluator_id="mae-v1").propose(empty_store)
