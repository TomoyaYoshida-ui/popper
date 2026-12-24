"""Black-box acceptance and fault-injection tests for heterogeneous multi-source intake & Proof Bundle integration."""
from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from popper.core import ProtocolError, canonical, digest, file_hash, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.intake import SECOND_BATCH_IDS, adapters, import_intake_events, intake
from popper.research.multisource import (
    MANIFEST_SCHEMA as MULTISOURCE_SCHEMA,
    import_multisource_events,
    register_multisource_bundle,
    summarize_multisource_for_context,
    verify_multisource_bundle,
)
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.research.runtime import ResearchRuntime
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project
from tests.test_unit_comparison import polynomial_project

RATIOS = {
    "train_ratio": "0.600000",
    "dev_ratio": "0.200000",
    "holdout_ratio": "0.200000",
}


def _seed_primary_and_sources(
    project: Path,
    *,
    seal_primary: bool = True,
    with_ode_project: bool = False,
) -> tuple[dict, list[str]]:
    if with_ode_project:
        copy_registered_project(EXAMPLES / "ode-convergence", project)
    else:
        project.mkdir(parents=True, exist_ok=True)

    sample_ids = [f"S{i:02d}" for i in range(1, 11)]
    primary_rows = ["sample_id,step_size,order_est,outcome"]
    for idx, sid in enumerate(sample_ids):
        order = 1.0 if idx % 2 == 0 else 4.0
        outcome = 0 if idx % 2 == 0 else 1
        primary_rows.append(f"{sid},{0.1 / (idx + 1):.4f},{order},{outcome}")
    (project / "observations.csv").write_text("\n".join(primary_rows) + "\n", encoding="utf-8")

    aux_rows = ["sample_id,batch,viscosity"]
    for idx, sid in enumerate(sample_ids):
        aux_rows.append(f"{sid},B{idx % 3},{1.25 + idx * 0.1:.2f}")
    (project / "aux_features.csv").write_text("\n".join(aux_rows) + "\n", encoding="utf-8")

    (project / "notes").mkdir(exist_ok=True)
    (project / "notes" / "protocol.md").write_text(
        "# Assay Protocol\n\nAll samples measured under isothermal baseline.\n",
        encoding="utf-8",
    )

    (project / "telemetry").mkdir(exist_ok=True)
    write_json(
        project / "telemetry" / "assay.json",
        {
            "run_batch": "B0",
            "calibration_offset": 0.02,
            "channel_count": 4,
        },
    )

    if seal_primary:
        intake(
            project,
            raw="observations.csv",
            split_strategy="random",
            seed=7,
            source_note="primary-seal",
            id_column="sample_id",
            target_column="outcome",
            **RATIOS,
        )

    primary_spec: dict = {
        "raw": "observations.csv",
        "id_column": "sample_id",
        "target_column": "outcome",
    }
    if not seal_primary:
        primary_spec.update({
            "split_strategy": "random",
            "seed": 7,
            "source_note": "unsealed-primary-seal",
            **RATIOS,
        })

    spec = {
        "schema": MULTISOURCE_SCHEMA,
        "source_note": "heterogeneous-3-kind-bundle",
        "primary": primary_spec,
        "sources": [
            {
                "source_id": "aux_lab_table",
                "kind": "auxiliary_table",
                "path": "aux_features.csv",
                "format": "csv",
                "join_key": "sample_id",
                "unique_key": True,
                "strict_fk": True,
            },
            {
                "source_id": "protocol_note",
                "kind": "document_evidence",
                "path": "notes/protocol.md",
                "media_type": "text/markdown",
                "role": "protocol",
                "claims": ["Isothermal baseline maintained across batches."],
            },
            {
                "source_id": "spectrometer_run",
                "kind": "measurement_telemetry",
                "path": "telemetry/assay.json",
                "instrument_id": "spec-01",
                "units": "nm",
                "linked_ids": sample_ids[:6],
                "strict_fk": True,
            },
        ],
    }
    return spec, sample_ids


def _mutate_zip(src_zip: Path, dst_zip: Path, mutator) -> None:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    mutator(entries)
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


