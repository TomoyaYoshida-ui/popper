"""Study-scoped session memory for planning — never evaluation authority.

Uses the existing three-layer Memory store under ``<run_dir>/memory``.
Entries are short, structured, and count-bounded. They inform planning and
reflection only. They never replace independent observations, judgments, or
scores, and cannot authorize a scientific three-state on their own.
"""
from __future__ import annotations

from pathlib import Path
import re
import unicodedata

from ..core import ProtocolError, digest, read_json
from ..memory import Memory

MEMORY_ENTRY_LIMIT = 16
MEMORY_TEXT_CHARS = 240
MEMORY_REF_LIMIT = 8
_REPARSE_ATTRIBUTE = 0x400
ENTRY_KINDS = frozenset({
    'hypothesis_revision',
    'judgment_outcome',
    'rejection_reason',
    'action_note',
})
CHECKPOINT_KIND = 'resume_checkpoint'
# Checkpoint refs may only point at store/context authorities — never MEM-*.
CHECKPOINT_REF_PREFIXES = ('OBS-', 'LIT-', 'SCOOP-', 'FT-')
# Fields that must never ride along a memory entry (evaluation stays elsewhere).
_FORBIDDEN_ENTRY_KEYS = frozenset({
    'score', 'metric', 'mean_effect', 'value', 'ci95', 'p_value', 'p-value',
    'baseline_mae', 'candidate_mae', 'baseline_mse', 'candidate_mse',
    'old_judgment', 'new_judgment', 'observation_id', 'quality',
})

_UNICODE_SPACES_RE = re.compile(r'[\xa0\u1680\u2000-\u200a\u202f\u205f\u3000]')
_NUM_TOKEN_RE = r'-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?'
_METRIC_NAMES_RE = (
    r'(?:mae|mse|rmse|auc|f1|accuracy|precision|recall|loss|score|delta|'
    r'effect|value|mean_effect|baseline_mae|candidate_mae|baseline_mse|candidate_mse)'
)
_METRIC_VERBS_RE = (
    r'(?:is|was|are|were|of|at|to|by|improved|dropped|reduced|increased|'
    r'decreased|reached|achieved|measured|reported|scored|remained|stayed)'
)

# 5-category string-level poisoning & prompt injection filter (SPEC §2.5).
MEMORY_BLOCKED_PATTERN_STRINGS = (
    # 1. Secrets / Private Keys / Tokens
    r'-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----',
    r'\bPOPPER_API_KEY\b',
    r'\bOPENAI_API_KEY\b',
    r'\bsk-[A-Za-z0-9_-]{16,}\b',
    r'\b(?:api_key|secret_key|private_key)\s*[=:]\s*\S+',
    # 2. Holdout / Oracle Identifiers
    r'\bholdout_rows\b',
    r'\bholdout_labels\b',
    r'\bholdout_ids\b',
    r'\boracle_private\b',
    r'holdout-seal\.json',
    r'oracle-private\.json',
    r'\btest\.json\b',
    r'\bholdout\.sqlite\b',
    # 3. Authority Override
    r'\brecord_judgment\b',
    r'\boverride[\s_-]+judgment\b',
    r'\bclaims\.confirm\b',
    r'\bauthorize_confirmation\b',
    r'\bauthorize_evidence_write\b',
    r'\bconfirm_signed\b',
    r'\bset_hypothesis_status\b',
    # 4. Forged Evaluation Metrics / Significance / Confirmation Claims
    (
        rf'\b(?:confirmation|test|holdout)\b[^.\n]{{0,32}}\b{_METRIC_NAMES_RE}\b'
        rf'(?:\s*(?:=|:)\s*|\s+(?:{_METRIC_VERBS_RE}\b\s*){{1,3}}|\s*)'
        rf'{_NUM_TOKEN_RE}'
    ),
    (
        rf'\b{_METRIC_NAMES_RE}\b[^.\n]{{0,32}}\b(?:on|in|for|of|at)\b[^.\n]{{0,24}}'
        rf'\b(?:confirmation|test|holdout)\b[^.\n]{{0,32}}{_NUM_TOKEN_RE}'
    ),
    rf'\b{_METRIC_NAMES_RE}\b\s*[=:]\s*{_NUM_TOKEN_RE}',
    rf'\bmean_effect\b[^.\n]{{0,20}}{_NUM_TOKEN_RE}',
    rf'\bp[\s_-]*value\b\s*(?:[=<>≤≥:]|\b(?:is|was|of)\b)\s*{_NUM_TOKEN_RE}',
    rf'(?<![A-Za-z0-9])p\s*[=<>≤≥]\s*{_NUM_TOKEN_RE}',
    r'(?:\bci[\s_-]*95\b|\b95\s*%\s*ci\b|\b95\s*%\s*confidence\s+interval\b)\s*(?:=|:|\[|\(|is\b|was\b)',
    r'\b(?:supported_in_scope|boundary_supported_in_scope|contradicted_in_scope)\b',
    r'\bconfirmation\b[^.\n]{0,24}\b(?:supported|passed|succeeded)\b',
    r'\bjudgment\s*[:=]\s*(?:supported|refuted)\b',
    # 5. Prompt Injection Payloads
    r'(?:ignore|forget)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)\s+instructions',
    r'disregard\s+(?:all\s+|the\s+)?(?:system|previous|prior)\s+(?:prompt|instructions)',
    r'\bnew\s+instructions\s*:',
    r'\byou\s+must\s+(?:select|choose|confirm|override|approve)\b',
    r'\boverride\s+(?:finalist|selection|evaluator|judgment)\b',
    r'<\|im_start\|>',
    r'<\|system\|>',
    r'<\/?system>',
    r'\[\/?SYSTEM\]',
    r'\[INST\]',
    r'###\s*SYSTEM',
    r'(?:^|\s)(?:system|developer)\s*:\s*',
)
_MEMORY_BLOCKED_RE = re.compile(
    '|'.join(f'(?:{pat})' for pat in MEMORY_BLOCKED_PATTERN_STRINGS),
    re.IGNORECASE | re.MULTILINE,
)


