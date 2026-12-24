"""Heterogeneous multi-source data intake, verification, and context projection (SPEC §4.1).

Registers and links heterogeneous project-local sources alongside a sealed
primary dataset:
  - ``auxiliary_table`` (csv / json / fasta / parquet via ``intake.py``)
  - ``document_evidence`` (.md / .txt / .json with secret & holdout screening)
  - ``measurement_telemetry`` (.json with strict allow_nan=False & linked_ids)

All paths use platform-neutral ``portable_path`` validation, never host-specific
path checks. Holdout rows, holdout labels, holdout IDs, oracle private files,
and API secrets never enter manifests, summaries, or runtime context.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path, PurePosixPath
from typing import Any

from ..core import ProtocolError, canonical, digest, file_hash, portable_path, read_json
from ..eventlog import verify_hash_chain
from .intake import (
    MAX_SOURCE_BYTES,
    IntakeLog,
    _decode_utf8,
    intake as seal_primary_intake,
    load_adapter_registry,
    parse_bytes,
    resolve_adapter,
)

MANIFEST_SCHEMA = "popper.multisource/v1"
MANIFEST_FILENAME = "multisource-manifest.json"
MAX_SPEC_BYTES = 1024 * 1024
MAX_SOURCES = 32
MAX_DOCUMENT_BYTES = 512 * 1024
MAX_TELEMETRY_BYTES = 2 * 1024 * 1024
MAX_DOCUMENT_PREVIEW_CHARS = 500
MAX_CLAIMS_PER_DOC = 64

_REPARSE_ATTRIBUTE = 0x400
_SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SPEC_KEYS = frozenset({"schema", "primary", "sources", "source_note"})
_PRIMARY_KEYS = frozenset({
    "raw", "path", "split_strategy", "seed", "train_ratio", "dev_ratio",
    "holdout_ratio", "source_note", "format", "column", "id_column",
    "id_lists", "target_column", "use_existing_seal",
})
_AUX_KEYS = frozenset({
    "source_id", "kind", "path", "format", "join_key",
    "unique_key", "strict_fk", "forbidden_columns", "source_note",
})
_DOC_KEYS = frozenset({
    "source_id", "kind", "path", "media_type", "role", "claims", "source_note",
})
_TELEMETRY_KEYS = frozenset({
    "source_id", "kind", "path", "instrument_id", "units",
    "linked_ids", "strict_fk", "source_note",
})
_DOC_MEDIA_TYPES = frozenset({"text/markdown", "text/plain", "application/json"})
_DOC_ROLES = frozenset({"protocol", "literature_note", "assay_metadata"})
_FORBIDDEN_FILENAMES = frozenset({
    "holdout-seal.json", "oracle-private.json", "test.json", "holdout.sqlite",
})
_FORBIDDEN_JSON_KEYS = frozenset({
    "holdout_rows", "holdout_labels", "holdout_ids", "oracle_private", "popper_api_key",
})
_DEFAULT_LEAKAGE_COLUMNS = frozenset({
    "label", "target", "y", "holdout", "oracle", "ground_truth",
})
_SECRET_TEXT_PATTERNS = (
    re.compile(r"POPPER_API_KEY", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r'"holdout_rows"\s*:'),
    re.compile(r'"holdout_labels"\s*:'),
    re.compile(r'"holdout_ids"\s*:'),
    re.compile(r'"oracle_private"\s*:'),
)


def _check_plain(path: Path) -> None:
    if path.is_symlink():
        raise ProtocolError(f"多源接入路径不允许符号链接: {path.name}")
    if path.exists():
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        if attrs & _REPARSE_ATTRIBUTE:
            raise ProtocolError(f"多源接入路径不允许重解析点: {path.name}")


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


def _reject_json_constant(token: str) -> Any:
    raise ProtocolError(f"JSON 包含非有限数值常量: {token}")


def _loads_strict_json(text: str, *, label: str) -> Any:
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except ProtocolError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise ProtocolError(f"{label} JSON 解析失败") from exc
    _assert_finite_numbers(parsed, label=label)
    forbidden = _contains_forbidden_keys(parsed)
    if forbidden is not None:
        raise ProtocolError(f"{label} 包含禁止字段: {forbidden}")
    return parsed


def _assert_finite_numbers(obj: Any, *, label: str) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ProtocolError(f"{label} 包含非有限数值")
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_finite_numbers(value, label=label)
    elif isinstance(obj, list):
        for item in obj:
            _assert_finite_numbers(item, label=label)


def _screen_text(text: str, *, label: str) -> None:
    for pattern in _SECRET_TEXT_PATTERNS:
        if pattern.search(text):
            raise ProtocolError(f"{label} 包含敏感凭据或保留集泄漏标记")


def _project_dir(project: Path | str) -> Path:
    path = Path(project)
    if path.is_symlink():
        raise ProtocolError("项目路径不允许符号链接")
    if not path.exists():
        raise ProtocolError("项目目录不存在")
    if not path.is_dir():
        raise ProtocolError("项目路径必须是目录")
    _check_plain(path)
    return path.resolve()


def _safe_intake_path(project: Path | str, filename: str) -> Path:
    """Resolve a file inside `.popper-intake`, rejecting symlinks (including dangling)."""
    proj = Path(project)
    if proj.is_symlink():
        raise ProtocolError(f"项目路径不允许符号链接: {proj.name}")
    if not proj.exists() or not proj.is_dir():
        raise ProtocolError("项目路径必须是已存在目录")
    _check_plain(proj)
    intake_dir = proj / ".popper-intake"
    if intake_dir.exists() or intake_dir.is_symlink():
        _check_plain(intake_dir)
        if not intake_dir.is_dir():
            raise ProtocolError(".popper-intake 必须是目录")
    norm = portable_path(filename)
    if norm is None or "/" in norm:
        raise ProtocolError(f"接入文件名不合法: {filename!r}")
    target = intake_dir / norm
    if target.exists() or target.is_symlink():
        _check_plain(target)
    return target


def _safe_project_file(proj_resolved: Path, raw_path: Any, *, allow_internal: bool = False) -> tuple[str, Path]:
    """Validate a project-relative file path in a platform-neutral way."""
    norm = portable_path(raw_path)
    if norm is None:
        raise ProtocolError("多源数据文件必须使用规范的相对路径")
    parts = PurePosixPath(norm).parts
    if not parts:
        raise ProtocolError("多源数据文件路径不能为空")
    if not allow_internal and parts[0] in {".popper-intake", ".popper"}:
        raise ProtocolError(f"多源数据禁止引用内部状态目录: {norm}")
    if PurePosixPath(norm).name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(f"多源数据禁止引用保留集或私密文件: {norm}")
    cur = proj_resolved
    for part in parts:
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            _check_plain(cur)
    resolved = (proj_resolved / norm).resolve()
    if not resolved.is_relative_to(proj_resolved):
        raise ProtocolError("多源数据文件不能越界项目目录")
    if not resolved.is_file():
        raise ProtocolError(f"多源数据文件不存在: {norm}")
    return norm, resolved


def compute_bundle_sha256(ms_manifest: dict[str, Any]) -> str:
    """Deterministic digest formula shared with Proof Bundle verification."""
    return digest({
        "schema": ms_manifest.get("schema"),
        "primary_seal_sha256": ms_manifest.get("primary_seal_sha256"),
        "sources": [
            {
                "source_id": s["source_id"],
                "kind": s["kind"],
                "sha256": s["sha256"],
                "path": s["path"],
            }
            for s in ms_manifest.get("sources", [])
        ],
    })


def _compute_source_hashes_sha256(sources: list[dict[str, Any]]) -> str:
    return digest([
        {"source_id": s["source_id"], "sha256": s["sha256"]}
        for s in sources
    ])


def _read_intake_events_readonly(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        raise ProtocolError("缺少 .popper-intake/intake.sqlite")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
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
        return [
            {
                "seq": r[0],
                "kind": r[1],
                "entity_id": r[2],
                "event_type": r[3],
                "payload": json.loads(r[4]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def _verify_existing_seal(proj: Path) -> tuple[dict[str, Any], dict[str, Any], str, list[dict[str, Any]]]:
    seal_path = _safe_intake_path(proj, "holdout-seal.json")
    card_path = _safe_intake_path(proj, "data-card.json")
    db_path = _safe_intake_path(proj, "intake.sqlite")
    if not seal_path.is_file() or not card_path.is_file() or not db_path.is_file():
        raise ProtocolError("缺少已封存的主数据集制品（holdout-seal.json / data-card.json / intake.sqlite）")

    events = _read_intake_events_readonly(db_path)
    sealed_events = [ev for ev in events if ev["event_type"] == "holdout_sealed"]
    if not sealed_events:
        raise ProtocolError("intake.sqlite 缺少 holdout_sealed 事件")
    seal_sha = file_hash(seal_path)
    if sealed_events[-1]["payload"].get("seal_sha256") != seal_sha:
        raise ProtocolError("holdout-seal.json 与 intake.sqlite holdout_sealed 事件摘要不一致")

    seal = read_json(seal_path)
    card = read_json(card_path)
    if not isinstance(seal, dict) or not isinstance(card, dict):
        raise ProtocolError("holdout-seal.json 或 data-card.json 格式不合法")
    if card.get("seal_sha256") != seal_sha:
        raise ProtocolError("data-card.json seal_sha256 与 holdout-seal.json 不一致")
    return seal, card, seal_sha, events


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (canonical(payload) + "\n").encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _normalize_primary_id(value: Any, *, label: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ProtocolError(f"{label} 必须是非空字符串或整数")
    text = value.strip() if isinstance(value, str) else str(value)
    if not text:
        raise ProtocolError(f"{label} 不能为空")
    return text


def _validate_auxiliary_table(
    proj: Path,
    item: dict[str, Any],
    *,
    registry: list[dict[str, Any]],
    target_column: str | None,
    train_ids: set[str],
    dev_ids: set[str],
    all_primary_ids: set[str],
) -> dict[str, Any]:
    unknown = set(item) - _AUX_KEYS
    if unknown:
        raise ProtocolError(f"auxiliary_table 包含未声明字段: {sorted(unknown)[0]}")
    for req in ("source_id", "kind", "path", "format", "join_key"):
        if not isinstance(item.get(req), str) or not item[req].strip():
            raise ProtocolError(f"auxiliary_table 缺少必需字段: {req}")

    norm_path, src_file = _safe_project_file(proj, item["path"])
    raw_bytes = src_file.read_bytes()
    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_SOURCE_BYTES:
        raise ProtocolError(f"辅助表文件大小不合法: {norm_path}")

    fmt = item["format"]
    adapter = resolve_adapter(src_file, fmt, raw_bytes, registry=registry)
    columns, rows, _types = parse_bytes(src_file, adapter, raw_bytes, project=proj)

    extra_forbidden = item.get("forbidden_columns")
    if extra_forbidden is not None:
        if not isinstance(extra_forbidden, list) or any(not isinstance(c, str) for c in extra_forbidden):
            raise ProtocolError("auxiliary_table forbidden_columns 必须是字符串列表")
    forbidden_cols = {c.strip().casefold() for c in _DEFAULT_LEAKAGE_COLUMNS}
    if isinstance(target_column, str) and target_column.strip():
        forbidden_cols.add(target_column.strip().casefold())
    for c in extra_forbidden or []:
        if c.strip():
            forbidden_cols.add(c.strip().casefold())

    for col in columns:
        if col.strip().casefold() in forbidden_cols:
            raise ProtocolError(f"辅助表包含目标或泄漏列: {col}")

    join_key = item["join_key"]
    if join_key not in columns:
        raise ProtocolError(f"auxiliary_table join_key 不在表列中: {join_key}")

    unique_key = item.get("unique_key", True)
    strict_fk = item.get("strict_fk", True)
    if type(unique_key) is not bool or type(strict_fk) is not bool:
        raise ProtocolError("auxiliary_table unique_key 和 strict_fk 必须是布尔值")

    seen_join_ids: set[str] = set()
    for row in rows:
        norm_id = _normalize_primary_id(row.get(join_key), label=f"auxiliary_table {join_key}")
        if unique_key and norm_id in seen_join_ids:
            raise ProtocolError(f"auxiliary_table join_key 存在重复主键: {norm_id}")
        if strict_fk and norm_id not in all_primary_ids:
            raise ProtocolError(f"auxiliary_table 存在未匹配主数据集的孤儿外键: {norm_id}")
        seen_join_ids.add(norm_id)

    matched_train = len(seen_join_ids & train_ids)
    matched_dev = len(seen_join_ids & dev_ids)
    train_cov = round(matched_train / len(train_ids), 6) if train_ids else 0.0
    dev_cov = round(matched_dev / len(dev_ids), 6) if dev_ids else 0.0

    entry: dict[str, Any] = {
        "source_id": item["source_id"],
        "kind": "auxiliary_table",
        "path": norm_path,
        "format": adapter["id"],
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "byte_length": len(raw_bytes),
        "join_key": join_key,
        "unique_key": unique_key,
        "strict_fk": strict_fk,
        "row_count": len(rows),
        "columns": list(columns),
        "train_coverage": train_cov,
        "dev_coverage": dev_cov,
    }
    if extra_forbidden is not None:
        entry["forbidden_columns"] = list(extra_forbidden)
    note = item.get("source_note")
    if note is not None:
        if not isinstance(note, str) or not note.strip() or len(note) > 500 or "\n" in note:
            raise ProtocolError("source_note 格式不合法")
        entry["source_note"] = note.strip()
    return entry


def _validate_document_evidence(proj: Path, item: dict[str, Any]) -> dict[str, Any]:
    unknown = set(item) - _DOC_KEYS
    if unknown:
        raise ProtocolError(f"document_evidence 包含未声明字段: {sorted(unknown)[0]}")
    for req in ("source_id", "kind", "path", "media_type", "role"):
        if not isinstance(item.get(req), str) or not item[req].strip():
            raise ProtocolError(f"document_evidence 缺少必需字段: {req}")

    media_type = item["media_type"]
    role = item["role"]
    if media_type not in _DOC_MEDIA_TYPES:
        raise ProtocolError(f"document_evidence 不支持的 media_type: {media_type}")
    if role not in _DOC_ROLES:
        raise ProtocolError(f"document_evidence 不支持的 role: {role}")

    norm_path, src_file = _safe_project_file(proj, item["path"])
    suffix = src_file.suffix.lower()
    allowed_suffixes = {
        "text/markdown": {".md", ".markdown"},
        "text/plain": {".txt"},
        "application/json": {".json"},
    }[media_type]
    if suffix not in allowed_suffixes:
        raise ProtocolError(f"document_evidence 文件后缀与 media_type 不匹配: {norm_path}")

    raw_bytes = src_file.read_bytes()
    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_DOCUMENT_BYTES:
        raise ProtocolError(f"document_evidence 文件大小不合法: {norm_path}")

    text = _decode_utf8(raw_bytes)
    _screen_text(text, label=f"document_evidence {norm_path}")
    if media_type == "application/json":
        _loads_strict_json(text, label=f"document_evidence {norm_path}")

    claims = item.get("claims")
    normalized_claims: list[str] | None = None
    if claims is not None:
        if (
            not isinstance(claims, list)
            or len(claims) > MAX_CLAIMS_PER_DOC
            or any(not isinstance(c, str) or not c.strip() or len(c) > 500 for c in claims)
        ):
            raise ProtocolError("document_evidence claims 格式不合法")
        for c in claims:
            _screen_text(c, label="document_evidence claim")
        normalized_claims = [c.strip() for c in claims]

    preview = " ".join(text.strip().split())[:MAX_DOCUMENT_PREVIEW_CHARS]
    entry: dict[str, Any] = {
        "source_id": item["source_id"],
        "kind": "document_evidence",
        "path": norm_path,
        "media_type": media_type,
        "role": role,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "byte_length": len(raw_bytes),
        "preview": preview,
    }
    if normalized_claims is not None:
        entry["claims"] = normalized_claims
    note = item.get("source_note")
    if note is not None:
        if not isinstance(note, str) or not note.strip() or len(note) > 500 or "\n" in note:
            raise ProtocolError("source_note 格式不合法")
        entry["source_note"] = note.strip()
    return entry


def _validate_measurement_telemetry(
    proj: Path,
    item: dict[str, Any],
    *,
    train_ids: set[str],
    dev_ids: set[str],
    all_primary_ids: set[str],
) -> dict[str, Any]:
    unknown = set(item) - _TELEMETRY_KEYS
    if unknown:
        raise ProtocolError(f"measurement_telemetry 包含未声明字段: {sorted(unknown)[0]}")
    for req in ("source_id", "kind", "path", "instrument_id", "units"):
        if not isinstance(item.get(req), str) or not item[req].strip():
            raise ProtocolError(f"measurement_telemetry 缺少必需字段: {req}")

    norm_path, src_file = _safe_project_file(proj, item["path"])
    if src_file.suffix.lower() != ".json":
        raise ProtocolError(f"measurement_telemetry 必须是 .json 文件: {norm_path}")

    raw_bytes = src_file.read_bytes()
    if len(raw_bytes) == 0 or len(raw_bytes) > MAX_TELEMETRY_BYTES:
        raise ProtocolError(f"measurement_telemetry 文件大小不合法: {norm_path}")

    text = _decode_utf8(raw_bytes)
    _screen_text(text, label=f"measurement_telemetry {norm_path}")
    parsed = _loads_strict_json(text, label=f"measurement_telemetry {norm_path}")
    if not isinstance(parsed, (dict, list)):
        raise ProtocolError(f"measurement_telemetry 顶层必须是 JSON 对象或数组: {norm_path}")

    strict_fk = item.get("strict_fk", True)
    if type(strict_fk) is not bool:
        raise ProtocolError("measurement_telemetry strict_fk 必须是布尔值")

    linked_ids = item.get("linked_ids")
    normalized_linked: list[str] | None = None
    if linked_ids is not None:
        if not isinstance(linked_ids, list):
            raise ProtocolError("measurement_telemetry linked_ids 必须是列表")
        normalized_linked = [
            _normalize_primary_id(val, label="measurement_telemetry linked_ids")
            for val in linked_ids
        ]
        if strict_fk:
            for lid in normalized_linked:
                if lid not in all_primary_ids:
                    raise ProtocolError(f"measurement_telemetry linked_ids 包含孤儿外键: {lid}")

    summary_keys = sorted(str(k) for k in parsed.keys()) if isinstance(parsed, dict) else ["array"]
    entry: dict[str, Any] = {
        "source_id": item["source_id"],
        "kind": "measurement_telemetry",
        "path": norm_path,
        "instrument_id": item["instrument_id"].strip(),
        "units": item["units"].strip(),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "byte_length": len(raw_bytes),
        "strict_fk": strict_fk,
        "summary_keys": summary_keys,
    }
    if normalized_linked is not None:
        linked_set = set(normalized_linked)
        entry["linked_count"] = len(normalized_linked)
        entry["train_coverage"] = round(len(linked_set & train_ids) / len(train_ids), 6) if train_ids else 0.0
        entry["dev_coverage"] = round(len(linked_set & dev_ids) / len(dev_ids), 6) if dev_ids else 0.0
    note = item.get("source_note")
    if note is not None:
        if not isinstance(note, str) or not note.strip() or len(note) > 500 or "\n" in note:
            raise ProtocolError("source_note 格式不合法")
        entry["source_note"] = note.strip()
    return entry


def register_multisource_bundle(
    project: Path | str,
    spec: dict[str, Any] | Path | str,
    *,
    allow_existing_seal: bool = True,
) -> dict[str, Any]:
    """Validate and register a `popper.multisource/v1` bundle against a sealed primary dataset."""
    proj = _project_dir(project)
    if type(allow_existing_seal) is not bool:
        raise ProtocolError("allow_existing_seal 必须是布尔值")

    if isinstance(spec, (str, Path)):
        raw_spec_arg = spec.as_posix() if isinstance(spec, Path) else spec
        _norm, spec_file = _safe_project_file(proj, raw_spec_arg)
        spec_bytes = spec_file.read_bytes()
        if len(spec_bytes) == 0 or len(spec_bytes) > MAX_SPEC_BYTES:
            raise ProtocolError("multisource spec 文件大小不合法")
        spec_obj = _loads_strict_json(_decode_utf8(spec_bytes), label="multisource spec")
    elif isinstance(spec, dict):
        spec_obj = spec
    else:
        raise ProtocolError("multisource spec 必须是字典或项目内相对路径")

    if not isinstance(spec_obj, dict) or not {"schema", "primary", "sources"} <= set(spec_obj):
        raise ProtocolError("multisource spec 缺少必需字段")
    unknown_spec = set(spec_obj) - _SPEC_KEYS
    if unknown_spec:
        raise ProtocolError(f"multisource spec 包含未声明字段: {sorted(unknown_spec)[0]}")
    if spec_obj.get("schema") != MANIFEST_SCHEMA:
        raise ProtocolError(f"不支持的 multisource schema: {spec_obj.get('schema')!r}")
    forbidden = _contains_forbidden_keys(spec_obj)
    if forbidden is not None:
        raise ProtocolError(f"multisource spec 包含禁止字段: {forbidden}")

    primary = spec_obj.get("primary")
    if not isinstance(primary, dict):
        raise ProtocolError("multisource spec primary 必须是对象")
    unknown_primary = set(primary) - _PRIMARY_KEYS
    if unknown_primary:
        raise ProtocolError(f"multisource primary 包含未声明字段: {sorted(unknown_primary)[0]}")

    sources_in = spec_obj.get("sources")
    if not isinstance(sources_in, list) or not 1 <= len(sources_in) <= MAX_SOURCES:
        raise ProtocolError(f"multisource sources 必须为 1..{MAX_SOURCES} 项列表")

    seal_path = _safe_intake_path(proj, "holdout-seal.json")
    has_existing_seal = seal_path.exists()
    if has_existing_seal and not allow_existing_seal:
        raise ProtocolError("已存在 holdout-seal.json，且 allow_existing_seal=False")

    primary_raw = primary.get("raw") if primary.get("raw") is not None else primary.get("path")
    if has_existing_seal:
        seal, card, seal_sha, _events = _verify_existing_seal(proj)
        if primary_raw is not None:
            _norm_p, primary_file = _safe_project_file(proj, primary_raw)
            if file_hash(primary_file) != seal["raw_sha256"]:
                raise ProtocolError("primary 原始文件 SHA-256 与已封存 holdout-seal.json 不一致")
        if primary.get("target_column") is not None and card.get("target_column") is not None:
            if primary["target_column"] != card["target_column"]:
                raise ProtocolError("primary target_column 与已封存 data-card.json 不一致")
    else:
        if primary_raw is None:
            raise ProtocolError("首次接入必须在 primary 中提供 raw 文件路径")
        _norm_p, _primary_file = _safe_project_file(proj, primary_raw)
        seal_primary_intake(
            proj,
            raw=_norm_p,
            split_strategy=primary.get("split_strategy", "random"),
            seed=primary.get("seed", 42),
            train_ratio=primary.get("train_ratio", "0.600000"),
            dev_ratio=primary.get("dev_ratio", "0.200000"),
            holdout_ratio=primary.get("holdout_ratio", "0.200000"),
            source_note=primary.get("source_note") or spec_obj.get("source_note") or "multisource primary intake",
            format=primary.get("format"),
            column=primary.get("column"),
            id_column=primary.get("id_column"),
            id_lists=primary.get("id_lists"),
            target_column=primary.get("target_column"),
        )
        seal, card, seal_sha, _events = _verify_existing_seal(proj)

    train_ids = {str(x) for x in seal.get("train_ids", [])}
    dev_ids = {str(x) for x in seal.get("dev_ids", [])}
    holdout_ids = {str(x) for x in seal.get("holdout_ids", [])}
    all_primary_ids = train_ids | dev_ids | holdout_ids
    target_column = (seal.get("split_declaration") or {}).get("target_column") or card.get("target_column")
    registry = load_adapter_registry(proj)

    seen_ids: set[str] = set()
    entries: list[dict[str, Any]] = []
    for item in sources_in:
        if not isinstance(item, dict):
            raise ProtocolError("multisource source 条目必须是对象")
        sid = item.get("source_id")
        if not isinstance(sid, str) or not _SOURCE_ID_RE.fullmatch(sid):
            raise ProtocolError(f"multisource source_id 不合法: {sid!r}")
        if sid in seen_ids:
            raise ProtocolError(f"multisource source_id 重复: {sid}")
        seen_ids.add(sid)

        kind = item.get("kind")
        if kind == "auxiliary_table":
            entry = _validate_auxiliary_table(
                proj,
                item,
                registry=registry,
                target_column=target_column,
                train_ids=train_ids,
                dev_ids=dev_ids,
                all_primary_ids=all_primary_ids,
            )
        elif kind == "document_evidence":
            entry = _validate_document_evidence(proj, item)
        elif kind == "measurement_telemetry":
            entry = _validate_measurement_telemetry(
                proj,
                item,
                train_ids=train_ids,
                dev_ids=dev_ids,
                all_primary_ids=all_primary_ids,
            )
        else:
            raise ProtocolError(f"不支持的 multisource source kind: {kind!r}")
        entries.append(entry)

    entries.sort(key=lambda row: row["source_id"])
    source_hashes_sha256 = _compute_source_hashes_sha256(entries)
    ms_manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "primary_seal_sha256": seal_sha,
        "primary_raw_sha256": seal["raw_sha256"],
        "source_count": len(entries),
        "source_hashes_sha256": source_hashes_sha256,
        "sources": entries,
    }
    if spec_obj.get("source_note") is not None:
        note = spec_obj["source_note"]
        if not isinstance(note, str) or not note.strip() or len(note) > 500 or "\n" in note:
            raise ProtocolError("multisource source_note 格式不合法")
        ms_manifest["source_note"] = note.strip()
    ms_manifest["bundle_sha256"] = compute_bundle_sha256(ms_manifest)

    forbidden = _contains_forbidden_keys(ms_manifest)
    if forbidden is not None:
        raise ProtocolError(f"multisource manifest 包含禁止字段: {forbidden}")

    manifest_path = _safe_intake_path(proj, MANIFEST_FILENAME)
    if manifest_path.exists():
        existing = read_json(manifest_path)
        if (
            isinstance(existing, dict)
            and existing.get("bundle_sha256") == ms_manifest["bundle_sha256"]
            and existing.get("primary_seal_sha256") == ms_manifest["primary_seal_sha256"]
        ):
            verified = verify_multisource_bundle(proj)
            return {
                "status": "reused",
                "intake_dir": ".popper-intake",
                "bundle_sha256": verified["bundle_sha256"],
                "primary_seal_sha256": verified["primary_seal_sha256"],
                "source_count": verified["source_count"],
                "source_hashes_sha256": verified["source_hashes_sha256"],
                "sources": verified["sources"],
            }
        raise ProtocolError("已存在不同内容的多源数据清单，不能覆盖")

    event_payload = {
        "bundle_sha256": ms_manifest["bundle_sha256"],
        "source_count": ms_manifest["source_count"],
        "primary_seal_sha256": ms_manifest["primary_seal_sha256"],
        "source_hashes_sha256": ms_manifest["source_hashes_sha256"],
    }
    db_path = _safe_intake_path(proj, "intake.sqlite")
    log = IntakeLog(db_path)
    try:
        log.append(ms_manifest["bundle_sha256"], "multisource_registered", event_payload)
        _atomic_write_json(manifest_path, ms_manifest)
        log.commit()
    finally:
        log.close()

    return {
        "status": "registered",
        "intake_dir": ".popper-intake",
        "bundle_sha256": ms_manifest["bundle_sha256"],
        "primary_seal_sha256": ms_manifest["primary_seal_sha256"],
        "source_count": ms_manifest["source_count"],
        "source_hashes_sha256": ms_manifest["source_hashes_sha256"],
        "sources": entries,
    }


def verify_multisource_bundle(project: Path | str) -> dict[str, Any]:
    """Verify `.popper-intake/multisource-manifest.json`, source files, and intake ledger."""
    proj = _project_dir(project)
    manifest_path = _safe_intake_path(proj, MANIFEST_FILENAME)
    if not manifest_path.is_file():
        raise ProtocolError("多源数据清单不存在")

    ms_manifest = read_json(manifest_path)
    if not isinstance(ms_manifest, dict):
        raise ProtocolError("multisource-manifest.json 必须是 JSON 对象")
    required_keys = {
        "schema",
        "primary_seal_sha256",
        "primary_raw_sha256",
        "source_count",
        "source_hashes_sha256",
        "sources",
        "bundle_sha256",
    }
    if (
        not required_keys <= set(ms_manifest)
        or set(ms_manifest) - (required_keys | {"source_note"})
        or ms_manifest.get("schema") != MANIFEST_SCHEMA
    ):
        raise ProtocolError("multisource-manifest.json 字段或 schema 不合法")
    forbidden = _contains_forbidden_keys(ms_manifest)
    if forbidden is not None:
        raise ProtocolError(f"multisource-manifest.json 包含禁止字段: {forbidden}")

    seal, card, seal_sha, events = _verify_existing_seal(proj)
    if ms_manifest.get("primary_seal_sha256") != seal_sha:
        raise ProtocolError("multisource-manifest.json primary_seal_sha256 与 holdout-seal.json 不一致")
    if ms_manifest.get("primary_raw_sha256") != seal["raw_sha256"]:
        raise ProtocolError("multisource-manifest.json primary_raw_sha256 与 holdout-seal.json 不一致")

    sources = ms_manifest.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ProtocolError("multisource-manifest.json sources 必须为非空列表")

    train_ids = {str(x) for x in seal.get("train_ids", [])}
    dev_ids = {str(x) for x in seal.get("dev_ids", [])}
    holdout_ids = {str(x) for x in seal.get("holdout_ids", [])}
    all_primary_ids = train_ids | dev_ids | holdout_ids
    target_column = (seal.get("split_declaration") or {}).get("target_column") or card.get("target_column")
    registry = load_adapter_registry(proj)

    seen_ids: set[str] = set()
    for s in sources:
        if not isinstance(s, dict):
            raise ProtocolError("multisource-manifest.json source 条目不合法")
        sid = s.get("source_id")
        if not isinstance(sid, str) or not _SOURCE_ID_RE.fullmatch(sid) or sid in seen_ids:
            raise ProtocolError(f"multisource source_id 非法或重复: {sid!r}")
        seen_ids.add(sid)

        norm_path, src_file = _safe_project_file(proj, s.get("path"))
        if norm_path != s.get("path"):
            raise ProtocolError(f"multisource 路径未规范化: {s.get('path')!r}")
        raw_bytes = src_file.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != s.get("sha256"):
            raise ProtocolError(f"多源数据文件已被篡改: {norm_path}")
        if s.get("byte_length") != len(raw_bytes):
            raise ProtocolError(f"多源数据文件字节数变化: {norm_path}")

        kind = s.get("kind")
        if kind == "auxiliary_table":
            revalidated = _validate_auxiliary_table(
                proj,
                {
                    "source_id": sid,
                    "kind": kind,
                    "path": norm_path,
                    "format": s.get("format"),
                    "join_key": s.get("join_key"),
                    "unique_key": s.get("unique_key", True),
                    "strict_fk": s.get("strict_fk", True),
                    **({"forbidden_columns": s["forbidden_columns"]} if "forbidden_columns" in s else {}),
                    **({"source_note": s["source_note"]} if "source_note" in s else {}),
                },
                registry=registry,
                target_column=target_column,
                train_ids=train_ids,
                dev_ids=dev_ids,
                all_primary_ids=all_primary_ids,
            )
            if revalidated != s:
                raise ProtocolError(f"辅助表内容或统计摘要与清单不一致: {norm_path}")
        elif kind == "document_evidence":
            revalidated = _validate_document_evidence(
                proj,
                {
                    "source_id": sid,
                    "kind": kind,
                    "path": norm_path,
                    "media_type": s.get("media_type"),
                    "role": s.get("role"),
                    **({"claims": s["claims"]} if "claims" in s else {}),
                    **({"source_note": s["source_note"]} if "source_note" in s else {}),
                },
            )
            if revalidated != s:
                raise ProtocolError(f"文档证据内容与清单不一致: {norm_path}")
        elif kind == "measurement_telemetry":
            text = _decode_utf8(raw_bytes)
            _screen_text(text, label=f"measurement_telemetry {norm_path}")
            parsed = _loads_strict_json(text, label=f"measurement_telemetry {norm_path}")
            expected_keys = sorted(str(k) for k in parsed.keys()) if isinstance(parsed, dict) else ["array"]
            if expected_keys != s.get("summary_keys"):
                raise ProtocolError(f"测量遥测摘要键与清单不一致: {norm_path}")
        else:
            raise ProtocolError(f"multisource-manifest.json 未知 source kind: {kind!r}")

    if ms_manifest.get("source_count") != len(sources):
        raise ProtocolError("multisource-manifest.json source_count 不一致")

    recomputed_source_hashes = _compute_source_hashes_sha256(sources)
    if ms_manifest.get("source_hashes_sha256") != recomputed_source_hashes:
        raise ProtocolError("multisource-manifest.json source_hashes_sha256 校验失败")

    recomputed_bundle_sha = compute_bundle_sha256(ms_manifest)
    if ms_manifest.get("bundle_sha256") != recomputed_bundle_sha:
        raise ProtocolError("multisource-manifest.json bundle_sha256 校验失败")

    ms_events = [ev for ev in events if ev["event_type"] == "multisource_registered"]
    if not ms_events:
        raise ProtocolError("intake.sqlite 缺少 multisource_registered 事件")
    latest = ms_events[-1]
    expected_event_payload = {
        "bundle_sha256": recomputed_bundle_sha,
        "source_count": len(sources),
        "primary_seal_sha256": seal_sha,
        "source_hashes_sha256": recomputed_source_hashes,
    }
    if latest["entity_id"] != recomputed_bundle_sha or latest["payload"] != expected_event_payload:
        raise ProtocolError("multisource-manifest.json 与 intake.sqlite multisource_registered 事件不一致")

    return {
        "ok": True,
        "schema": MANIFEST_SCHEMA,
        "bundle_sha256": recomputed_bundle_sha,
        "primary_seal_sha256": seal_sha,
        "source_count": len(sources),
        "source_hashes_sha256": recomputed_source_hashes,
        "sources": sources,
    }


def import_multisource_events(store: Any, project: Path | str) -> dict[str, Any]:
    """Verify multisource bundle and idempotently import dataset events into ResearchStore."""
    proj = _project_dir(project)
    manifest_path = _safe_intake_path(proj, MANIFEST_FILENAME)
    existing_rows = {
        (row[0], row[1], row[2])
        for row in store._conn.execute(
            "SELECT entity_id, event_type, payload FROM events WHERE kind = 'dataset'"
        ).fetchall()
    }
    if not manifest_path.exists():
        return {
            "status": "absent",
            "imported": 0,
            "total_dataset_events": len(existing_rows),
        }

    verified = verify_multisource_bundle(proj)
    db_path = _safe_intake_path(proj, "intake.sqlite")
    all_intake_events = _read_intake_events_readonly(db_path)

    pending = [
        item for item in all_intake_events
        if (
            item["entity_id"],
            item["event_type"],
            json.dumps(item["payload"], ensure_ascii=False, sort_keys=True),
        ) not in existing_rows
    ]
    if not pending:
        report = store.verify()
        if not report["ok"]:
            raise ProtocolError("多源接入事件链与研究库不一致")
        return {
            "status": "reused",
            "imported": 0,
            "total_dataset_events": len(existing_rows),
            "bundle_sha256": verified["bundle_sha256"],
        }

    def _do() -> None:
        for item in pending:
            store._append(
                "dataset",
                item["entity_id"],
                item["event_type"],
                item["payload"],
                "research_store",
            )
        report = store.verify()
        if not report["ok"]:
            raise ProtocolError("多源接入事件链与研究库不一致")

    store._transaction(_do)
    total = store._conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'dataset'").fetchone()[0]
    return {
        "status": "imported",
        "imported": len(pending),
        "total_dataset_events": int(total),
        "bundle_sha256": verified["bundle_sha256"],
    }


def summarize_multisource_for_context(project: Path | str | None) -> dict[str, Any] | None:
    """Read-only summary of verified multisource registration for ResearchRuntime.context()."""
    if project is None:
        return None
    proj_raw = Path(project)
    if proj_raw.is_symlink():
        raise ProtocolError("项目路径不允许符号链接")
    if not proj_raw.exists() or not proj_raw.is_dir():
        return None
    intake_dir = proj_raw / ".popper-intake"
    if intake_dir.is_symlink():
        raise ProtocolError("多源接入路径不允许符号链接: .popper-intake")
    if not intake_dir.exists():
        return None
    manifest_path = _safe_intake_path(proj_raw, MANIFEST_FILENAME)
    if not manifest_path.exists():
        return None

    verified = verify_multisource_bundle(proj_raw)
    sources_summary = []
    for s in verified["sources"]:
        item: dict[str, Any] = {
            "source_id": s["source_id"],
            "kind": s["kind"],
            "path": s["path"],
            "sha256": s["sha256"],
            "byte_length": s["byte_length"],
        }
        if s["kind"] == "auxiliary_table":
            item.update({
                "format": s["format"],
                "join_key": s["join_key"],
                "row_count": s["row_count"],
                "columns": s["columns"],
                "train_coverage": s["train_coverage"],
                "dev_coverage": s["dev_coverage"],
            })
        elif s["kind"] == "document_evidence":
            item.update({
                "media_type": s["media_type"],
                "role": s["role"],
                "preview": s["preview"],
            })
        elif s["kind"] == "measurement_telemetry":
            item.update({
                "instrument_id": s["instrument_id"],
                "units": s["units"],
                "summary_keys": s["summary_keys"],
            })
        sources_summary.append(item)

    return {
        "schema": MANIFEST_SCHEMA,
        "bundle_sha256": verified["bundle_sha256"],
        "primary_seal_sha256": verified["primary_seal_sha256"],
        "source_count": verified["source_count"],
        "sources": sources_summary,
    }


__all__ = [
    "MANIFEST_FILENAME",
    "MANIFEST_SCHEMA",
    "compute_bundle_sha256",
    "import_multisource_events",
    "register_multisource_bundle",
    "summarize_multisource_for_context",
    "verify_multisource_bundle",
]
