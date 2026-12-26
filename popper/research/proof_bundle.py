"""Multi-Source Evidence Compiler & Portable Proof Bundle (M2).

Compiles a Popper Research Study run directory into a self-contained,
tamper-evident Proof Bundle (ZIP archive or directory) and verifies it
offline without access to the author's host workspace or private holdout labels.

Verification return contract:
    verify_proof_bundle(...) ALWAYS returns a structured dictionary:
    - On success: {"ok": True, "reason": "...", "verification_level": "research_proof_bundle/v1", ...}
    - On any integrity, safety, schema, signature, or recomputation failure:
      {"ok": False, "reason": "<human-readable failure reason>", "verification_level": "research_proof_bundle/v1", ...}
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from ..core import ProtocolError, canonical, digest, file_hash, portable_path, read_json
from ..eventlog import GENESIS_HASH, verify_hash_chain
from ..identity import EntityKind, content_id
from ..storage import SQLiteStorageAdapter
from .claim_projection import SCIENTIFIC_LABELS, project_claim
from .diagnostics import (
    DIAG_SCHEMA,
    _ABS_VALUE_START_RE,
    _UNC_PATH_RE,
    _UNIX_ABS_PATH_RE,
    _WIN_ABS_PATH_RE,
    _validate_loaded_diagnostic,
    load_diagnostics,
)
from .judgment import derive as derive_judgment, interval_verdict
from .manuscript_gate import (
    load_known_manuscript_ids,
    manuscript_body_text,
    validate_manuscript_writing,
)
from .revisions import RevisionStore
from .store import AUTHORITY, RETIRED_WRITERS, ResearchStore, _claim_limitations

MAX_BUNDLE_MEMBERS = 2048
MAX_BUNDLE_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
BUNDLE_SCHEMA_VERSION = "popper.proof-bundle/v1"
VERIFICATION_LEVEL = "research_proof_bundle/v1"
BUNDLE_SCHEMA_VERSION_V2 = "popper.proof-bundle/v2"
VERIFICATION_LEVEL_V2 = "research_proof_bundle/v2"

_FORBIDDEN_FILENAMES = frozenset({
    "holdout-seal.json",
    "oracle-private.json",
    "test.json",
    "holdout.sqlite",
})
_FORBIDDEN_JSON_KEYS = frozenset({
    "holdout_rows",
    "holdout_labels",
    "holdout_ids",
    "oracle_private",
    "test_labels",
    "hidden_truth",
    "ground_truth",
    "popper_api_key",
})
_REPARSE_ATTRIBUTE = 0x400
_S_IFMT = 0o170000
_S_IFLNK = 0o120000
_FIXED_ZIP_DT = (1980, 1, 1, 0, 0, 0)
_INTAKE_SUMMARY_EVENTS = frozenset({
    "dataset_hashed",
    "holdout_sealed",
    "data_card_written",
    "adapter_registered",
    "adapter_approved",
    "multisource_registered",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_plain(path: Path) -> None:
    if path.is_symlink():
        raise ProtocolError(f"Proof Bundle 不允许符号链接: {path.name}")
    if path.exists():
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        if attrs & _REPARSE_ATTRIBUTE:
            raise ProtocolError(f"Proof Bundle 不允许目录重解析点: {path.name}")


def _check_plain_ancestors(path: Path) -> None:
    for item in (path, *path.parents):
        _check_plain(item)


def _validate_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        raise ProtocolError(f"Proof Bundle 成员路径不合法: {name!r}")
    if name.startswith("/"):
        raise ProtocolError(f"Proof Bundle 不允许绝对路径: {name!r}")
    norm = portable_path(name)
    if norm is None or norm != name:
        raise ProtocolError(f"Proof Bundle 成员路径未规范化: {name!r}")
    if PurePosixPath(norm).name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(f"Proof Bundle 禁止包含保留集敏感文件: {norm}")
    return norm


def _contains_forbidden_keys(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key.casefold() in _FORBIDDEN_JSON_KEYS:
                return key
            found = _contains_forbidden_keys(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_forbidden_keys(item)
            if found is not None:
                return found
    return None


def _contains_host_abs_path(obj: Any) -> str | None:
    if isinstance(obj, dict):
        for value in obj.values():
            found = _contains_host_abs_path(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _contains_host_abs_path(item)
            if found is not None:
                return found
    elif isinstance(obj, str):
        if _ABS_VALUE_START_RE.search(obj):
            return obj
    return None


def _scrub_host_abs_paths(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _scrub_host_abs_paths(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_host_abs_paths(item) for item in obj]
    if isinstance(obj, str):
        cleaned = _WIN_ABS_PATH_RE.sub("<path>", obj)
        cleaned = _UNC_PATH_RE.sub("<path>", cleaned)
        cleaned = _UNIX_ABS_PATH_RE.sub("<path>", cleaned)
        if _ABS_VALUE_START_RE.search(cleaned):
            return "<path>"
        return cleaned
    return obj


def _assert_safe_json_content(obj: Any, label: str, *, check_paths: bool = True) -> None:
    forbidden = _contains_forbidden_keys(obj)
    if forbidden is not None:
        raise ProtocolError(f"{label} 包含禁止导出字段: {forbidden}")
    if check_paths and _contains_host_abs_path(obj) is not None:
        raise ProtocolError(f"{label} 包含宿主绝对路径")


def _compute_study_outcome(
    study_status: str,
    runs: list[dict[str, Any]],
    claims: list[dict[str, Any]],
) -> str:
    if study_status in {"integrity_failed", "blocked_external"}:
        return "failed"
    if len(runs) == 0 and len(claims) == 0:
        return "abstained"
    if study_status == "concluded" and len(claims) > 0:
        return "concluded"
    if study_status == "active" and len(runs) >= 1:
        return "partial"
    if study_status == "budget_exhausted" and len(claims) == 0:
        return "partial"
    if len(claims) > 0:
        return "concluded"
    return "partial"


def _extract_multiplicity_audit_from_records(
    runtime_records: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    for rec in reversed(runtime_records):
        if rec.get("record_kind") != "planner_closed":
            continue
        body = rec.get("body")
        if not isinstance(body, dict):
            continue
        audit = body.get("multiplicity_audit")
        if isinstance(audit, dict):
            return audit
        finalist = body.get("finalist")
        if isinstance(finalist, dict):
            receipt = finalist.get("selection_receipt")
            if isinstance(receipt, dict) and isinstance(receipt.get("multiplicity_audit"), dict):
                return receipt["multiplicity_audit"]
    for dec in reversed(decisions):
        if dec.get("actor") != "registered_confirmation_controller":
            continue
        try:
            rationale = json.loads(dec.get("rationale", ""))
        except (TypeError, ValueError):
            continue
        if isinstance(rationale, dict) and isinstance(rationale.get("multiplicity_audit"), dict):
            return rationale["multiplicity_audit"]
    return None


def _compute_planner_audit(runtime_records: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    for rec in runtime_records:
        rk = rec.get("record_kind")
        if isinstance(rk, str):
            by_kind[rk] = by_kind.get(rk, 0) + 1
    return {
        "total_records": len(runtime_records),
        "by_kind": dict(sorted(by_kind.items())),
        "sessions": by_kind.get("session", 0),
        "requests_started": by_kind.get("request_started", 0),
        "responses_received": by_kind.get("response_received", 0),
        "actions_completed": by_kind.get("action_completed", 0),
        "model_responses_received": by_kind.get("model_response_received", 0),
        "model_responses_rejected": by_kind.get("model_response_rejected", 0),
        "model_outputs_accepted": by_kind.get("model_output_accepted", 0),
        "agent_assessments": by_kind.get("agent_assessment", 0),
        "assessments_rejected": by_kind.get("assessment_rejected", 0),
        "planner_closed": by_kind.get("planner_closed", 0),
    }


def _extract_intake_commitments(
    project: Path,
    research_dataset_events: list[dict[str, Any]],
) -> dict[str, Any]:
    intake_db = project / ".popper-intake" / "intake.sqlite"
    raw_events: list[dict[str, Any]] = []
    has_intake = False

    if intake_db.is_file():
        _check_plain(intake_db)
        has_intake = True
        conn = sqlite3.connect(f"{intake_db.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                "SELECT seq, kind, entity_id, event_type, payload, writer, previous_hash, hash "
                "FROM events ORDER BY seq"
            ).fetchall()
            chain = verify_hash_chain(
                rows,
                lambda r: {
                    "kind": r[1],
                    "entity_id": r[2],
                    "event_type": r[3],
                    "payload": json.loads(r[4]),
                    "writer": r[5],
                },
                lambda r: r[6],
                lambda r: r[7],
                label="intake 事件链",
                previous_key="previous",
                seq_for=lambda r: r[0],
            )
            if not chain["ok"]:
                raise ProtocolError(f"接入事件链校验失败: {chain['reason']}")
            for row in rows:
                raw_events.append({
                    "seq": row[0],
                    "entity_id": row[2],
                    "event_type": row[3],
                    "payload": json.loads(row[4]),
                })
        finally:
            conn.close()
    elif research_dataset_events:
        has_intake = True
        raw_events = list(research_dataset_events)

    summary_events: list[dict[str, Any]] = []
    latest_by_type: dict[str, dict[str, Any]] = {}
    for ev in raw_events:
        ev_type = ev.get("event_type")
        if ev_type not in _INTAKE_SUMMARY_EVENTS:
            continue
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            raise ProtocolError(f"接入事件载荷无效: {ev_type}")
        forbidden = _contains_forbidden_keys(payload)
        if forbidden is not None:
            raise ProtocolError(f"接入事件包含禁止导出的保留集字段: {forbidden}")
        entry = {
            "entity_id": ev.get("entity_id"),
            "event_type": ev_type,
            "payload": payload,
        }
        summary_events.append(entry)
        latest_by_type[ev_type] = payload

    commitments = {
        "schema_version": "1.0",
        "has_intake": has_intake,
        "dataset_hashed": latest_by_type.get("dataset_hashed"),
        "holdout_sealed": latest_by_type.get("holdout_sealed"),
        "data_card_written": latest_by_type.get("data_card_written"),
        "events": summary_events,
    }
    if "multisource_registered" in latest_by_type:
        commitments["multisource_registered"] = latest_by_type["multisource_registered"]
    forbidden = _contains_forbidden_keys(commitments)
    if forbidden is not None:
        raise ProtocolError(f"intake-commitments 包含禁止字段: {forbidden}")
    return commitments


def _crypto_ed25519():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
        return serialization, Ed25519PrivateKey, Ed25519PublicKey, InvalidSignature
    except ImportError:
        raise ProtocolError("签名/验签 Proof Bundle 需要安装 cryptography 依赖") from None


def _sign_bundle_sha256(bundle_sha256: str, private_key_pem: str | bytes) -> dict[str, Any]:
    serialization, Ed25519PrivateKey, _, _ = _crypto_ed25519()
    pem_bytes = (
        private_key_pem.encode("utf-8")
        if isinstance(private_key_pem, str)
        else private_key_pem
    )
    if not isinstance(pem_bytes, (bytes, bytearray)) or not pem_bytes.strip():
        raise ProtocolError("Ed25519 私钥 PEM 不能为空")
    try:
        key = serialization.load_pem_private_key(bytes(pem_bytes), password=None)
    except (ValueError, TypeError) as exc:
        raise ProtocolError("无效的 Ed25519 私钥 PEM") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ProtocolError("Proof Bundle 签名仅支持 Ed25519 私钥")
    sig_bytes = key.sign(bundle_sha256.encode("utf-8"))
    pub_raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    return {
        "schema_version": "1.0",
        "algorithm": "Ed25519",
        "bundle_sha256": bundle_sha256,
        "public_key_id": digest(pub_b64)[:24],
        "public_key_b64": pub_b64,
        "signature": base64.b64encode(sig_bytes).decode("ascii"),
    }


def _verify_bundle_signature(
    bundle_sha256: str,
    sig_doc: Any,
    public_key_pem: str | bytes | None,
) -> dict[str, Any]:
    serialization, _, Ed25519PublicKey, InvalidSignature = _crypto_ed25519()
    if not isinstance(sig_doc, dict):
        raise ProtocolError("signature.json 必须是 JSON 对象")
    expected_keys = {
        "schema_version",
        "algorithm",
        "bundle_sha256",
        "public_key_id",
        "public_key_b64",
        "signature",
    }
    if set(sig_doc) != expected_keys or sig_doc.get("schema_version") != "1.0":
        raise ProtocolError("signature.json 字段或 schema_version 不合法")
    if sig_doc.get("algorithm") != "Ed25519":
        raise ProtocolError("Proof Bundle 仅支持 Ed25519 签名算法")
    if sig_doc.get("bundle_sha256") != bundle_sha256:
        raise ProtocolError("signature.json 中的 bundle_sha256 与清单不一致")

    try:
        pub_raw = base64.b64decode(sig_doc["public_key_b64"], validate=True)
        if len(pub_raw) != 32:
            raise ValueError("public key length")
        embedded_key = Ed25519PublicKey.from_public_bytes(pub_raw)
    except (ValueError, TypeError) as exc:
        raise ProtocolError("signature.json 公钥编码不合法") from exc

    if sig_doc.get("public_key_id") != digest(sig_doc["public_key_b64"])[:24]:
        raise ProtocolError("signature.json public_key_id 与公钥不匹配")

    if public_key_pem is not None:
        pem_bytes = (
            public_key_pem.encode("utf-8")
            if isinstance(public_key_pem, str)
            else public_key_pem
        )
        if not isinstance(pem_bytes, (bytes, bytearray)) or not pem_bytes.strip():
            raise ProtocolError("提供的 Ed25519 公钥 PEM 无效")
        try:
            verify_key = serialization.load_pem_public_key(bytes(pem_bytes))
        except (ValueError, TypeError) as exc:
            raise ProtocolError("无效的 Ed25519 公钥 PEM") from exc
        if not isinstance(verify_key, Ed25519PublicKey):
            raise ProtocolError("提供的公钥必须是 Ed25519 公钥")
        supplied_raw = verify_key.public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        if supplied_raw != pub_raw:
            raise ProtocolError("Proof Bundle 签名公钥与提供的 public_key_pem 不匹配")
    else:
        verify_key = embedded_key

    try:
        sig_bytes = base64.b64decode(sig_doc["signature"], validate=True)
        if len(sig_bytes) != 64:
            raise ValueError("signature length")
        verify_key.verify(sig_bytes, bundle_sha256.encode("utf-8"))
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise ProtocolError("Proof Bundle Ed25519 签名验证失败") from exc

    return {"public_key_id": sig_doc["public_key_id"], "algorithm": "Ed25519"}


def _locate_revision_root(run_dir: Path, project: Path, revision_id: str) -> Path:
    candidates = [
        run_dir / "revisions",
        project / ".popper" / "revisions",
    ]
    for root in candidates:
        manifest = root / revision_id / "revision.json"
        if manifest.is_file():
            return root
    raise ProtocolError(f"找不到 Run 引用的 CodeRevision: {revision_id}")


def compile_proof_bundle(
    run_dir: Path | str,
    out_path: Path | str,
    *,
    format: Literal["zip", "dir"] = "zip",
    manuscript_json: Path | str | None = None,
    signing_private_key_pem: str | None = None,
    bundle_version: Literal["v1", "v2"] = "v1",
) -> dict[str, Any]:
    """Compile a Study run_dir into a portable, tamper-evident Proof Bundle."""
    if format not in {"zip", "dir"}:
        raise ProtocolError("Proof Bundle format 必须是 'zip' 或 'dir'")
    if bundle_version not in {"v1", "v2"}:
        raise ProtocolError("Proof Bundle bundle_version 必须是 'v1' 或 'v2'")

    run_path = Path(run_dir).resolve()
    manifest_path = run_path / "research.json"
    db_path = run_path / "research.sqlite"
    if not manifest_path.is_file() or not db_path.is_file():
        raise ProtocolError("编译 Proof Bundle 需要已初始化的 research.json 与 research.sqlite")
    _check_plain(manifest_path)
    _check_plain(db_path)

    research_manifest = read_json(manifest_path)
    if not isinstance(research_manifest, dict) or not isinstance(research_manifest.get("study_id"), str):
        raise ProtocolError("research.json 缺少合法的 study_id")
    study_id = research_manifest["study_id"]
    project = Path(research_manifest.get("project", "")).resolve()
    exp_path = project / "experiment.json"
    if not exp_path.is_file():
        raise ProtocolError("项目目录缺少冻结的 experiment.json")
    _check_plain(exp_path)
    exp_spec = read_json(exp_path)

    target = Path(out_path).absolute()
    _check_plain_ancestors(target.parent)
    if target.is_symlink():
        raise ProtocolError("Proof Bundle 输出路径不能是符号链接")
    if format == "dir" and target.exists():
        raise ProtocolError("Proof Bundle 输出目录已存在，不能覆盖")
    if format == "zip" and target.is_dir():
        raise ProtocolError("Proof Bundle ZIP 输出路径不能是已存在目录")
    target.parent.mkdir(parents=True, exist_ok=True)

    store = ResearchStore(db_path, readonly=True)
    try:
        audit = store.verify()
        if not audit["ok"]:
            raise ProtocolError(f"研究库完整性校验失败，拒绝打包: {audit['reason']}")
        study = store.get("study", study_id)
        if study is None:
            raise ProtocolError(f"研究库中不存在 Study: {study_id}")
        try:
            scope = json.loads(study["scope"])
        except (KeyError, TypeError, ValueError):
            raise ProtocolError("Study 缺少可核验的登记范围") from None
        if not isinstance(scope, dict) or scope.get("manifest_sha256") != file_hash(manifest_path):
            raise ProtocolError("research.json 与 Study 冻结登记摘要不一致")

        runs = [r for r in store.list_with_ids("run") if r.get("study_id") == study_id]
        observations = [o for o in store.list_with_ids("observation") if o.get("study_id") == study_id]
        claims = [c for c in store.list_with_ids("claim") if c.get("study_id") == study_id]
        decisions = [d for d in store.list_with_ids("decision") if d.get("study_id") == study_id]
        judgments = [j for j in store.list_with_ids("judgment") if j.get("study_id") == study_id]
        runtime_records = [r for r in store.list_with_ids("runtime_record") if r.get("study_id") == study_id]
        dataset_events = [
            {
                "seq": row[0],
                "entity_id": row[1],
                "event_type": row[2],
                "payload": json.loads(row[3]),
            }
            for row in store._conn.execute(
                "SELECT seq, entity_id, event_type, payload FROM events "
                "WHERE kind = 'dataset' ORDER BY seq"
            ).fetchall()
        ]

        with tempfile.TemporaryDirectory(prefix="popper-proof-", dir=target.parent) as staged:
            staged_root = Path(staged)
            bundle_root = staged_root / "bundle"
            bundle_root.mkdir()

            members: dict[str, bytes] = {}
            seen_folded: set[str] = set()
            total_bytes = 0

            def add_member(rel_posix: str, content: bytes) -> str:
                nonlocal total_bytes
                norm = _validate_member_name(rel_posix)
                folded = norm.casefold()
                if folded in seen_folded:
                    raise ProtocolError(f"Proof Bundle 成员路径冲突: {norm}")
                if len(members) + 2 > MAX_BUNDLE_MEMBERS:
                    raise ProtocolError(f"Proof Bundle 成员数超过上限 {MAX_BUNDLE_MEMBERS}")
                total_bytes += len(content)
                if total_bytes > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                    raise ProtocolError("Proof Bundle 未压缩总大小超过 128 MiB 上限")
                seen_folded.add(folded)
                members[norm] = content
                dest = bundle_root / norm
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
                return _sha256_bytes(content)

            def add_json_member(rel_posix: str, payload: Any) -> str:
                return add_member(rel_posix, (canonical(payload) + "\n").encode("utf-8"))

            def copy_member(rel_posix: str, src: Path) -> str:
                _check_plain(src)
                if not src.is_file():
                    raise ProtocolError(f"Proof Bundle 源文件不存在: {src}")
                return add_member(rel_posix, src.read_bytes())

            file_hashes: dict[str, str] = {}

            # 1. Research manifest & SQLite snapshot
            file_hashes["research/research.json"] = copy_member("research/research.json", manifest_path)
            sqlite_dest_path = bundle_root / "research" / "research.sqlite"
            sqlite_dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_conn = sqlite3.connect(str(sqlite_dest_path))
            try:
                store._conn.raw.backup(dest_conn)
            finally:
                dest_conn.close()
            sqlite_bytes = sqlite_dest_path.read_bytes()
            total_bytes += len(sqlite_bytes)
            if total_bytes > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                raise ProtocolError("Proof Bundle 未压缩总大小超过 128 MiB 上限")
            seen_folded.add("research/research.sqlite")
            members["research/research.sqlite"] = sqlite_bytes
            file_hashes["research/research.sqlite"] = _sha256_bytes(sqlite_bytes)

            # 2. Project specs (never oracle-private.json)
            file_hashes["project/experiment.json"] = copy_member("project/experiment.json", exp_path)
            provenance_files = exp_spec.get("provenance_files", [])
            if "judgment-protocol.json" in provenance_files:
                jp_path = project / "judgment-protocol.json"
                if jp_path.is_file():
                    file_hashes["project/judgment-protocol.json"] = copy_member(
                        "project/judgment-protocol.json", jp_path
                    )

            # 3. Intake summary & metadata (never holdout-seal.json / holdout_rows / holdout_labels)
            intake_dir = project / ".popper-intake"
            if intake_dir.is_symlink():
                raise ProtocolError("接入目录不允许符号链接: .popper-intake")
            data_card_sha = None
            data_card_path = intake_dir / "data-card.json"
            if data_card_path.is_file():
                _check_plain(data_card_path)
                card_obj = read_json(data_card_path)
                if _contains_forbidden_keys(card_obj) is not None:
                    raise ProtocolError("data-card.json 包含禁止导出的保留集标签字段")
                file_hashes["intake/data-card.json"] = copy_member("intake/data-card.json", data_card_path)
                data_card_sha = digest(card_obj)

            adapter_reg_path = intake_dir / "adapter-registry.json"
            if adapter_reg_path.is_file():
                file_hashes["intake/adapter-registry.json"] = copy_member(
                    "intake/adapter-registry.json", adapter_reg_path
                )

            ms_manifest_sha = None
            ms_manifest_path = intake_dir / "multisource-manifest.json"
            if ms_manifest_path.exists() or ms_manifest_path.is_symlink():
                _check_plain(ms_manifest_path)
                from .multisource import verify_multisource_bundle
                verify_multisource_bundle(project)
                ms_manifest = read_json(ms_manifest_path)
                forbidden = _contains_forbidden_keys(ms_manifest)
                if forbidden is not None:
                    raise ProtocolError(f"multisource-manifest.json 包含禁止导出的敏感字段: {forbidden}")
                file_hashes["intake/multisource-manifest.json"] = copy_member(
                    "intake/multisource-manifest.json", ms_manifest_path
                )
                ms_manifest_sha = digest(ms_manifest)

            commitments = _extract_intake_commitments(project, dataset_events)
            file_hashes["intake/intake-commitments.json"] = add_json_member(
                "intake/intake-commitments.json", commitments
            )

            # 4. CodeRevisions referenced by runs (and their immutable parents)
            pending_revs = [
                r["revision_id"]
                for r in runs
                if isinstance(r.get("revision_id"), str) and r["revision_id"]
            ]
            diagnostic_sidecar: list[dict[str, Any]] = []
            lineage_sidecar: list[dict[str, Any]] = []
            failure_mode_ledger: list[dict[str, Any]] = []
            if bundle_version == "v2":
                diagnostic_sidecar = store.list_diagnostic_sidecars(study_id)
                lineage_sidecar = store.list_lineage_edges(study_id)
                failure_mode_ledger = store.list_failure_modes(study_id)
                for edge in lineage_sidecar:
                    src_id = edge.get("source_id")
                    tgt_id = edge.get("target_id")
                    if (
                        isinstance(src_id, str)
                        and src_id.startswith("REV-")
                        and (edge.get("source_kind") == "code_revision" or len(src_id) == 28)
                    ):
                        pending_revs.append(src_id)
                    if (
                        isinstance(tgt_id, str)
                        and tgt_id.startswith("REV-")
                        and (edge.get("target_kind") == "code_revision" or len(tgt_id) == 28)
                    ):
                        pending_revs.append(tgt_id)
                for fm in failure_mode_ledger:
                    rev_id = fm.get("revision_id")
                    if isinstance(rev_id, str) and rev_id.startswith("REV-"):
                        pending_revs.append(rev_id)

            seen_revs: set[str] = set()
            revision_manifests: dict[str, dict[str, Any]] = {}
            while pending_revs:
                rev_id = pending_revs.pop(0)
                if rev_id in seen_revs:
                    continue
                seen_revs.add(rev_id)
                rev_root = _locate_revision_root(run_path, project, rev_id)
                rev_store = RevisionStore(rev_root)
                rev_manifest = rev_store.verify(rev_id)
                revision_manifests[rev_id] = rev_manifest
                rev_dir = rev_root / rev_id
                file_hashes[f"revisions/{rev_id}/revision.json"] = copy_member(
                    f"revisions/{rev_id}/revision.json", rev_dir / "revision.json"
                )
                for code_rel in sorted(rev_manifest.get("files", {})):
                    norm_rel = _validate_member_name(code_rel)
                    file_hashes[f"revisions/{rev_id}/code/{norm_rel}"] = copy_member(
                        f"revisions/{rev_id}/code/{norm_rel}", rev_dir / "code" / norm_rel
                    )
                parent_id = (rev_manifest.get("identity") or {}).get("parent_revision_id")
                if isinstance(parent_id, str) and parent_id and parent_id not in seen_revs:
                    pending_revs.append(parent_id)

            # 5. Evaluation artifacts mapped via artifact_map
            artifact_map: dict[str, dict[str, Any]] = {}
            for obs in sorted(observations, key=lambda o: o["entity_id"]):
                obs_id = obs["entity_id"]
                art_id = obs.get("artifact_id")
                if art_id:
                    art_path = Path(art_id)
                    if not art_path.is_file() or file_hash(art_path) != obs.get("artifact_sha256"):
                        raise ProtocolError(f"Observation {obs_id} 评估制品缺失或摘要不一致")
                    art_obj = read_json(art_path)
                    forbidden = _contains_forbidden_keys(art_obj)
                    if forbidden is not None:
                        raise ProtocolError(f"Observation {obs_id} 评估制品包含禁止导出字段: {forbidden}")
                    art_rel = f"evaluations/{obs_id}.json"
                    file_hashes[art_rel] = copy_member(art_rel, art_path)
                    entry: dict[str, Any] = {
                        "artifact_path": art_rel,
                        "artifact_sha256": obs["artifact_sha256"],
                        "selector": obs["selector"],
                        "value": obs["value"],
                    }
                    req_path = art_path.parent / "request.json"
                    if req_path.is_file():
                        req_obj = read_json(req_path)
                        forbidden = _contains_forbidden_keys(req_obj)
                        if forbidden is not None:
                            raise ProtocolError(f"Observation {obs_id} 评估请求包含禁止导出字段: {forbidden}")
                        req_rel = f"evaluations/{obs_id}.request.json"
                        file_hashes[req_rel] = copy_member(req_rel, req_path)
                        entry["request_path"] = req_rel
                    artifact_map[obs_id] = entry

            # 5b. Comparison artifacts (response / packet) mapped via comparisons/index.json
            comparisons_index: dict[str, dict[str, Any]] = {}
            for j in sorted(judgments, key=lambda item: item["entity_id"]):
                j_id = j["entity_id"]
                comp = j.get("comparison_artifact")
                if not isinstance(comp, dict):
                    continue
                comp_entry: dict[str, Any] = {}
                resp_raw = comp.get("response")
                if isinstance(resp_raw, str) and resp_raw:
                    resp_path = Path(resp_raw)
                    _check_plain(resp_path)
                    if resp_path.is_file():
                        resp_obj = read_json(resp_path)
                        forbidden = _contains_forbidden_keys(resp_obj)
                        if forbidden is not None:
                            raise ProtocolError(f"比较制品包含禁止导出字段: {forbidden}")
                        resp_rel = f"comparisons/{j_id}.response.json"
                        resp_sha = copy_member(resp_rel, resp_path)
                        if comp.get("response_sha256") and resp_sha != comp.get("response_sha256"):
                            raise ProtocolError(f"Judgment {j_id} 比较 response SHA-256 不一致")
                        file_hashes[resp_rel] = resp_sha
                        comp_entry["response_path"] = resp_rel
                        comp_entry["response_sha256"] = resp_sha
                pkt_raw = comp.get("packet")
                if isinstance(pkt_raw, str) and pkt_raw:
                    pkt_path = Path(pkt_raw)
                    _check_plain(pkt_path)
                    if pkt_path.is_file():
                        pkt_obj = read_json(pkt_path)
                        forbidden = _contains_forbidden_keys(pkt_obj)
                        if forbidden is not None:
                            raise ProtocolError(f"比较请求包包含禁止导出字段: {forbidden}")
                        pkt_rel = f"comparisons/{j_id}.packet.json"
                        pkt_sha = copy_member(pkt_rel, pkt_path)
                        if comp.get("packet_sha256") and pkt_sha != comp.get("packet_sha256"):
                            raise ProtocolError(f"Judgment {j_id} 比较 packet SHA-256 不一致")
                        file_hashes[pkt_rel] = pkt_sha
                        comp_entry["packet_path"] = pkt_rel
                        comp_entry["packet_sha256"] = pkt_sha
                if comp_entry:
                    comp_entry.setdefault("packet_path", None)
                    comp_entry.setdefault("packet_sha256", None)
                    comparisons_index[j_id] = comp_entry
            if comparisons_index:
                file_hashes["comparisons/index.json"] = add_json_member(
                    "comparisons/index.json", comparisons_index
                )

            # 5c. External confirmation contracts/bundles/results for signed claims
            signed_scopes = {"signed_external_positive_effect", "signed_external_scope_boundary"}
            obs_by_id = {obs["entity_id"]: obs for obs in observations}
            for c in sorted(claims, key=lambda item: item["entity_id"]):
                if c.get("scope") not in signed_scopes:
                    continue
                claim_id = c["entity_id"]
                refs = c.get("observation_refs") or []
                obs0 = obs_by_id.get(refs[0]) if refs else None
                obs0_parent = (
                    Path(obs0["artifact_id"]).parent
                    if (obs0 and isinstance(obs0.get("artifact_id"), str) and obs0["artifact_id"])
                    else None
                )
                candidate_dirs = [
                    project / ".popper" / "external-confirmation",
                    project / ".popper" / "external-confirmation" / "bundle",
                    run_path / "external-confirmation",
                    run_path / "external-confirmation" / "bundle",
                ]
                if obs0_parent is not None:
                    candidate_dirs.extend([obs0_parent, obs0_parent / "bundle"])
                for fname in ("contract.json", "bundle.json", "result.json"):
                    for cand_dir in candidate_dirs:
                        cand_file = cand_dir / fname
                        if cand_file.exists() or cand_file.is_symlink():
                            _check_plain(cand_file)
                            if cand_file.is_file():
                                obj = read_json(cand_file)
                                forbidden = _contains_forbidden_keys(obj)
                                if forbidden is not None:
                                    raise ProtocolError(f"外部确认文件包含禁止导出字段: {forbidden}")
                                rel = f"external-confirmation/{claim_id}/{fname}"
                                file_hashes[rel] = copy_member(rel, cand_file)
                                break

            # 6. Compiled claims & optional manuscript gate
            repeat_vals = research_manifest.get("repeat_values", research_manifest.get("seeds", []))
            split_path = run_path / "split-confirmation.json"
            split_confirmation = read_json(split_path) if split_path.is_file() else None
            projected_claims = [
                project_claim(
                    c,
                    judgments,
                    observations=observations,
                    repeat_values=repeat_vals,
                    split_confirmation=split_confirmation,
                )
                for c in sorted(claims, key=lambda item: item["entity_id"])
            ]
            compiled_claims_doc = {
                "schema_version": "1.0",
                "study_id": study_id,
                "repeat_values": repeat_vals,
                "split_confirmation": split_confirmation,
                "claims": projected_claims,
            }
            _assert_safe_json_content(
                compiled_claims_doc, "claims/compiled-claims.json", check_paths=True
            )
            file_hashes["claims/compiled-claims.json"] = add_json_member(
                "claims/compiled-claims.json", compiled_claims_doc
            )

            if manuscript_json is not None:
                if isinstance(manuscript_json, (str, Path)):
                    ms_path = Path(manuscript_json)
                    _check_plain(ms_path)
                    if not ms_path.is_file():
                        raise ProtocolError(f"稿件 JSON 不存在: {ms_path}")
                    ms_data = read_json(ms_path)
                elif isinstance(manuscript_json, dict):
                    ms_data = manuscript_json
                else:
                    raise ProtocolError("manuscript_json 必须是文件路径或 JSON 对象")
                from . import manuscript_gate as _mg

                if hasattr(_mg, "load_known_manuscript_context"):
                    ctx = _mg.load_known_manuscript_context(project, run_dirs=(run_path,))
                    known_ids = tuple(
                        dict.fromkeys([
                            *[o["entity_id"] for o in observations],
                            *ctx["known_ids"],
                        ])
                    )
                    gate = _mg.validate_manuscript_writing(
                        manuscript_body_text(ms_data),
                        known_ids=known_ids,
                        authoritative_values=ctx.get("authoritative_values"),
                        liveness_by_id=ctx.get("liveness_by_id"),
                    )
                else:
                    known_ids = tuple(
                        dict.fromkeys([
                            *[o["entity_id"] for o in observations],
                            *load_known_manuscript_ids(project, run_dirs=(run_path,)),
                        ])
                    )
                    gate = validate_manuscript_writing(
                        manuscript_body_text(ms_data), known_ids=known_ids
                    )
                manuscript_gate_doc = {
                    "schema_version": "1.0",
                    "manuscript_sha256": digest(ms_data),
                    **gate,
                }
                _assert_safe_json_content(
                    manuscript_gate_doc, "claims/manuscript-gate.json", check_paths=True
                )
                file_hashes["claims/manuscript-gate.json"] = add_json_member(
                    "claims/manuscript-gate.json",
                    manuscript_gate_doc,
                )

            multiplicity_audit = _extract_multiplicity_audit_from_records(runtime_records, decisions)
            if multiplicity_audit is not None:
                _assert_safe_json_content(
                    multiplicity_audit, "claims/multiplicity-audit.json", check_paths=True
                )
                file_hashes["claims/multiplicity-audit.json"] = add_json_member(
                    "claims/multiplicity-audit.json",
                    multiplicity_audit,
                )

            sidecar_summary: dict[str, int] | None = None
            if bundle_version == "v2":
                bundled_diags = [
                    d
                    for d in load_diagnostics(run_path)
                    if d.get("study_id") in (None, study_id)
                ]
                for diag in bundled_diags:
                    diag_rel = f"diagnostics/{diag['diag_id']}.json"
                    _assert_safe_json_content(diag, diag_rel, check_paths=True)
                    file_hashes[diag_rel] = copy_member(
                        diag_rel, run_path / "diagnostics" / f"{diag['diag_id']}.json"
                    )

                evolution_sidecar_doc = {
                    "schema_version": "1.0",
                    "study_id": study_id,
                    "diagnostic_sidecar": diagnostic_sidecar,
                    "lineage_sidecar": lineage_sidecar,
                    "failure_mode_ledger": failure_mode_ledger,
                }
                _assert_safe_json_content(
                    evolution_sidecar_doc,
                    "sidecars/evolution-sidecar.json",
                    check_paths=True,
                )
                file_hashes["sidecars/evolution-sidecar.json"] = add_json_member(
                    "sidecars/evolution-sidecar.json", evolution_sidecar_doc
                )

                from . import evidence_binding as _eb

                compile_from_bundle = getattr(_eb, "compile_live_evidence_from_bundle", None)
                if compile_from_bundle is None:
                    raise ProtocolError(
                        "缺少 compile_live_evidence_from_bundle 接口，无法编译 v2 Proof Bundle"
                    )
                live_state = compile_from_bundle(
                    sqlite_dest_path,
                    research_manifest,
                    bundled_diags,
                    dict(sorted(revision_manifests.items())),
                )
                live_state = _scrub_host_abs_paths(live_state)
                _assert_safe_json_content(
                    live_state, "claims/live-compiler-state.json", check_paths=True
                )
                file_hashes["claims/live-compiler-state.json"] = add_json_member(
                    "claims/live-compiler-state.json", live_state
                )

                diag_ids_union = {
                    d["diag_id"] for d in bundled_diags if isinstance(d.get("diag_id"), str)
                } | {
                    s["diag_id"] for s in diagnostic_sidecar if isinstance(s.get("diag_id"), str)
                }
                sidecar_summary = {
                    "diagnostic_count": len(diag_ids_union),
                    "lineage_edge_count": len(lineage_sidecar),
                    "failure_mode_count": len(failure_mode_ledger),
                }

            # 7. Root manifest & optional signature
            study_outcome = _compute_study_outcome(study["status"], runs, claims)
            planner_audit = _compute_planner_audit(runtime_records)
            claims_summary = [
                {
                    "claim_id": c["claim_id"],
                    "status": c["status"],
                    "scientific_status": c["scientific_status"],
                    "sentence_sha256": c["sentence_sha256"],
                }
                for c in projected_claims
            ]
            input_identity = research_manifest.get("input_identity", {})
            data_provenance = {
                "has_intake": commitments["has_intake"],
                "input_hashes": input_identity.get("input_hashes", {}),
                "evaluator_id": research_manifest.get("scorer_id"),
                "evaluator_hash": research_manifest.get("scorer_hash"),
                "scoring_code_sha256": research_manifest.get("scoring_code_sha256"),
                "data_card_sha256": data_card_sha,
                "holdout_seal_sha256": (commitments.get("holdout_sealed") or {}).get("seal_sha256"),
            }
            if ms_manifest_sha is not None:
                data_provenance["multisource_manifest_sha256"] = ms_manifest_sha
            signed = signing_private_key_pem is not None
            schema_version_out = (
                BUNDLE_SCHEMA_VERSION_V2 if bundle_version == "v2" else BUNDLE_SCHEMA_VERSION
            )
            verification_level_out = (
                VERIFICATION_LEVEL_V2 if bundle_version == "v2" else VERIFICATION_LEVEL
            )
            manifest_body = {
                "schema_version": schema_version_out,
                "verification_level": verification_level_out,
                "study_id": study_id,
                "family_id": research_manifest["family_id"],
                "study_status": study["status"],
                "study_outcome": study_outcome,
                "holdout_labels_excluded": True,
                "signed": signed,
                "data_provenance": data_provenance,
                "artifact_map": artifact_map,
                "planner_audit": planner_audit,
                "claims_summary": claims_summary,
                "files": file_hashes,
            }
            if bundle_version == "v2":
                manifest_body["sidecar_summary"] = sidecar_summary
            bundle_sha256 = digest(manifest_body)
            proof_manifest = {**manifest_body, "bundle_sha256": bundle_sha256}
            add_json_member("proof-bundle.json", proof_manifest)

            if signed:
                sig_doc = _sign_bundle_sha256(bundle_sha256, signing_private_key_pem)
                add_json_member("signature.json", sig_doc)

            if format == "zip":
                staged_zip = staged_root / "proof-bundle.zip"
                with zipfile.ZipFile(staged_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                    for rel_name in sorted(members):
                        info = zipfile.ZipInfo(rel_name, date_time=_FIXED_ZIP_DT)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.external_attr = 0o644 << 16
                        zf.writestr(info, members[rel_name])
                if target.exists() and target.is_dir():
                    raise ProtocolError("Proof Bundle ZIP 输出路径不能是目录")
                os.replace(staged_zip, target)
            else:
                if target.exists():
                    raise ProtocolError("Proof Bundle 输出目录已存在，不能覆盖")
                bundle_root.rename(target)

            compile_result: dict[str, Any] = {
                "status": "compiled",
                "format": format,
                "output_path": str(target),
                "study_id": study_id,
                "study_status": study["status"],
                "study_outcome": study_outcome,
                "bundle_sha256": bundle_sha256,
                "signed": signed,
                "claim_count": len(claims_summary),
                "verification_level": verification_level_out,
                "bundle_version": bundle_version,
                "file_count": len(file_hashes),
            }
            if sidecar_summary is not None:
                compile_result["sidecar_summary"] = sidecar_summary
            return compile_result
    finally:
        store.close()


def _load_bundle_entries(
    bundle_path: Path,
    extract_dir: Path,
) -> tuple[dict[str, bytes], Path]:
    """Read & bound-check ZIP or directory bundle into memory and safe directory."""
    _check_plain_ancestors(bundle_path)
    entries: dict[str, bytes] = {}
    seen_folded: set[str] = set()
    total_bytes = 0

    if bundle_path.is_dir():
        pending = [bundle_path]
        while pending:
            directory = pending.pop()
            for item in sorted(directory.iterdir()):
                _check_plain(item)
                rel = item.relative_to(bundle_path).as_posix()
                if item.is_dir():
                    _validate_member_name(rel)
                    pending.append(item)
                    continue
                if not item.is_file():
                    raise ProtocolError(f"Proof Bundle 只允许普通文件和目录: {rel}")
                norm = _validate_member_name(rel)
                folded = norm.casefold()
                if folded in seen_folded:
                    raise ProtocolError(f"Proof Bundle 存在大小写重复文件: {norm}")
                if len(entries) + 1 > MAX_BUNDLE_MEMBERS:
                    raise ProtocolError(f"Proof Bundle 成员数超过上限 {MAX_BUNDLE_MEMBERS}")
                data = item.read_bytes()
                total_bytes += len(data)
                if total_bytes > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                    raise ProtocolError("Proof Bundle 总大小超过 128 MiB 上限")
                seen_folded.add(folded)
                entries[norm] = data
        return entries, bundle_path

    if not bundle_path.is_file():
        raise ProtocolError(f"Proof Bundle 不存在: {bundle_path}")

    with zipfile.ZipFile(bundle_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_BUNDLE_MEMBERS:
            raise ProtocolError(f"Proof Bundle 成员数超过上限 {MAX_BUNDLE_MEMBERS}")
        for info in infos:
            raw_name = info.filename
            if info.is_dir():
                _validate_member_name(raw_name.rstrip("/"))
                continue
            mode = (info.external_attr >> 16) & _S_IFMT
            if mode == _S_IFLNK:
                raise ProtocolError(f"Proof Bundle 禁止包含符号链接条目: {raw_name}")
            norm = _validate_member_name(raw_name)
            folded = norm.casefold()
            if folded in seen_folded:
                raise ProtocolError(f"Proof Bundle 存在大小写重复条目: {norm}")
            if len(entries) + 1 > MAX_BUNDLE_MEMBERS:
                raise ProtocolError(f"Proof Bundle 成员数超过上限 {MAX_BUNDLE_MEMBERS}")
            if info.file_size > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                raise ProtocolError(f"Proof Bundle 条目体积超过上限: {norm}")
            remaining = MAX_BUNDLE_UNCOMPRESSED_BYTES - total_bytes
            with zf.open(info, "r") as stream:
                chunk = stream.read(remaining + 1)
            if len(chunk) > remaining:
                raise ProtocolError("Proof Bundle 解压总大小超过 128 MiB 上限")
            total_bytes += len(chunk)
            seen_folded.add(folded)
            entries[norm] = chunk
            dest = extract_dir / norm
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(chunk)
    return entries, extract_dir


def _verify_sqlite_portable(
    sqlite_path: Path,
    study_id: str,
    entries: dict[str, bytes],
    artifact_map: dict[str, Any],
    research_manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Verify hash chain, snapshot replay, and versions strictly offline."""
    adapter = SQLiteStorageAdapter(sqlite_path)
    conn = adapter.connect_readonly()
    try:
        rows = list(conn.execute("SELECT * FROM events ORDER BY seq"))
        integrity = verify_hash_chain(
            rows,
            lambda row: {
                "kind": row[1],
                "entity_id": row[2],
                "event_type": row[3],
                "payload": json.loads(row[4]),
                "writer": row[5],
            },
            lambda row: row[6],
            lambda row: row[7],
            label="research 事件链",
            previous_key="previous",
            seq_for=lambda row: row[0],
        )
        if not integrity["ok"]:
            raise ProtocolError(integrity["reason"])

        expected_head = [rows[-1][0], rows[-1][7]] if rows else [0, GENESIS_HASH]
        meta_row = conn.execute("SELECT value FROM store_meta WHERE key = 'chain_head'").fetchone()
        if rows:
            if meta_row is None or json.loads(meta_row[0]) != expected_head:
                raise ProtocolError("research.sqlite chain_head 与事件链不一致")
        elif meta_row is not None and json.loads(meta_row[0]) != expected_head:
            raise ProtocolError("research.sqlite chain_head 与空事件链不一致")

        expected_snapshots: dict[tuple[str, str], dict[str, Any]] = {}
        expected_versions: dict[str, int] = {}
        expected_receipts: dict[str, dict[str, Any]] = {}
        dataset_events: list[dict[str, Any]] = []

        def study_for(key: tuple[str, str]) -> str | None:
            snap = expected_snapshots.get(key)
            return snap["payload"].get("study_id") if snap else None

        signed_scopes = {"signed_external_positive_effect", "signed_external_scope_boundary"}
        from .intake import EVENT_PAYLOAD_KEYS

        for row in rows:
            seq, kind, entity_id, event_type, payload_raw, writer, _prev, _ev_hash = row
            authority = AUTHORITY.get(kind)
            if writer != authority and RETIRED_WRITERS.get((kind, writer)) != authority:
                raise ProtocolError(
                    f"事件写入方与权威不一致 @seq={seq}: {kind} 只能由 {authority} 写入（记录为 {writer}）"
                )
            decoded = json.loads(payload_raw)

            if kind == "claim" and event_type == "created" and decoded.get("scope") in signed_scopes:
                refs = decoded.get("observation_refs") or []
                if not isinstance(refs, list) or len(refs) < 2 or ("claim", entity_id) in expected_snapshots:
                    raise ProtocolError(f"签名 Claim 引用或唯一性不合法 @seq={seq}")
                if any(("observation", ref) not in expected_snapshots for ref in refs):
                    raise ProtocolError(f"签名 Claim 观察引用缺失 @seq={seq}")
                observations = [expected_snapshots[("observation", ref)]["payload"] for ref in refs]
                if any(obs.get("study_id") != decoded.get("study_id") for obs in observations):
                    raise ProtocolError(f"签名 Claim 观察 study_id 不一致 @seq={seq}")
                designs = [expected_snapshots.get(("design", obs.get("design_id"))) for obs in observations]
                runs = [expected_snapshots.get(("run", obs.get("run_id"))) for obs in observations]
                if any(d is None for d in designs) or any(r is None for r in runs):
                    raise ProtocolError(f"签名 Claim 缺少冻结设计或 Run @seq={seq}")
                for obs, d_snap, r_snap in zip(observations, designs, runs):
                    if (
                        r_snap["status"] != "succeeded"
                        or r_snap["payload"].get("study_id") != decoded.get("study_id")
                        or r_snap["payload"].get("design_id") != obs.get("design_id")
                        or d_snap["status"] != "frozen"
                        or d_snap["payload"].get("study_id") != decoded.get("study_id")
                    ):
                        raise ProtocolError(f"签名 Claim Run/Design 状态或归属不一致 @seq={seq}")
                obs0_id = refs[0]
                if obs0_id not in artifact_map:
                    raise ProtocolError(f"签名 Claim 缺少打包回执制品: {obs0_id}")
                receipt = json.loads(entries[artifact_map[obs0_id]["artifact_path"]].decode("utf-8"))
                if digest(receipt) != decoded.get("receipt_sha256"):
                    raise ProtocolError(f"签名 Claim 回执摘要不一致 @seq={seq}")
                base_design = designs[0]["payload"]
                cand_design = designs[1]["payload"]
                direction = decoded.get("metric_direction") or cand_design.get("metric_direction")
                threshold = decoded.get("min_meaningful_effect")
                if threshold is None:
                    threshold = cand_design.get("min_meaningful_effect")
                if (
                    cand_design.get("design_id") != decoded.get("design_id")
                    or cand_design.get("hypothesis_id") != decoded.get("hypothesis_id")
                    or cand_design.get("hypothesis_version") != decoded.get("hypothesis_version")
                    or cand_design.get("metric") != decoded.get("metric")
                    or cand_design.get("metric_direction") != direction
                    or cand_design.get("min_meaningful_effect") != threshold
                    or base_design.get("design_id") == cand_design.get("design_id")
                ):
                    raise ProtocolError(f"签名 Claim 与冻结设计不一致 @seq={seq}")
                baseline_obs, candidate_obs = observations[:2]
                if baseline_obs.get("scope") != "confirmation" or candidate_obs.get("scope") != "confirmation":
                    raise ProtocolError(f"签名 Claim 主观察范围必须是 confirmation @seq={seq}")
                effect = (
                    baseline_obs["value"] - candidate_obs["value"]
                    if direction == "min"
                    else candidate_obs["value"] - baseline_obs["value"]
                )
                if not math.isclose(float(decoded.get("oriented_delta")), float(effect), rel_tol=1e-12, abs_tol=1e-12):
                    raise ProtocolError(f"签名 Claim oriented_delta 重算不一致 @seq={seq}")
                receipt_payload = receipt.get("payload", receipt) if isinstance(receipt, dict) else {}
                if isinstance(receipt_payload, dict):
                    if receipt_payload.get("status") not in (None, "succeeded"):
                        raise ProtocolError(f"签名 Claim 回执状态不是 succeeded @seq={seq}")
                    if "effect" in receipt_payload and not math.isclose(
                        float(effect), float(receipt_payload["effect"]), rel_tol=1e-12, abs_tol=1e-12
                    ):
                        raise ProtocolError(f"签名 Claim 与回执 effect 不一致 @seq={seq}")
                if decoded.get("scope") == "signed_external_scope_boundary":
                    if len(observations) < 4 or len(observations) % 2 != 0:
                        raise ProtocolError(f"边界签名 Claim 缺少切片观察 @seq={seq}")
                    slice_effects = []
                    for idx in range(2, len(observations), 2):
                        b_s, c_s = observations[idx], observations[idx + 1]
                        if (
                            not str(b_s.get("scope", "")).startswith("confirmation:slice:")
                            or b_s.get("scope") != c_s.get("scope")
                        ):
                            raise ProtocolError(f"边界签名 Claim 切片范围不合法 @seq={seq}")
                        raw_s = c_s["value"] - b_s["value"]
                        slice_effects.append(-raw_s if direction == "min" else raw_s)
                    passed = (
                        abs(effect) < threshold
                        and max(slice_effects) >= threshold
                        and min(slice_effects) < threshold
                    )
                    expected_status = (
                        "boundary_supported_in_scope" if passed else "boundary_not_supported_in_scope"
                    )
                else:
                    if len(observations) != 2:
                        raise ProtocolError(f"整体签名 Claim 只能引用两项确认观察 @seq={seq}")
                    passed = effect >= threshold
                    expected_status = "supported_in_scope" if passed else "not_supported_in_scope"
                if decoded.get("status") != expected_status:
                    raise ProtocolError(f"签名 Claim status 重算不一致 @seq={seq}")
                expected_id = content_id(EntityKind.CLAIM, {
                    "study_id": decoded["study_id"],
                    "decision_id": decoded["decision_id"],
                    "observation_refs": refs,
                })
                if entity_id != expected_id or decoded.get("claim_id") != entity_id:
                    raise ProtocolError(f"签名 Claim ID 不一致 @seq={seq}")
                ext_prefix = f"external-confirmation/{entity_id}/"
                if any(name.startswith(ext_prefix) for name in entries):
                    ext_contract_rel = ext_prefix + "contract.json"
                    ext_bundle_rel = ext_prefix + "bundle.json"
                    ext_result_rel = ext_prefix + "result.json"
                    enrollment = (research_manifest or {}).get("external_confirmation") or {}
                    pinned_pk = enrollment.get("pinned_public_key")
                    if not isinstance(pinned_pk, str) or not pinned_pk:
                        raise ProtocolError(f"签名 Claim 缺少 pinned_public_key @seq={seq}")
                    from .confirmation_contracts import validate_contract, validate_result
                    contract_env = (
                        json.loads(entries[ext_contract_rel].decode("utf-8"))
                        if ext_contract_rel in entries
                        else enrollment.get("contract")
                    )
                    if contract_env is None:
                        raise ProtocolError(f"签名 Claim 缺少 contract 无法验签 @seq={seq}")
                    if ext_contract_rel in entries:
                        validate_contract(contract_env, pinned_pk)
                    if ext_bundle_rel in entries:
                        submission_doc = json.loads(entries[ext_bundle_rel].decode("utf-8"))
                        result_env = (
                            json.loads(entries[ext_result_rel].decode("utf-8"))
                            if ext_result_rel in entries
                            else receipt
                        )
                        if ext_result_rel in entries and result_env != receipt:
                            raise ProtocolError(f"签名 Claim 打包 result.json 与回执不一致 @seq={seq}")
                        validate_result(result_env, contract_env, submission_doc, pinned_pk)
                    elif ext_result_rel in entries:
                        result_env = json.loads(entries[ext_result_rel].decode("utf-8"))
                        if result_env != receipt:
                            raise ProtocolError(f"签名 Claim 打包 result.json 与回执不一致 @seq={seq}")
            elif kind == "claim" and event_type == "created" and decoded.get("scope") not in signed_scopes:
                expected_fields = {
                    "claim_id", "study_id", "decision_id", "hypothesis_id",
                    "hypothesis_version", "design_id", "observation_refs",
                    "metric", "metric_direction", "oriented_delta",
                    "min_meaningful_effect", "scope", "limitations", "status",
                }
                if "prediction_result" in decoded:
                    expected_fields.add("prediction_result")
                if not isinstance(decoded, dict) or set(decoded) != expected_fields or ("claim", entity_id) in expected_snapshots:
                    raise ProtocolError(f"Claim 创建载荷或唯一性不合法 @seq={seq}")
                refs = decoded["observation_refs"]
                if not isinstance(refs, list) or len(refs) != 2 or refs[0] == refs[1]:
                    raise ProtocolError(f"Claim 观察引用不合法 @seq={seq}")
                decision_snap = expected_snapshots[("decision", decoded["decision_id"])]
                observations = [expected_snapshots[("observation", ref)]["payload"] for ref in refs]
                designs = [expected_snapshots[("design", obs["design_id"])] for obs in observations]
                runs = [expected_snapshots[("run", obs["run_id"])] for obs in observations]
                baseline_design = designs[0]["payload"]
                candidate_design = designs[1]["payload"]
                decision = decision_snap["payload"]
                direction = candidate_design["metric_direction"]
                delta = (
                    observations[0]["value"] - observations[1]["value"]
                    if direction == "min"
                    else observations[1]["value"] - observations[0]["value"]
                )
                expected_status = (
                    "supported_in_scope"
                    if delta >= candidate_design["min_meaningful_effect"]
                    else "not_supported_in_scope"
                )
                expected_id = content_id(EntityKind.CLAIM, {
                    "study_id": decoded["study_id"],
                    "decision_id": decoded["decision_id"],
                    "observation_refs": refs,
                })
                dev_obs_count = sum(
                    1
                    for (snap_kind, _), snap in expected_snapshots.items()
                    if snap_kind == "observation"
                    and snap["payload"].get("design_id") == candidate_design["design_id"]
                    and snap["payload"].get("scope") == "dev"
                )
                if (
                    entity_id != expected_id
                    or decoded["claim_id"] != entity_id
                    or decoded["status"] != expected_status
                    or decoded["oriented_delta"] != delta
                    or decoded["min_meaningful_effect"] != candidate_design["min_meaningful_effect"]
                    or decoded["metric_direction"] != direction
                    or decoded["metric"] != candidate_design["metric"]
                    or decoded["design_id"] != candidate_design["design_id"]
                    or decoded["hypothesis_id"] != candidate_design["hypothesis_id"]
                    or decoded["hypothesis_version"] != candidate_design["hypothesis_version"]
                    or decoded["scope"] != "registered_independent_confirmation"
                    or decoded["limitations"] != _claim_limitations(dev_obs_count)
                    or any(
                        run["status"] != "succeeded"
                        or run["payload"]["design_id"] != obs["design_id"]
                        or run["payload"]["study_id"] != decoded["study_id"]
                        or run["payload"].get("external_source") is not None
                        for run, obs in zip(runs, observations)
                    )
                    or any(
                        design["status"] != "frozen"
                        or design["payload"]["study_id"] != decoded["study_id"]
                        for design in designs
                    )
                    or baseline_design["design_id"] == candidate_design["design_id"]
                    or baseline_design["interventions"] != [baseline_design["control"]]
                    or candidate_design["interventions"] == [candidate_design["control"]]
                    or baseline_design["control"] != candidate_design["control"]
                    or baseline_design["metric"] != candidate_design["metric"]
                    or baseline_design["metric_direction"] != direction
                    or baseline_design["scorer_id"] != candidate_design["scorer_id"]
                    or baseline_design["min_meaningful_effect"] != candidate_design["min_meaningful_effect"]
                    or any(
                        obs["scorer_id"] != candidate_design["scorer_id"]
                        or obs["unit"] != candidate_design["metric"]
                        for obs in observations
                    )
                    or any(
                        obs["study_id"] != decoded["study_id"] or obs["scope"] != "confirmation"
                        for obs in observations
                    )
                    or decision["study_id"] != decoded["study_id"]
                    or decision["actor"] != "confirmation_controller"
                    or decision["action"] != "stop"
                    or decision["observation_refs"] != refs
                ):
                    raise ProtocolError(f"Claim 与确认依据不一致 @seq={seq}")
                from .prediction import evaluate_prediction, validate_design_prediction
                prediction = validate_design_prediction(candidate_design)
                if prediction is not None and decoded.get("prediction_result") != evaluate_prediction(
                    prediction, delta, repeat_unit=candidate_design["analysis_unit"]
                ):
                    raise ProtocolError(f"Claim 预测契约结果不一致 @seq={seq}")
                if prediction is None and "prediction_result" in decoded:
                    raise ProtocolError(f"历史 Claim 不能升级预测验证等级 @seq={seq}")

            if kind == "audit_event" and event_type == "envelope_approved":
                required = {
                    "actor", "code_files", "envelope_sha256", "max_dev_runs",
                    "max_model_tokens", "max_wall_clock_minutes", "state_version", "study_id",
                }
                if "contract_sha256" in decoded:
                    required.add("contract_sha256")
                if set(decoded) != required or decoded["envelope_sha256"] != entity_id or decoded["actor"] != "envelope":
                    raise ProtocolError(f"自治包络批准事件不合法 @seq={seq}")
                continue

            if kind == "audit_event":
                if event_type != "command_applied":
                    raise ProtocolError(f"未知审计事件 {event_type} @seq={seq}")
                required = {"idempotency_key", "study_id", "actor", "trace_id", "command_hash", "result", "created"}
                if set(decoded) != required or decoded["idempotency_key"] != entity_id:
                    raise ProtocolError(f"命令审计事件字段不合法 @seq={seq}")
                if entity_id in expected_receipts:
                    raise ProtocolError(f"重复命令审计事件: {entity_id} @seq={seq}")
                expected_receipts[entity_id] = {
                    "study_id": decoded["study_id"],
                    "actor": decoded["actor"],
                    "trace_id": decoded["trace_id"],
                    "command_hash": decoded["command_hash"],
                    "result": decoded["result"],
                    "created": decoded["created"],
                }
                continue

            if kind == "dataset":
                expected_keys = EVENT_PAYLOAD_KEYS.get(event_type)
                if expected_keys is None or set(decoded) != expected_keys:
                    raise ProtocolError(f"未知接入事件类型 {event_type} @seq={seq}")
                dataset_events.append({
                    "seq": seq,
                    "entity_id": entity_id,
                    "event_type": event_type,
                    "payload": decoded,
                })
                continue

            key = (kind, entity_id)
            current = expected_snapshots.get(key)
            if kind == "decision" and decoded.get("judgment_refs"):
                for ref in decoded["judgment_refs"]:
                    judgment_snap = expected_snapshots.get(("judgment", ref))
                    if (
                        judgment_snap is None
                        or judgment_snap["payload"]["study_id"] != decoded["study_id"]
                        or not set(judgment_snap["payload"]["observation_refs"]).issubset(decoded["observation_refs"])
                    ):
                        raise ProtocolError("决策判断引用无法重放")
            if kind == "judgment":
                h_snap = expected_snapshots.get(("hypothesis", decoded.get("hypothesis_id")))
                if h_snap is None or current is not None:
                    raise ProtocolError("Judgment 引用假设缺失或重复")
                if any(("observation", r) not in expected_snapshots for r in decoded.get("observation_refs", [])):
                    raise ProtocolError("Judgment 引用 Observation 缺失")
                j_body = {k: v for k, v in decoded.items() if k != "judgment_id"}
                if decoded.get("judgment_id") != "J-" + digest(j_body)[:24] or entity_id != decoded.get("judgment_id"):
                    raise ProtocolError(f"Judgment 身份摘要不一致 @seq={seq}")
                if decoded.get("comparison_artifact") is None:
                    h_payload = h_snap["payload"]
                    designs = [
                        s["payload"]
                        for (sk, _), s in expected_snapshots.items()
                        if sk == "design"
                        and s["payload"].get("hypothesis_id") == h_payload.get("hypothesis_id")
                        and s["payload"].get("hypothesis_version") == h_payload.get("version")
                    ]
                    if not designs:
                        raise ProtocolError(f"Judgment 缺少匹配的设计快照 @seq={seq}")
                    obs_list = [
                        expected_snapshots[("observation", r)]["payload"]
                        for r in decoded.get("observation_refs", [])
                    ]
                    prev_snap = (
                        expected_snapshots.get(("judgment", decoded.get("previous_judgment_id")))
                        if decoded.get("previous_judgment_id")
                        else None
                    )
                    if decoded.get("previous_judgment_id") and prev_snap is None:
                        raise ProtocolError(f"Judgment 引用的前序判断缺失 @seq={seq}")
                    expected_j = derive_judgment(
                        h_payload,
                        designs[-1],
                        obs_list,
                        prev_snap["payload"] if prev_snap else None,
                        None,
                    )
                    for j_field in ("new_judgment", "reason", "next_action", "judgment_id"):
                        if decoded.get(j_field) != expected_j.get(j_field):
                            raise ProtocolError(f"Judgment {j_field} 离线重算不一致 @seq={seq}")

            if event_type in {"created", "registered", "revised"}:
                statuses = {
                    ("study", "created"): "active",
                    ("hypothesis", "created"): "untested",
                    ("hypothesis", "revised"): "untested",
                    ("design", "created"): "draft",
                    ("run", "registered"): "queued",
                    ("observation", "created"): "computed",
                    ("decision", "created"): "recorded",
                    ("claim", "created"): decoded.get("status"),
                    ("reflection", "created"): "recorded",
                    ("judgment", "created"): decoded.get("new_judgment"),
                    ("runtime_record", "created"): "recorded",
                }
                status = statuses.get((kind, event_type))
                if status is None:
                    raise ProtocolError(f"未知创建事件 {kind}.{event_type} @seq={seq}")
                snapshot_payload = dict(decoded)
                snapshot_payload.pop("status", None)
                expected_snapshots[key] = {
                    "status": status,
                    "payload": snapshot_payload,
                    "writer": writer,
                    "updated_seq": seq,
                }
            elif event_type in {"status", "frozen"}:
                if current is None:
                    raise ProtocolError(f"状态事件缺少前序实体 {kind}:{entity_id} @seq={seq}")
                target_status = decoded.get("to")
                if not target_status:
                    raise ProtocolError(f"状态事件缺少目标状态 @seq={seq}")
                expected_snapshots[key] = {
                    "status": target_status,
                    "payload": current["payload"],
                    "writer": writer,
                    "updated_seq": seq,
                }
            else:
                raise ProtocolError(f"未知事件类型 {kind}.{event_type} @seq={seq}")

            if kind == "study" and event_type == "created":
                if entity_id in expected_versions:
                    raise ProtocolError(f"重复创建 study: {entity_id} @seq={seq}")
                expected_versions[entity_id] = 1
            else:
                ev_study_id = entity_id if kind == "study" else study_for(key)
                if not ev_study_id or ev_study_id not in expected_versions:
                    raise ProtocolError(f"事件无法绑定已创建 study @seq={seq}")
                expected_versions[ev_study_id] += 1

        actual_snapshots = {}
        for kind, entity_id, status, payload_raw, writer, updated_seq in conn.execute(
            "SELECT kind, entity_id, status, payload, writer, updated_seq FROM snapshots"
        ):
            actual_snapshots[(kind, entity_id)] = {
                "status": status,
                "payload": json.loads(payload_raw),
                "writer": writer,
                "updated_seq": updated_seq,
            }
        if actual_snapshots != expected_snapshots:
            raise ProtocolError("research.sqlite 快照与事件重放不一致")

        actual_versions = dict(conn.execute("SELECT study_id, version FROM study_versions"))
        if actual_versions != expected_versions:
            raise ProtocolError("research.sqlite study 状态版本与事件重放不一致")

        actual_receipts = {}
        for key, r_study_id, actor, trace_id, command_hash, result_raw, created in conn.execute(
            "SELECT idempotency_key, study_id, actor, trace_id, command_hash, result, created "
            "FROM command_receipts"
        ):
            actual_receipts[key] = {
                "study_id": r_study_id,
                "actor": actor,
                "trace_id": trace_id,
                "command_hash": command_hash,
                "result": json.loads(result_raw),
                "created": created,
            }
        if actual_receipts != expected_receipts:
            raise ProtocolError("research.sqlite 命令收据与审计事件链不一致")

        study_snap = expected_snapshots.get(("study", study_id))
        if study_snap is None:
            raise ProtocolError(f"research.sqlite 中缺少 Study: {study_id}")
        study_obj = {**study_snap["payload"], "status": study_snap["status"], "state_version": expected_versions[study_id]}

        by_kind: dict[str, list[dict[str, Any]]] = {
            k: [] for k in ("hypothesis", "design", "run", "observation", "decision", "claim", "reflection", "judgment", "runtime_record")
        }
        for (kind, entity_id), snap in sorted(
            expected_snapshots.items(), key=lambda item: (item[1]["updated_seq"], item[0][1])
        ):
            if kind not in by_kind:
                continue
            if snap["payload"].get("study_id") != study_id:
                continue
            by_kind[kind].append({"entity_id": entity_id, "status": snap["status"], **snap["payload"]})

        return {"study": study_obj}, by_kind, dataset_events
    finally:
        conn.close()