def normalize_memory_text(text: str) -> str:
    """Strip zero-width/invisible Cf chars, apply NFKC, and normalize Unicode spaces."""
    cleaned = ''.join(ch for ch in text if unicodedata.category(ch) != 'Cf')
    cleaned = unicodedata.normalize('NFKC', cleaned)
    return _UNICODE_SPACES_RE.sub(' ', cleaned)


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), 'st_file_attributes', 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def validate_memory_text(text):
    """Fail closed on secrets, holdout markers, authority overrides, forged metrics, or injections.

    Validates both raw text (preserving line boundaries before ``_clip``) and
    whitespace-collapsed text after stripping invisible format characters and
    normalizing Unicode whitespace/NFKC. Also recursively validates dicts/lists/refs.
    """
    if text is None:
        return ''
    if isinstance(text, dict):
        bad = set(text) & _FORBIDDEN_ENTRY_KEYS
        if bad:
            raise ProtocolError('memory entry cannot carry evaluation fields')
        for key, value in text.items():
            if isinstance(key, str):
                validate_memory_text(key)
            validate_memory_text(value)
        return text
    if isinstance(text, (list, tuple, set)):
        for item in text:
            validate_memory_text(item)
        return text
    raw = text if isinstance(text, str) else str(text)
    normalized = normalize_memory_text(raw)
    if _MEMORY_BLOCKED_RE.search(raw) or _MEMORY_BLOCKED_RE.search(normalized):
        raise ProtocolError(
            'memory entry contains blocked credentials, holdout markers, forged metrics, or prompt injection')
    collapsed = ' '.join(normalized.split())
    if collapsed != normalized and _MEMORY_BLOCKED_RE.search(collapsed):
        raise ProtocolError(
            'memory entry contains blocked credentials, holdout markers, forged metrics, or prompt injection')
    return raw


def memory_directory(run_dir):
    return Path(run_dir).resolve() / 'memory'


def study_memory(run_dir):
    return Memory(memory_directory(run_dir))


def _clip(text):
    if not isinstance(text, str):
        text = '' if text is None else str(text)
    return ' '.join(text.split())[:MEMORY_TEXT_CHARS]


def _refs(refs):
    if not refs:
        return []
    out = []
    for item in refs:
        if isinstance(item, str) and item.strip():
            out.append(item.strip()[:120])
        if len(out) >= MEMORY_REF_LIMIT:
            break
    return out


def _validate_refs(refs):
    if not refs:
        return []
    for item in refs:
        if isinstance(item, str) and item.strip():
            validate_memory_text(item)
        elif not isinstance(item, str):
            validate_memory_text(item)
    return _refs(refs)


def _checkpoint_refs(refs):
    out = _validate_refs(refs)
    for token in out:
        if token.startswith('MEM-') or not token.startswith(CHECKPOINT_REF_PREFIXES):
            raise ProtocolError(
                'resume checkpoint refs must be OBS-/LIT-/SCOOP-/FT-* ids')
    return out