# ---------------------------------------------------------------------------
# Registration, Verification, Store Import & Context Isolation
# ---------------------------------------------------------------------------


def test_multisource_full_lifecycle_idempotency_and_store_import(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True, with_ode_project=True)

    assert summarize_multisource_for_context(project) is None

    # allow_existing_seal=False refuses binding onto an already-sealed primary
    with pytest.raises(ProtocolError, match="allow_existing_seal=False"):
        register_multisource_bundle(project, spec, allow_existing_seal=False)

    # allow_existing_seal=True binds cleanly to existing primary seal
    reg = register_multisource_bundle(project, spec, allow_existing_seal=True)
    assert reg["status"] == "registered"
    assert reg["source_count"] == 3
    assert {s["kind"] for s in reg["sources"]} == {
        "auxiliary_table",
        "document_evidence",
        "measurement_telemetry",
    }

    # Exact re-registration is idempotent -> status == "reused"
    reused = register_multisource_bundle(project, spec, allow_existing_seal=True)
    assert reused["status"] == "reused"
    assert reused["bundle_sha256"] == reg["bundle_sha256"]
    assert reused["primary_seal_sha256"] == reg["primary_seal_sha256"]

    verified = verify_multisource_bundle(project)
    assert verified["ok"] is True
    assert verified["bundle_sha256"] == reg["bundle_sha256"]
    assert verified["source_count"] == 3

    # Context summary excludes holdout IDs/rows and covers all 3 kinds
    summary = summarize_multisource_for_context(project)
    assert summary is not None
    assert summary["source_count"] == 3
    by_kind = {s["kind"]: s for s in summary["sources"]}
    assert by_kind["auxiliary_table"]["train_coverage"] == 1.0
    assert by_kind["auxiliary_table"]["dev_coverage"] == 1.0
    assert "preview" in by_kind["document_evidence"]
    assert by_kind["measurement_telemetry"]["instrument_id"] == "spec-01"

    serialized_summary = json.dumps(summary)
    for forbidden in ("holdout_ids", "holdout_rows", "holdout_labels", "oracle_private"):
        assert forbidden not in serialized_summary

    # ResearchController.initialize calls import_intake_events; register multisource
    # on a second fresh study initialized *before* multisource registration to verify
    # import_multisource_events imports only the missing multisource_registered event
    # and is idempotent on repeat calls.
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        import_intake_events(controller.store, project)
        already = import_multisource_events(controller.store, project)
        assert already["status"] == "reused"
        assert already["imported"] == 0
        assert controller.store.verify()["ok"] is True
    finally:
        controller.close()

    proj2 = tmp_path / "project_late_ms"
    run2 = tmp_path / "research_late_ms"
    spec2, _ids2 = _seed_primary_and_sources(proj2, seal_primary=True, with_ode_project=True)
    initialize(proj2)
    ResearchController.initialize(proj2, run2)
    ctrl2 = ResearchController(run2)
    try:
        reg2 = register_multisource_bundle(proj2, spec2, allow_existing_seal=True)
        first_import = import_multisource_events(ctrl2.store, proj2)
        assert first_import["status"] == "imported"
        assert first_import["imported"] == 1
        assert first_import["bundle_sha256"] == reg2["bundle_sha256"]
        count_after_first = ctrl2.store._conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'dataset'"
        ).fetchone()[0]

        second_import = import_multisource_events(ctrl2.store, proj2)
        assert second_import["status"] == "reused"
        assert second_import["imported"] == 0
        assert second_import["total_dataset_events"] == first_import["total_dataset_events"]
        assert ctrl2.store._conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'dataset'"
        ).fetchone()[0] == count_after_first
        assert ctrl2.store.verify()["ok"] is True
    finally:
        ctrl2.close()


def test_multisource_seals_unsealed_primary_when_no_seal_exists(tmp_path):
    project = tmp_path / "fresh_project"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=False, with_ode_project=False)

    reg = register_multisource_bundle(project, spec, allow_existing_seal=True)
    assert reg["status"] == "registered"
    assert (project / ".popper-intake" / "holdout-seal.json").is_file()
    assert (project / ".popper-intake" / "data-card.json").is_file()
    assert (project / ".popper-intake" / "multisource-manifest.json").is_file()
    assert verify_multisource_bundle(project)["ok"] is True


