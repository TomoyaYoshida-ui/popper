"""Deterministic, locally verifiable bindings from Research Claims to prose.

This is an evidence appendix, not a scientific manuscript or portable replay.
The original ResearchStore and source artifacts remain the authority.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Literal

from ..core import (EVALUATORS, ProtocolError, digest, file_hash, inside,
                    canonical, read_json, write_json)
from ..eventlog import GENESIS_HASH, verify_hash_chain
from ..storage import SQLiteStorageAdapter
from .evaluation_service import scoring_code_hash
from .diagnostics import load_diagnostics
from .readout import read_research_state
from .revisions import RevisionStore
from .store import ResearchStore
from .claim_projection import (
    LIVENESS_STATES,
    claim_verdict,
    compute_claim_liveness,
    project_claim,
)


_VERDICTS = {
    "supported_in_scope": "在预注册确认范围内达到最小有意义效应",
    "not_supported_in_scope": "在预注册确认范围内未达到最小有意义效应",
    "boundary_supported_in_scope": "整体效应未过阈值，但预注册切片支持存在边界",
    "boundary_not_supported_in_scope": "未确认预注册切片边界",
}


def _derive(project_dir, run_dir):
    project, run = Path(project_dir).resolve(), Path(run_dir).resolve()
    manifest_path = run / "research.json"
    if not manifest_path.is_file() or not (run / "research.sqlite").is_file():
        raise ProtocolError("研究证据导出需要已登记的 Research Run")
    manifest = read_json(manifest_path)
    if Path(manifest.get("project", "")).resolve() != project:
        raise ProtocolError("Research Run 未绑定当前项目")
    store = ResearchStore(run / "research.sqlite", readonly=True)
    try:
        audit = store.verify()
        if not audit["ok"]:
            raise ProtocolError(f"研究证据完整性校验失败: {audit['reason']}")
        cursor = store.event_cursor()
        study_id = manifest["study_id"]
        study = store.get("study", study_id)
        if study is None:
            raise ProtocolError("研究证据缺少 Study")
        if study["status"] not in {"concluded", "budget_exhausted"}:
            raise ProtocolError("Study 尚未终结，不能导出最终证据附录")
        try:
            scope = json.loads(study["scope"])
        except (KeyError, TypeError, ValueError):
            raise ProtocolError("Study 缺少可核验的研究登记范围") from None
        if (not isinstance(scope, dict) or scope.get("project") != str(project)
                or scope.get("manifest_sha256") != file_hash(manifest_path)):
            raise ProtocolError("Research manifest 与 Study 冻结登记不一致")
        if manifest.get("scoring_code_sha256") != scoring_code_hash():
            raise ProtocolError("独立计分代码与冻结研究版本不一致")
        evaluator_id = manifest.get("scorer_id")
        if (evaluator_id not in EVALUATORS
                or manifest.get("scorer_hash") != digest(EVALUATORS[evaluator_id])):
            raise ProtocolError("领域评估器与冻结研究版本不一致")
        identity = manifest.get("input_identity", {})
        hashes = identity.get("input_hashes") if isinstance(identity, dict) else None
        if not isinstance(hashes, dict) or not hashes:
            raise ProtocolError("研究输入缺少冻结摘要")
        for name, expected in hashes.items():
            try:
                current_hash = file_hash(inside(project, name))
            except (OSError, TypeError, ValueError):
                raise ProtocolError(f"已登记研究输入不可读: {name}") from None
            if current_hash != expected:
                raise ProtocolError(f"已登记研究输入发生变化: {name}")
        claims = [row for row in store.list_with_ids("claim")
                  if row["study_id"] == study_id]
        if not claims:
            raise ProtocolError("研究尚无独立确认 Claim，不能生成证据附录")
        bindings = []
        for claim in sorted(claims, key=lambda row: row["entity_id"]):
            claim = project_claim(claim, store.list('judgment'))
            if claim["status"] not in _VERDICTS:
                raise ProtocolError("研究 Claim 裁定状态不受支持")
            sources = []
            for observation_id in claim["observation_refs"]:
                observation = store.get("observation", observation_id)
                if observation is None or observation["study_id"] != study_id:
                    raise ProtocolError("Claim 引用的 Observation 缺失或跨 Study")
                sources.append({
                    "observation_id": observation_id,
                    "run_id": observation["run_id"],
                    "scope": observation["scope"],
                    "value": observation["value"],
                    "unit": observation["unit"],
                    "uncertainty": observation["uncertainty"],
                    "artifact_sha256": observation["artifact_sha256"],
                    "selector": observation["selector"],
                })
            core = {
                "claim_id": claim["entity_id"], "status": claim["status"],
                "verdict": claim_verdict(claim),
                **{key: claim[key] for key in ('scientific_status', 'judgment_ref',
                    'effect_type', 'effect_unit', 'effect_value', 'threshold', 'ci95',
                    'descriptive_status', 'conclusion_basis')},
                "scope": claim["scope"],
                "metric": claim["metric"],
                "metric_direction": claim["metric_direction"],
                "oriented_delta": claim["oriented_delta"],
                "min_meaningful_effect": claim["min_meaningful_effect"],
                "slice_effects": claim.get("slice_effects", []),
                "design_id": claim["design_id"],
                "decision_id": claim["decision_id"],
                "observation_refs": claim["observation_refs"],
                "sources": sources,
                "receipt_sha256": claim.get("receipt_sha256"),
                "trust": claim.get("trust", "separate_process_same_account"),
                "limitations": claim["limitations"],
            }
            bindings.append({"binding_id": "EB-" + digest(core)[:24], **core})
        projection = read_research_state(run)
        if (not projection.get("ok")
                or not projection["experiment_graph"]["integrity"]["ok"]):
            raise ProtocolError("研究来源图不完整，不能生成证据附录")
        if store.event_cursor() != cursor:
            raise ProtocolError("研究在证据导出期间发生变化，请重试")
        return {
            "schema_version": "1.0", "kind": "research_evidence_bindings",
            "verification_level": "local_research_store_and_source_artifacts",
            "study_id": study_id, "study_state_version": study["state_version"],
            "research_manifest_sha256": file_hash(manifest_path),
            "bindings": bindings,
            "limitations": ["not_a_portable_reproduction_package",
                            "not_an_institutionally_independent_review",
                            "not_a_reviewed_manuscript"],
        }
    finally:
        store.close()


def _markdown(bundle):
    lines = ["# 研究证据附录", "",
             "> 从已验证的 Research Claim 与 Observation 确定性生成；不是人工审校稿件、"
             "机构独立复核或便携复现实验。", "",
             f"Study：`{bundle['study_id']}`；状态版本：{bundle['study_state_version']}", ""]
    for item in bundle["bindings"]:
        lines.extend([
            f"## Claim `{item['claim_id']}`", "",
            f"{item['verdict']}。效应 `{item['effect_type']}` 为 "
            f"`{item['effect_value']!r}` `{item['effect_unit']}`，登记阈值 "
            f"`{item['threshold']!r}`，95% 区间 `{item['ci95']!r}`。", "",
            f"历史描述性阈值记录：`{item['descriptive_status']}`；不作为科学支持判据。", "",
            f"适用范围：`{item['scope']}`；设计：`{item['design_id']}`；"
            f"决策：`{item['decision_id']}`。", "",
            "证据绑定：", "",
        ])
        for source in item["sources"]:
            lines.append(f"- `{source['observation_id']}` / `{source['run_id']}` "
                         f"/ `{source['scope']}`：`{source['value']!r}` "
                         f"（制品 SHA-256 `{source['artifact_sha256']}`，"
                         f"selector `{source['selector']}`）")
        if item["slice_effects"]:
            lines.extend(["", "预注册切片方向统一效应：", ""])
            for row in item["slice_effects"]:
                lines.append(f"- `{row['slice_id']}`：`{row['oriented_delta']!r}`")
        if item["receipt_sha256"]:
            lines.extend(["", f"签名回执 SHA-256：`{item['receipt_sha256']}`；"
                          f"信任级别：`{item['trust']}`。"])
        lines.extend(["", "限制：不证明机制，不自动推广到预注册范围之外。", "",
                      f"绑定 ID：`{item['binding_id']}`。", ""])
    return "\n".join(lines)


def render_research_evidence(
    project_dir,
    run_dir,
    *,
    draft_mode: Literal["concluded", "in_progress_live"] = "concluded",
):
    """Return a checked, read-only appendix for an explicit workbench download."""
    if draft_mode not in {"concluded", "in_progress_live"}:
        raise ProtocolError("draft_mode 必须为 'concluded' 或 'in_progress_live'")
    if draft_mode == "in_progress_live":
        bundle = compile_live_evidence(
            project_dir, run_dir, draft_mode="in_progress_live"
        )
        return {
            "bundle": bundle,
            "json_text": canonical(bundle) + "\n",
            "markdown": _live_markdown(bundle),
        }
    bundle = _derive(project_dir, run_dir)
    return {"bundle": bundle, "json_text": canonical(bundle) + "\n",
            "markdown": _markdown(bundle)}


def export_research_evidence(project_dir, run_dir, out_dir):
    """Write an immutable-by-policy evidence appendix into a new directory."""
    bundle = _derive(project_dir, run_dir)
    target = Path(out_dir).absolute()
    if target.exists():
        raise ProtocolError("证据附录输出目录已存在，不能覆盖")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="popper-evidence-", dir=target.parent) as staged:
        staging = Path(staged)
        write_json(staging / "research-evidence.json", bundle)
        (staging / "research-evidence.md").write_text(
            _markdown(bundle), encoding="utf-8")
        if target.exists():
            raise ProtocolError("证据附录输出目录在生成期间被创建")
        staging.rename(target)
    return {"status": "exported", "output_dir": str(target),
            "claim_count": len(bundle["bindings"]),
            "verification_level": bundle["verification_level"]}


def verify_research_evidence(project_dir, run_dir, out_dir):
    """Fail closed if the appendix or its original research evidence changed."""
    target = Path(out_dir)
    path, markdown = target / "research-evidence.json", target / "research-evidence.md"
    if (not target.is_dir() or path.is_symlink() or markdown.is_symlink()
            or not path.is_file() or not markdown.is_file()
            or {item.name for item in target.iterdir()} !=
               {"research-evidence.json", "research-evidence.md"}):
        raise ProtocolError("证据附录缺少 JSON 或 Markdown 文件")
    expected = _derive(project_dir, run_dir)
    try:
        recorded = read_json(path)
        rendered = markdown.read_text(encoding="utf-8")
    except (OSError, ValueError, UnicodeError):
        raise ProtocolError("证据附录不可读或格式损坏") from None
    if recorded != expected or rendered != _markdown(expected):
        raise ProtocolError("证据附录与当前权威研究状态不一致")
    return {"ok": True, "claim_count": len(expected["bindings"]),
            "verification_level": expected["verification_level"]}


def _resolve_input_hash_path(project: Path, name: str, *, is_v2: bool) -> Path | None:
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        candidate = inside(project, name)
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    except (OSError, TypeError, ValueError, ProtocolError):
        pass
    if is_v2 and "/" not in name and "\\" not in name and ".." not in name:
        matches: list[Path] = []
        queue: list[tuple[Path, int]] = [(project, 0)]
        while queue:
            cur, depth = queue.pop(0)
            if cur.is_symlink():
                continue
            try:
                children = sorted(cur.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for entry in children:
                if entry.is_symlink():
                    continue
                if entry.is_file() and entry.name == name:
                    matches.append(entry)
                elif entry.is_dir() and depth < 3 and not entry.name.startswith(".popper"):
                    queue.append((entry, depth + 1))
        if len(matches) == 1:
            return matches[0]
    return None


def _has_sqlite_table(conn, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _read_sidecar_rows(conn, study_id: str) -> tuple[list[dict], list[dict], list[dict]]:
    diag_rows: list[dict] = []
    if _has_sqlite_table(conn, "diagnostic_sidecar"):
        for r in conn.execute(
            "SELECT diag_id, study_id, run_id, design_id, hypothesis_id, "
            "hypothesis_version, source_split, artifact_sha256, summary_json, created_seq "
            "FROM diagnostic_sidecar WHERE study_id = ? ORDER BY created_seq, diag_id",
            (study_id,),
        ):
            diag_rows.append({
                "diag_id": r[0],
                "study_id": r[1],
                "run_id": r[2],
                "design_id": r[3],
                "hypothesis_id": r[4],
                "hypothesis_version": r[5],
                "source_split": r[6],
                "artifact_sha256": r[7],
                "summary": json.loads(r[8]),
                "created_seq": r[9],
            })
    lineage_rows: list[dict] = []
    if _has_sqlite_table(conn, "lineage_sidecar"):
        for r in conn.execute(
            "SELECT edge_id, study_id, source_kind, source_id, relation, "
            "target_kind, target_id, metadata_json, created_seq "
            "FROM lineage_sidecar WHERE study_id = ? ORDER BY created_seq, edge_id",
            (study_id,),
        ):
            lineage_rows.append({
                "edge_id": r[0],
                "study_id": r[1],
                "source_kind": r[2],
                "source_id": r[3],
                "relation": r[4],
                "target_kind": r[5],
                "target_id": r[6],
                "metadata": json.loads(r[7]),
                "created_seq": r[8],
            })
    failure_rows: list[dict] = []
    if _has_sqlite_table(conn, "failure_mode_ledger"):
        for r in conn.execute(
            "SELECT pattern_id, study_id, hypothesis_id, hypothesis_version, "
            "design_id, revision_id, source_split, failure_kind, signature_hash, "
            "pattern_json, evidence_refs_json, diagnostic_refs_json, created_seq "
            "FROM failure_mode_ledger WHERE study_id = ? ORDER BY created_seq, pattern_id",
            (study_id,),
        ):
            failure_rows.append({
                "pattern_id": r[0],
                "study_id": r[1],
                "hypothesis_id": r[2],
                "hypothesis_version": r[3],
                "design_id": r[4],
                "revision_id": r[5],
                "source_split": r[6],
                "failure_kind": r[7],
                "signature_hash": r[8],
                "pattern": json.loads(r[9]),
                "evidence_refs": json.loads(r[10]),
                "diagnostic_refs": json.loads(r[11]),
                "created_seq": r[12],
            })
    return diag_rows, lineage_rows, failure_rows


def _load_study_snapshot_from_conn(conn, study_id: str) -> dict:
    entities = {
        "hypothesis": [],
        "design": [],
        "run": [],
        "observation": [],
        "decision": [],
        "claim": [],
        "judgment": [],
    }
    study = None
    for kind, entity_id, status, payload, seq in conn.execute(
        "SELECT kind, entity_id, status, payload, updated_seq FROM snapshots "
        "ORDER BY updated_seq, entity_id"
    ):
        data = json.loads(payload)
        if kind == "study":
            if entity_id == study_id:
                data["status"] = status
                data["entity_id"] = entity_id
                study = data
            continue
        if kind not in entities or data.get("study_id") != study_id:
            continue
        data["status"] = status
        data["entity_id"] = entity_id
        data["_updated_seq"] = seq
        entities[kind].append(data)

    hypothesis_events = []
    for seq, entity_id, event_type, payload in conn.execute(
        "SELECT seq, entity_id, event_type, payload FROM events "
        "WHERE kind = 'hypothesis' AND event_type IN ('created', 'revised') "
        "ORDER BY seq"
    ):
        data = json.loads(payload)
        if data.get("study_id") != study_id:
            continue
        hypothesis_events.append({
            "hypothesis_id": entity_id,
            "version": data.get("version"),
            "parent_version": data.get("parent_version"),
            "origin": event_type,
            "seq": seq,
        })

    row = conn.execute(
        "SELECT version FROM study_versions WHERE study_id = ?",
        (study_id,),
    ).fetchone()
    state_version = row[0] if row else None
    diag_sidecars, lineage_edges, failure_modes = _read_sidecar_rows(conn, study_id)
    return {
        "study": study,
        "state_version": state_version,
        "entities": entities,
        "hypothesis_events": hypothesis_events,
        "diag_sidecars": diag_sidecars,
        "lineage_edges": lineage_edges,
        "failure_modes": failure_modes,
    }


def _compile_from_snapshot_data(
    *,
    study_id: str,
    study: dict | None,
    state_version: int | None,
    manifest: dict,
    manifest_sha256: str,
    entities: dict,
    hypothesis_events: list[dict],
    lineage_edges: list[dict],
    failure_modes: list[dict],
    diagnostics: list[dict],
    revision_manifests: dict[str, dict],
    split_confirmation: dict | None,
    integrity_ok: bool,
    integrity_reason: str | None,
    draft_mode: str,
) -> dict:
    hypotheses = entities["hypothesis"]
    designs = entities["design"]
    runs = entities["run"]
    observations = entities["observation"]
    claims = entities["claim"]
    judgments = entities["judgment"]

    hyp_by_id = {h["entity_id"]: h for h in hypotheses}
    design_by_id = {d["entity_id"]: d for d in designs}
    run_by_id = {r["entity_id"]: r for r in runs}
    obs_by_id = {o["entity_id"]: o for o in observations}

    # 1. Hypothesis version & evolution staleness maps
    latest_hyp_version: dict[str, int] = {}
    for h in hypotheses:
        hid = h["entity_id"]
        ver = h.get("version")
        if type(ver) is int:
            latest_hyp_version[hid] = max(latest_hyp_version.get(hid, ver), ver)
    for ev in hypothesis_events:
        hid = ev.get("hypothesis_id")
        ver = ev.get("version")
        if hid and type(ver) is int:
            latest_hyp_version[hid] = max(latest_hyp_version.get(hid, ver), ver)

    evolved_hypotheses: set[str] = set()
    revised_from_versions: set[tuple[str, int]] = set()
    for edge in lineage_edges:
        rel = edge.get("relation")
        src = edge.get("source_id")
        tgt = edge.get("target_id")
        meta = edge.get("metadata") or {}
        if not isinstance(src, str):
            continue
        if rel == "evolved_to" and isinstance(tgt, str) and tgt != src:
            evolved_hypotheses.add(src)
        elif rel == "revised_to":
            if isinstance(tgt, str) and tgt != src:
                evolved_hypotheses.add(src)
            elif isinstance(meta, dict) and type(meta.get("from_version")) is int:
                revised_from_versions.add((src, meta["from_version"]))

    def _hyp_stale_reasons(hid: str | None, hver: int | None) -> list[str]:
        reasons: list[str] = []
        if not hid:
            return reasons
        if hid in evolved_hypotheses:
            reasons.append(f"假设 {hid} 已演化出后续假设")
        if type(hver) is int and latest_hyp_version.get(hid, hver) > hver:
            reasons.append(f"假设 {hid} v{hver} 已被 v{latest_hyp_version[hid]} 替代")
        if type(hver) is int and (hid, hver) in revised_from_versions:
            reasons.append(f"假设 {hid} v{hver} 已被修订")
        return reasons

    # 2. CodeRevision staleness & dirty source tree maps
    stale_revisions: dict[str, list[str]] = {}

    def _mark_rev_stale(rev_id: str | None, reason: str) -> None:
        if not rev_id:
            return
        bucket = stale_revisions.setdefault(rev_id, [])
        if reason not in bucket:
            bucket.append(reason)

    for rev_id, rev in sorted(revision_manifests.items()):
        identity = rev.get("identity") or {}
        parent = identity.get("parent_revision_id")
        if isinstance(parent, str) and parent:
            _mark_rev_stale(parent, f"代码修订 {parent} 已被子修订 {rev_id} 替代")
        sc = identity.get("source_control")
        if isinstance(sc, dict) and sc.get("source_files_clean") is False:
            _mark_rev_stale(rev_id, f"代码修订 {rev_id} 存在未提交脏工作区改动")

    for edge in lineage_edges:
        if edge.get("relation") == "mutated_to":
            src = edge.get("source_id")
            tgt = edge.get("target_id")
            if isinstance(src, str) and isinstance(tgt, str) and tgt != src:
                _mark_rev_stale(src, f"代码修订 {src} 已被 {tgt} 替代")

    # Group runs by design_id (ordered by updated_seq) and non-control hypothesis_id
    revs_by_design_runs: dict[str, list[str]] = {}
    revs_by_noncontrol_hyp_runs: dict[str, list[str]] = {}
    referenced_revs: set[str] = set()
    for run in runs:
        rev_id = run.get("revision_id")
        if not isinstance(rev_id, str) or not rev_id:
            continue
        referenced_revs.add(rev_id)
        did = run.get("design_id")
        if isinstance(did, str) and did:
            lst = revs_by_design_runs.setdefault(did, [])
            if not lst or lst[-1] != rev_id:
                lst.append(rev_id)
        design = design_by_id.get(did) if did else None
        if design is not None:
            is_control = design.get("interventions") == [design.get("control")]
            hid = design.get("hypothesis_id")
            if not is_control and isinstance(hid, str) and hid:
                hlst = revs_by_noncontrol_hyp_runs.setdefault(hid, [])
                if not hlst or hlst[-1] != rev_id:
                    hlst.append(rev_id)

    for did, rev_list in revs_by_design_runs.items():
        if len(rev_list) > 1:
            latest_rev = rev_list[-1]
            for old_rev in rev_list[:-1]:
                if old_rev != latest_rev:
                    _mark_rev_stale(old_rev, f"设计 {did} 已有更新代码修订 {latest_rev}")

    for hid, rev_list in revs_by_noncontrol_hyp_runs.items():
        if len(rev_list) > 1:
            latest_rev = rev_list[-1]
            for old_rev in rev_list[:-1]:
                if old_rev != latest_rev:
                    _mark_rev_stale(old_rev, f"假设 {hid} 已有更新代码修订 {latest_rev}")

    # Also catch un-executed newer CodeRevisions for same design_id
    revs_by_design_manifest: dict[str, list[str]] = {}
    for rev_id, rev in sorted(revision_manifests.items()):
        did = (rev.get("identity") or {}).get("design_id")
        if isinstance(did, str) and did:
            revs_by_design_manifest.setdefault(did, []).append(rev_id)
    for did, all_revs in revs_by_design_manifest.items():
        unrun = [r for r in all_revs if r not in referenced_revs]
        if unrun:
            for run_rev in revs_by_design_runs.get(did, []):
                _mark_rev_stale(run_rev, f"设计 {did} 存在更新的未运行代码修订 {unrun[-1]}")

    # 3. Execution failures
    failed_runs: set[str] = {
        r["entity_id"]
        for r in runs
        if r.get("status") in {"implementation_failed", "infrastructure_failed", "cancelled"}
    }
    failed_revs: set[str] = set()
    for diag in diagnostics:
        efm = diag.get("execution_failure_mode")
        if isinstance(efm, dict) and efm.get("error_type") != "unsupported_task_shape":
            if isinstance(diag.get("run_id"), str) and diag["run_id"]:
                failed_runs.add(diag["run_id"])
    for fm in failure_modes:
        if fm.get("failure_kind") in {"execution_failure", "non_finite_residual"}:
            if isinstance(fm.get("revision_id"), str) and fm["revision_id"]:
                failed_revs.add(fm["revision_id"])

    # 4. Concluded bindings
    liveness_by_id: dict[str, str] = {}
    if not integrity_ok:
        liveness_by_id["__global__"] = "integrity_locked"

    repeat_vals = manifest.get("repeat_values", manifest.get("seeds", []))
    concluded_bindings: list[dict] = []
    claim_liveness_for_obs: dict[str, str] = {}

    for raw_claim in sorted(claims, key=lambda row: row["entity_id"]):
        claim = project_claim(
            raw_claim,
            judgments,
            observations=observations,
            repeat_values=repeat_vals,
            split_confirmation=split_confirmation,
        )
        claim_id = claim["entity_id"]
        sources = []
        rev_ids: list[str] = []
        run_ids: list[str] = []
        for observation_id in claim.get("observation_refs") or []:
            obs = obs_by_id.get(observation_id)
            if obs is None:
                continue
            run_id = obs.get("run_id")
            if isinstance(run_id, str) and run_id not in run_ids:
                run_ids.append(run_id)
            run_row = run_by_id.get(run_id)
            rev_id = run_row.get("revision_id") if run_row else None
            if isinstance(rev_id, str) and rev_id and rev_id not in rev_ids:
                rev_ids.append(rev_id)
            sources.append({
                "observation_id": observation_id,
                "run_id": run_id,
                "scope": obs.get("scope"),
                "value": obs.get("value"),
                "unit": obs.get("unit"),
                "uncertainty": obs.get("uncertainty"),
                "artifact_sha256": obs.get("artifact_sha256"),
                "selector": obs.get("selector"),
            })

        hid = claim.get("hypothesis_id")
        hver = claim.get("hypothesis_version")
        did = claim.get("design_id")
        diag_refs = sorted({
            d["diag_id"]
            for d in diagnostics
            if (d.get("hypothesis_id") == hid and d.get("hypothesis_version") == hver)
            or d.get("design_id") == did
            or d.get("run_id") in set(run_ids)
        })

        stale_reasons = _hyp_stale_reasons(hid, hver)
        for rev_id in rev_ids:
            stale_reasons.extend(stale_revisions.get(rev_id, []))
        stale_reasons = list(dict.fromkeys(stale_reasons))
        exec_failed = any(rid in failed_runs for rid in run_ids) or any(
            rev_id in failed_revs for rev_id in rev_ids
        )
        liveness = compute_claim_liveness(
            claim,
            integrity_ok=integrity_ok,
            is_stale=bool(stale_reasons),
            execution_failed=exec_failed,
        )
        liveness_reasons = list(stale_reasons)
        if not integrity_ok and integrity_reason:
            liveness_reasons.insert(0, integrity_reason)
        elif liveness == "invalidated_refuted":
            liveness_reasons.insert(0, "结论未通过确认阈值或已被独立证据反驳")
        elif liveness == "invalidated_inconclusive":
            liveness_reasons.insert(0, "独立证据不足以支持该主张")

        liveness_by_id[claim_id] = liveness
        for observation_id in claim.get("observation_refs") or []:
            claim_liveness_for_obs[observation_id] = liveness

        core = {
            "claim_id": claim_id,
            "status": claim["status"],
            "verdict": claim_verdict(claim),
            **{
                key: claim[key]
                for key in (
                    "scientific_status",
                    "judgment_ref",
                    "effect_type",
                    "effect_unit",
                    "effect_value",
                    "threshold",
                    "ci95",
                    "descriptive_status",
                    "conclusion_basis",
                )
            },
            "scope": claim["scope"],
            "metric": claim["metric"],
            "metric_direction": claim["metric_direction"],
            "oriented_delta": claim["oriented_delta"],
            "min_meaningful_effect": claim["min_meaningful_effect"],
            "slice_effects": claim.get("slice_effects", []),
            "design_id": did,
            "decision_id": claim["decision_id"],
            "observation_refs": claim["observation_refs"],
            "sources": sources,
            "receipt_sha256": claim.get("receipt_sha256"),
            "trust": claim.get("trust", "separate_process_same_account"),
            "limitations": claim["limitations"],
        }
        concluded_bindings.append({
            "binding_id": "EB-" + digest(core)[:24],
            **core,
            "hypothesis_id": hid,
            "hypothesis_version": hver,
            "compiled_sentence": claim.get("compiled_sentence"),
            "sentence_sha256": claim.get("sentence_sha256"),
            "revision_ids": rev_ids,
            "diagnostic_refs": diag_refs,
            "liveness": liveness,
            "liveness_reasons": liveness_reasons,
            "confirmation_ready": liveness == "valid",
        })

    # 5. Live dev bindings & observation liveness
    live_bindings: list[dict] = []
    for obs in sorted(observations, key=lambda row: row["entity_id"]):
        obs_id = obs["entity_id"]
        run_id = obs.get("run_id")
        run_row = run_by_id.get(run_id)
        did = run_row.get("design_id") if run_row else obs.get("design_id")
        design_row = design_by_id.get(did) if did else None
        hid = design_row.get("hypothesis_id") if design_row else obs.get("hypothesis_id")
        hver = (
            design_row.get("hypothesis_version")
            if design_row and design_row.get("hypothesis_version") is not None
            else obs.get("hypothesis_version")
        )
        rev_id = run_row.get("revision_id") if run_row else None

        matching_judgments = [
            j
            for j in judgments
            if obs_id in (j.get("observation_refs") or [])
            and (hid is None or j.get("hypothesis_id") == hid)
        ]
        latest_j = matching_judgments[-1] if matching_judgments else None
        j_state = latest_j.get("new_judgment") if latest_j else None
        j_reason = latest_j.get("reason") if latest_j else None
        j_has_artifact = bool(latest_j and latest_j.get("comparison_artifact") is not None)

        stale_reasons = _hyp_stale_reasons(hid, hver)
        if rev_id:
            stale_reasons.extend(stale_revisions.get(rev_id, []))
        stale_reasons = list(dict.fromkeys(stale_reasons))

        exec_failed = (run_id in failed_runs) or (rev_id in failed_revs if rev_id else False)
        fm_refuted = any(
            fm.get("hypothesis_id") == hid
            and fm.get("hypothesis_version") == hver
            and fm.get("failure_kind") == "refuted_judgment"
            and (not fm.get("evidence_refs") or obs_id in fm.get("evidence_refs", []))
            for fm in failure_modes
        )

        scope = obs.get("scope") or ""
        if not integrity_ok:
            obs_liveness = "integrity_locked"
            obs_reasons = [integrity_reason] if integrity_reason else ["完整性校验失败"]
        elif scope.startswith("confirmation"):
            if obs_id in claim_liveness_for_obs:
                obs_liveness = claim_liveness_for_obs[obs_id]
                obs_reasons = list(stale_reasons)
            elif exec_failed or j_state == "refuted":
                obs_liveness = "invalidated_refuted"
                obs_reasons = ["确认证据被反驳或执行失败"]
            elif j_state == "inconclusive":
                obs_liveness = "invalidated_inconclusive"
                obs_reasons = ["确认证据不足"]
            elif stale_reasons:
                obs_liveness = "stale_superseded"
                obs_reasons = list(stale_reasons)
            else:
                obs_liveness = "in_progress_dev"
                obs_reasons = []
        else:
            if exec_failed or j_state == "refuted" or fm_refuted:
                obs_liveness = "invalidated_refuted"
                obs_reasons = ["开发期判断为反驳或执行失败"]
            elif j_state == "inconclusive" and (
                j_has_artifact or j_reason != "descriptive_threshold_is_not_statistical_support"
            ):
                obs_liveness = "invalidated_inconclusive"
                obs_reasons = ["开发期统计判断为证据不足"]
            elif stale_reasons:
                obs_liveness = "stale_superseded"
                obs_reasons = list(stale_reasons)
            else:
                obs_liveness = "in_progress_dev"
                obs_reasons = []

        liveness_by_id[obs_id] = obs_liveness

        if scope == "dev":
            diag_refs = sorted({
                d["diag_id"]
                for d in diagnostics
                if d.get("run_id") == run_id
                or d.get("design_id") == did
                or (d.get("hypothesis_id") == hid and d.get("hypothesis_version") == hver)
            })
            live_core = {
                "observation_id": obs_id,
                "run_id": run_id,
                "design_id": did,
                "hypothesis_id": hid,
                "hypothesis_version": hver,
                "revision_id": rev_id,
                "scope": scope,
                "value": obs.get("value"),
                "unit": obs.get("unit"),
                "uncertainty": obs.get("uncertainty"),
                "artifact_sha256": obs.get("artifact_sha256"),
                "selector": obs.get("selector"),
            }
            live_bindings.append({
                "binding_id": "LB-" + digest(live_core)[:24],
                **live_core,
                "diagnostic_refs": diag_refs,
                "judgment_ref": latest_j.get("judgment_id") if latest_j else None,
                "judgment_state": j_state,
                "liveness": obs_liveness,
                "liveness_reasons": obs_reasons,
                "confirmation_ready": False,
                "trust": "dev_exploratory_not_confirmed",
            })

    # 6. Populate hypothesis & diagnostic liveness
    for hid, hyp in hyp_by_id.items():
        if not integrity_ok:
            liveness_by_id[hid] = "integrity_locked"
        elif hid in evolved_hypotheses:
            liveness_by_id[hid] = "stale_superseded"
        elif hyp.get("status") == "contradicted_in_scope":
            liveness_by_id[hid] = "invalidated_refuted"
        elif hyp.get("status") == "supported_in_scope":
            liveness_by_id[hid] = "valid"
        elif hyp.get("status") == "inconclusive":
            liveness_by_id[hid] = "invalidated_inconclusive"
        else:
            liveness_by_id[hid] = "in_progress_dev"

    for diag in diagnostics:
        diag_id = diag.get("diag_id")
        if not isinstance(diag_id, str):
            continue
        if not integrity_ok:
            liveness_by_id[diag_id] = "integrity_locked"
        else:
            efm = diag.get("execution_failure_mode")
            if isinstance(efm, dict) and efm.get("error_type") != "unsupported_task_shape":
                liveness_by_id[diag_id] = "invalidated_refuted"
            elif _hyp_stale_reasons(diag.get("hypothesis_id"), diag.get("hypothesis_version")):
                liveness_by_id[diag_id] = "stale_superseded"
            else:
                liveness_by_id[diag_id] = "in_progress_dev"

    # 7. Summary & global liveness
    liveness_summary = {state: 0 for state in LIVENESS_STATES}
    for item in [*concluded_bindings, *live_bindings]:
        state = item["liveness"]
        if state in liveness_summary:
            liveness_summary[state] += 1

    if not integrity_ok:
        global_liveness = "integrity_locked"
    elif concluded_bindings:
        c_states = [item["liveness"] for item in concluded_bindings]
        if any(s == "valid" for s in c_states):
            global_liveness = "valid"
        elif any(s == "stale_superseded" for s in c_states):
            global_liveness = "stale_superseded"
        elif any(s == "invalidated_refuted" for s in c_states):
            global_liveness = "invalidated_refuted"
        else:
            global_liveness = "invalidated_inconclusive"
    elif live_bindings:
        l_states = [item["liveness"] for item in live_bindings]
        if any(s == "in_progress_dev" for s in l_states):
            global_liveness = "in_progress_dev"
        elif any(s == "stale_superseded" for s in l_states):
            global_liveness = "stale_superseded"
        elif any(s == "invalidated_refuted" for s in l_states):
            global_liveness = "invalidated_refuted"
        else:
            global_liveness = "invalidated_inconclusive"
    else:
        global_liveness = (
            "in_progress_dev"
            if (study or {}).get("status") == "active"
            else "invalidated_inconclusive"
        )

    return {
        "schema_version": "1.0",
        "kind": "live_evidence_compilation",
        "draft_mode": draft_mode,
        "ok": bool(integrity_ok),
        "integrity_ok": bool(integrity_ok),
        "integrity_reason": integrity_reason,
        "global_liveness": global_liveness,
        "study_id": study_id,
        "study_status": (study or {}).get("status"),
        "study_state_version": state_version,
        "research_manifest_sha256": manifest_sha256,
        "concluded_bindings": concluded_bindings,
        "live_bindings": live_bindings,
        "liveness_by_id": liveness_by_id,
        "liveness_summary": liveness_summary,
    }


def compile_live_evidence(
    project_dir,
    run_dir,
    *,
    draft_mode: Literal["concluded", "in_progress_live"] = "in_progress_live",
) -> dict:
    """Compile concluded and/or in-progress live bindings with deterministic liveness."""
    if draft_mode not in {"concluded", "in_progress_live"}:
        raise ProtocolError("draft_mode 必须为 'concluded' 或 'in_progress_live'")
    project, run = Path(project_dir).resolve(), Path(run_dir).resolve()
    manifest_path = run / "research.json"
    db_path = run / "research.sqlite"
    if not manifest_path.is_file() or not db_path.is_file():
        raise ProtocolError("研究证据编译需要已登记的 Research Run")
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("study_id"), str):
        raise ProtocolError("research.json 缺少合法的 study_id")
    manifest_sha = file_hash(manifest_path)
    study_id = manifest["study_id"]
    is_v2 = manifest.get("planning_protocol") == "research-runtime/v2"

    integrity_issues: list[str] = []
    manifest_project = manifest.get("project")
    try:
        if not manifest_project or Path(manifest_project).resolve() != project:
            integrity_issues.append("Research Run 未绑定当前项目")
    except (OSError, TypeError, ValueError):
        integrity_issues.append("Research Run 项目路径不合法")

    store = ResearchStore(db_path, readonly=True)
    try:
        audit = store.verify()
        if not audit["ok"]:
            integrity_issues.append(f"研究证据完整性校验失败: {audit['reason']}")
        snap_data = _load_study_snapshot_from_conn(store._conn, study_id)
        study = snap_data["study"]
        if study is None:
            integrity_issues.append("研究证据缺少 Study")
        else:
            try:
                scope = json.loads(study["scope"])
            except (KeyError, TypeError, ValueError):
                scope = None
            if (
                not isinstance(scope, dict)
                or scope.get("manifest_sha256") != manifest_sha
                or (
                    scope.get("project") != str(project)
                    and (
                        not isinstance(scope.get("project"), str)
                        or Path(scope["project"]).resolve() != project
                    )
                )
            ):
                integrity_issues.append("Research manifest 与 Study 冻结登记不一致")

        if "scoring_code_sha256" in manifest or not is_v2:
            if manifest.get("scoring_code_sha256") != scoring_code_hash():
                integrity_issues.append("独立计分代码与冻结研究版本不一致")

        evaluator_id = manifest.get("scorer_id")
        if (
            evaluator_id not in EVALUATORS
            or manifest.get("scorer_hash") != digest(EVALUATORS[evaluator_id])
        ):
            integrity_issues.append("领域评估器与冻结研究版本不一致")

        identity = manifest.get("input_identity", {})
        hashes = identity.get("input_hashes") if isinstance(identity, dict) else None
        if not isinstance(hashes, dict) or not hashes:
            integrity_issues.append("研究输入缺少冻结摘要")
        else:
            for name, expected in hashes.items():
                resolved_input = _resolve_input_hash_path(project, name, is_v2=is_v2)
                if resolved_input is None:
                    integrity_issues.append(f"已登记研究输入不可读: {name}")
                    continue
                try:
                    if file_hash(resolved_input) != expected:
                        integrity_issues.append(f"已登记研究输入发生变化: {name}")
                except (OSError, TypeError, ValueError):
                    integrity_issues.append(f"已登记研究输入不可读: {name}")

        try:
            diagnostics = load_diagnostics(run)
        except ProtocolError as exc:
            diagnostics = []
            integrity_issues.append(f"诊断制品完整性校验失败: {exc}")

        revision_manifests: dict[str, dict] = {}
        rev_roots = [r for r in (run / "revisions", project / ".popper" / "revisions") if r.is_dir()]
        for rev_root in rev_roots:
            rev_store = RevisionStore(rev_root, create=False)
            for rev_dir in sorted(rev_root.glob("REV-*")):
                if not rev_dir.is_dir():
                    continue
                rev_id = rev_dir.name
                try:
                    revision_manifests[rev_id] = rev_store.verify(rev_id)
                except (ProtocolError, OSError, ValueError) as exc:
                    integrity_issues.append(f"CodeRevision 完整性校验失败 ({rev_id}): {exc}")

        for run_row in snap_data["entities"]["run"]:
            rev_id = run_row.get("revision_id")
            if isinstance(rev_id, str) and rev_id:
                if rev_id not in revision_manifests:
                    integrity_issues.append(f"Run 引用的 CodeRevision 缺失或未通过校验: {rev_id}")
                else:
                    expected_sha = run_row.get("revision_manifest_sha256")
                    rev_path = next(
                        (
                            root / rev_id / "revision.json"
                            for root in rev_roots
                            if (root / rev_id / "revision.json").is_file()
                        ),
                        None,
                    )
                    if expected_sha and rev_path and file_hash(rev_path) != expected_sha:
                        integrity_issues.append(f"Run 引用的 CodeRevision 摘要不一致: {rev_id}")

        projection = read_research_state(run)
        if not projection.get("ok"):
            integrity_issues.append(projection.get("reason") or "研究状态投影失败")
        else:
            eg_integrity = (projection.get("experiment_graph") or {}).get("integrity") or {}
            if not eg_integrity.get("ok"):
                issue_codes = ", ".join(
                    item.get("code", "unknown") for item in (eg_integrity.get("issues") or [])[:3]
                )
                integrity_issues.append(f"研究来源图不完整 ({issue_codes})")

        integrity_ok = not integrity_issues
        integrity_reason = integrity_issues[0] if integrity_issues else None

        if draft_mode == "concluded":
            if not integrity_ok:
                raise ProtocolError(integrity_reason or "研究完整性校验失败")
            if study is None or study["status"] not in {"concluded", "budget_exhausted"}:
                raise ProtocolError("Study 尚未终结，不能导出最终证据附录")
            if not snap_data["entities"]["claim"]:
                raise ProtocolError("研究尚无独立确认 Claim，不能生成证据附录")

        split_path = run / "split-confirmation.json"
        split_confirmation = read_json(split_path) if split_path.is_file() else None

        return _compile_from_snapshot_data(
            study_id=study_id,
            study=study,
            state_version=snap_data["state_version"],
            manifest=manifest,
            manifest_sha256=manifest_sha,
            entities=snap_data["entities"],
            hypothesis_events=snap_data["hypothesis_events"],
            lineage_edges=snap_data["lineage_edges"],
            failure_modes=snap_data["failure_modes"],
            diagnostics=diagnostics,
            revision_manifests=revision_manifests,
            split_confirmation=split_confirmation,
            integrity_ok=integrity_ok,
            integrity_reason=integrity_reason,
            draft_mode=draft_mode,
        )
    finally:
        store.close()


def compile_live_evidence_from_bundle(
    sqlite_path,
    manifest,
    diagnostics,
    revision_manifests,
    *,
    split_confirmation: dict | None = None,
) -> dict:
    """Portable live-evidence compiler reading ONLY bundled SQLite, manifest, diagnostics & revisions."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("study_id"), str):
        raise ProtocolError("Bundle manifest 缺少合法的 study_id")
    study_id = manifest["study_id"]
    integrity_issues: list[str] = []

    norm_revisions: dict[str, dict] = {}
    if isinstance(revision_manifests, dict):
        items = revision_manifests.items()
    elif isinstance(revision_manifests, list):
        items = [(m.get("revision_id"), m) for m in revision_manifests if isinstance(m, dict)]
    else:
        items = []
        integrity_issues.append("Bundle revision_manifests 格式无效")

    for rev_id, rev in items:
        if not isinstance(rev_id, str) or not isinstance(rev, dict):
            integrity_issues.append("Bundle CodeRevision 条目格式无效")
            continue
        identity = rev.get("identity")
        if (
            rev.get("revision_id") != rev_id
            or rev.get("status") != "immutable"
            or "REV-" + digest(identity)[:24] != rev_id
        ):
            integrity_issues.append(f"Bundle CodeRevision 身份校验失败: {rev_id}")
            continue
        if isinstance(identity, dict) and "diff_sha256" in identity:
            if not isinstance(rev.get("diff"), str) or digest(rev["diff"]) != identity["diff_sha256"]:
                integrity_issues.append(f"Bundle CodeRevision diff 摘要校验失败: {rev_id}")
                continue
        norm_revisions[rev_id] = rev
    norm_revisions = dict(sorted(norm_revisions.items()))

    norm_diagnostics: list[dict] = []
    for item in diagnostics or []:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("diag_id"), str)
            or item.get("trust") != "unverified_diagnostic_attribution"
        ):
            integrity_issues.append("Bundle 诊断条目格式或信任标签无效")
            continue
        norm_diagnostics.append(item)

    adapter = SQLiteStorageAdapter(Path(sqlite_path))
    conn = adapter.connect_readonly()
    try:
        rows = list(conn.execute("SELECT * FROM events ORDER BY seq"))
        chain = verify_hash_chain(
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
        if not chain["ok"]:
            integrity_issues.append(f"研究事件链校验失败: {chain['reason']}")
        expected_head = [rows[-1][0], rows[-1][7]] if rows else [0, GENESIS_HASH]
        meta_row = conn.execute(
            "SELECT value FROM store_meta WHERE key = 'chain_head'"
        ).fetchone()
        if rows and (meta_row is None or json.loads(meta_row[0]) != expected_head):
            integrity_issues.append("research.sqlite chain_head 与事件链不一致")

        snap_data = _load_study_snapshot_from_conn(conn, study_id)
        study = snap_data["study"]
        manifest_sha = digest(manifest)
        if study is None:
            integrity_issues.append("Bundle SQLite 中缺少 Study")
        else:
            try:
                scope = json.loads(study["scope"])
                if isinstance(scope, dict) and isinstance(scope.get("manifest_sha256"), str):
                    manifest_sha = scope["manifest_sha256"]
            except (KeyError, TypeError, ValueError):
                integrity_issues.append("Bundle Study 缺少可核验 scope")

        for run_row in snap_data["entities"]["run"]:
            rev_id = run_row.get("revision_id")
            if isinstance(rev_id, str) and rev_id and rev_id not in norm_revisions:
                integrity_issues.append(f"Bundle 缺少 Run 引用的 CodeRevision: {rev_id}")

        integrity_ok = not integrity_issues
        integrity_reason = integrity_issues[0] if integrity_issues else None
        return _compile_from_snapshot_data(
            study_id=study_id,
            study=study,
            state_version=snap_data["state_version"],
            manifest=manifest,
            manifest_sha256=manifest_sha,
            entities=snap_data["entities"],
            hypothesis_events=snap_data["hypothesis_events"],
            lineage_edges=snap_data["lineage_edges"],
            failure_modes=snap_data["failure_modes"],
            diagnostics=norm_diagnostics,
            revision_manifests=norm_revisions,
            split_confirmation=split_confirmation,
            integrity_ok=integrity_ok,
            integrity_reason=integrity_reason,
            draft_mode="in_progress_live",
        )
    except (sqlite3.Error, ValueError, TypeError) as exc:
        return {
            "schema_version": "1.0",
            "kind": "live_evidence_compilation",
            "draft_mode": "in_progress_live",
            "ok": False,
            "integrity_ok": False,
            "integrity_reason": f"Bundle 研究库读取失败: {exc}",
            "global_liveness": "integrity_locked",
            "study_id": study_id,
            "study_status": None,
            "study_state_version": None,
            "research_manifest_sha256": digest(manifest),
            "concluded_bindings": [],
            "live_bindings": [],
            "liveness_by_id": {"__global__": "integrity_locked"},
            "liveness_summary": {state: 0 for state in LIVENESS_STATES},
        }
    finally:
        conn.close()


def _live_markdown(bundle: dict) -> str:
    lines = [
        "# 研究实时证据编译视图",
        "",
        f"Study：`{bundle['study_id']}`；全局状态：`{bundle['global_liveness']}`；"
        f"完整性：`{'通过' if bundle['integrity_ok'] else '锁定'}`。",
        "",
    ]
    if not bundle["integrity_ok"] and bundle.get("integrity_reason"):
        lines.extend([f"> 完整性锁定原因：{bundle['integrity_reason']}", ""])
    if bundle["concluded_bindings"]:
        lines.extend(["## 已确认结论", ""])
        for item in bundle["concluded_bindings"]:
            lines.extend([
                f"- `{item['claim_id']}` [{item['liveness']}]：{item['verdict']} "
                f"（`{item['effect_type']}` = `{item['effect_value']!r}`）",
            ])
        lines.append("")
    if bundle["live_bindings"]:
        lines.extend(["## 开发期探索观测（未确认）", ""])
        for item in bundle["live_bindings"]:
            lines.extend([
                f"- `{item['observation_id']}` [{item['liveness']}]："
                f"`{item['value']!r}` `{item.get('unit') or ''}`（{item['trust']}）",
            ])
        lines.append("")
    return "\n".join(lines)
