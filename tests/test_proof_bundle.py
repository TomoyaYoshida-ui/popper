"""M2 tests: Proof Bundle compilation, offline portability, Ed25519 signing, fault injection, and HTTP routes."""
from __future__ import annotations

import base64
import json
import shutil
import sqlite3
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from popper.core import ProtocolError, canonical, digest, initialize, read_json, write_json
from popper.research.controller import ResearchController
from popper.research.intake import intake
from popper.research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from popper.server import Workstation
from tests.test_cross_domain_kernel import EXAMPLES, copy_registered_project


def _generate_ed25519_pems() -> tuple[str, str]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


def _seed_intake_ode_study(root: Path, *, run: bool = True, confirm: bool = True):
    project = root / "project"
    run_dir = root / "research"
    copy_registered_project(EXAMPLES / "ode-convergence", project)
    raw_csv = project / "observations.csv"
    raw_csv.write_text(
        "step_size,order_est,label\n"
        "0.1,1.0,0\n0.05,2.0,1\n0.025,4.0,1\n0.0125,4.0,1\n"
        "0.2,1.0,0\n0.15,2.0,1\n0.08,4.0,1\n0.04,4.0,1\n"
        "0.3,1.0,0\n0.25,2.0,1\n",
        encoding="utf-8",
    )
    intake(
        project,
        raw="observations.csv",
        split_strategy="random",
        seed=7,
        source_note="ode-fixture",
        target_column="label",
        train_ratio="0.600000",
        dev_ratio="0.200000",
        holdout_ratio="0.200000",
    )
    initialize(project)
    ResearchController.initialize(project, run_dir)
    controller = ResearchController(run_dir)
    final = None
    try:
        if run:
            controller.run(trusted_local=True, max_steps=2)
        if confirm:
            final = controller.confirm(trusted_local=True)
    finally:
        controller.close()
    return project, run_dir, final


def _mutate_zip(src_zip: Path, dst_zip: Path, mutator) -> None:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            entries[info.filename] = zf.read(info.filename)
    mutator(entries)
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


@pytest.mark.parametrize("fmt", ["zip", "dir"])
def test_compile_and_verify_portable_after_deleting_workspace(tmp_path, fmt):
    workspace = tmp_path / "author_workspace"
    workspace.mkdir()
    project, run_dir, final = _seed_intake_ode_study(workspace, run=True, confirm=True)
    assert len(final["claims"]) == 1

    manuscript_spec = workspace / "manuscript.json"
    write_json(
        manuscript_spec,
        {
            "title": "ODE Convergence Study",
            "sections": [
                {
                    "heading": "Results",
                    "body": f"Verified observation {final['claims'][0]['observation_refs'][1]}.",
                }
            ],
        },
    )

    out_bundle = tmp_path / ("proof-bundle.zip" if fmt == "zip" else "proof-bundle-dir")
    compiled = compile_proof_bundle(
        run_dir,
        out_bundle,
        format=fmt,
        manuscript_json=manuscript_spec,
    )
    assert compiled["status"] == "compiled"
    assert compiled["study_outcome"] == "concluded"
    assert compiled["claim_count"] == 1
    assert compiled["verification_level"] == "research_proof_bundle/v1"

    # Copy bundle to an isolated directory and delete author workspace completely
    isolated_dir = tmp_path / "reviewer_isolated"
    isolated_dir.mkdir()
    isolated_bundle = isolated_dir / out_bundle.name
    if fmt == "zip":
        shutil.copy2(out_bundle, isolated_bundle)
    else:
        shutil.copytree(out_bundle, isolated_bundle)
    shutil.rmtree(workspace)
    assert not project.exists()
    assert not run_dir.exists()

    verified = verify_proof_bundle(isolated_bundle)
    assert verified["ok"] is True, verified.get("reason")
    assert verified["verification_level"] == "research_proof_bundle/v1"
    assert verified["holdout_labels_excluded"] is True
    assert verified["study_outcome"] == "concluded"
    assert verified["claim_count"] == 1
    assert verified["observation_count"] >= 2
    assert verified["revision_count"] >= 1
    assert verified["manuscript_gate"]["passed"] is True
    assert verified["claims_summary"][0]["claim_id"] == final["claims"][0]["claim_id"]

    if fmt == "zip":
        with zipfile.ZipFile(isolated_bundle, "r") as zf:
            names = set(zf.namelist())
            assert "holdout-seal.json" not in names
            assert "intake/holdout-seal.json" not in names
            assert "project/oracle-private.json" not in names
            manifest = json.loads(zf.read("proof-bundle.json").decode("utf-8"))
            commitments = json.loads(zf.read("intake/intake-commitments.json").decode("utf-8"))
    else:
        manifest = read_json(isolated_bundle / "proof-bundle.json")
        commitments = read_json(isolated_bundle / "intake" / "intake-commitments.json")

    assert manifest["data_provenance"]["has_intake"] is True
    assert "holdout_rows" not in json.dumps(commitments)
    assert "holdout_labels" not in json.dumps(commitments)
    assert manifest["claims_summary"] == verified["claims_summary"]


