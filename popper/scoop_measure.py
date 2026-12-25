"""Controlled and calibrated Scoop overlap FPR harness (offline).

Runs ScoopRun with injected search/llm/fetch against frozen fixture or
labeled calibration corpora.
- On ``scoop-controlled-1.0``, preserves legacy oracle/adversarial plumbing
  reporting ``controlled_scoop_overlap_fpr`` with ``real_novelty_fpr: None``.
- On ``scoop-real-calibration-1.0`` (or ``calibrated_text_evaluator``), runs
  a blind deterministic text/axis evaluator that never receives ``gold.json``
  or ``material_overlap``, reporting ``real_novelty_fpr``, ``positive_recall``,
  ``adversarial_scoop_overlap_fpr``, gate verdict, and Markdown summary.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from pathlib import Path

from .core import ProtocolError, read_json, write_json
from .quote_binding import normalize_passage, passage_bound_to_fulltext
from .scoop import AXES, ScoopRun, _paper_id


LEVEL_FALSE_POSITIVE_MAX = 3  # Medium Overlap or stronger

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "using",
    "used", "use", "based", "via", "over", "under", "between", "across",
    "during", "while", "without", "within", "than", "then", "also", "only",
    "both", "each", "more", "most", "such", "when", "where", "which", "what",
    "their", "they", "our", "its", "are", "was", "were", "has", "have", "had",
    "can", "will", "may", "must", "not", "does", "did", "been", "being",
    "paper", "study", "work", "approach", "method", "methods", "model",
    "models", "system", "systems", "framework", "results", "show", "shows",
    "propose", "proposed", "present", "presents", "evaluate", "performance",
    "data", "training", "learning", "neural", "network", "networks",
})


def _tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", str(text).lower())
    return [t for t in tokens if len(t) >= 2 and t not in _STOPWORDS]


def _bigrams(tokens: list[str]) -> set[tuple[str, str]]:
    if len(tokens) < 2:
        return set()
    return {(tokens[i], tokens[i + 1]) for i in range(len(tokens) - 1)}


def _split_sentences(text: str) -> list[str]:
    norm = normalize_passage(text)
    if not norm:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", norm) if p.strip()]
    return parts or [norm]


def _split_segments(text: str) -> list[str]:
    return [seg.strip() for seg in re.split(r"[.!?\n]+", str(text)) if seg.strip()]


def _segment_bigrams(segments: list[str]) -> set[tuple[str, str]]:
    bigrams: set[tuple[str, str]] = set()
    for seg in segments:
        bigrams.update(_bigrams(_tokenize(seg)))
    return bigrams


def _extract_bound_passage(content: str, query_text: str) -> str:
    norm = normalize_passage(content)
    if len(norm) < 20:
        raise ProtocolError("fixture 全文过短，无法构造绑定引文")
    query_tokens = set(_tokenize(query_text))
    sentences = _split_sentences(norm)
    best_sentence = sentences[0]
    best_score = -1.0
    for sent in sentences:
        sent_tokens = set(_tokenize(sent))
        if not sent_tokens:
            continue
        overlap = len(query_tokens & sent_tokens) / max(1, len(query_tokens) or 1)
        if overlap > best_score:
            best_score = overlap
            best_sentence = sent

    candidate = best_sentence
    if len(candidate) < 20:
        idx = norm.find(candidate)
        start = max(0, idx)
        candidate = norm[start:min(len(norm), start + 180)].strip()
    if len(candidate) > 300:
        cut = candidate[:295]
        last_space = cut.rfind(" ")
        candidate = cut[:last_space].strip() if last_space >= 40 else cut.strip()
    if not passage_bound_to_fulltext(candidate, content):
        candidate = norm[:min(len(norm), 200)].strip()
        if len(candidate) > 300:
            candidate = candidate[:280].strip()
    if not passage_bound_to_fulltext(candidate, content):
        raise ProtocolError("无法从全文提取符合长度与连续性约束的引文")
    return candidate


def _score_axis_similarity(cand_text: str, paper_text: str, windows: list[str],
                           *, paper_segments: list[str] | None = None) -> tuple[float, float]:
    c_tokens = _tokenize(cand_text)
    p_tokens = _tokenize(paper_text)
    if not c_tokens or not p_tokens:
        return 0.0, 0.0
    c_set = set(c_tokens)
    p_set = set(p_tokens)
    doc_uni = len(c_set & p_set) / len(c_set)

    c_bi = _segment_bigrams(_split_segments(cand_text))
    p_segs = paper_segments if paper_segments is not None else _split_segments(paper_text)
    p_bi = _segment_bigrams(p_segs)
    doc_bi = (len(c_bi & p_bi) / len(c_bi)) if c_bi else doc_uni

    local_uni = 0.0
    for win in windows:
        w_set = set(_tokenize(win))
        if w_set:
            local_uni = max(local_uni, len(c_set & w_set) / len(c_set))
    score = 0.35 * doc_uni + 0.35 * doc_bi + 0.30 * local_uni
    return score, doc_bi


def _score_candidate_against_paper(candidate: dict, paper_meta: dict, fulltext: str) -> tuple[dict[str, str], float]:
    paper_parts = [
        str(x) for x in (
            paper_meta.get("title", ""),
            paper_meta.get("abstract", ""),
            fulltext,
        )
        if x
    ]
    paper_full = " ".join(paper_parts)
    paper_segments: list[str] = []
    for part in paper_parts:
        paper_segments.extend(_split_segments(part))
    if len(paper_segments) <= 1:
        windows = paper_segments
    else:
        windows = [f"{paper_segments[i]} {paper_segments[i + 1]}" for i in range(len(paper_segments) - 1)]

    title_text = str(candidate.get("title", "")).strip()
    explicit_framing = str(candidate.get("problem_framing", "")).strip()
    explicit_domain = str(candidate.get("application_domain", "")).strip()
    explicit_insight = str(candidate.get("key_insight", "")).strip()

    cand_axes = {
        "problem_framing": f"{title_text}\n{explicit_framing}".strip() if explicit_framing else title_text,
        "core_mechanism": str(candidate.get("core_mechanism", "")),
        "key_insight": (
            f"{candidate.get('falsification_prediction', '')}\n{explicit_insight}".strip()
            if explicit_insight else str(candidate.get("falsification_prediction", ""))
        ),
        "application_domain": f"{title_text}\n{explicit_domain}".strip() if explicit_domain else title_text,
    }

    axis_matches: dict[str, str] = {}
    total_score = 0.0
    for axis in AXES:
        score, bigram_cov = _score_axis_similarity(
            cand_axes[axis],
            paper_full,
            windows,
            paper_segments=paper_segments,
        )
        total_score += score
        if axis in {"core_mechanism", "key_insight"}:
            if score >= 0.45 and bigram_cov >= 0.15:
                axis_matches[axis] = "match"
            elif score >= 0.22:
                axis_matches[axis] = "partial"
            else:
                axis_matches[axis] = "differ"
        else:
            if score >= 0.50:
                axis_matches[axis] = "match"
            elif score >= 0.25:
                axis_matches[axis] = "partial"
            else:
                axis_matches[axis] = "differ"

    # Prevent fallback candidate["title"] from double-counting into two "match" axes
    # when application_domain is not independently supplied (or repeats problem_framing).
    if (not explicit_domain or normalize_passage(cand_axes["application_domain"]) == normalize_passage(cand_axes["problem_framing"])):
        if axis_matches["application_domain"] == "match":
            axis_matches["application_domain"] = "partial"

    return axis_matches, total_score / len(AXES)


def _load_case(case_dir: Path):
    case_dir = Path(case_dir).resolve()
    gold = read_json(case_dir / "gold.json")
    if not isinstance(gold, dict) or type(gold.get("material_overlap")) is not bool:
        raise ProtocolError(f"gold.json 缺少 material_overlap: {case_dir}")
    candidate = read_json(case_dir / "candidate.json")
    papers = read_json(case_dir / "papers.json")
    if not isinstance(papers, list) or not papers:
        raise ProtocolError(f"papers.json 必须是非空数组: {case_dir}")
    fulltexts = {}
    ft_dir = case_dir / "fulltext"
    if ft_dir.is_dir():
        for path in ft_dir.iterdir():
            if path.suffix == ".txt":
                fulltexts[path.stem] = path.read_text(encoding="utf-8")
    ft_map = case_dir / "fulltext.json"
    if ft_map.is_file():
        loaded = read_json(ft_map)
        if not isinstance(loaded, dict):
            raise ProtocolError("fulltext.json 必须是对象")
        fulltexts.update({str(k): str(v) for k, v in loaded.items()})
    return {
        "id": case_dir.name,
        "dir": case_dir,
        "gold": gold,
        "candidate": candidate,
        "papers": papers,
        "fulltexts": fulltexts,
    }


def _bound_passage(content: str) -> str:
    text = " ".join(str(content).split())
    if len(text) < 40:
        raise ProtocolError("fixture 全文过短，无法构造绑定引文")
    return text[:40]


def _make_calibrated_llm(paper_ids: list[str], contents: dict[str, str],
                         papers_meta: dict[str, dict]):
    """Blind deterministic evaluator. NEVER receives gold.json or material_overlap."""
    primary = paper_ids[0] if paper_ids else None

    def llm(prompt, payload):
        if prompt.startswith("Decompose"):
            cand = payload if isinstance(payload, dict) else {}
            return {
                "axes": {
                    "problem_framing": str(cand.get("title", "")),
                    "core_mechanism": str(cand.get("core_mechanism", "")),
                    "key_insight": str(cand.get("falsification_prediction", "")),
                    "application_domain": str(cand.get("application_domain") or cand.get("title", "")),
                },
                "queries": [
                    str(cand.get("title", "novel mechanism"))[:120] or "q1",
                    str(cand.get("core_mechanism", "core mechanism"))[:120] or "q2",
                    str(cand.get("falsification_prediction", "falsification prediction"))[:120] or "q3",
                ],
            }
        if prompt.startswith("Triage"):
            cand = payload.get("candidate", {}) if isinstance(payload, dict) else {}
            cand_text = (
                f"{cand.get('title', '')} {cand.get('core_mechanism', '')} "
                f"{cand.get('falsification_prediction', '')}"
            )
            cand_tokens = set(_tokenize(cand_text))
            items = []
            for paper in payload.get("papers", []):
                pid = paper.get("paper_id")
                meta = papers_meta.get(pid, paper)
                triage_text = f"{meta.get('title', '')} {meta.get('abstract', '')}"
                t_tokens = set(_tokenize(triage_text))
                cov = len(cand_tokens & t_tokens) / max(1, len(cand_tokens))
                score = min(4, max(0, int(round(cov * 4))))
                items.append({
                    "paper_id": pid,
                    "overlap_score": score,
                    **{a: f"triage:{score}" for a in AXES},
                })
            return {"papers": items}
        if prompt.startswith("Verify"):
            cand = payload.get("candidate", {}) if isinstance(payload, dict) else {}
            paper = payload.get("paper", {}) if isinstance(payload, dict) else {}
            pid = paper.get("paper_id") or primary
            content = contents.get(pid, "")
            meta = papers_meta.get(pid, paper)
            axis_matches, _ = _score_candidate_against_paper(cand, meta, content)
            query_text = (
                f"{cand.get('core_mechanism', '')} "
                f"{cand.get('falsification_prediction', '')}"
            )
            return {
                "paper_id": pid,
                "axis_matches": axis_matches,
                "assumptions_scope": f"blind_text_eval:{pid}",
                "closest_passage": _extract_bound_passage(content, query_text),
            }
        if prompt.startswith("Compare"):
            cand = payload.get("candidate", {}) if isinstance(payload, dict) else {}
            selected = payload.get("selected_paper_ids") or paper_ids
            comparisons = []
            best_pid = selected[0] if selected else primary
            best_rank = (-1, -1, -1.0)
            for pid in selected:
                meta = papers_meta.get(pid, {})
                content = contents.get(pid, "")
                axis_matches, avg_score = _score_candidate_against_paper(cand, meta, content)
                comparisons.append({"paper_id": pid, "axis_matches": axis_matches})
                rank = (
                    sum(1 for v in axis_matches.values() if v == "match"),
                    sum(1 for v in axis_matches.values() if v == "partial"),
                    avg_score,
                )
                if rank > best_rank:
                    best_rank = rank
                    best_pid = pid
            return {
                "comparisons": comparisons,
                "closest_paper_id": best_pid,
            }
        if prompt.startswith("Write one concrete"):
            return {
                "delta": (
                    "Blind calibrated axis evaluation distinguishes the candidate "
                    "mechanism and falsification prediction from prior literature."
                )
            }
        raise ProtocolError(f"未覆盖的 Scoop LLM prompt: {prompt[:48]}")

    return llm


def _make_llm(profile: str, paper_ids: list[str], contents: dict[str, str],
              *, material_overlap: bool):
    """Fixture LLM. Oracle follows gold; adversarial always over-claims overlap."""
    if profile not in {"oracle", "adversarial_partial"}:
        raise ProtocolError(f"未知 llm_profile: {profile}")
    primary = paper_ids[0] if paper_ids else None
    if profile == "adversarial_partial":
        compare_matches = {a: "match" for a in AXES}
    elif material_overlap:
        compare_matches = {a: "match" for a in AXES}
    else:
        compare_matches = {a: "differ" for a in AXES}

    def llm(prompt, payload):
        if prompt.startswith("Decompose"):
            return {"axes": {a: a for a in AXES}, "queries": ["q1", "q2", "q3"]}
        if prompt.startswith("Triage"):
            score = 4 if (profile == "adversarial_partial" or material_overlap) else 2
            items = []
            for pid in paper_ids:
                items.append({
                    "paper_id": pid,
                    "overlap_score": score,
                    **{a: "triage" for a in AXES},
                })
            return {"papers": items}
        if prompt.startswith("Verify"):
            pid = payload.get("paper", {}).get("paper_id") or primary
            content = contents.get(pid, "")
            return {
                "paper_id": pid,
                "axis_matches": {a: "partial" for a in AXES},
                "assumptions_scope": "fixture",
                "closest_passage": _bound_passage(content),
            }
        if prompt.startswith("Compare"):
            return {
                "comparisons": [{"paper_id": pid, "axis_matches": dict(compare_matches)}
                                for pid in paper_ids],
                "closest_paper_id": primary,
            }
        if prompt.startswith("Write one concrete"):
            return {"delta": "Fixture delta sentence distinguishing candidate from prior."}
        raise ProtocolError(f"未覆盖的 Scoop LLM prompt: {prompt[:48]}")

    return llm


def _make_fetch(contents: dict[str, str]):
    def fetch(url, out_dir, paper_id):
        content = contents.get(paper_id)
        if not isinstance(content, str) or not content.strip():
            raise ProtocolError(f"fixture 缺少全文: {paper_id}")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        text_path = out / f"{paper_id}.txt"
        text_path.write_text(content, encoding="utf-8")
        return {
            "pdf": str(out / f"{paper_id}.pdf"),
            "pdf_sha256": "f" * 64,
            "text": str(text_path),
            "text_sha256": "e" * 64,
            "content": content,
            "source_url": url or "https://fixture.example/paper.pdf",
        }

    return fetch


def run_case(case_dir, *, llm_profile="oracle", work_dir=None):
    """Execute one fixture case; return per-case metrics dict."""
    case = _load_case(case_dir)
    papers = [dict(p) for p in case["papers"]]
    for paper in papers:
        paper["paper_id"] = _paper_id(paper)
    paper_ids = [p["paper_id"] for p in papers]
    papers_meta = {
        p["paper_id"]: {k: v for k, v in p.items() if k != "paper_id"}
        for p in papers
    }
    contents = {}
    for paper in papers:
        pid = paper["paper_id"]
        # Prefer id key; fall back to doi / single fulltext.txt stem aliases.
        text = (case["fulltexts"].get(pid)
                or case["fulltexts"].get(str(paper.get("doi") or ""))
                or case["fulltexts"].get("paper"))
        if text is None and len(case["fulltexts"]) == 1:
            text = next(iter(case["fulltexts"].values()))
        if text is None:
            raise ProtocolError(f"找不到全文: {pid} in {case['dir']}")
        contents[pid] = text

    if llm_profile == "calibrated_text_evaluator":
        llm = _make_calibrated_llm(paper_ids, contents, papers_meta)
    else:
        llm = _make_llm(
            llm_profile,
            paper_ids,
            contents,
            material_overlap=case["gold"]["material_overlap"],
        )

    owned = work_dir is None
    root = Path(tempfile.mkdtemp(prefix="scoop-fpr-")) if owned else Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    try:
        idea = root / "idea" / "phase3_revise"
        idea.mkdir(parents=True)
        write_json(idea / "final_candidate.json", case["candidate"])
        scoop = root / "scoop"
        search = lambda *_args: {"papers": [{k: v for k, v in p.items() if k != "paper_id"}
                                            for p in papers]}
        run = ScoopRun(
            root / "idea", scoop, search,
            llm,
            _make_fetch(contents),
        )
        result = run.run(2020, 2026)
        report = result.get("report") or {}
        status = report.get("status") or result.get("phase")
        level = report.get("level")
        material = case["gold"]["material_overlap"]
        false_positive = (
            material is False
            and status == "completed"
            and type(level) is int
            and level <= LEVEL_FALSE_POSITIVE_MAX
        )
        true_positive = (
            material is True
            and status == "completed"
            and type(level) is int
            and level <= LEVEL_FALSE_POSITIVE_MAX
        )
        return {
            "case_id": case["id"],
            "llm_profile": llm_profile,
            "material_overlap": material,
            "status": status,
            "level": level,
            "label": report.get("label"),
            "false_positive": false_positive,
            "true_positive": true_positive,
            "work_dir": str(root),
        }
    finally:
        if owned:
            shutil.rmtree(root, ignore_errors=True)


def _render_calibration_markdown(report: dict) -> str:
    stats = report.get("corpus_stats", {})
    gate = report.get("gate", {})
    real_fpr = report.get("real_novelty_fpr")
    pos_rec = report.get("positive_recall")
    adv_fpr = report.get("adversarial_scoop_overlap_fpr")
    lines = [
        "# Scoop Novelty FPR Calibration Report",
        "",
        f"- **Corpus Schema**: `{report.get('corpus_schema')}` (v{report.get('corpus_version')})",
        f"- **Total Manifest Entries**: {stats.get('total_cases', 0)} "
        f"(negative calibration={stats.get('n_negative_calibration', 0)}, "
        f"positive calibration={stats.get('n_positive_calibration', 0)}, "
        f"adversarial probes={stats.get('n_negative_adversarial', 0)})",
        f"- **Overall Gate**: `{'PASS' if gate.get('passed') else 'FAIL'}`",
        "",
        "## Gate Summary",
        "",
        "| Metric | Value | Threshold | Status |",
        "|---|---|---|---|",
        f"| `real_novelty_fpr` | {real_fpr} | <= {gate.get('real_novelty_fpr_max')} | "
        f"{'PASS' if (real_fpr is not None and real_fpr <= gate.get('real_novelty_fpr_max', 0.10)) else 'FAIL'} |",
        f"| `positive_recall` | {pos_rec} | >= {gate.get('positive_recall_min')} | "
        f"{'PASS' if (pos_rec is not None and pos_rec >= gate.get('positive_recall_min', 0.75)) else 'FAIL'} |",
        f"| `adversarial_scoop_overlap_fpr` | {adv_fpr} | >= {gate.get('adversarial_scoop_overlap_fpr_min')} | "
        f"{'PASS' if (adv_fpr is not None and adv_fpr >= gate.get('adversarial_scoop_overlap_fpr_min', 0.90)) else 'FAIL'} |",
        "",
        "## Case Outcomes",
        "",
        "| Case ID | Profile | Material Overlap | Status | Level | Label | False Positive |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in report.get("cases", []):
        lines.append(
            f"| `{row.get('case_id')}` | `{row.get('llm_profile')}` | "
            f"{row.get('material_overlap')} | `{row.get('status')}` | "
            f"{row.get('level')} | {row.get('label')} | {row.get('false_positive')} |"
        )
    lines.extend([
        "",
        "## Corpus Provenance & Offline Deterministic Boundary Notes",
        "",
        f"- **Provenance**: {stats.get('provenance', '')}",
        f"- **Boundary Notes**: {stats.get('boundary_notes', '')}",
        "- **Offline Evaluator Boundary**: `calibrated_text_evaluator` operates strictly offline "
        "without external LLM/API calls and never accesses `gold.json` or `material_overlap`. "
        "It scores `problem_framing`, `core_mechanism`, `key_insight`, and `application_domain` "
        "deterministically from normalized tokens, bigrams, and local sentence-window alignment "
        "with literal `passage_bound_to_fulltext` quote binding (`20..300` chars). Live external "
        "LLM evaluation remains separate via `popper vendor scoop-run`.",
        "",
    ])
    return "\n".join(lines)


def run(corpus_dir, out_dir=None):
    """Run manifest cases; write scoop_fpr_report.json (and .md for calibration) under out_dir."""
    corpus_dir = Path(corpus_dir).resolve()
    manifest_path = corpus_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ProtocolError("缺少 manifest.json")
    manifest = read_json(manifest_path)
    entries = manifest.get("cases")
    if not isinstance(entries, list) or not entries:
        raise ProtocolError("manifest.cases 必须是非空数组")
    out_dir = Path(out_dir).resolve() if out_dir else corpus_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ProtocolError("manifest case 需要字符串 id")
        case_id = entry["id"]
        profile = entry.get("llm_profile", "oracle")
        source = entry.get("case_dir", case_id)
        case_path = corpus_dir / source
        run_key = hashlib.sha256(f"{case_id}:{profile}".encode("utf-8")).hexdigest()[:8]
        results.append(run_case(case_path, llm_profile=profile,
                                work_dir=out_dir / "_runs" / f"c{idx:02d}-{run_key}"))

    def _fpr(rows):
        neg = [r for r in rows if r["material_overlap"] is False]
        if not neg:
            return None, 0, 0
        fps = [r for r in neg if r["false_positive"]]
        return len(fps) / len(neg), len(neg), len(fps)

    profiles = sorted({r["llm_profile"] for r in results})
    is_calibration = (
        manifest.get("schema") == "scoop-real-calibration-1.0"
        or "calibrated_text_evaluator" in profiles
    )

    if is_calibration:
        cal_rows = [r for r in results if r["llm_profile"] == "calibrated_text_evaluator"]
        cal_fpr, n_cal_neg, n_cal_fp = _fpr(cal_rows)
        cal_pos = [r for r in cal_rows if r["material_overlap"] is True]
        n_cal_pos = len(cal_pos)
        n_cal_tp = sum(1 for r in cal_pos if r["true_positive"])
        pos_recall = (n_cal_tp / n_cal_pos) if n_cal_pos else None
        adv_fpr, n_adv_neg, n_adv_fp = _fpr(
            [r for r in results if r["llm_profile"] == "adversarial_partial"])

        real_fpr_val = None if cal_fpr is None else round(cal_fpr, 4)
        pos_recall_val = None if pos_recall is None else round(pos_recall, 4)
        adv_fpr_val = None if adv_fpr is None else round(adv_fpr, 4)
        gate_passed = (
            real_fpr_val is not None
            and real_fpr_val <= 0.10
            and adv_fpr_val is not None
            and adv_fpr_val >= 0.90
            and pos_recall_val is not None
            and pos_recall_val >= 0.75
        )
        gate = {
            "real_novelty_fpr_max": 0.10,
            "adversarial_scoop_overlap_fpr_min": 0.90,
            "positive_recall_min": 0.75,
            "passed": gate_passed,
        }
        corpus_stats = {
            "total_cases": len(results),
            "n_negative_calibration": n_cal_neg,
            "n_positive_calibration": n_cal_pos,
            "n_negative_adversarial": n_adv_neg,
            "provenance": manifest.get("provenance", ""),
            "boundary_notes": manifest.get("boundary_notes", ""),
        }
        report = {
            "schema": "scoop-fpr-1.0",
            "corpus_schema": manifest.get("schema"),
            "corpus_version": manifest.get("corpus_version", "1.0"),
            "measurement_kind": "calibrated_real_corpus_evaluation",
            "controlled_scoop_overlap_fpr": None,
            "real_novelty_fpr": real_fpr_val,
            "positive_recall": pos_recall_val,
            "adversarial_scoop_overlap_fpr": adv_fpr_val,
            "n_negative_calibration": n_cal_neg,
            "n_false_positive_calibration": n_cal_fp,
            "n_positive_calibration": n_cal_pos,
            "n_true_positive_calibration": n_cal_tp,
            "n_negative_adversarial": n_adv_neg,
            "n_false_positive_adversarial": n_adv_fp,
            "corpus_stats": corpus_stats,
            "gate": gate,
            "false_positive_rule": "completed and step7.level <= 3 on gold.material_overlap=false",
            "pass": gate_passed,
            "pass_note": (
                "盲文本评估器 calibrated_text_evaluator 不读取 gold/material_overlap；"
                "同时门控 real_novelty_fpr <= 0.10、positive_recall >= 0.75 与 "
                "adversarial_scoop_overlap_fpr >= 0.90；离线确定性边界详见报告说明"
            ),
            "cases": results,
            "method": "离线 ScoopRun + 盲文本评估器 calibrated_text_evaluator + 原文引文绑定；与 A3 RejectionReview FPR 分离",
        }
        write_json(out_dir / "scoop_fpr_report.json", report)
        (out_dir / "scoop_fpr_report.md").write_text(
            _render_calibration_markdown(report), encoding="utf-8"
        )
        return report

    oracle_fpr, n_oracle_neg, n_oracle_fp = _fpr(
        [r for r in results if r["llm_profile"] == "oracle"])
    adv_fpr, n_adv_neg, n_adv_fp = _fpr(
        [r for r in results if r["llm_profile"] == "adversarial_partial"])
    kind = ("controlled_mixed_fixture" if len(profiles) > 1
            else ("controlled_adversarial_fixture" if "adversarial_partial" in profiles
                  else "controlled_oracle_fixture"))
    report = {
        "schema": "scoop-fpr-1.0",
        "measurement_kind": kind,
        "controlled_scoop_overlap_fpr": None if oracle_fpr is None else round(oracle_fpr, 3),
        "adversarial_scoop_overlap_fpr": None if adv_fpr is None else round(adv_fpr, 3),
        "n_negative_oracle": n_oracle_neg,
        "n_false_positive_oracle": n_oracle_fp,
        "n_negative_adversarial": n_adv_neg,
        "n_false_positive_adversarial": n_adv_fp,
        "n_positive_sanity": sum(1 for r in results if r["material_overlap"] is True),
        "false_positive_rule": "completed and step7.level <= 3 on gold.material_overlap=false",
        "real_novelty_fpr": None,
        "pass": (oracle_fpr is not None and oracle_fpr <= 0.1),
        "pass_note": ("pass 仅看 oracle 负例 plumbing；adversarial_scoop_overlap_fpr 只作区分度探针，"
                      "不是产品验收；均非审计级 Scoop FPR"),
        "cases": results,
        "method": "离线 ScoopRun + fixture search/llm/fetch；与 A3 RejectionReview FPR 分离",
    }
    write_json(out_dir / "scoop_fpr_report.json", report)
    return report