def test_runtime_preview_and_context_include_identical_sanitized_multisource(tmp_path):
    project = tmp_path / "project"
    run_dir = tmp_path / "research"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True, with_ode_project=True)
    register_multisource_bundle(project, spec, allow_existing_seal=True)
    initialize(project)
    ResearchController.initialize(project, run_dir)

    seal = read_json(project / ".popper-intake" / "holdout-seal.json")
    holdout_ids = set(seal["holdout_ids"])
    assert holdout_ids

    controller = ResearchController(run_dir)
    try:
        preview_gen = ResearchRuntime.preview_context(controller, profile="generic_iteration")
        preview_ev = ResearchRuntime.preview_context(controller, profile="evidence_driven")
        expected_summary = summarize_multisource_for_context(project)

        assert preview_gen["multisource"] == expected_summary
        assert preview_ev["multisource"] == expected_summary

        runtime = ResearchRuntime(controller, session_id="ms-ctx-check", profile="generic_iteration")
        live_ctx = runtime.context()
        assert live_ctx["multisource"] == expected_summary

        for payload in (preview_gen, preview_ev, live_ctx):
            dumped = json.dumps(payload)
            assert "holdout_ids" not in dumped
            assert "holdout_rows" not in dumped
            assert "holdout_labels" not in dumped
            for hid in holdout_ids:
                assert hid not in json.dumps(payload["multisource"])
    finally:
        controller.close()


# ---------------------------------------------------------------------------
# Proof Bundle Integration (Multisource + paired-unit-ci/v2 comparisons)
# ---------------------------------------------------------------------------


def test_proof_bundle_carries_multisource_manifest_and_detects_tampering(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "project"
    run_dir = workspace / "research"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True, with_ode_project=True)
    register_multisource_bundle(project, spec, allow_existing_seal=True)

    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    try:
        import_multisource_events(controller.store, project)
        controller.run(trusted_local=True, max_steps=2)
        controller.confirm(trusted_local=True)
    finally:
        controller.close()

    bundle_zip = tmp_path / "proof-multisource.zip"
    compiled = compile_proof_bundle(run_dir, bundle_zip, format="zip")
    assert compiled["status"] == "compiled"

    shutil.rmtree(workspace)
    verified = verify_proof_bundle(bundle_zip)
    assert verified["ok"] is True

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        assert "intake/multisource-manifest.json" in zf.namelist()
        manifest = json.loads(zf.read("proof-bundle.json").decode("utf-8"))
        ms_manifest = json.loads(zf.read("intake/multisource-manifest.json").decode("utf-8"))
        assert manifest["data_provenance"]["multisource_manifest_sha256"] == digest(ms_manifest)

    # Fault 1: Mutate intake/multisource-manifest.json bytes -> ok: False
    tampered_file = tmp_path / "tampered-ms-file.zip"

    def _tamper_ms_bytes(entries: dict[str, bytes]) -> None:
        doc = json.loads(entries["intake/multisource-manifest.json"].decode("utf-8"))
        doc["source_note"] = "tampered-note"
        entries["intake/multisource-manifest.json"] = (canonical(doc) + "\n").encode("utf-8")

    _mutate_zip(bundle_zip, tampered_file, _tamper_ms_bytes)
    assert verify_proof_bundle(tampered_file)["ok"] is False

    # Fault 2: Mutate data_provenance.multisource_manifest_sha256 -> ok: False
    tampered_hash = tmp_path / "tampered-ms-sha.zip"

    def _tamper_ms_sha(entries: dict[str, bytes]) -> None:
        pb = json.loads(entries["proof-bundle.json"].decode("utf-8"))
        pb["data_provenance"]["multisource_manifest_sha256"] = "0" * 64
        body = {k: v for k, v in pb.items() if k != "bundle_sha256"}
        pb["bundle_sha256"] = digest(body)
        entries["proof-bundle.json"] = (canonical(pb) + "\n").encode("utf-8")

    _mutate_zip(bundle_zip, tampered_hash, _tamper_ms_sha)
    assert verify_proof_bundle(tampered_hash)["ok"] is False

    # Fault 3: Drop intake/multisource-manifest.json while keeping multisource_manifest_sha256 -> ok: False
    dropped_ms = tmp_path / "dropped-ms.zip"

    def _drop_ms(entries: dict[str, bytes]) -> None:
        entries.pop("intake/multisource-manifest.json", None)
        pb = json.loads(entries["proof-bundle.json"].decode("utf-8"))
        pb["files"].pop("intake/multisource-manifest.json", None)
        body = {k: v for k, v in pb.items() if k != "bundle_sha256"}
        pb["bundle_sha256"] = digest(body)
        entries["proof-bundle.json"] = (canonical(pb) + "\n").encode("utf-8")

    _mutate_zip(bundle_zip, dropped_ms, _drop_ms)
    assert verify_proof_bundle(dropped_ms)["ok"] is False