def verify_proof_bundle(
    bundle_path: Path | str,
    *,
    public_key_pem: str | None = None,
    require_signature: bool = False,
) -> dict[str, Any]:
    """Verify a Proof Bundle offline without relying on host paths or holdout labels."""
    study_id = None
    detected_level = VERIFICATION_LEVEL
    try:
        path = Path(bundle_path)
        with tempfile.TemporaryDirectory(prefix="popper-proof-verify-") as temp_dir:
            entries, work_root = _load_bundle_entries(path, Path(temp_dir))

            if "proof-bundle.json" not in entries:
                raise ProtocolError("Proof Bundle 缺少根目录 proof-bundle.json")

            manifest = json.loads(entries["proof-bundle.json"].decode("utf-8"))
            if not isinstance(manifest, dict):
                raise ProtocolError("proof-bundle.json 必须是 JSON 对象")
            schema_ver = manifest.get("schema_version")
            if schema_ver == BUNDLE_SCHEMA_VERSION:
                is_v2 = False
                detected_level = VERIFICATION_LEVEL
            elif schema_ver == BUNDLE_SCHEMA_VERSION_V2:
                is_v2 = True
                detected_level = VERIFICATION_LEVEL_V2
            else:
                raise ProtocolError("proof-bundle.json schema_version 不受支持")

            required_keys = {
                "schema_version",
                "verification_level",
                "study_id",
                "family_id",
                "study_status",
                "study_outcome",
                "holdout_labels_excluded",
                "signed",
                "data_provenance",
                "artifact_map",
                "planner_audit",
                "claims_summary",
                "files",
                "bundle_sha256",
            }
            if is_v2:
                required_keys.add("sidecar_summary")
            if set(manifest) != required_keys:
                raise ProtocolError("proof-bundle.json 缺少必需字段或含未声明字段")
            if manifest.get("verification_level") != detected_level:
                raise ProtocolError("proof-bundle.json verification_level 不受支持")
            if manifest.get("holdout_labels_excluded") is not True:
                raise ProtocolError("proof-bundle.json 必须声明 holdout_labels_excluded=true")

            study_id = manifest.get("study_id")
            manifest_body = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
            if manifest.get("bundle_sha256") != digest(manifest_body):
                raise ProtocolError("proof-bundle.json bundle_sha256 校验失败")

            files = manifest.get("files")
            if not isinstance(files, dict) or not files:
                raise ProtocolError("proof-bundle.json files 清单不合法")

            signed = manifest.get("signed")
            if type(signed) is not bool:
                raise ProtocolError("proof-bundle.json signed 字段必须是布尔值")

            expected_members = set(files.keys()) | {"proof-bundle.json"}
            if signed:
                expected_members.add("signature.json")
            actual_members = set(entries.keys())
            if actual_members != expected_members:
                extra = sorted(actual_members - expected_members)
                missing = sorted(expected_members - actual_members)
                raise ProtocolError(f"Proof Bundle 文件清单不匹配 (missing={missing[:3]}, extra={extra[:3]})")

            # 2. Recompute sha256 of every member file
            for rel_path, expected_sha in files.items():
                _validate_member_name(rel_path)
                if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
                    raise ProtocolError(f"files 清单摘要格式不合法: {rel_path}")
                if _sha256_bytes(entries[rel_path]) != expected_sha:
                    raise ProtocolError(f"Proof Bundle 文件 SHA-256 不匹配: {rel_path}")

            # 3. Holdout leakage & host-path checks
            for name in entries:
                if PurePosixPath(name).name.casefold() in _FORBIDDEN_FILENAMES:
                    raise ProtocolError(f"Proof Bundle 泄露保留集敏感文件: {name}")
            if "intake/intake-commitments.json" not in files:
                raise ProtocolError("Proof Bundle 缺少 intake/intake-commitments.json")
            for json_member in sorted(entries):
                if not json_member.endswith(".json"):
                    continue
                is_claims_json = json_member.startswith("claims/")
                is_v2_diag_or_sidecar = json_member.startswith(("diagnostics/", "sidecars/"))
                if (
                    json_member.startswith(("intake/", "evaluations/", "comparisons/", "external-confirmation/"))
                    or is_claims_json
                    or is_v2_diag_or_sidecar
                ):
                    parsed_obj = json.loads(entries[json_member].decode("utf-8"))
                    forbidden_key = _contains_forbidden_keys(parsed_obj)
                    if forbidden_key is not None:
                        raise ProtocolError(f"{json_member} 泄露敏感字段: {forbidden_key}")
                    if (is_claims_json or is_v2_diag_or_sidecar) and _contains_host_abs_path(parsed_obj) is not None:
                        raise ProtocolError(f"{json_member} 包含宿主绝对路径")
            commitments = json.loads(entries["intake/intake-commitments.json"].decode("utf-8"))
            if not isinstance(commitments, dict):
                raise ProtocolError("intake/intake-commitments.json 必须是 JSON 对象")
            if "intake/data-card.json" in entries:
                data_card = json.loads(entries["intake/data-card.json"].decode("utf-8"))
                if not isinstance(data_card, dict):
                    raise ProtocolError("intake/data-card.json 必须是 JSON 对象")
            else:
                data_card = None

            # 4. Signature check
            if require_signature and not signed:
                raise ProtocolError("策略要求已签名 Proof Bundle，但该包未签名")
            if public_key_pem is not None and not signed:
                raise ProtocolError("已提供验签公钥，但 Proof Bundle 未签名")
            sig_info = None
            if signed:
                if "signature.json" not in entries:
                    raise ProtocolError("Proof Bundle 声明已签名但缺少 signature.json")
                sig_doc = json.loads(entries["signature.json"].decode("utf-8"))
                if not isinstance(sig_doc, dict):
                    raise ProtocolError("signature.json 必须是 JSON 对象")
                sig_info = _verify_bundle_signature(manifest["bundle_sha256"], sig_doc, public_key_pem)

            # 5. Portable SQLite hash-chain & state replay + manifest/intake consistency
            for required_member in ("research/research.json", "research/research.sqlite", "project/experiment.json", "claims/compiled-claims.json"):
                if required_member not in files:
                    raise ProtocolError(f"Proof Bundle 缺少核心成员: {required_member}")

            research_manifest = json.loads(entries["research/research.json"].decode("utf-8"))
            if not isinstance(research_manifest, dict):
                raise ProtocolError("research/research.json 必须是 JSON 对象")
            exp_spec = json.loads(entries["project/experiment.json"].decode("utf-8"))
            if not isinstance(exp_spec, dict):
                raise ProtocolError("project/experiment.json 必须是 JSON 对象")
            if research_manifest.get("study_id") != study_id or research_manifest.get("family_id") != manifest.get("family_id"):
                raise ProtocolError("research.json 与 proof-bundle.json study_id/family_id 不一致")

            artifact_map = manifest.get("artifact_map")
            if not isinstance(artifact_map, dict):
                raise ProtocolError("proof-bundle.json artifact_map 必须是对象")

            study_wrap, by_kind, dataset_events = _verify_sqlite_portable(
                work_root / "research" / "research.sqlite",
                study_id,
                entries,
                artifact_map,
                research_manifest=research_manifest,
            )
            study = study_wrap["study"]
            if study["status"] != manifest.get("study_status") or study["family_id"] != manifest.get("family_id"):
                raise ProtocolError("proof-bundle.json study_status 或 family_id 与研究库不一致")
            try:
                study_scope = json.loads(study["scope"])
            except (KeyError, TypeError, ValueError):
                raise ProtocolError("Study 缺少 scope 元数据") from None
            if not isinstance(study_scope, dict) or study_scope.get("manifest_sha256") != files["research/research.json"]:
                raise ProtocolError("Study scope.manifest_sha256 与 bundled research.json 不一致")

            runs = by_kind["run"]
            observations = by_kind["observation"]
            judgments = by_kind["judgment"]
            claims = by_kind["claim"]
            runtime_records = by_kind["runtime_record"]

            expected_outcome = _compute_study_outcome(study["status"], runs, claims)
            if manifest.get("study_outcome") != expected_outcome:
                raise ProtocolError(f"study_outcome 不一致: 期望 {expected_outcome}，实际 {manifest.get('study_outcome')}")

            input_identity = research_manifest.get("input_identity", {})
            if not isinstance(input_identity, dict):
                raise ProtocolError("research.json input_identity 必须是对象")
            input_hashes = input_identity.get("input_hashes", {})
            if not isinstance(input_hashes, dict):
                raise ProtocolError("research.json input_hashes 必须是对象")
            if "experiment.json" in input_hashes and files["project/experiment.json"] != input_hashes["experiment.json"]:
                raise ProtocolError("bundled project/experiment.json 与 research.json input_hashes 不一致")
            if "judgment-protocol.json" in input_hashes:
                if "project/judgment-protocol.json" not in files:
                    raise ProtocolError("缺少 bundled project/judgment-protocol.json")
                if files["project/judgment-protocol.json"] != input_hashes["judgment-protocol.json"]:
                    raise ProtocolError("bundled project/judgment-protocol.json 与 input_hashes 不一致")

            prov = manifest.get("data_provenance")
            if not isinstance(prov, dict):
                raise ProtocolError("data_provenance 必须是对象")
            if (
                prov.get("input_hashes") != input_hashes
                or prov.get("evaluator_id") != research_manifest.get("scorer_id")
                or prov.get("evaluator_hash") != research_manifest.get("scorer_hash")
            ):
                raise ProtocolError("data_provenance 与 research.json 一致性校验失败")

            if data_card is not None:
                if prov.get("data_card_sha256") != digest(data_card):
                    raise ProtocolError("data_provenance.data_card_sha256 与 bundled data-card.json 不一致")
                if commitments.get("data_card_written") and commitments["data_card_written"].get("data_card_sha256") != digest(data_card):
                    raise ProtocolError("intake-commitments data_card_sha256 与 bundled data-card.json 不一致")
                if commitments.get("holdout_sealed") and data_card.get("seal_sha256") != commitments["holdout_sealed"].get("seal_sha256"):
                    raise ProtocolError("data-card.json seal_sha256 与 intake-commitments 不一致")

            # Verify multisource manifest & commitments if present
            ms_manifest = None
            if "multisource_manifest_sha256" in prov and "intake/multisource-manifest.json" not in entries:
                raise ProtocolError("data_provenance 声明了 multisource_manifest_sha256 但缺少 intake/multisource-manifest.json")
            if "intake/multisource-manifest.json" in entries:
                ms_manifest = json.loads(entries["intake/multisource-manifest.json"].decode("utf-8"))
                if not isinstance(ms_manifest, dict):
                    raise ProtocolError("intake/multisource-manifest.json 必须是 JSON 对象")
                if ms_manifest.get("schema") != "popper.multisource/v1":
                    raise ProtocolError("intake/multisource-manifest.json schema 必须是 popper.multisource/v1")
                if prov.get("multisource_manifest_sha256") != digest(ms_manifest):
                    raise ProtocolError("data_provenance.multisource_manifest_sha256 与 bundled multisource-manifest.json 不一致")
                sources_list = ms_manifest.get("sources")
                if not isinstance(sources_list, list) or not sources_list:
                    raise ProtocolError("multisource-manifest.json sources 必须为非空列表")
                try:
                    recomputed_ms_bundle_sha = digest({
                        "schema": ms_manifest.get("schema"),
                        "primary_seal_sha256": ms_manifest.get("primary_seal_sha256"),
                        "sources": [
                            {
                                "source_id": s["source_id"],
                                "kind": s["kind"],
                                "sha256": s["sha256"],
                                "path": s["path"],
                            }
                            for s in sources_list
                        ],
                    })
                except (KeyError, TypeError) as exc:
                    raise ProtocolError("multisource-manifest.json sources 条目缺少必需字段") from exc
                if ms_manifest.get("bundle_sha256") != recomputed_ms_bundle_sha:
                    raise ProtocolError("multisource-manifest.json bundle_sha256 校验失败")
                ms_commit_events = [
                    ev.get("payload")
                    for ev in commitments.get("events", [])
                    if isinstance(ev, dict) and ev.get("event_type") == "multisource_registered"
                ]
                ms_commit_payload = ms_commit_events[-1] if ms_commit_events else commitments.get("multisource_registered")
                if not isinstance(ms_commit_payload, dict):
                    raise ProtocolError("intake-commitments.json 缺少 multisource_registered 记录")
                if (
                    ms_commit_payload.get("bundle_sha256") != recomputed_ms_bundle_sha
                    or ms_commit_payload.get("source_count") != len(sources_list)
                    or ms_commit_payload.get("primary_seal_sha256") != ms_manifest.get("primary_seal_sha256")
                ):
                    raise ProtocolError("intake-commitments.json multisource_registered 与 multisource-manifest.json 不一致")
                if commitments.get("holdout_sealed") and ms_manifest.get("primary_seal_sha256") is not None:
                    if ms_manifest.get("primary_seal_sha256") != commitments["holdout_sealed"].get("seal_sha256"):
                        raise ProtocolError("multisource-manifest.json primary_seal_sha256 与 holdout_sealed 不一致")

            # Verify dataset events in research.sqlite match intake-commitments.json
            latest_db_dataset: dict[str, dict[str, Any]] = {}
            for ev in dataset_events:
                latest_db_dataset[ev["event_type"]] = ev["payload"]
            for ev_key in ("dataset_hashed", "holdout_sealed", "data_card_written", "multisource_registered"):
                if ev_key in latest_db_dataset:
                    committed_ev = commitments.get(ev_key)
                    if committed_ev is None:
                        matching = [
                            ev.get("payload")
                            for ev in commitments.get("events", [])
                            if isinstance(ev, dict) and ev.get("event_type") == ev_key
                        ]
                        committed_ev = matching[-1] if matching else None
                    if committed_ev != latest_db_dataset[ev_key]:
                        raise ProtocolError(f"intake-commitments {ev_key} 与 research.sqlite dataset 事件不一致")
            if "multisource_registered" in latest_db_dataset:
                if ms_manifest is None:
                    raise ProtocolError("research.sqlite 存在 multisource_registered 但缺少 bundled multisource-manifest.json")
                if latest_db_dataset["multisource_registered"].get("bundle_sha256") != ms_manifest.get("bundle_sha256"):
                    raise ProtocolError("research.sqlite multisource_registered bundle_sha256 与 multisource-manifest.json 不一致")

            # 6. Portable Observation artifact & selector recomputation
            obs_with_artifacts = set()
            for obs in observations:
                obs_id = obs["entity_id"]
                if obs.get("artifact_id") or obs.get("artifact_sha256"):
                    obs_with_artifacts.add(obs_id)
                    if obs_id not in artifact_map:
                        raise ProtocolError(f"artifact_map 缺少 Observation 映射: {obs_id}")
                    mapping = artifact_map[obs_id]
                    if not isinstance(mapping, dict):
                        raise ProtocolError(f"artifact_map[{obs_id}] 必须是对象")
                    expected_art_rel = f"evaluations/{obs_id}.json"
                    if mapping.get("artifact_path") != expected_art_rel or expected_art_rel not in files:
                        raise ProtocolError(f"Observation {obs_id} 评估制品未打包")
                    if mapping.get("artifact_sha256") != obs.get("artifact_sha256") or files[expected_art_rel] != obs.get("artifact_sha256"):
                        raise ProtocolError(f"Observation {obs_id} 评估制品 SHA-256 不一致")
                    selector = obs.get("selector")
                    if not isinstance(selector, str):
                        raise ProtocolError(f"Observation {obs_id} selector 必须是字符串")
                    if mapping.get("selector") != selector:
                        raise ProtocolError(f"Observation {obs_id} selector 映射不一致")
                    selected = json.loads(entries[expected_art_rel].decode("utf-8"))
                    try:
                        for part in selector.split("."):
                            selected = selected[int(part)] if isinstance(selected, list) else selected[part]
                    except (ValueError, KeyError, IndexError, TypeError) as exc:
                        raise ProtocolError(f"Observation {obs_id} selector 无法离线重算") from exc
                    if str(selected) != str(obs["value"]):
                        raise ProtocolError(f"Observation {obs_id} 值与打包评估制品不一致")
            if set(artifact_map.keys()) != obs_with_artifacts:
                raise ProtocolError("artifact_map 包含未绑定的条目")

            # 7. Judgment interval_verdict & Claim projection recomputation
            for j in judgments:
                state_j = j.get("new_judgment")
                if state_j not in SCIENTIFIC_LABELS:
                    raise ProtocolError(f"Judgment {j.get('entity_id')} 状态不合法: {state_j}")
                raw_evidence = j.get("evidence")
                if raw_evidence is not None and not isinstance(raw_evidence, dict):
                    raise ProtocolError(f"Judgment {j.get('entity_id')} evidence 必须是对象")
                evidence = raw_evidence or {}
                raw_preds = evidence.get("hypothesis_predictions")
                if raw_preds is not None and not isinstance(raw_preds, dict):
                    raise ProtocolError(f"Judgment {j.get('entity_id')} hypothesis_predictions 必须是对象")
                prediction = (raw_preds or {}).get(j.get("hypothesis_id"))
                if prediction:
                    if not isinstance(prediction, dict):
                        raise ProtocolError(f"Judgment {j.get('entity_id')} 预测条目必须是对象")
                    expected_verdict = interval_verdict(
                        prediction["operator"],
                        prediction["threshold"],
                        evidence.get("ci95"),
                        quality=evidence.get("quality", "invalid"),
                    )
                    if state_j != expected_verdict:
                        raise ProtocolError(f"Judgment {j.get('entity_id')} 区间裁定重算不一致")
                elif state_j == "supported":
                    raise ProtocolError(f"Judgment {j.get('entity_id')} 缺少注册预测却标记为 supported")

            if "comparisons/index.json" in entries:
                comp_index = json.loads(entries["comparisons/index.json"].decode("utf-8"))
                if not isinstance(comp_index, dict) or not comp_index:
                    raise ProtocolError("comparisons/index.json 必须是非空对象")
                judgments_by_id = {j["entity_id"]: j for j in judgments}
                for j_id, comp_entry in comp_index.items():
                    if not isinstance(comp_entry, dict) or j_id not in judgments_by_id:
                        raise ProtocolError(f"comparisons/index.json 引用了未知 Judgment: {j_id}")
                    j_obj = judgments_by_id[j_id]
                    comp_art = j_obj.get("comparison_artifact")
                    if not isinstance(comp_art, dict):
                        raise ProtocolError(f"comparisons/index.json 中的 Judgment 缺少 comparison_artifact: {j_id}")
                    resp_rel = comp_entry.get("response_path")
                    resp_sha = comp_entry.get("response_sha256")
                    if resp_rel != f"comparisons/{j_id}.response.json" or resp_rel not in files:
                        raise ProtocolError(f"Judgment {j_id} 比较 response 制品未打包")
                    if files[resp_rel] != resp_sha:
                        raise ProtocolError(f"Judgment {j_id} 比较 response SHA-256 不一致")
                    if comp_art.get("response_sha256") and comp_art["response_sha256"] != resp_sha:
                        raise ProtocolError(f"Judgment {j_id} comparison_artifact.response_sha256 与打包文件不一致")
                    resp_json = json.loads(entries[resp_rel].decode("utf-8"))
                    j_evidence = j_obj.get("evidence") or {}
                    if not isinstance(resp_json, dict) or not isinstance(j_evidence, dict):
                        raise ProtocolError(f"Judgment {j_id} 比较证据格式不合法")
                    if (
                        resp_json.get("ci95") != j_evidence.get("ci95")
                        or resp_json.get("quality") != j_evidence.get("quality")
                    ):
                        raise ProtocolError(f"Judgment {j_id} 打包比较结果 ci95/quality 与研究库不一致")
                    pkt_rel = comp_entry.get("packet_path")
                    pkt_sha = comp_entry.get("packet_sha256")
                    if pkt_rel is not None:
                        if pkt_rel != f"comparisons/{j_id}.packet.json" or pkt_rel not in files:
                            raise ProtocolError(f"Judgment {j_id} 比较 packet 制品未打包")
                        if files[pkt_rel] != pkt_sha:
                            raise ProtocolError(f"Judgment {j_id} 比较 packet SHA-256 不一致")
                        if comp_art.get("packet_sha256") and comp_art["packet_sha256"] != pkt_sha:
                            raise ProtocolError(f"Judgment {j_id} comparison_artifact.packet_sha256 与打包文件不一致")

            compiled_doc = json.loads(entries["claims/compiled-claims.json"].decode("utf-8"))
            if not isinstance(compiled_doc, dict) or compiled_doc.get("study_id") != study_id:
                raise ProtocolError("claims/compiled-claims.json study_id 不一致")
            expected_repeats = research_manifest.get("repeat_values", research_manifest.get("seeds", []))
            if compiled_doc.get("repeat_values") != expected_repeats:
                raise ProtocolError("claims/compiled-claims.json repeat_values 与 research.json 不一致")
            split_confirmation = compiled_doc.get("split_confirmation")
            compiled_claims = compiled_doc.get("claims")
            if not isinstance(compiled_claims, list):
                raise ProtocolError("claims/compiled-claims.json claims 必须是列表")

            sorted_claims = sorted(claims, key=lambda c: c["entity_id"])
            if len(compiled_claims) != len(sorted_claims):
                raise ProtocolError("claims/compiled-claims.json Claim 数量与研究库不一致")
            expected_summary = []
            for raw_claim, recorded_claim in zip(sorted_claims, compiled_claims):
                recomputed = project_claim(
                    raw_claim,
                    judgments,
                    observations=observations,
                    repeat_values=expected_repeats,
                    split_confirmation=split_confirmation,
                )
                if not isinstance(recorded_claim, dict) or recorded_claim.get("claim_id") != recomputed.get("claim_id"):
                    raise ProtocolError("compiled-claims.json Claim ID 与研究库不匹配")
                for field in ("status", "scientific_status", "compiled_sentence", "sentence_sha256"):
                    if recorded_claim.get(field) != recomputed.get(field):
                        raise ProtocolError(f"Claim {recomputed.get('claim_id')} {field} 重算不一致")
                expected_summary.append({
                    "claim_id": recomputed["claim_id"],
                    "status": recomputed["status"],
                    "scientific_status": recomputed["scientific_status"],
                    "sentence_sha256": recomputed["sentence_sha256"],
                })
            if manifest.get("claims_summary") != expected_summary:
                raise ProtocolError("proof-bundle.json claims_summary 与重算 Claim 不一致")

            # 8. CodeRevision integrity & planner_audit consistency
            bundled_revs = sorted({
                PurePosixPath(name).parts[1]
                for name in files
                if name.startswith("revisions/") and len(PurePosixPath(name).parts) >= 3
            })
            for run in runs:
                rev_id = run.get("revision_id")
                if rev_id:
                    rev_manifest_rel = f"revisions/{rev_id}/revision.json"
                    if rev_manifest_rel not in files:
                        raise ProtocolError(f"Run {run['entity_id']} 引用的 CodeRevision 未打包: {rev_id}")
                    if files[rev_manifest_rel] != run.get("revision_manifest_sha256"):
                        raise ProtocolError(f"CodeRevision {rev_id} manifest SHA-256 与 Run 登记不一致")

            revision_manifests_bundled: dict[str, dict[str, Any]] = {}
            for rev_id in bundled_revs:
                rev_manifest_rel = f"revisions/{rev_id}/revision.json"
                if rev_manifest_rel not in files:
                    raise ProtocolError(f"CodeRevision {rev_id} 缺少 revision.json")
                rev_manifest = json.loads(entries[rev_manifest_rel].decode("utf-8"))
                if not isinstance(rev_manifest, dict):
                    raise ProtocolError(f"CodeRevision {rev_id} revision.json 必须是 JSON 对象")
                if rev_manifest.get("revision_id") != rev_id or rev_manifest.get("status") != "immutable":
                    raise ProtocolError(f"CodeRevision {rev_id} manifest 身份错误")
                identity = rev_manifest.get("identity")
                if "REV-" + digest(identity)[:24] != rev_id:
                    raise ProtocolError(f"CodeRevision {rev_id} identity 摘要不一致")
                if isinstance(identity, dict) and "diff_sha256" in identity:
                    if not isinstance(rev_manifest.get("diff"), str) or digest(rev_manifest["diff"]) != identity["diff_sha256"]:
                        raise ProtocolError(f"CodeRevision {rev_id} diff 摘要不一致")
                declared_files = rev_manifest.get("files")
                if not isinstance(declared_files, dict):
                    raise ProtocolError(f"CodeRevision {rev_id} files 字段不合法")
                prefix = f"revisions/{rev_id}/code/"
                actual_code_files = {
                    name[len(prefix):]: files[name]
                    for name in files
                    if name.startswith(prefix)
                }
                if actual_code_files != declared_files:
                    raise ProtocolError(f"CodeRevision {rev_id} 代码文件集合或 SHA-256 不一致")
                revision_manifests_bundled[rev_id] = rev_manifest

            expected_planner_audit = _compute_planner_audit(runtime_records)
            if manifest.get("planner_audit") != expected_planner_audit:
                raise ProtocolError("planner_audit 计数与 research.sqlite runtime_record 不一致")

            manuscript_gate = None
            if "claims/manuscript-gate.json" in entries:
                manuscript_gate = json.loads(entries["claims/manuscript-gate.json"].decode("utf-8"))
                if not isinstance(manuscript_gate, dict) or type(manuscript_gate.get("passed")) is not bool:
                    raise ProtocolError("claims/manuscript-gate.json 格式不合法")

            expected_mult = _extract_multiplicity_audit_from_records(
                runtime_records, by_kind.get("decision", [])
            )
            multiplicity_audit = None
            if "claims/multiplicity-audit.json" in entries:
                multiplicity_audit = json.loads(entries["claims/multiplicity-audit.json"].decode("utf-8"))
                if (
                    not isinstance(multiplicity_audit, dict)
                    or multiplicity_audit.get("schema") != "multiplicity-audit/v1"
                    or type(multiplicity_audit.get("abstained")) is not bool
                    or type(multiplicity_audit.get("M")) is not int
                    or multiplicity_audit["M"] < 1
                    or type(multiplicity_audit.get("tau_0")) not in (int, float)
                    or not math.isfinite(multiplicity_audit["tau_0"])
                    or type(multiplicity_audit.get("penalty_c")) not in (int, float)
                    or not math.isfinite(multiplicity_audit["penalty_c"])
                    or type(multiplicity_audit.get("tau_eff")) not in (int, float)
                    or not math.isfinite(multiplicity_audit["tau_eff"])
                ):
                    raise ProtocolError("claims/multiplicity-audit.json 格式不合法")
                if expected_mult is not None and multiplicity_audit != expected_mult:
                    raise ProtocolError("claims/multiplicity-audit.json 与 research.sqlite 记录不一致")
            elif expected_mult is not None:
                raise ProtocolError("Proof Bundle 缺少 claims/multiplicity-audit.json")

            v2_summary: dict[str, int] | None = None
            if is_v2:
                if "sidecars/evolution-sidecar.json" not in files:
                    raise ProtocolError("v2 Proof Bundle 缺少 sidecars/evolution-sidecar.json")
                if "claims/live-compiler-state.json" not in files:
                    raise ProtocolError("v2 Proof Bundle 缺少 claims/live-compiler-state.json")

                bundled_diags: list[dict[str, Any]] = []
                for name in sorted(files):
                    if not name.startswith("diagnostics/"):
                        continue
                    if not re.fullmatch(r"diagnostics/DIAG-[0-9a-f]{16}\.json", name):
                        raise ProtocolError(f"v2 Proof Bundle 诊断文件命名不合法: {name}")
                    stem = PurePosixPath(name).stem
                    diag_raw = json.loads(entries[name].decode("utf-8"))
                    valid_diag = _validate_loaded_diagnostic(diag_raw, stem)
                    if valid_diag is None:
                        raise ProtocolError(f"v2 Proof Bundle 诊断文件校验失败: {name}")
                    if valid_diag.get("study_id") not in (None, study_id):
                        raise ProtocolError(f"v2 Proof Bundle 诊断文件 study_id 不匹配: {name}")
                    bundled_diags.append(valid_diag)
                bundled_diags.sort(
                    key=lambda item: (
                        str(item.get("hypothesis_id", "")),
                        int(item.get("hypothesis_version", 0))
                        if type(item.get("hypothesis_version")) is int
                        else 0,
                        str(item.get("diag_id", "")),
                    )
                )

                sidecar_doc = json.loads(
                    entries["sidecars/evolution-sidecar.json"].decode("utf-8")
                )
                expected_sidecar_keys = {
                    "schema_version",
                    "study_id",
                    "diagnostic_sidecar",
                    "lineage_sidecar",
                    "failure_mode_ledger",
                }
                if (
                    not isinstance(sidecar_doc, dict)
                    or set(sidecar_doc) != expected_sidecar_keys
                    or sidecar_doc.get("schema_version") != "1.0"
                    or sidecar_doc.get("study_id") != study_id
                ):
                    raise ProtocolError("sidecars/evolution-sidecar.json 结构或 study_id 不合法")

                bundled_store = ResearchStore(
                    work_root / "research" / "research.sqlite", readonly=True
                )
                try:
                    expected_diag_sc = bundled_store.list_diagnostic_sidecars(study_id)
                    expected_lineage_sc = bundled_store.list_lineage_edges(study_id)
                    expected_fm_sc = bundled_store.list_failure_modes(study_id)
                finally:
                    bundled_store.close()

                if sidecar_doc.get("diagnostic_sidecar") != expected_diag_sc:
                    raise ProtocolError("evolution-sidecar.json diagnostic_sidecar 与研究库不一致")
                if sidecar_doc.get("lineage_sidecar") != expected_lineage_sc:
                    raise ProtocolError("evolution-sidecar.json lineage_sidecar 与研究库不一致")
                if sidecar_doc.get("failure_mode_ledger") != expected_fm_sc:
                    raise ProtocolError("evolution-sidecar.json failure_mode_ledger 与研究库不一致")

                for edge in expected_lineage_sc:
                    for kind_key, id_key in (("source_kind", "source_id"), ("target_kind", "target_id")):
                        ref_id = edge.get(id_key)
                        if (
                            isinstance(ref_id, str)
                            and ref_id.startswith("REV-")
                            and (edge.get(kind_key) == "code_revision" or len(ref_id) == 28)
                        ):
                            if f"revisions/{ref_id}/revision.json" not in files:
                                raise ProtocolError(
                                    f"lineage_sidecar 引用的 CodeRevision 未打包: {ref_id}"
                                )
                for fm in expected_fm_sc:
                    ref_id = fm.get("revision_id")
                    if isinstance(ref_id, str) and ref_id.startswith("REV-"):
                        if f"revisions/{ref_id}/revision.json" not in files:
                            raise ProtocolError(
                                f"failure_mode_ledger 引用的 CodeRevision 未打包: {ref_id}"
                            )

                diag_ids_union = {
                    d["diag_id"] for d in bundled_diags if isinstance(d.get("diag_id"), str)
                } | {
                    s["diag_id"] for s in expected_diag_sc if isinstance(s.get("diag_id"), str)
                }
                v2_summary = {
                    "diagnostic_count": len(diag_ids_union),
                    "lineage_edge_count": len(expected_lineage_sc),
                    "failure_mode_count": len(expected_fm_sc),
                }
                if manifest.get("sidecar_summary") != v2_summary:
                    raise ProtocolError("proof-bundle.json sidecar_summary 与旁路表/诊断重算不一致")

                recorded_live = json.loads(
                    entries["claims/live-compiler-state.json"].decode("utf-8")
                )
                from . import evidence_binding as _eb

                compile_from_bundle = getattr(_eb, "compile_live_evidence_from_bundle", None)
                if compile_from_bundle is None:
                    raise ProtocolError(
                        "缺少 compile_live_evidence_from_bundle 接口，无法校验 v2 Proof Bundle"
                    )
                recomputed_live = _scrub_host_abs_paths(
                    compile_from_bundle(
                        work_root / "research" / "research.sqlite",
                        research_manifest,
                        bundled_diags,
                        revision_manifests_bundled,
                    )
                )
                if recorded_live != recomputed_live:
                    raise ProtocolError("claims/live-compiler-state.json 离线重算不一致")

            result: dict[str, Any] = {
                "ok": True,
                "reason": "Proof Bundle 离线验证通过",
                "verification_level": detected_level,
                "study_id": study_id,
                "family_id": manifest["family_id"],
                "study_status": manifest["study_status"],
                "study_outcome": manifest["study_outcome"],
                "bundle_sha256": manifest["bundle_sha256"],
                "signed": signed,
                "signature_verified": bool(signed),
                "holdout_labels_excluded": True,
                "claim_count": len(expected_summary),
                "observation_count": len(observations),
                "judgment_count": len(judgments),
                "revision_count": len(bundled_revs),
                "planner_audit": expected_planner_audit,
                "claims_summary": expected_summary,
            }
            if is_v2 and v2_summary is not None:
                result["bundle_version"] = "v2"
                result["diagnostic_count"] = v2_summary["diagnostic_count"]
                result["lineage_edge_count"] = v2_summary["lineage_edge_count"]
                result["failure_mode_count"] = v2_summary["failure_mode_count"]
                result["sidecar_summary"] = v2_summary
            if sig_info is not None:
                result["signature"] = sig_info
            if manuscript_gate is not None:
                result["manuscript_gate"] = manuscript_gate
            if multiplicity_audit is not None:
                result["multiplicity_audit"] = multiplicity_audit
            return result
    except (
        ProtocolError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        sqlite3.Error,
        zipfile.BadZipFile,
        UnicodeDecodeError,
    ) as error:
        return {
            "ok": False,
            "reason": str(error),
            "verification_level": detected_level,
            **({"study_id": study_id} if isinstance(study_id, str) and study_id else {}),
        }


__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "BUNDLE_SCHEMA_VERSION_V2",
    "MAX_BUNDLE_MEMBERS",
    "MAX_BUNDLE_UNCOMPRESSED_BYTES",
    "VERIFICATION_LEVEL",
    "VERIFICATION_LEVEL_V2",
    "compile_proof_bundle",
    "verify_proof_bundle",
]