@pytest.mark.parametrize(
    "run_dev,expected_outcome",
    [(True, "partial"), (False, "abstained")],
)
def test_partial_and_abstained_bundles_verify_honestly(tmp_path, run_dev, expected_outcome):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _project, run_dir, _ = _seed_intake_ode_study(workspace, run=run_dev, confirm=False)

    bundle_zip = tmp_path / f"{expected_outcome}.zip"
    compiled = compile_proof_bundle(run_dir, bundle_zip, format="zip")
    assert compiled["study_outcome"] == expected_outcome
    assert compiled["claim_count"] == 0

    shutil.rmtree(workspace)
    verified = verify_proof_bundle(bundle_zip)
    assert verified["ok"] is True, verified.get("reason")
    assert verified["study_outcome"] == expected_outcome
    assert verified["claim_count"] == 0
    assert verified["claims_summary"] == []


def test_ed25519_signed_bundle_and_key_enforcement(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _project, run_dir, _ = _seed_intake_ode_study(workspace, run=True, confirm=True)
    priv_pem, pub_pem = _generate_ed25519_pems()
    _other_priv, other_pub_pem = _generate_ed25519_pems()

    signed_zip = tmp_path / "signed.zip"
    compiled = compile_proof_bundle(run_dir, signed_zip, format="zip", signing_private_key_pem=priv_pem)
    assert compiled["signed"] is True

    ok_res = verify_proof_bundle(signed_zip, public_key_pem=pub_pem, require_signature=True)
    assert ok_res["ok"] is True, ok_res.get("reason")
    assert ok_res["signed"] is True
    assert ok_res["signature_verified"] is True

    wrong_key = verify_proof_bundle(signed_zip, public_key_pem=other_pub_pem, require_signature=True)
    assert wrong_key["ok"] is False

    unsigned_zip = tmp_path / "unsigned.zip"
    compile_proof_bundle(run_dir, unsigned_zip, format="zip")
    assert verify_proof_bundle(unsigned_zip, require_signature=True)["ok"] is False
    assert verify_proof_bundle(unsigned_zip, public_key_pem=pub_pem)["ok"] is False


def test_fault_injection_tampering_leakage_and_zip_slip(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _project, run_dir, _ = _seed_intake_ode_study(workspace, run=True, confirm=True)
    clean_zip = tmp_path / "clean.zip"
    compile_proof_bundle(run_dir, clean_zip, format="zip")

    def assert_tamper_fails(name: str, mutator):
        bad_zip = tmp_path / f"bad_{name}.zip"
        _mutate_zip(clean_zip, bad_zip, mutator)
        res = verify_proof_bundle(bad_zip)
        assert res["ok"] is False, f"{name} should fail verification"

    # 1. Tamper SQLite snapshot / database
    def tamper_sqlite(entries):
        db_tmp = tmp_path / "tamper.sqlite"
        db_tmp.write_bytes(entries["research/research.sqlite"])
        conn = sqlite3.connect(str(db_tmp))
        conn.execute("UPDATE snapshots SET status='tampered' WHERE kind='study'")
        conn.commit()
        conn.close()
        entries["research/research.sqlite"] = db_tmp.read_bytes()

    assert_tamper_fails("sqlite", tamper_sqlite)

    # 2. Tamper compiled-claims.json
    def tamper_claims(entries):
        doc = json.loads(entries["claims/compiled-claims.json"].decode("utf-8"))
        doc["claims"][0]["compiled_sentence"] = "Fabricated 100% support"
        entries["claims/compiled-claims.json"] = (canonical(doc) + "\n").encode("utf-8")

    assert_tamper_fails("compiled_claims", tamper_claims)

    # 3. Tamper evaluations/*.json
    def tamper_eval(entries):
        eval_key = next(k for k in entries if k.startswith("evaluations/") and k.endswith(".json") and not k.endswith(".request.json"))
        entries[eval_key] = entries[eval_key] + b" "

    assert_tamper_fails("evaluation_artifact", tamper_eval)

    # 4. Tamper revisions/*/code/*.py
    def tamper_code(entries):
        code_key = next(k for k in entries if k.startswith("revisions/") and "/code/" in k)
        entries[code_key] = entries[code_key] + b"\n# tampered\n"

    assert_tamper_fails("revision_code", tamper_code)

    # 5. Tamper intake/data-card.json
    def tamper_datacard(entries):
        card = json.loads(entries["intake/data-card.json"].decode("utf-8"))
        card["row_count"] = 999999
        entries["intake/data-card.json"] = (canonical(card) + "\n").encode("utf-8")

    assert_tamper_fails("data_card", tamper_datacard)

    # 6. Holdout / oracle leakage injection
    assert_tamper_fails(
        "holdout_seal_file",
        lambda e: e.__setitem__("holdout-seal.json", b'{"holdout_rows": []}'),
    )
    assert_tamper_fails(
        "oracle_private_file",
        lambda e: e.__setitem__("project/oracle-private.json", b'{"truth": 1}'),
    )

    def inject_holdout_rows_key(entries):
        doc = json.loads(entries["intake/intake-commitments.json"].decode("utf-8"))
        doc["holdout_rows"] = [{"id": "h1", "label": 1}]
        entries["intake/intake-commitments.json"] = (canonical(doc) + "\n").encode("utf-8")

    assert_tamper_fails("holdout_rows_key", inject_holdout_rows_key)

    # 7. Zip-slip, backslash, case-collision, extra unmanifested file
    assert_tamper_fails("zip_slip", lambda e: e.__setitem__("../evil.txt", b"pwn"))
    assert_tamper_fails("backslash", lambda e: e.__setitem__("research\\evil.txt", b"pwn"))
    assert_tamper_fails("case_collision", lambda e: e.__setitem__("research/Research.json", e["research/research.json"]))
    assert_tamper_fails("extra_file", lambda e: e.__setitem__("extra.txt", b"unmanifested"))


def test_http_routes_export_and_verify_proof_bundle(tmp_path):
    workspace = tmp_path / "http_ws"
    workspace.mkdir()
    project, run_dir, _ = _seed_intake_ode_study(workspace, run=True, confirm=True)
    study_id = read_json(run_dir / "research.json")["study_id"]

    server = Workstation(("127.0.0.1", 0), project, research_runs=[run_dir], trusted_local=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        export_url = f"{base}/api/v1/research/{study_id}/proof-bundle"
        verify_url = f"{base}/api/v1/research/proof-bundle/verify"

        # Unauthenticated GET -> 403
        with pytest.raises(urllib.error.HTTPError) as denied_get:
            urllib.request.urlopen(export_url, timeout=5)
        assert denied_get.value.code == 403

        with urllib.request.urlopen(f"{base}/api/session", timeout=5) as resp:
            token = json.load(resp)["token"]

        # Authenticated GET -> 200 ZIP + SHA header
        req_get = urllib.request.Request(export_url, headers={"X-Popper-Token": token})
        with urllib.request.urlopen(req_get, timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "application/zip"
            bundle_sha = resp.headers.get("X-Popper-Bundle-SHA256")
            zip_bytes = resp.read()
        assert bundle_sha and len(zip_bytes) > 0

        downloaded = tmp_path / "downloaded.zip"
        downloaded.write_bytes(zip_bytes)
        assert verify_proof_bundle(downloaded)["bundle_sha256"] == bundle_sha

        valid_payload = json.dumps({
            "schema_version": "1.0",
            "bundle_b64": base64.b64encode(zip_bytes).decode("ascii"),
        }).encode("utf-8")

        # Unauthenticated POST -> 403
        with pytest.raises(urllib.error.HTTPError) as denied_post:
            urllib.request.urlopen(
                urllib.request.Request(verify_url, data=valid_payload, headers={"Content-Type": "application/json"}),
                timeout=5,
            )
        assert denied_post.value.code == 403

        # Cross-origin POST -> 403
        with pytest.raises(urllib.error.HTTPError) as xorigin_post:
            urllib.request.urlopen(
                urllib.request.Request(
                    verify_url,
                    data=valid_payload,
                    headers={
                        "X-Popper-Token": token,
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                ),
                timeout=5,
            )
        assert xorigin_post.value.code == 403

        # Valid POST verify -> 200 ok=True
        with urllib.request.urlopen(
            urllib.request.Request(
                verify_url,
                data=valid_payload,
                headers={"X-Popper-Token": token, "Content-Type": "application/json"},
            ),
            timeout=10,
        ) as resp:
            verified_body = json.load(resp)["data"]
        assert verified_body["ok"] is True
        assert verified_body["bundle_sha256"] == bundle_sha

        # Tampered ZIP POST verify -> 200 ok=False
        tampered_zip = tmp_path / "tampered_http.zip"
        _mutate_zip(downloaded, tampered_zip, lambda e: e.__setitem__("extra.txt", b"tampered"))
        tampered_payload = json.dumps({
            "schema_version": "1.0",
            "bundle_b64": base64.b64encode(tampered_zip.read_bytes()).decode("ascii"),
        }).encode("utf-8")
        with urllib.request.urlopen(
            urllib.request.Request(
                verify_url,
                data=tampered_payload,
                headers={"X-Popper-Token": token, "Content-Type": "application/json"},
            ),
            timeout=10,
        ) as resp:
            tampered_body = json.load(resp)["data"]
        assert tampered_body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