def test_proof_bundle_paired_unit_ci_comparisons_index_and_offline_ci95_tamper(tmp_path):
    workspace = tmp_path / "poly_ws"
    workspace.mkdir()
    project = workspace / "project"
    run_dir = workspace / "research"
    polynomial_project(project)
    initialize(project)
    ResearchController.initialize(project, run_dir, budget_cap=5)

    ctrl = ResearchController(run_dir)
    try:
        runtime = ctrl.planning_runtime(profile="fixed_queue", max_experiments=2)
        result = runtime.run(trusted_local=True)
        receipt = result["finalist"]["selection_receipt"]
        confirmed = ctrl.confirm_registered_candidate(
            receipt["hypothesis_id"],
            expected_version=receipt["state_version"],
            selection_receipt=receipt,
            trusted_local=True,
        )
        assert confirmed["integrity"]["ok"] is True
    finally:
        ctrl.close()

    bundle_zip = tmp_path / "poly-proof.zip"
    compiled = compile_proof_bundle(run_dir, bundle_zip, format="zip")
    assert compiled["status"] == "compiled"

    # Delete original workspace to verify completely standalone offline checks
    shutil.rmtree(workspace)
    verified = verify_proof_bundle(bundle_zip)
    assert verified["ok"] is True

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        names = set(zf.namelist())
        assert "comparisons/index.json" in names
        comp_index = json.loads(zf.read("comparisons/index.json").decode("utf-8"))
        assert len(comp_index) >= 1
        first_jid, first_entry = next(iter(comp_index.items()))
        resp_rel = first_entry["response_path"]
        assert resp_rel in names

    # Tamper ci95 inside bundled comparison response AND recompute response_sha256,
    # files sha256, and bundle_sha256 -> offline verifier still rejects ci95 mismatch!
    tampered_ci = tmp_path / "poly-tampered-ci95.zip"

    def _tamper_ci95(entries: dict[str, bytes]) -> None:
        import hashlib

        resp = json.loads(entries[resp_rel].decode("utf-8"))
        resp["ci95"] = [-99.0, -98.0]
        new_resp_bytes = (canonical(resp) + "\n").encode("utf-8")
        entries[resp_rel] = new_resp_bytes
        new_resp_sha = hashlib.sha256(new_resp_bytes).hexdigest()

        idx = json.loads(entries["comparisons/index.json"].decode("utf-8"))
        idx[first_jid]["response_sha256"] = new_resp_sha
        new_idx_bytes = (canonical(idx) + "\n").encode("utf-8")
        entries["comparisons/index.json"] = new_idx_bytes

        pb = json.loads(entries["proof-bundle.json"].decode("utf-8"))
        pb["files"][resp_rel] = new_resp_sha
        pb["files"]["comparisons/index.json"] = hashlib.sha256(new_idx_bytes).hexdigest()
        body = {k: v for k, v in pb.items() if k != "bundle_sha256"}
        pb["bundle_sha256"] = digest(body)
        entries["proof-bundle.json"] = (canonical(pb) + "\n").encode("utf-8")

    _mutate_zip(bundle_zip, tampered_ci, _tamper_ci95)
    res_tampered = verify_proof_bundle(tampered_ci)
    assert res_tampered["ok"] is False
    assert "ci95" in res_tampered["reason"] or "comparison_artifact" in res_tampered["reason"]