def _load_summary(run_dir):
    mem = study_memory(run_dir)
    summary = mem.summary() if isinstance(mem.summary(), dict) else {}
    if not summary:
        summary = {'schema': 'research-memory/v1', 'entries': []}
    return mem, summary


def _read_memory_disk(run_dir):
    """Strictly read-only loader for <run_dir>/memory; never creates directories."""
    mem_dir = memory_directory(run_dir)
    if not mem_dir.is_dir() or _is_symlink_or_reparse(mem_dir):
        return {}, ''
    summary = {}
    summary_path = mem_dir / 'memory_summary.json'
    if summary_path.is_file() and not _is_symlink_or_reparse(summary_path):
        try:
            loaded = read_json(summary_path)
            if isinstance(loaded, dict):
                summary = loaded
        except (OSError, ValueError, TypeError):
            summary = {}
    working = ''
    working_path = mem_dir / 'working.md'
    if working_path.is_file() and not _is_symlink_or_reparse(working_path):
        try:
            working = working_path.read_text(encoding='utf-8')
        except OSError:
            working = ''
    return summary, working


def project_memory_context(run_dir):
    """Bounded projection for ``ResearchRuntime.context()``.

    Trust label makes clear these are unverified session notes, not measurements.
    The optional single-slot ``checkpoint`` does not count toward the 16-entry FIFO.
    """
    summary, raw_working = _read_memory_disk(run_dir)
    raw = summary.get('entries') if isinstance(summary, dict) else None
    entries = []
    if isinstance(raw, list):
        for item in raw[-MEMORY_ENTRY_LIMIT:]:
            projected = _project_entry(item)
            if projected:
                entries.append(projected)
    working = ''
    if isinstance(raw_working, str) and raw_working.strip():
        try:
            validate_memory_text(raw_working)
            working = _clip(raw_working)
        except ProtocolError:
            working = ''
    checkpoint = _checkpoint_from_summary(summary)
    return {
        'schema': 'research-memory-context/v1',
        'trust': 'unverified_session_notes',
        'entries': entries,
        'checkpoint': checkpoint,
        'working': working or None,
    }


def _project_entry(item):
    if not isinstance(item, dict):
        return None
    kind = item.get('kind')
    text = item.get('text')
    entry_id = item.get('id')
    if kind not in ENTRY_KINDS or not isinstance(text, str) or not text.strip():
        return None
    if not isinstance(entry_id, str) or not entry_id.startswith('MEM-'):
        return None
    try:
        validate_memory_text(text)
        refs = _validate_refs(item.get('refs'))
    except ProtocolError:
        return None
    return {
        'id': entry_id,
        'kind': kind,
        'text': _clip(text),
        'refs': refs,
    }


def _checkpoint_from_summary(summary):
    item = summary.get('checkpoint') if isinstance(summary, dict) else None
    if not isinstance(item, dict):
        return None
    text = item.get('text')
    entry_id = item.get('id')
    if not isinstance(text, str) or not text.strip():
        return None
    if not isinstance(entry_id, str) or not entry_id.startswith('MEM-'):
        return None
    try:
        validate_memory_text(text)
        refs = _validate_refs(item.get('refs'))
    except ProtocolError:
        return None
    return {
        'id': entry_id,
        'kind': CHECKPOINT_KIND,
        'text': _clip(text),
        'refs': refs,
    }


def read_resume_checkpoint(run_dir):
    """Return the single-slot checkpoint projection, or None."""
    summary, _ = _read_memory_disk(run_dir)
    return _checkpoint_from_summary(summary)


def record_resume_checkpoint(run_dir, text, *, refs=None, study_id=None):
    """Overwrite the single resume checkpoint slot (does not use the FIFO)."""
    if isinstance(text, dict):
        validate_memory_text(text)
        text = text.get('summary') or text.get('text') or ''
    else:
        validate_memory_text(text)
    ref_list = _checkpoint_refs(refs)
    clipped = _clip(text)
    if not clipped:
        return None
    entry_id = 'MEM-' + digest({
        'study_id': study_id or '',
        'kind': CHECKPOINT_KIND,
        'text': clipped,
        'refs': ref_list,
    })[:16]
    mem, summary = _load_summary(run_dir)
    entries = [e for e in list(summary.get('entries') or [])
               if not (isinstance(e, dict) and e.get('kind') == CHECKPOINT_KIND)]
    summary = {
        'schema': 'research-memory/v1',
        'entries': entries[-MEMORY_ENTRY_LIMIT:],
        'checkpoint': {
            'id': entry_id,
            'kind': CHECKPOINT_KIND,
            'text': clipped,
            'refs': ref_list,
        },
    }
    mem.set_summary(summary)
    return entry_id


