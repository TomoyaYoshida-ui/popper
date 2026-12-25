"""Manuscript writing gate: numeric/scientific claims need claim/ev/ref markers.

This is not a paper generator. It only refuses to treat unmarked or
unverifiable numeric conclusions as a completed manuscript when materializing.
Cited observation / LIT- / SCOOP- / FT- / DIAG- ids must already exist in the
study context passed by the caller, and DIAG-* attribution cannot substitute
for observation_id (OBS-*) on numeric scientific claims.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from pathlib import Path

from ..core import ProtocolError, read_json
from ..evidence import CLAIM_PATTERN, EV_PATTERN, REF_PATTERN, parse_manuscript

GATE_FAILED = "gate_failed"
PASSED = "passed"

_CANONICAL_CLAIM_RE = re.compile(r"clm_[a-z2-7]{26}")

# Context ids that must resolve against the current study projection.
_CONTEXT_PREFIXES = ("LIT-", "SCOOP-", "FT-", "OBS-", "DIAG-", "clm_")
_CONTEXT_ID = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(?:LIT|SCOOP|FT|OBS|DIAG)-[A-Za-z0-9_-]{1,80}|clm_[a-z2-7]{26})(?![A-Za-z0-9_-])"
)
_SEGMENT_SPLIT = re.compile(r"(?:\r?\n|[。！？!?；;]|\.(?=\s|$))+")

_WRAPPER_TAG_RE = re.compile(r"\[\[(?:claim|ev|ref):[^\]]+\]\]|\[\[/claim\]\]")
_ALL_POPPER_IDS_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(?:LIT|SCOOP|FT|OBS|DIAG|REV|RUN|DEC|PAT|EB|H|D|J)-[A-Za-z0-9_-]{1,80}|clm_[a-z2-7]{26})(?![A-Za-z0-9_-])"
)
_CI_LABEL_RE = re.compile(r"95\s*%\s*(?:CI|置信区间|区间)|CI\s*95", re.IGNORECASE)
_YEAR_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_.])((?:19|20)\d{2})(?![A-Za-z0-9_.])")
_YEAR_NEGATIVE_AFTER_RE = re.compile(r"\s*%")
_YEAR_NEGATIVE_BEFORE_RE = re.compile(
    r"(?:=|≈|~|:|：|\b(?:to|is|was|of|by|at|around|reached|exceeded))\s*$",
    re.IGNORECASE,
)
_YEAR_POSITIVE_BEFORE_RE = re.compile(
    r"(?:\(|[,，]\s*|;\s*|\b(?:in|since|from|year|circa)\s+)$",
    re.IGNORECASE,
)
_YEAR_POSITIVE_AFTER_RE = re.compile(r"(?:\s*年|-\d{2}(?:-\d{2})?(?!\d))")
_VERSION_RE = re.compile(r"(?<![A-Za-z0-9_])v\d+(?:\.\d+)*\b", re.IGNORECASE)
_METRIC_NAME_DIGIT_RE = re.compile(r"\b(?:F1|L1|L2)\b")
_NUM_SCAN_RE = re.compile(r"(?<![A-Za-z0-9_.])[-\u2212]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?%?")
_RATIO_UNITS = frozenset({"ratio", "accuracy", "f1", "auc", "precision", "recall"})
_INVALIDATED_LIVENESS = frozenset({
    "invalidated_refuted",
    "invalidated_inconclusive",
    "integrity_locked",
})
_POSITIVE_CLAIM_RE = re.compile(
    r"(?:\boutperform|\bimprov|\bsignifican|\bbetter\b|\bgain|\breduc|\bincreas|\bachiev|\bconfirm|\bsupport|\bsuperior\b|\badvantage"
    r"|有效|显著|优于|提升|改善|支持|证实|领先|超越)",
    re.IGNORECASE,
)
_NEGATION_REFUTATION_RE = re.compile(
    r"(?:\bnot[_\s]+supported\b|\brefuted\b|\bfailed\b|\bdid\s+not\b|\bdoes\s+not\b|\bcannot\b"
    r"|\bno\s+(?:significant|improvement|gain|evidence)\b|\binconclusive\b|\binsufficient\b"
    r"|未达到|未通过|被反驳|反驳|失败|不足|不支持|无显著|没有显著|无效)",
    re.IGNORECASE,
)

# Scientific/numeric conclusions (aligned with chat gate intent; not every year).
_NUMERIC_CLAIM = re.compile(
    r"\d+(?:\.\d+)?\s*%"
    r"|百分之\s*\d"
    r"|(?<![A-Za-z0-9])p(?:\s*|-)?(?:值|value)\s*[=:：<>≤≥]?\s*[-\u2212]?\d"
    r"|(?<![A-Za-z0-9])p\s*[=<>≤≥]\s*[-\u2212]?\d"
    r"|置信区间|confidence interval"
    r"|\bCI\d*\b[^0-9\n]{0,6}[-\u2212]?\d"
    r"|\[[\s]*[-\u2212]?\d+(?:\.\d+)?\s*[,，]\s*[-\u2212]?\d+(?:\.\d+)?\s*\]"
    r"|(?:改善|提升|降低|下降|增幅|降幅|improved|improvement|reduced|reduction|delta|Δ)"
    r"[^0-9\n]{0,12}[-\u2212]?\d"
    r"|\b(?:MAE|MSE|RMSE|AUC|F1|accuracy|precision|recall)\b[^0-9\n]{0,8}[-\u2212]?\d"
    r"|(?:误差|均值|准确率|得分)\s*(?:为|是|=|:|：)\s*[-\u2212]?\d"
    r"|[-\u2212]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\s*(?:ms|μs|ns|kg|mg|mm|cm|°C|℃|mol|mA|kPa|MPa)\b",
    re.IGNORECASE,
)


def _is_claim_id(token):
    return isinstance(token, str) and bool(_CANONICAL_CLAIM_RE.fullmatch(token))


def is_context_id(token):
    return isinstance(token, str) and (
        token.startswith(("LIT-", "SCOOP-", "FT-", "OBS-", "DIAG-"))
        or _is_claim_id(token)
    )


def _is_evidence_id(token):
    return isinstance(token, str) and (token.startswith("OBS-") or _is_claim_id(token))


def manuscript_body_text(manuscript_json):
    """Flatten user-authored manuscript fields for scanning (not system disclosure)."""
    if not isinstance(manuscript_json, dict):
        raise ProtocolError("manuscript 必须是 JSON 对象")
    parts = []
    for key in ("title", "abstract"):
        value = manuscript_json.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value)
    sections = manuscript_json.get("sections", [])
    if sections is None:
        sections = []
    if not isinstance(sections, list):
        raise ProtocolError("manuscript sections 必须是列表")
    for item in sections:
        if isinstance(item, dict):
            heading = item.get("heading")
            body = item.get("body")
            if isinstance(heading, str) and heading.strip():
                parts.append(heading)
            if isinstance(body, str) and body.strip():
                parts.append(body)
        elif item is not None:
            parts.append(str(item))
    return "\n".join(parts)


def _has_markers(parsed):
    return bool(parsed["claims"] or parsed["evs"] or parsed["refs"])


def _has_scientific_numeric_claim(text):
    if not isinstance(text, str) or not text.strip():
        return False
    unwrapped = _WRAPPER_TAG_RE.sub(" ", text)
    if _NUMERIC_CLAIM.search(text) or _NUMERIC_CLAIM.search(unwrapped):
        return True
    parsed = parse_manuscript(text)
    for bare in parsed["bare_numbers"]:
        token = bare["text"]
        if re.fullmatch(r"19\d{2}|20\d{2}", token):
            start = bare["pos"][0]
            before = text[:start]
            if not _YEAR_NEGATIVE_BEFORE_RE.search(before):
                continue
        return True
    return False


def cited_context_ids(text):
    """Observation / claim / literature / scoop / fulltext / diagnostic ids referenced in the manuscript."""
    found = []
    seen = set()

    def _add(token):
        if not is_context_id(token) or token in seen:
            return
        seen.add(token)
        found.append(token)

    for pattern in (EV_PATTERN, REF_PATTERN, CLAIM_PATTERN):
        for match in pattern.finditer(text or ""):
            _add(match.group(1))
    for match in _CONTEXT_ID.finditer(text or ""):
        _add(match.group(0))
    return found


def _mask_years(text: str) -> str:
    if not text:
        return text
    pieces: list[str] = []
    last = 0
    for match in _YEAR_CANDIDATE_RE.finditer(text):
        start, end = match.span(1)
        before = text[:start]
        after = text[end:]
        should_mask = False
        if (
            not _YEAR_NEGATIVE_AFTER_RE.match(after)
            and not _YEAR_NEGATIVE_BEFORE_RE.search(before)
        ):
            iso_match = re.match(r"-\d{2}(?:-\d{2})?(?!\d)", after)
            if iso_match:
                end += iso_match.end()
                should_mask = True
            elif _YEAR_POSITIVE_AFTER_RE.match(after) or _YEAR_POSITIVE_BEFORE_RE.search(before):
                should_mask = True
            elif re.match(r"\s*\)", after) and re.search(r"\([^()]*$", before):
                should_mask = True
        if should_mask:
            pieces.append(text[last:start])
            pieces.append(" ")
            last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _extract_claim_numbers(segment: str) -> list[str]:
    masked = _WRAPPER_TAG_RE.sub(" ", segment or "")
    masked = _ALL_POPPER_IDS_RE.sub(" ", masked)
    masked = _CI_LABEL_RE.sub(" ", masked)
    masked = _mask_years(masked)
    masked = _VERSION_RE.sub(" ", masked)
    masked = _METRIC_NAME_DIGIT_RE.sub(" ", masked)
    return [m.group(0) for m in _NUM_SCAN_RE.finditer(masked)]


def _has_positive_scientific_claim(segment: str) -> bool:
    if not isinstance(segment, str) or not segment.strip():
        return False
    masked = _WRAPPER_TAG_RE.sub(" ", segment)
    masked = _ALL_POPPER_IDS_RE.sub(" ", masked)
    if _NEGATION_REFUTATION_RE.search(masked):
        return False
    return bool(_POSITIVE_CLAIM_RE.search(masked))


def _is_ratio_entity(meta: dict) -> bool:
    if not isinstance(meta, dict):
        return False
    unit = str(meta.get("unit") or "").strip().lower()
    metric = str(meta.get("metric") or "").strip().lower()
    effect_type = str(meta.get("effect_type") or "").strip().lower()
    if (
        unit in _RATIO_UNITS
        or metric in _RATIO_UNITS
        or "ratio" in unit
        or "relative" in effect_type
        or "rate" in unit
        or "rate" in metric
    ):
        return True
    if not unit and not metric:
        vals = meta.get("values") or []
        return bool(vals) and all(
            isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and 0.0 <= abs(float(v)) <= 1.0
            for v in vals
        )
    return False


def _number_matches_entities(num_token: str, entity_ids: list[str], authoritative_values: dict) -> bool:
    is_pct = num_token.endswith("%")
    raw = (num_token[:-1] if is_pct else num_token).replace("\u2212", "-")
    try:
        x = float(raw)
    except ValueError:
        return True
    if not math.isfinite(x):
        return False
    for eid in entity_ids:
        meta = authoritative_values.get(eid)
        if not isinstance(meta, dict):
            continue
        vals = meta.get("values") or []
        for v in vals:
            if type(v) not in (int, float) or not math.isfinite(v):
                continue
            if math.isclose(x, float(v), rel_tol=1e-3, abs_tol=1e-4):
                return True
            if is_pct and _is_ratio_entity(meta):
                if math.isclose(x / 100.0, float(v), rel_tol=1e-3, abs_tol=1e-4):
                    return True
    return False


def validate_manuscript_writing(
    text,
    *,
    known_ids=(),
    authoritative_values=None,
    liveness_by_id=None,
):
    """Return {passed, status, problems, ...}. Does not write files."""
    known = {token for token in known_ids
             if isinstance(token, str) and token.strip()}
    text = text if isinstance(text, str) else ""
    problems = []
    stale_warnings = []
    parsed = parse_manuscript(text) if text else {
        "claims": [], "evs": [], "refs": [], "bare_numbers": [],
    }
    scientific = _has_scientific_numeric_claim(text)
    markers = _has_markers(parsed)
    cited = cited_context_ids(text)

    if scientific and not markers:
        problems.append({
            "type": "缺标记",
            "text": "数字结论或科学主张必须带 [[claim:]] / [[ev:]] / [[ref:]] 标记",
        })

    if scientific and markers and not cited:
        problems.append({
            "type": "缺上下文引用",
            "text": "数字结论须引用当前 study 中的 observation_id 或 LIT-/SCOOP-/FT-*",
        })

    for token in cited:
        if token not in known:
            problems.append({"type": "无效 id", "text": token})

    diag_cited = any(token.startswith("DIAG-") for token in cited)
    obs_cited = any(_is_evidence_id(token) for token in cited)
    diag_replaces_obs = bool(scientific and diag_cited and not obs_cited)
    if not diag_replaces_obs and text:
        for segment in _SEGMENT_SPLIT.split(text):
            seg = segment.strip()
            if not seg:
                continue
            seg_cited = cited_context_ids(seg)
            if not seg_cited:
                continue
            seg_diag = any(token.startswith("DIAG-") for token in seg_cited)
            seg_obs = any(_is_evidence_id(token) for token in seg_cited)
            if seg_diag and not seg_obs and _has_scientific_numeric_claim(seg):
                diag_replaces_obs = True
                break

    if diag_replaces_obs:
        problems.append({
            "type": "诊断不可替代观察",
            "text": "DIAG-* 仅用于误差归因与动机说明，不能替代 observation_id (OBS-*) 支撑正向数值科学主张",
        })

    if liveness_by_id is not None:
        if liveness_by_id.get("__global__") == "integrity_locked":
            problems.append({
                "type": "完整性锁定",
                "text": "研究完整性校验失败或输入已篡改，禁止输出有效科学结论",
            })
        seen_stale = set()
        seen_invalid = set()
        for segment in (_SEGMENT_SPLIT.split(text) if text else ()):
            seg = segment.strip()
            if not seg:
                continue
            seg_cited = cited_context_ids(seg)
            seg_ev_ids = [t for t in seg_cited if _is_evidence_id(t)]
            if not seg_ev_ids:
                continue
            seg_numeric = _has_scientific_numeric_claim(seg)
            seg_positive_or_claim = (
                seg_numeric
                or bool(CLAIM_PATTERN.search(seg))
                or _has_positive_scientific_claim(seg)
            )
            for token in seg_ev_ids:
                state = liveness_by_id.get(token)
                if state in _INVALIDATED_LIVENESS and seg_positive_or_claim:
                    if token not in seen_invalid:
                        seen_invalid.add(token)
                        problems.append({
                            "type": "引用已失效",
                            "text": f"{token} 状态为 {state}，禁止作为有效支持结论",
                        })
                elif state == "stale_superseded" and token not in seen_stale:
                    seen_stale.add(token)
                    stale_warnings.append({
                        "type": "声明已过时",
                        "text": f"{token} 已被更新假设版本或新代码修订替代 (stale_superseded)",
                    })

    if authoritative_values is not None and text:
        for segment in _SEGMENT_SPLIT.split(text):
            seg = segment.strip()
            if not seg or not _has_scientific_numeric_claim(seg):
                continue
            seg_cited = cited_context_ids(seg)
            seg_ev_ids = [t for t in seg_cited if _is_evidence_id(t)]
            if not seg_ev_ids:
                if not any(t.startswith("DIAG-") for t in seg_cited):
                    nums = _extract_claim_numbers(seg)
                    if nums:
                        problems.append({
                            "type": "数值与证据不一致",
                            "text": f"{nums[0]} 缺少本段绑定的 OBS-*/Claim 数值证据",
                        })
                continue
            known_ev_ids = [t for t in seg_ev_ids if t in authoritative_values]
            if not known_ev_ids:
                continue
            nums = _extract_claim_numbers(seg)
            for num_token in nums:
                if not _number_matches_entities(num_token, known_ev_ids, authoritative_values):
                    problems.append({
                        "type": "数值与证据不一致",
                        "text": f"{num_token} 不匹配已绑定证据 ({', '.join(known_ev_ids)})",
                    })
                    break

    passed = not problems
    return {
        "passed": passed,
        "status": PASSED if passed else GATE_FAILED,
        "problems": problems,
        "stale_warnings": stale_warnings,
        "cited_context_ids": cited,
        "scientific_claim": scientific,
        "has_markers": markers,
    }


def enforce_manuscript_writing(
    manuscript_json,
    *,
    known_ids=(),
    authoritative_values=None,
    liveness_by_id=None,
):
    """Raise ProtocolError when the writing gate fails. Returns the gate result."""
    text = manuscript_body_text(manuscript_json)
    result = validate_manuscript_writing(
        text,
        known_ids=known_ids,
        authoritative_values=authoritative_values,
        liveness_by_id=liveness_by_id,
    )
    if result["passed"]:
        return result
    detail = "；".join(
        f"{item['type']}:{item['text']}" for item in result["problems"]
    ) or "未通过"
    error = ProtocolError(f"稿件写作门禁未通过（{GATE_FAILED}）：{detail}")
    error.details = result["problems"]
    error.gate_status = GATE_FAILED
    raise error


def _collect_run_claim_ids(run_dirs) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for run_dir in run_dirs:
        db_path = Path(run_dir) / "research.sqlite"
        if not db_path.is_file():
            continue
        try:
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=5.0,
            )
        except sqlite3.Error:
            continue
        try:
            for (entity_id,) in conn.execute(
                "SELECT entity_id FROM snapshots WHERE kind = 'claim' ORDER BY updated_seq, entity_id"
            ):
                if isinstance(entity_id, str) and entity_id not in seen:
                    seen.add(entity_id)
                    found.append(entity_id)
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return found


def load_known_manuscript_ids(*roots, run_dirs=()):
    """Collect citable ids from study / campaign roots for the writing gate."""
    from .diagnostics import diagnostic_ids
    from .literature_context import workspace_evidence_ids

    directories = [Path(item) for item in run_dirs if item is not None]
    search = [Path(item) for item in roots if item is not None]
    if not directories and not search:
        return ()
    observations, citable = workspace_evidence_ids(directories or search, search or directories)
    diagnostics = diagnostic_ids(directories or search)
    claims = _collect_run_claim_ids(directories or search)
    return tuple(dict.fromkeys([*observations, *claims, *citable, *diagnostics]))


def load_known_manuscript_context(*roots, run_dirs=()) -> dict:
    """Read-only loader returning known_ids, authoritative_values, and liveness_by_id."""
    from .claim_projection import extract_claim_numeric_values, project_claim
    from .diagnostics import diagnostic_ids, load_diagnostics
    from .evidence_binding import compile_live_evidence, compile_live_evidence_from_bundle
    from .literature_context import workspace_evidence_ids

    directories = [Path(item) for item in run_dirs if item is not None]
    search = [Path(item) for item in roots if item is not None]
    if not directories and not search:
        return {"known_ids": (), "authoritative_values": {}, "liveness_by_id": {}}

    target_runs = directories or search
    observations_ids, citable_ids = workspace_evidence_ids(target_runs, search or directories)
    diag_ids = diagnostic_ids(target_runs)
    claim_ids: list[str] = []
    authoritative_values: dict[str, dict] = {}
    liveness_by_id: dict[str, str] = {}

    for rdir in target_runs:
        rpath = Path(rdir)
        db_path = rpath / "research.sqlite"
        manifest_path = rpath / "research.json"
        if not db_path.is_file() or not manifest_path.is_file():
            continue
        try:
            manifest = read_json(manifest_path)
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or not isinstance(manifest.get("study_id"), str):
            continue
        study_id = manifest["study_id"]
        try:
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=5.0,
            )
        except sqlite3.Error:
            continue
        try:
            entities: dict[str, list[dict]] = {
                "design": [],
                "run": [],
                "observation": [],
                "claim": [],
                "judgment": [],
            }
            for kind, entity_id, status, payload in conn.execute(
                "SELECT kind, entity_id, status, payload FROM snapshots ORDER BY updated_seq, entity_id"
            ):
                if kind not in entities:
                    continue
                data = json.loads(payload)
                if data.get("study_id") != study_id:
                    continue
                data["status"] = status
                data["entity_id"] = entity_id
                entities[kind].append(data)
        except (sqlite3.Error, ValueError):
            continue
        finally:
            conn.close()

        designs_by_id = {d["entity_id"]: d for d in entities["design"]}
        runs_by_id = {r["entity_id"]: r for r in entities["run"]}
        repeat_vals = manifest.get("repeat_values", manifest.get("seeds", []))
        split_path = rpath / "split-confirmation.json"
        split_confirmation = None
        if split_path.is_file():
            try:
                split_confirmation = read_json(split_path)
            except (OSError, ValueError):
                split_confirmation = None

        for obs in entities["observation"]:
            obs_id = obs["entity_id"]
            run_row = runs_by_id.get(obs.get("run_id"))
            design_id = run_row.get("design_id") if run_row else obs.get("design_id")
            design_row = designs_by_id.get(design_id) if design_id else None
            vals: list[float] = []
            if type(obs.get("value")) in (int, float) and math.isfinite(obs["value"]):
                vals.append(float(obs["value"]))
            if type(obs.get("uncertainty")) in (int, float) and math.isfinite(obs["uncertainty"]):
                vals.append(float(obs["uncertainty"]))
            authoritative_values[obs_id] = {
                "kind": "observation",
                "values": vals,
                "uncertainty": obs.get("uncertainty"),
                "unit": obs.get("unit"),
                "scope": obs.get("scope"),
                "hypothesis_id": design_row.get("hypothesis_id") if design_row else obs.get("hypothesis_id"),
                "hypothesis_version": (
                    design_row.get("hypothesis_version")
                    if design_row and design_row.get("hypothesis_version") is not None
                    else obs.get("hypothesis_version")
                ),
            }

        for raw_claim in entities["claim"]:
            cid = raw_claim["entity_id"]
            if cid not in claim_ids:
                claim_ids.append(cid)
            proj = project_claim(
                raw_claim,
                entities["judgment"],
                observations=entities["observation"],
                repeat_values=repeat_vals,
                split_confirmation=split_confirmation,
            )
            authoritative_values[cid] = {
                "kind": "claim",
                "values": extract_claim_numeric_values(proj),
                "unit": proj.get("effect_unit") or proj.get("metric"),
                "metric": proj.get("metric"),
                "effect_type": proj.get("effect_type"),
                "scientific_status": proj.get("scientific_status"),
                "status": proj.get("status"),
            }

        proj_raw = manifest.get("project")
        live_compiled = None
        if isinstance(proj_raw, str) and proj_raw.strip() and Path(proj_raw).is_dir():
            try:
                live_compiled = compile_live_evidence(
                    proj_raw,
                    rpath,
                    draft_mode="in_progress_live",
                )
            except ProtocolError:
                live_compiled = None
        if live_compiled is None:
            rev_manifests: dict[str, dict] = {}
            rev_dir = rpath / "revisions"
            if rev_dir.is_dir():
                for mpath in sorted(rev_dir.glob("REV-*/revision.json")):
                    try:
                        rev_manifests[mpath.parent.name] = read_json(mpath)
                    except (OSError, ValueError):
                        continue
            try:
                diags = load_diagnostics(rpath)
            except ProtocolError:
                diags = []
            live_compiled = compile_live_evidence_from_bundle(
                db_path,
                manifest,
                diags,
                rev_manifests,
                split_confirmation=split_confirmation,
            )
        for k, v in (live_compiled.get("liveness_by_id") or {}).items():
            if k == "__global__" and v == "integrity_locked":
                liveness_by_id["__global__"] = "integrity_locked"
            else:
                liveness_by_id[k] = v

    known_ids = tuple(dict.fromkeys([*observations_ids, *claim_ids, *citable_ids, *diag_ids]))
    return {
        "known_ids": known_ids,
        "authoritative_values": authoritative_values,
        "liveness_by_id": liveness_by_id,
    }