# ---------------------------------------------------------------------------
# Fault Injection & Security Boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("leak_col", ["label", "target", "y", "holdout", "oracle", "ground_truth", "outcome"])
def test_fault_auxiliary_leakage_column_rejected_before_manifest(tmp_path, leak_col):
    project = tmp_path / "project"
    spec, sample_ids = _seed_primary_and_sources(project, seal_primary=True)
    (project / "aux_features.csv").write_text(
        f"sample_id,{leak_col}\n{sample_ids[0]},1\n{sample_ids[1]},0\n",
        encoding="utf-8",
    )

    with pytest.raises(ProtocolError):
        register_multisource_bundle(project, spec, allow_existing_seal=True)

    assert not (project / ".popper-intake" / "multisource-manifest.json").exists()


@pytest.mark.parametrize("ws_leak_col", [" LABEL ", "  Outcome  "])
def test_fault_json_auxiliary_whitespace_leakage_columns_rejected(tmp_path, ws_leak_col):
    project = tmp_path / "json_ws_leak_proj"
    spec, sample_ids = _seed_primary_and_sources(project, seal_primary=True)
    write_json(
        project / "aux_features.json",
        [
            {"sample_id": sample_ids[0], ws_leak_col: 1},
            {"sample_id": sample_ids[1], ws_leak_col: 0},
        ],
    )
    spec_json = json.loads(json.dumps(spec))
    spec_json["sources"][0]["path"] = "aux_features.json"
    spec_json["sources"][0]["format"] = "json"

    with pytest.raises(ProtocolError):
        register_multisource_bundle(project, spec_json, allow_existing_seal=True)

    assert not (project / ".popper-intake" / "multisource-manifest.json").exists()


def test_fault_auxiliary_duplicate_key_and_orphan_fk_rejected(tmp_path):
    proj_dup = tmp_path / "dup_proj"
    spec_dup, sample_ids = _seed_primary_and_sources(proj_dup, seal_primary=True)
    (proj_dup / "aux_features.csv").write_text(
        f"sample_id,batch\n{sample_ids[0]},B0\n{sample_ids[0]},B1\n",
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError, match="重复"):
        register_multisource_bundle(proj_dup, spec_dup, allow_existing_seal=True)
    assert not (proj_dup / ".popper-intake" / "multisource-manifest.json").exists()

    proj_fk = tmp_path / "fk_proj"
    spec_fk, sample_ids = _seed_primary_and_sources(proj_fk, seal_primary=True)
    (proj_fk / "aux_features.csv").write_text(
        f"sample_id,batch\n{sample_ids[0]},B0\nORPHAN_999,B1\n",
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError, match="孤儿外键"):
        register_multisource_bundle(proj_fk, spec_fk, allow_existing_seal=True)
    assert not (proj_fk / ".popper-intake" / "multisource-manifest.json").exists()


@pytest.mark.parametrize(
    "bad_text",
    [
        "API key POPPER_API_KEY=sk-test-12345 leaked",
        '{"holdout_rows": [1, 2, 3]}',
    ],
)
def test_fault_document_evidence_secret_or_holdout_rejected(tmp_path, bad_text):
    project = tmp_path / "doc_proj"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True)
    (project / "notes" / "protocol.md").write_text(bad_text + "\n", encoding="utf-8")

    with pytest.raises(ProtocolError):
        register_multisource_bundle(project, spec, allow_existing_seal=True)
    assert not (project / ".popper-intake" / "multisource-manifest.json").exists()