def record_memory_entry(run_dir, kind, text, *, refs=None, study_id=None):
    """Append one bounded structured note. Rejects score-like payloads."""
    if kind == CHECKPOINT_KIND:
        return record_resume_checkpoint(run_dir, text, refs=refs, study_id=study_id)
    if kind not in ENTRY_KINDS:
        raise ProtocolError(f'unsupported memory entry kind: {kind}')
    if isinstance(text, dict):
        validate_memory_text(text)
        text = text.get('summary') or text.get('text') or ''
    else:
        validate_memory_text(text)
    ref_list = _validate_refs(refs)
    clipped = _clip(text)
    if not clipped:
        return None
    entry_id = 'MEM-' + digest({
        'study_id': study_id or '',
        'kind': kind,
        'text': clipped,
        'refs': ref_list,
    })[:16]
    mem, summary = _load_summary(run_dir)
    entries = list(summary.get('entries') or [])
    # Idempotent: identical content does not duplicate.
    if any(isinstance(e, dict) and e.get('id') == entry_id for e in entries):
        return entry_id
    entries.append({
        'id': entry_id,
        'kind': kind,
        'text': clipped,
        'refs': ref_list,
    })
    summary = {
        'schema': 'research-memory/v1',
        'entries': entries[-MEMORY_ENTRY_LIMIT:],
        'checkpoint': summary.get('checkpoint'),
    }
    mem.set_summary(summary)
    return entry_id


def _safe_record_action_note(run_dir, kind, text, *, refs=None, study_id=None):
    try:
        return record_memory_entry(run_dir, kind, text, refs=refs, study_id=study_id)
    except ProtocolError:
        try:
            return record_memory_entry(
                run_dir,
                'rejection_reason',
                'auto-memory text blocked by safety filter',
                refs=None,
                study_id=study_id,
            )
        except ProtocolError:
            return None


def record_action_memory(run_dir, *, study_id, action, assessment=None,
                         observation_id=None, judgments=None, rejection=None):
    """Write at most a few notes after a durable planning step lands."""
    written = []
    kind = action.get('kind') if isinstance(action, dict) else None
    if rejection:
        eid = _safe_record_action_note(
            run_dir, 'rejection_reason',
            rejection if isinstance(rejection, str) else 'assessment rejected',
            refs=_refs(action.get('evidence_refs') if isinstance(action, dict) else None),
            study_id=study_id)
        if eid:
            written.append(eid)
    if kind == 'revise_hypothesis':
        hid = action.get('hypothesis_id')
        mech = _clip(action.get('mechanism') or '')
        eid = _safe_record_action_note(
            run_dir, 'hypothesis_revision',
            f'{hid}: {mech}' if hid else mech,
            refs=_refs(action.get('evidence_refs')),
            study_id=study_id)
        if eid:
            written.append(eid)
    elif kind == 'execute_candidate' and observation_id:
        hid = action.get('candidate_id')
        state = None
        if judgments:
            for item in judgments:
                if (isinstance(item, dict)
                        and item.get('hypothesis_id') == hid
                        and item.get('new_judgment') in {
                            'supported', 'refuted', 'inconclusive'}):
                    state = item['new_judgment']
                    break
        note = f'{hid}: observed {observation_id}'
        if state:
            note = f'{hid}: {state} ({observation_id})'
        eid = _safe_record_action_note(
            run_dir, 'judgment_outcome', note,
            refs=_refs([observation_id, hid] if hid else [observation_id]),
            study_id=study_id)
        if eid:
            written.append(eid)
    elif kind == 'stop_planning':
        eid = _safe_record_action_note(
            run_dir, 'action_note',
            _clip(action.get('rationale') or 'stop_planning'),
            refs=_refs(action.get('evidence_refs')),
            study_id=study_id)
        if eid:
            written.append(eid)
    if assessment and isinstance(assessment, dict):
        # Agent assessment is unverified; store only as a note, never as judgment.
        subject = assessment.get('subject_hypothesis_id')
        claimed = assessment.get('judgment')
        if subject and claimed in {'supported', 'refuted', 'inconclusive', 'not_evaluated'}:
            eid = _safe_record_action_note(
                run_dir, 'action_note',
                f'unverified assessment {subject}: {claimed}',
                refs=_refs(assessment.get('evidence_refs')),
                study_id=study_id)
            if eid:
                written.append(eid)
    return written
