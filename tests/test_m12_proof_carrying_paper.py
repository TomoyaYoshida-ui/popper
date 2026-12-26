"""M12-1 tests: Proof-Carrying Paper Studio, offline tamper detection, and AdversarialPeerReviewer."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from popper.literature import LiteratureGraphStore, ingest_corpus_bundle
from popper.paper import (
    PAPER_SCHEMA_VERSION,
    AdversarialPeerReviewer,
    BoundCitation,
    BoundFigureSpec,
    BoundMechanismVerdict,
    BoundMetricValue,
    BoundTable,
    PaperDocument,
    PaperSection,
    ProofCarryingPaperCompiler,
    verify_compiled_paper,
)


def _init_literature(tmp_path: Path) -> tuple[LiteratureGraphStore, dict]:
    quote = "Symplectic Velocity Verlet preserves Hamiltonian energy under long horizons."
    bundle = {
        "papers": [
            {
                "paper_id": "P-verlet-2025",
                "title": "Symplectic Integrators for Scientific Discovery",
                "year": 2025,
                "access_tier": "fulltext",
                "fulltext": f"Introduction. {quote} Conclusion.",
            }
        ],
        "claims": [
            {
                "claim_id": "CLM-verlet-1",
                "paper_id": "P-verlet-2025",
                "claim_type": "finding",
                "statement": "Velocity Verlet preserves Hamiltonian energy.",
                "quote": quote,
            }
        ],
        "citations": [],
        "contradictions": [],
    }
    store = LiteratureGraphStore(tmp_path / "lit.sqlite")
    ingest_corpus_bundle(store, bundle)
    claim = store.get_claim("CLM-verlet-1")
    return store, {
        "claim_id": claim.claim_id,
        "ft_id": claim.ft_id,
        "span_sha256": claim.span_sha256,
        "quote": quote,
    }


def _valid_paper_doc(cit_info: dict, *, with_mechanism: bool = True) -> PaperDocument:
    metric_mae = BoundMetricValue(
        metric_id="m_verlet_mae",
        label="Velocity Verlet MAE",
        value=0.0042,
        unit="mae",
        claim_id="CLM-exp-1",
        observation_id="OBS-dev-001",
        receipt_sha256="a" * 64,
    )
    metric_drift = BoundMetricValue(
        metric_id="m_energy_drift",
        label="Max Energy Drift",
        value=0.0008,
        unit="joules",
        claim_id="CLM-exp-2",
        observation_id="OBS-dev-002",
        receipt_sha256="b" * 64,
    )
    citation = BoundCitation(
        cite_key="verlet2025",
        ft_id=cit_info["ft_id"],
        claim_id=cit_info["claim_id"],
        span_sha256=cit_info["span_sha256"],
        verbatim_excerpt=cit_info["quote"],
    )
    table = BoundTable(
        table_id="tbl_results",
        caption="Independent evaluator metrics on harmonic oscillator benchmark.",
        headers=["Method", "MAE", "Max Energy Drift"],
        rows=[["Velocity Verlet", metric_mae, metric_drift]],
    )
    figure = BoundFigureSpec(
        figure_id="fig_energy",
        caption="Energy conservation trajectory across integration steps.",
        observation_ids=["OBS-dev-001", "OBS-dev-002"],
        series_data_sha256="c" * 64,
        script_ref="scripts/plot_energy.py",
    )
    verdict = (
        BoundMechanismVerdict(
            program_id="MECH-osc-01",
            battery_id="BAT-osc-01",
            mechanism_status="mechanistically_corroborated_within_tested_interventions",
            verdict_sha256="d" * 64,
        )
        if with_mechanism
        else None
    )
    return PaperDocument(
        paper_id="PAPER-osc-2026",
        title="Symplectic Integration Under Conservation Constraints",
        authors=["Popper Autonomous Scientist"],
        mechanism_verdict=verdict,
        proof_bundle_sha256="e" * 64,
        sections=[
            PaperSection(
                section_id="sec_abs",
                heading="Abstract",
                kind="abstract",
                prose=(
                    "We evaluate symplectic integration against explicit Euler using frozen "
                    "evaluators and a pre-registered negative control, achieving [[metric:m_verlet_mae]] "
                    "and energy drift [[metric:m_energy_drift]]."
                ),
                metrics=[metric_mae, metric_drift],
            ),
            PaperSection(
                section_id="sec_rel",
                heading="Related Work",
                kind="related_work",
                prose="Prior symplectic analysis established energy stability [[cite:verlet2025]].",
                citations=[citation],
            ),
            PaperSection(
                section_id="sec_exp",
                heading="Experiments",
                kind="experiments",
                prose=(
                    "Independent dev evaluation records [[metric:m_verlet_mae]] with bounded "
                    "energy drift [[metric:m_energy_drift]] under negative control verification."
                ),
                tables=[table],
                figures=[figure],
            ),
            PaperSection(
                section_id="sec_lim",
                heading="Limitations",
                kind="limitations",
                prose=(
                    "Results are scoped to conservative Hamiltonian systems under bounded step sizes "
                    "and do not generalize to strongly dissipative or non-autonomous regimes."
                ),
            ),
        ],
    )


def test_compile_verify_and_1byte_tamper_detection(tmp_path: Path):
    lit, cit_info = _init_literature(tmp_path)
    try:
        doc = _valid_paper_doc(cit_info, with_mechanism=True)
        out_dir = tmp_path / "compiled_paper"
        res = ProofCarryingPaperCompiler().compile(doc, out_dir, literature_store=lit)
        assert res.ok is True
        assert res.manifest_sha256 is not None and len(res.manifest_sha256) == 64
        assert Path(res.tex_path).is_file()
        assert Path(res.md_path).is_file()
        assert Path(res.manifest_path).is_file()

        tex = Path(res.tex_path).read_text(encoding="utf-8")
        md = Path(res.md_path).read_text(encoding="utf-8")
        assert r"\documentclass{article}" in tex
        assert r"\begin{table}" in tex
        assert r"\cite{verlet2025}" in tex
        assert "[[ev:m_verlet_mae|obs:OBS-dev-001|" in md
        assert "[[ref:verlet2025|" in md

        # Offline verification passes cleanly
        ver = verify_compiled_paper(out_dir, literature_store=lit)
        assert ver.ok is True
        assert set(ver.verified_files) == {"manuscript.tex", "manuscript.md", "paper_ast.json"}
        assert ver.verified_citations == ("verlet2025",)

        # 1-byte tamper on manuscript.tex MUST fail verification
        tex_path = out_dir / "manuscript.tex"
        orig_tex = tex_path.read_bytes()
        tex_path.write_bytes(orig_tex + b" ")
        bad_tex = verify_compiled_paper(out_dir, literature_store=lit)
        assert bad_tex.ok is False
        assert any(i.code in {"file_sha256_mismatch", "tex_render_mismatch"} for i in bad_tex.issues)
        tex_path.write_bytes(orig_tex)

        # 1-byte tamper on manuscript.md MUST fail verification
        md_path = out_dir / "manuscript.md"
        orig_md = md_path.read_bytes()
        md_path.write_bytes(orig_md + b" ")
        bad_md = verify_compiled_paper(out_dir, literature_store=lit)
        assert bad_md.ok is False
        assert any(i.code in {"file_sha256_mismatch", "md_render_mismatch"} for i in bad_md.issues)
        md_path.write_bytes(orig_md)

        # 1-byte tamper on paper-manifest.json MUST fail verification
        mf_path = out_dir / "paper-manifest.json"
        mf_obj = json.loads(mf_path.read_text(encoding="utf-8"))
        mf_obj["title"] = mf_obj["title"] + "!"
        mf_path.write_text(json.dumps(mf_obj), encoding="utf-8")
        bad_mf = verify_compiled_paper(out_dir, literature_store=lit)
        assert bad_mf.ok is False
        assert any(i.code == "manifest_sha256_mismatch" for i in bad_mf.issues)
    finally:
        lit.close()


def test_epistemic_gates_block_bare_numbers_fake_citations_overclaims_and_nan(tmp_path: Path):
    lit, cit_info = _init_literature(tmp_path)
    compiler = ProofCarryingPaperCompiler()
    try:
        # 1. NaN / Inf in BoundMetricValue rejected by AST
        with pytest.raises(ValidationError):
            BoundMetricValue(
                metric_id="m_nan",
                label="Bad",
                value=float("nan"),
                unit="mae",
                claim_id="C1",
                observation_id="O1",
                receipt_sha256="a" * 64,
            )

        # 2. Unbound bare quantitative claims in prose rejected before writing
        base = _valid_paper_doc(cit_info).to_dict()
        base["sections"][0]["prose"] = "Our method achieves a 20% gain and p < 0.05 with MAE 0.12."
        res_bare = compiler.compile(base, tmp_path / "bare_out", literature_store=lit)
        assert res_bare.ok is False
        assert any(i.code == "unbound_quantitative_claim" for i in res_bare.issues)
        assert not (tmp_path / "bare_out" / "paper-manifest.json").exists()

        # 3. Fabricated citation span_sha256 rejected when literature_store is provided
        bad_cit = _valid_paper_doc(cit_info).to_dict()
        bad_cit["sections"][1]["citations"][0]["span_sha256"] = "0" * 64
        res_cit = compiler.compile(bad_cit, tmp_path / "cit_out", literature_store=lit)
        assert res_cit.ok is False
        assert any(i.code == "unverified_citation" for i in res_cit.issues)

        # 4. Mechanism overclaim without corroborated MechanismVerdict rejected
        overclaim = _valid_paper_doc(cit_info, with_mechanism=False).to_dict()
        overclaim["sections"][0]["prose"] = "Our experiment definitively proves mechanism in all regimes."
        res_oc = compiler.compile(overclaim, tmp_path / "oc_out", literature_store=lit)
        assert res_oc.ok is False
        assert any(i.code == "unverified_mechanism_overclaim" for i in res_oc.issues)

        # 5. Missing limitations section rejected
        no_lim = _valid_paper_doc(cit_info).to_dict()
        no_lim["sections"] = [s for s in no_lim["sections"] if s["kind"] != "limitations"]
        res_lim = compiler.compile(no_lim, tmp_path / "lim_out", literature_store=lit)
        assert res_lim.ok is False
        assert any(i.code == "missing_limitations_section" for i in res_lim.issues)
    finally:
        lit.close()


def test_adversarial_peer_reviewer_accepts_verified_and_generates_followup_requests(tmp_path: Path):
    lit, cit_info = _init_literature(tmp_path)
    compiler = ProofCarryingPaperCompiler()
    reviewer = AdversarialPeerReviewer()
    try:
        # 1. Complete verified paper with corroborated MechanismVerdict -> accept_verified
        good_dir = tmp_path / "good_paper"
        assert compiler.compile(_valid_paper_doc(cit_info, with_mechanism=True), good_dir, literature_store=lit).ok
        rep_good = reviewer.review(good_dir, literature_store=lit)
        assert rep_good.verification_ok is True
        assert rep_good.decision == "accept_verified"
        assert rep_good.follow_up_requests == []

        # 2. Paper missing MechanismVerdict -> major_revision + FollowUpDesignRequest(execution_ready=False)
        inc_dir = tmp_path / "incomplete_paper"
        assert compiler.compile(_valid_paper_doc(cit_info, with_mechanism=False), inc_dir, literature_store=lit).ok
        rep_inc = reviewer.review(inc_dir, literature_store=lit)
        assert rep_inc.verification_ok is True
        assert rep_inc.decision == "major_revision"
        assert len(rep_inc.follow_up_requests) >= 1
        assert all(req.status == "proposed_unregistered" for req in rep_inc.follow_up_requests)
        assert all(req.execution_ready is False for req in rep_inc.follow_up_requests)

        # 3. Tampered compiled paper -> reject + blocking critique
        (inc_dir / "manuscript.tex").write_text("tampered", encoding="utf-8")
        rep_tampered = reviewer.review(inc_dir, literature_store=lit)
        assert rep_tampered.verification_ok is False
        assert rep_tampered.decision == "reject"
        assert any(c.severity == "blocking" for c in rep_tampered.critiques)
    finally:
        lit.close()