def test_fault_telemetry_nan_and_orphan_linked_ids_rejected(tmp_path):
    proj_nan = tmp_path / "nan_proj"
    spec_nan, _ids = _seed_primary_and_sources(proj_nan, seal_primary=True)
    (proj_nan / "telemetry" / "assay.json").write_text('{"offset": NaN}', encoding="utf-8")
    with pytest.raises(ProtocolError):
        register_multisource_bundle(proj_nan, spec_nan, allow_existing_seal=True)

    proj_orphan = tmp_path / "orphan_tel_proj"
    spec_orphan, sample_ids = _seed_primary_and_sources(proj_orphan, seal_primary=True)
    spec_orphan["sources"][2]["linked_ids"] = [sample_ids[0], "MISSING_SAMPLE_ID"]
    with pytest.raises(ProtocolError, match="linked_ids"):
        register_multisource_bundle(proj_orphan, spec_orphan, allow_existing_seal=True)


def test_fault_conflicting_reregistration_does_not_mutate_sealed_state(tmp_path):
    project = tmp_path / "conflict_proj"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True)
    register_multisource_bundle(project, spec, allow_existing_seal=True)

    manifest_path = project / ".popper-intake" / "multisource-manifest.json"
    sqlite_path = project / ".popper-intake" / "intake.sqlite"
    manifest_before = manifest_path.read_bytes()
    sqlite_sha_before = file_hash(sqlite_path)

    conflicting_spec = json.loads(json.dumps(spec))
    conflicting_spec["sources"] = conflicting_spec["sources"][:2]
    with pytest.raises(ProtocolError, match="覆盖"):
        register_multisource_bundle(project, conflicting_spec, allow_existing_seal=True)

    assert manifest_path.read_bytes() == manifest_before
    assert file_hash(sqlite_path) == sqlite_sha_before


def test_fault_post_registration_tamper_and_dangling_intake_symlink_fail_closed(tmp_path, monkeypatch):
    project = tmp_path / "tamper_proj"
    spec, sample_ids = _seed_primary_and_sources(project, seal_primary=True)
    register_multisource_bundle(project, spec, allow_existing_seal=True)

    # Tamper telemetry summary keys -> verify fails closed
    write_json(project / "telemetry" / "assay.json", {"run_batch": "TAMPERED", "extra": 1})
    with pytest.raises(ProtocolError, match="篡改|摘要"):
        verify_multisource_bundle(project)

    # Restore telemetry and tamper auxiliary table -> verify fails closed
    write_json(
        project / "telemetry" / "assay.json",
        {"run_batch": "B0", "calibration_offset": 0.02, "channel_count": 4},
    )
    assert verify_multisource_bundle(project)["ok"] is True

    (project / "aux_features.csv").write_text(
        f"sample_id,batch,viscosity\n{sample_ids[0]},B0,99.9\n",
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError, match="篡改|哈希"):
        verify_multisource_bundle(project)

    # Dangling .popper-intake symlink rejected even when .exists() is False
    dangling_proj = tmp_path / "dangling_proj"
    dangling_proj.mkdir()
    orig_is_symlink = Path.is_symlink

    def fake_dangling_intake_symlink(self: Path) -> bool:
        if self == dangling_proj / ".popper-intake":
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_dangling_intake_symlink)
    with pytest.raises(ProtocolError, match="符号链接"):
        summarize_multisource_for_context(dangling_proj)
    with pytest.raises(ProtocolError, match="符号链接"):
        verify_multisource_bundle(dangling_proj)
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)


@pytest.mark.parametrize("deferred_fmt", sorted(SECOND_BATCH_IDS))
def test_second_batch_formats_remain_rejected(tmp_path, deferred_fmt):
    assert not ({item["id"] for item in adapters()} & SECOND_BATCH_IDS)
    assert SECOND_BATCH_IDS == frozenset({"cif", "poscar", "pdb", "sdf", "fastq"})

    project = tmp_path / f"rej_{deferred_fmt}"
    spec, _ids = _seed_primary_and_sources(project, seal_primary=True)
    deferred_file = project / f"sample.{deferred_fmt}"
    deferred_file.write_text("dummy content\n", encoding="utf-8")

    spec_aux = json.loads(json.dumps(spec))
    spec_aux["sources"][0]["path"] = f"sample.{deferred_fmt}"
    spec_aux["sources"][0]["format"] = deferred_fmt
    with pytest.raises(ProtocolError):
        register_multisource_bundle(project, spec_aux, allow_existing_seal=True)
