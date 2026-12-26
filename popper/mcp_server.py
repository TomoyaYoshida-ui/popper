"""Zero-dependency JSON-RPC 2.0 stdio MCP servers for Popper (`popper mcp`).

Exposes:
- `PopperMCPServer` (`--mode legacy`, default): 7 bounded JSONL tools and
  resources within `allowed_roots`.
- `MCPServer` (`--mode v2`): 8 bounded tools (`popper_study_status`,
  `popper_context_preview`, `popper_verify_store`, `popper_check_manuscript`,
  `popper_multisource_status`, `popper_compile_proof`, `popper_verify_proof`,
  `popper_memory_note`), resources, optional `--project`/`--run-dir` defaults,
  and per-request matched `Content-Length` + JSONL framing (`serve_stdio`).

Both servers strictly enforce `allowed_roots` containment, reject symlinks /
reparse points (including dangling symlinks), block raw holdout / oracle /
test-split / SQLite direct reads, and never expose confirmation execution
(`confirm`, `confirm_signed`), `record_judgment`, or conclusive hypothesis
status mutations.
"""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path, PureWindowsPath
import re
import sys
from typing import Any
from urllib.parse import quote, unquote
import uuid

from .core import ProtocolError, is_safe_relative, portable_path, read_json
from .demo import summarize_research_status
from .research.contracts import DESIGN_PROPOSAL_FIELDS, HYPOTHESIS_PROPOSAL_FIELDS
from .research.controller import ResearchController
from .research.manuscript_gate import (
    load_known_manuscript_context,
    load_known_manuscript_ids,
    manuscript_body_text,
    validate_manuscript_writing,
)
from .research.memory_context import (
    MEMORY_BLOCKED_PATTERN_STRINGS,
    normalize_memory_text,
    record_memory_entry,
    validate_memory_text,
)
from .research.proof_bundle import compile_proof_bundle, verify_proof_bundle
from .research.readout import read_research_state
from .research.runtime import ResearchRuntime
from .research.store import ResearchStore

PROTOCOL_VERSION = "2024-11-05"
MAX_SCAN_DEPTH = 6
MAX_SCAN_DIRS = 2000
MAX_CONTENT_LENGTH = 16 * 1024 * 1024

_REPARSE_ATTRIBUTE = 0x400
_LEGACY_FORBIDDEN_FILENAMES = frozenset({
    "holdout-seal.json",
    "oracle-private.json",
    "test.json",
    "holdout.sqlite",
})
_FORBIDDEN_FILENAMES = _LEGACY_FORBIDDEN_FILENAMES
_FORBIDDEN_SQLITE_SUFFIXES = frozenset({
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
})
_FORBIDDEN_JSON_KEYS = frozenset({"holdout_rows", "holdout_labels", "holdout_ids"})
_MEMORY_NOTE_BLOCKED_RE = re.compile(
    "|".join(f"(?:{pat})" for pat in MEMORY_BLOCKED_PATTERN_STRINGS),
    re.IGNORECASE | re.MULTILINE,
)
_SKIP_SCAN_DIRS = frozenset({
    ".popper-index",
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
})

_LEGACY_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "popper.study_status",
        "description": "Read-only summary and projection of an initialized Popper research study run_dir.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_dir": {"type": "string"}},
            "required": ["run_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.preview_context",
        "description": "Read-only preview of ResearchRuntime planning context without opening a session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "profile": {
                    "type": "string",
                    "enum": ["fixed_queue", "generic_iteration", "evidence_driven"],
                },
            },
            "required": ["run_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.intake_inspect",
        "description": "Read-only inspection of .popper-intake/data-card.json and adapter-registry.json (never holdout-seal.json).",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": {"type": "string"}},
            "required": ["project_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.propose_hypothesis",
        "description": "Propose a new falsifiable hypothesis via ResearchStore.execute_command (actor='mcp_agent').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "study_id": {"type": "string"},
                "expected_version": {"type": "integer", "minimum": 1},
                "idempotency_key": {"type": "string"},
                "trace_id": {"type": "string"},
                "mechanism": {"type": "string"},
                "applicability": {"type": "string"},
                "predictions": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "falsification": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "alternatives": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": [
                "run_dir",
                "study_id",
                "expected_version",
                "idempotency_key",
                "mechanism",
                "applicability",
                "predictions",
                "falsification",
                "alternatives",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.create_design",
        "description": "Create an unexecuted draft ExperimentDesign (execution_ready=False) via ResearchStore.execute_command.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "study_id": {"type": "string"},
                "expected_version": {"type": "integer", "minimum": 1},
                "idempotency_key": {"type": "string"},
                "trace_id": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "expected_hypothesis_version": {"type": "integer", "minimum": 1},
                "interventions": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "control": {"type": "string"},
                "baseline": {"type": "string"},
                "metric": {"type": "string"},
                "scorer_id": {"type": "string"},
                "metric_direction": {"type": "string", "enum": ["min", "max"]},
                "analysis_unit": {"type": "string"},
                "splits": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "repeat_values": {"type": "array", "minItems": 1},
                "min_meaningful_effect": {"type": "number", "minimum": 0},
            },
            "required": [
                "run_dir",
                "study_id",
                "expected_version",
                "idempotency_key",
                *sorted(DESIGN_PROPOSAL_FIELDS),
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.compile_proof_bundle",
        "description": "Compile a Popper study run_dir into a portable, tamper-evident Proof Bundle.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "out_path": {"type": "string"},
                "format": {"type": "string", "enum": ["zip", "dir"]},
            },
            "required": ["run_dir", "out_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper.verify_proof_bundle",
        "description": "Verify a Proof Bundle offline without access to host workspace or holdout labels.",
        "inputSchema": {
            "type": "object",
            "properties": {"bundle_path": {"type": "string"}},
            "required": ["bundle_path"],
            "additionalProperties": False,
        },
    },
]
_TOOL_DEFINITIONS = _LEGACY_TOOL_DEFINITIONS
_REGISTERED_TOOL_NAMES = frozenset(tool["name"] for tool in _LEGACY_TOOL_DEFINITIONS)

_V2_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "popper_study_status",
        "description": "Read-only summary and projection of a Popper research study run_dir.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_dir": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_context_preview",
        "description": "Read-only preview of ResearchRuntime planning context without opening a session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "profile": {
                    "type": "string",
                    "enum": ["fixed_queue", "generic_iteration", "evidence_driven"],
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_verify_store",
        "description": "Verify research.sqlite hash-chain and snapshot integrity in read-only mode.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_dir": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_check_manuscript",
        "description": "Run offline manuscript writing gate against known study OBS-/LIT-/SCOOP-/FT-* ids.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "manuscript_path": {"type": "string"},
                "manuscript_json": {"type": "object"},
                "text": {"type": "string"},
                "project_dir": {"type": "string"},
                "run_dir": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_multisource_status",
        "description": "Inspect and verify multisource intake manifest status without exposing holdout rows.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_dir": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_compile_proof",
        "description": "Compile a Popper study run_dir into a portable, tamper-evident Proof Bundle.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "out_path": {"type": "string"},
                "format": {"type": "string", "enum": ["zip", "dir"]},
                "manuscript_json": {"type": "string"},
            },
            "required": ["out_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_verify_proof",
        "description": "Verify a Proof Bundle offline without access to host workspace or holdout labels.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle_path": {"type": "string"},
                "require_signature": {"type": "boolean"},
            },
            "required": ["bundle_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_memory_note",
        "description": "Write a bounded, unverified session memory note under run_dir/memory (never evaluation authority).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_dir": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": [
                        "resume_checkpoint",
                        "action_note",
                        "hypothesis_revision",
                        "judgment_outcome",
                        "rejection_reason",
                    ],
                },
                "text": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
                "study_id": {"type": "string"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_literature_gaps",
        "description": "Read-only query of a literature_graph.sqlite inside allowed_roots for verified contradictions and knowledge gaps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "index_path": {"type": "string"},
                "topic": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "verified_only": {"type": "boolean"},
            },
            "required": ["index_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_propose_charter",
        "description": "Formulate and validate a grounded ResearchCharter (status='proposed_unregistered', execution_ready=False) plus pre-registration draft from a literature_graph.sqlite inside allowed_roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "index_path": {"type": "string"},
                "topic": {"type": "string"},
                "max_gaps": {"type": "integer", "minimum": 1, "maximum": 10},
                "evaluator_id": {"type": "string"},
                "threshold": {"type": "number", "minimum": 0},
            },
            "required": ["index_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_swarm_status",
        "description": "Read-only inspection and SHA-256 hash-chain verification of a SwarmDebateStore SQLite file inside allowed_roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "debate_db": {"type": "string"},
            },
            "required": ["debate_db"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_swarm_propose",
        "description": "Run a bounded multi-round 5-role research swarm proposal debate against a read-only literature_graph.sqlite inside allowed_roots (always confirmation_unlocked=False, never writes research.sqlite).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "literature_index": {"type": "string"},
                "debate_db": {"type": "string"},
                "topic": {"type": "string"},
                "max_rounds": {"type": "integer", "minimum": 1, "maximum": 5},
                "dev_budget": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["literature_index"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_compile_mechanism",
        "description": "Compile a causal DAG MechanisticProgram into a deterministic 4-class DiscriminatingTestBattery (pure, stateless).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "program": {"type": "object"},
            },
            "required": ["program"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_compile_paper",
        "description": "Compile a proof-carrying PaperDocument (LaTeX + Markdown + manifest) into out_dir strictly inside allowed_roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": {"type": "object"},
                "out_dir": {"type": "string"},
                "literature_index": {"type": "string"},
            },
            "required": ["doc", "out_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "popper_verify_paper",
        "description": "Read-only offline verification of a compiled proof-carrying paper directory strictly inside allowed_roots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paper_dir": {"type": "string"},
                "literature_index": {"type": "string"},
            },
            "required": ["paper_dir"],
            "additionalProperties": False,
        },
    },
]
_V2_REGISTERED_TOOL_NAMES = frozenset(tool["name"] for tool in _V2_TOOL_DEFINITIONS)


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _has_forbidden_sqlite_suffix(name: str) -> bool:
    folded = name.casefold()
    return any(folded.endswith(sfx) for sfx in _FORBIDDEN_SQLITE_SUFFIXES)


def _is_declared_test_split(resolved: Path, matched_root: Path) -> bool:
    cur = resolved.parent
    while True:
        exp_path = cur / "experiment.json"
        if exp_path.is_file() and not _is_symlink_or_reparse(exp_path):
            try:
                spec = read_json(exp_path)
            except (OSError, ValueError):
                spec = None
            if isinstance(spec, dict):
                raw_test = spec.get("test")
                if isinstance(raw_test, str):
                    norm_test = portable_path(raw_test)
                    if norm_test is not None:
                        try:
                            declared = (cur / norm_test).resolve()
                        except OSError:
                            declared = None
                        if declared == resolved:
                            return True
        if cur == matched_root or cur == cur.parent or not cur.is_relative_to(matched_root):
            break
        cur = cur.parent
    return False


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


def _jsonrpc_result(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _normalize_allowed_roots(allowed_roots: tuple[Path | str, ...] | list[Path | str]) -> tuple[Path, ...]:
    if not isinstance(allowed_roots, (tuple, list)) or not allowed_roots:
        raise ProtocolError("allowed_roots 必须是非空目录列表")
    normalized: list[Path] = []
    for root in allowed_roots:
        raw = Path(root)
        if _is_symlink_or_reparse(raw):
            raise ProtocolError(f"allowed_root 不能是符号链接或重解析点: {root}")
        if not raw.exists() or not raw.is_dir():
            raise ProtocolError(f"allowed_root 不存在或不是目录: {root}")
        resolved = raw.resolve()
        if resolved not in normalized:
            normalized.append(resolved)
    return tuple(normalized)


def _resolve_path_in_roots(
    allowed_roots: tuple[Path, ...],
    raw_path: Any,
    *,
    must_exist: bool = True,
    expect_dir: bool | None = None,
    allow_sqlite: bool = False,
) -> Path:
    if isinstance(raw_path, Path):
        raw_str = str(raw_path)
    elif isinstance(raw_path, str):
        raw_str = raw_path
    else:
        raise ProtocolError("路径参数必须是字符串")
    if not raw_str or not raw_str.strip() or "\x00" in raw_str:
        raise ProtocolError("路径参数不能为空或包含空字节")

    # Reject '..' traversal segments and '.popper-index' upfront across both POSIX and Windows separators.
    raw_segments = raw_str.replace("\\", "/").split("/")
    if ".." in raw_segments:
        raise ProtocolError(f"路径不允许包含 '..' 越界段: {raw_str}")
    if any(seg.casefold() == ".popper-index" for seg in raw_segments):
        raise ProtocolError(f"禁止访问跨研究知识索引目录: {raw_str}")

    if raw_str == ".":
        rel_path: Path | None = Path(".")
    elif portable_path(raw_str) is not None:
        rel_path = Path(portable_path(raw_str))
    else:
        win_path = PureWindowsPath(raw_str)
        if (win_path.drive and win_path.root) or raw_str.startswith("/"):
            rel_path = None
        else:
            raise ProtocolError(f"路径格式不合法或越界: {raw_str}")

    if rel_path is not None:
        if len(allowed_roots) == 1:
            candidate = allowed_roots[0] / rel_path
        else:
            matches = [
                r / rel_path
                for r in allowed_roots
                if (r / rel_path).exists() or _is_symlink_or_reparse(r / rel_path)
            ]
            if len(matches) != 1:
                raise ProtocolError(f"相对路径在多个根目录中缺失或存在歧义: {raw_str}")
            candidate = matches[0]
    else:
        candidate = Path(raw_str)

    # Reject dangling or direct symlinks/reparse points BEFORE resolve().
    if _is_symlink_or_reparse(candidate):
        raise ProtocolError(f"路径包含禁止的符号链接或重解析点: {candidate.name}")

    # Also block forbidden names upfront even if target does not exist (e.g. out_path).
    if any(part.casefold() == ".popper-index" for part in candidate.parts):
        raise ProtocolError(f"禁止访问跨研究知识索引目录: {candidate.name}")
    if candidate.name.casefold().startswith("knowledge.sqlite"):
        raise ProtocolError(f"禁止访问跨研究知识索引文件: {candidate.name}")
    if candidate.name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(f"禁止访问保留集敏感文件: {candidate.name}")
    if not allow_sqlite and _has_forbidden_sqlite_suffix(candidate.name):
        raise ProtocolError(f"禁止直接访问 SQLite 数据库文件: {candidate.name}")

    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise ProtocolError(f"无法解析路径: {raw_str}") from exc

    matched_root = next(
        (root for root in allowed_roots if resolved.is_relative_to(root)),
        None,
    )
    if matched_root is None:
        raise ProtocolError(f"路径越界（不在允许的根目录内）: {raw_str}")

    # Walk from candidate up to matched_root rejecting any symlinks or reparse points.
    cur = candidate
    while True:
        if _is_symlink_or_reparse(cur):
            raise ProtocolError(f"路径包含禁止的符号链接或重解析点: {cur.name}")
        try:
            cur_resolved = cur.resolve()
        except OSError as exc:
            raise ProtocolError(f"无法解析父路径: {cur}") from exc
        if cur_resolved == matched_root:
            break
        if not cur_resolved.is_relative_to(matched_root) or cur == cur.parent:
            raise ProtocolError(f"路径越界（不在允许的根目录内）: {raw_str}")
        cur = cur.parent

    if any(part.casefold() == ".popper-index" for part in resolved.parts):
        raise ProtocolError(f"禁止访问跨研究知识索引目录: {resolved.name}")
    if resolved.name.casefold().startswith("knowledge.sqlite"):
        raise ProtocolError(f"禁止访问跨研究知识索引文件: {resolved.name}")
    if resolved.name.casefold() in _FORBIDDEN_FILENAMES:
        raise ProtocolError(f"禁止访问保留集敏感文件: {resolved.name}")
    if not allow_sqlite and _has_forbidden_sqlite_suffix(resolved.name):
        raise ProtocolError(f"禁止直接访问 SQLite 数据库文件: {resolved.name}")
    if _is_declared_test_split(resolved, matched_root):
        raise ProtocolError(f"禁止访问保留集或测试划分文件: {resolved.name}")

    if must_exist:
        if not resolved.exists():
            raise ProtocolError(f"路径不存在: {raw_str}")
        if expect_dir is True and not resolved.is_dir():
            raise ProtocolError(f"路径必须是目录: {raw_str}")
        if expect_dir is False and not resolved.is_file():
            raise ProtocolError(f"路径必须是普通文件: {raw_str}")
    else:
        if expect_dir is False and resolved.is_dir():
            raise ProtocolError(f"输出路径不能是已存在目录: {raw_str}")
    return resolved


class _BasePopperMCPServer:
    """Shared root-containment, validation, and resource helpers."""

    server_version = "0.1.0"

    def __init__(self, allowed_roots: tuple[Path | str, ...] | list[Path | str]) -> None:
        self.allowed_roots: tuple[Path, ...] = _normalize_allowed_roots(allowed_roots)

    def _resolve_inside_roots(
        self,
        raw_path: Any,
        *,
        must_exist: bool = True,
        expect_dir: bool | None = None,
        allow_sqlite: bool = False,
    ) -> Path:
        return _resolve_path_in_roots(
            self.allowed_roots,
            raw_path,
            must_exist=must_exist,
            expect_dir=expect_dir,
            allow_sqlite=allow_sqlite,
        )

    def _validate_run_dir(self, raw_run_dir: Any) -> tuple[Path, dict[str, Any]]:
        run_path = self._resolve_inside_roots(raw_run_dir, must_exist=True, expect_dir=True)
        manifest_path = self._resolve_inside_roots(
            run_path / "research.json", must_exist=True, expect_dir=False
        )
        self._resolve_inside_roots(
            run_path / "research.sqlite",
            must_exist=True,
            expect_dir=False,
            allow_sqlite=True,
        )
        manifest = read_json(manifest_path)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("study_id"), str):
            raise ProtocolError("research.json 缺少合法的 study_id")
        project_raw = manifest.get("project")
        if not isinstance(project_raw, str) or not project_raw.strip():
            raise ProtocolError("research.json 缺少合法的 project 路径")
        self._resolve_inside_roots(project_raw, must_exist=True, expect_dir=True)
        return run_path, manifest

    def _scan_workspace_targets(
        self,
    ) -> tuple[dict[str, list[Path]], list[tuple[Path, str]], list[tuple[Path, str]]]:
        studies: dict[str, list[Path]] = {}
        intakes: list[tuple[Path, str]] = []
        multisources: list[tuple[Path, str]] = []
        visited_dirs = 0

        for root in self.allowed_roots:
            queue: deque[tuple[Path, int]] = deque([(root, 0)])
            while queue:
                current, depth = queue.popleft()
                visited_dirs += 1
                if visited_dirs > MAX_SCAN_DIRS:
                    break
                if _is_symlink_or_reparse(current):
                    continue

                # Check if current is a study run_dir
                r_json = current / "research.json"
                r_db = current / "research.sqlite"
                if (
                    r_json.is_file()
                    and r_db.is_file()
                    and not _is_symlink_or_reparse(r_json)
                    and not _is_symlink_or_reparse(r_db)
                ):
                    try:
                        manifest = read_json(r_json)
                        study_id = manifest.get("study_id") if isinstance(manifest, dict) else None
                        project_raw = manifest.get("project") if isinstance(manifest, dict) else None
                        if isinstance(study_id, str) and study_id and isinstance(project_raw, str):
                            self._resolve_inside_roots(project_raw, must_exist=True, expect_dir=True)
                            studies.setdefault(study_id, []).append(current.resolve())
                    except (ProtocolError, OSError, ValueError):
                        pass

                # Check if current has .popper-intake/data-card.json or multisource-manifest.json
                intake_dir = current / ".popper-intake"
                if intake_dir.is_dir() and not _is_symlink_or_reparse(intake_dir):
                    rel_project = "." if current == root else current.relative_to(root).as_posix()
                    card_path = intake_dir / "data-card.json"
                    if card_path.is_file() and not _is_symlink_or_reparse(card_path):
                        intakes.append((current.resolve(), rel_project))
                    ms_path = intake_dir / "multisource-manifest.json"
                    if ms_path.is_file() and not _is_symlink_or_reparse(ms_path):
                        multisources.append((current.resolve(), rel_project))

                if depth >= MAX_SCAN_DEPTH:
                    continue
                try:
                    children = sorted(current.iterdir(), key=lambda p: p.name)
                except OSError:
                    continue
                for entry in children:
                    if not entry.is_dir() or _is_symlink_or_reparse(entry):
                        continue
                    if entry.name in _SKIP_SCAN_DIRS or entry.name == ".popper-intake":
                        continue
                    queue.append((entry, depth + 1))

        return studies, intakes, multisources

    def _list_resources(self, *, include_multisource: bool = False) -> list[dict[str, Any]]:
        studies, intakes, multisources = self._scan_workspace_targets()
        resources: list[dict[str, Any]] = []
        for study_id in sorted(studies):
            resources.append({
                "uri": f"popper://study/{study_id}/status",
                "name": f"Study {study_id} Status",
                "mimeType": "application/json",
            })
            resources.append({
                "uri": f"popper://study/{study_id}/claims",
                "name": f"Study {study_id} Claims",
                "mimeType": "application/json",
            })
        seen_intake_uris: set[str] = set()
        for _proj_path, rel_project in sorted(intakes, key=lambda item: item[1]):
            encoded = quote(rel_project, safe="")
            uri = f"popper://intake/{encoded}/data-card"
            if uri in seen_intake_uris:
                continue
            seen_intake_uris.add(uri)
            resources.append({
                "uri": uri,
                "name": f"Intake Data Card ({rel_project})",
                "mimeType": "application/json",
            })
        if include_multisource:
            seen_ms_uris: set[str] = set()
            for _proj_path, rel_project in sorted(multisources, key=lambda item: item[1]):
                encoded = quote(rel_project, safe="")
                uri = f"popper://intake/{encoded}/multisource"
                if uri in seen_ms_uris:
                    continue
                seen_ms_uris.add(uri)
                resources.append({
                    "uri": uri,
                    "name": f"Multisource Intake ({rel_project})",
                    "mimeType": "application/json",
                })
        return resources

    def _read_resource(self, uri: str, *, allow_multisource: bool = False) -> dict[str, Any]:
        if not isinstance(uri, str) or not uri.startswith("popper://"):
            raise ProtocolError(f"不支持的资源 URI: {uri!r}")
        decoded_uri = unquote(uri)
        if (
            any(seg.casefold() == ".popper-index" for seg in decoded_uri.replace("\\", "/").split("/"))
            or "knowledge.sqlite" in decoded_uri.casefold()
        ):
            raise ProtocolError(f"禁止访问跨研究知识索引资源: {uri}")
        rest = uri.removeprefix("popper://")
        parts = rest.split("/")

        if len(parts) == 3 and parts[0] == "study" and parts[2] in {"status", "claims"}:
            study_id, view = parts[1], parts[2]
            if not study_id or ".." in study_id:
                raise ProtocolError(f"非法的 study_id: {study_id!r}")
            studies, _, _ = self._scan_workspace_targets()
            matches = studies.get(study_id, [])
            if not matches:
                raise ProtocolError(f"未找到 Study: {study_id}")
            if len(matches) > 1:
                raise ProtocolError(f"Study ID 存在多个匹配运行目录，拒绝歧义读取: {study_id}")
            run_path, _manifest = self._validate_run_dir(matches[0])
            state = read_research_state(run_path)
            if not state.get("ok"):
                raise ProtocolError(state.get("reason") or "读取研究状态失败")
            if view == "status":
                return {
                    "study_id": study_id,
                    "study": state["study"],
                    "phase": state.get("lifecycle_phase") or state.get("phase"),
                    "state_version": state.get("state_version"),
                    "budget": state.get("budget"),
                    "status_brief": state.get("status_brief"),
                    "hypotheses": state.get("hypotheses"),
                    "observations": state.get("observations"),
                    "judgments": state.get("judgments"),
                    "claims": state.get("claims"),
                    "integrity": (state.get("experiment_graph") or {}).get("integrity"),
                }
            return {
                "study_id": study_id,
                "claims": state.get("claims", []),
                "judgments": state.get("judgments", []),
            }

        if len(parts) == 3 and parts[0] == "intake" and parts[2] == "data-card":
            rel_project = unquote(parts[1])
            if rel_project != "." and not is_safe_relative(rel_project):
                raise ProtocolError(f"非法的项目相对路径: {rel_project!r}")
            candidates: list[Path] = []
            for root in self.allowed_roots:
                proj = root if rel_project == "." else (root / rel_project)
                if (proj / ".popper-intake" / "data-card.json").exists():
                    candidates.append(proj)
            if not candidates:
                raise ProtocolError(f"未找到 data-card.json: {rel_project}")
            if len(candidates) > 1:
                raise ProtocolError(f"项目路径在多个根目录下存在歧义: {rel_project}")
            proj_path = self._resolve_inside_roots(candidates[0], must_exist=True, expect_dir=True)
            intake_dir = self._resolve_inside_roots(
                proj_path / ".popper-intake", must_exist=True, expect_dir=True
            )
            card_path = self._resolve_inside_roots(
                intake_dir / "data-card.json", must_exist=True, expect_dir=False
            )
            card = read_json(card_path)
            forbidden = _contains_forbidden_keys(card)
            if forbidden is not None:
                raise ProtocolError(f"data-card.json 包含禁止导出的字段: {forbidden}")
            return card

        if allow_multisource and len(parts) == 3 and parts[0] == "intake" and parts[2] == "multisource":
            rel_project = unquote(parts[1])
            if rel_project != "." and not is_safe_relative(rel_project):
                raise ProtocolError(f"非法的项目相对路径: {rel_project!r}")
            candidates = []
            for root in self.allowed_roots:
                proj = root if rel_project == "." else (root / rel_project)
                if (proj / ".popper-intake" / "multisource-manifest.json").exists():
                    candidates.append(proj)
            if not candidates:
                raise ProtocolError(f"未找到 multisource-manifest.json: {rel_project}")
            if len(candidates) > 1:
                raise ProtocolError(f"项目路径在多个根目录下存在歧义: {rel_project}")
            proj_path = self._resolve_inside_roots(candidates[0], must_exist=True, expect_dir=True)
            intake_dir = self._resolve_inside_roots(
                proj_path / ".popper-intake", must_exist=True, expect_dir=True
            )
            self._resolve_inside_roots(
                intake_dir / "multisource-manifest.json", must_exist=True, expect_dir=False
            )
            from .research.multisource import summarize_multisource_for_context, verify_multisource_bundle

            verification = verify_multisource_bundle(proj_path)
            summary = summarize_multisource_for_context(proj_path)
            forbidden = _contains_forbidden_keys(summary)
            if forbidden is not None:
                raise ProtocolError(f"multisource summary 包含禁止导出的字段: {forbidden}")
            return {"verification": verification, "summary": summary}

        raise ProtocolError(f"不支持或受限的 MCP 资源 URI: {uri}")


class PopperMCPServer(_BasePopperMCPServer):
    """Legacy zero-dependency JSON-RPC 2.0 MCP server strictly bounded to `allowed_roots`."""

    server_version = "0.1.0"

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "popper.study_status":
            if set(args) != {"run_dir"}:
                raise ProtocolError("popper.study_status 参数不合法")
            run_path, _manifest = self._validate_run_dir(args["run_dir"])
            state = read_research_state(run_path)
            if not state.get("ok"):
                raise ProtocolError(state.get("reason") or "读取研究状态失败")
            return {
                "study_id": state["manifest"]["study_id"],
                "summary": summarize_research_status(state),
                "state": state,
            }

        if name == "popper.preview_context":
            if not {"run_dir"} <= set(args) or set(args) - {"run_dir", "profile"}:
                raise ProtocolError("popper.preview_context 参数不合法")
            profile = args.get("profile", "evidence_driven")
            run_path, _manifest = self._validate_run_dir(args["run_dir"])
            controller = ResearchController(run_path, readonly=True)
            try:
                return ResearchRuntime.preview_context(controller, profile=profile)
            finally:
                controller.close()

        if name == "popper.intake_inspect":
            if set(args) != {"project_dir"}:
                raise ProtocolError("popper.intake_inspect 参数不合法")
            project_path = self._resolve_inside_roots(
                args["project_dir"], must_exist=True, expect_dir=True
            )
            intake_dir = self._resolve_inside_roots(
                project_path / ".popper-intake", must_exist=True, expect_dir=True
            )
            card_candidate = intake_dir / "data-card.json"
            reg_candidate = intake_dir / "adapter-registry.json"
            data_card = None
            adapter_registry = None
            if card_candidate.exists() or _is_symlink_or_reparse(card_candidate):
                card_path = self._resolve_inside_roots(
                    card_candidate, must_exist=True, expect_dir=False
                )
                data_card = read_json(card_path)
                forbidden = _contains_forbidden_keys(data_card)
                if forbidden is not None:
                    raise ProtocolError(f"data-card.json 包含禁止导出的字段: {forbidden}")
            if reg_candidate.exists() or _is_symlink_or_reparse(reg_candidate):
                reg_path = self._resolve_inside_roots(
                    reg_candidate, must_exist=True, expect_dir=False
                )
                adapter_registry = read_json(reg_path)
            if data_card is None and adapter_registry is None:
                raise ProtocolError("未找到 data-card.json 或 adapter-registry.json")
            return {
                "project_dir": str(project_path),
                "data_card": data_card,
                "adapter_registry": adapter_registry,
            }

        if name == "popper.propose_hypothesis":
            required = {
                "run_dir",
                "study_id",
                "expected_version",
                "idempotency_key",
                *HYPOTHESIS_PROPOSAL_FIELDS,
            }
            if not required <= set(args) or set(args) - required - {"trace_id"}:
                raise ProtocolError("popper.propose_hypothesis 参数不合法")
            run_path, manifest = self._validate_run_dir(args["run_dir"])
            if manifest["study_id"] != args["study_id"]:
                raise ProtocolError("study_id 与 research.json 不一致")
            trace_id = args.get("trace_id") or f"trc_{uuid.uuid4().hex[:16]}"
            payload = {field: args[field] for field in HYPOTHESIS_PROPOSAL_FIELDS}
            store = ResearchStore(run_path / "research.sqlite")
            try:
                return store.execute_command(
                    args["study_id"],
                    "create_hypothesis",
                    payload,
                    idempotency_key=args["idempotency_key"],
                    expected_version=args["expected_version"],
                    actor="mcp_agent",
                    trace_id=trace_id,
                )
            finally:
                store.close()

        if name == "popper.create_design":
            required = {
                "run_dir",
                "study_id",
                "expected_version",
                "idempotency_key",
                *DESIGN_PROPOSAL_FIELDS,
            }
            if not required <= set(args) or set(args) - required - {"trace_id"}:
                raise ProtocolError("popper.create_design 参数不合法")
            run_path, manifest = self._validate_run_dir(args["run_dir"])
            if manifest["study_id"] != args["study_id"]:
                raise ProtocolError("study_id 与 research.json 不一致")
            trace_id = args.get("trace_id") or f"trc_{uuid.uuid4().hex[:16]}"
            payload = {field: args[field] for field in DESIGN_PROPOSAL_FIELDS}
            store = ResearchStore(run_path / "research.sqlite")
            try:
                return store.execute_command(
                    args["study_id"],
                    "create_design",
                    payload,
                    idempotency_key=args["idempotency_key"],
                    expected_version=args["expected_version"],
                    actor="mcp_agent",
                    trace_id=trace_id,
                )
            finally:
                store.close()

        if name == "popper.compile_proof_bundle":
            if not {"run_dir", "out_path"} <= set(args) or set(args) - {"run_dir", "out_path", "format"}:
                raise ProtocolError("popper.compile_proof_bundle 参数不合法")
            run_path, _manifest = self._validate_run_dir(args["run_dir"])
            fmt = args.get("format", "zip")
            out_path = self._resolve_inside_roots(
                args["out_path"],
                must_exist=False,
                expect_dir=None if fmt == "dir" else False,
            )
            return compile_proof_bundle(run_path, out_path, format=fmt)

        if name == "popper.verify_proof_bundle":
            if set(args) != {"bundle_path"}:
                raise ProtocolError("popper.verify_proof_bundle 参数不合法")
            bundle_path = self._resolve_inside_roots(args["bundle_path"], must_exist=True)
            return verify_proof_bundle(bundle_path)

        raise ProtocolError(f"未注册的 MCP 工具: {name}")

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            msg_id = msg.get("id") if isinstance(msg, dict) else None
            return _jsonrpc_error(msg_id, -32600, "Invalid Request")

        method = msg["method"]
        has_id = "id" in msg
        msg_id = msg.get("id")
        params = msg.get("params")

        if method == "notifications/initialized" or (method.startswith("notifications/") and not has_id):
            return None
        if not has_id:
            return None

        if method == "initialize":
            return _jsonrpc_result(msg_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "popper-mcp", "version": self.server_version},
            })

        if method == "ping":
            return _jsonrpc_result(msg_id, {})

        if method == "tools/list":
            return _jsonrpc_result(msg_id, {"tools": _LEGACY_TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _jsonrpc_error(msg_id, -32602, "tools/call requires string params.name")
            tool_name = params["name"]
            if tool_name not in _REGISTERED_TOOL_NAMES:
                return _jsonrpc_error(msg_id, -32601, f"Unknown or blocked tool: {tool_name}")
            raw_args = params.get("arguments")
            if raw_args is None:
                raw_args = {}
            if not isinstance(raw_args, dict):
                return _jsonrpc_error(msg_id, -32602, "tools/call arguments must be an object")
            try:
                result = self._call_tool(tool_name, raw_args)
            except (ProtocolError, OSError, ValueError, KeyError, TypeError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {
                "content": [{
                    "type": "text",
                    "text": json.dumps(result, ensure_ascii=False, allow_nan=False),
                }],
                "structuredContent": result,
                "isError": False,
            })

        if method == "resources/list":
            try:
                resources = self._list_resources(include_multisource=False)
            except (ProtocolError, OSError, ValueError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {"resources": resources})

        if method == "resources/read":
            if not isinstance(params, dict) or not isinstance(params.get("uri"), str):
                return _jsonrpc_error(msg_id, -32602, "resources/read requires string params.uri")
            uri = params["uri"]
            try:
                data = self._read_resource(uri, allow_multisource=False)
            except (ProtocolError, OSError, ValueError, KeyError, TypeError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, ensure_ascii=False, allow_nan=False),
                }],
            })

        return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")

    def serve(self, stdin=None, stdout=None) -> int:
        in_stream = sys.stdin if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                resp = _jsonrpc_error(None, -32700, "Parse error")
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False, allow_nan=False) + "\n")
                out_stream.flush()
        return 0


class MCPServer(_BasePopperMCPServer):
    """MCP v2 stdio server supporting Content-Length + JSONL per-request framing and 8 bounded tools."""

    server_version = "0.2.0"

    def __init__(
        self,
        allowed_roots: tuple[Path | str, ...] | list[Path | str],
        *,
        default_project: Path | str | None = None,
        default_run_dir: Path | str | None = None,
    ) -> None:
        super().__init__(allowed_roots)
        self.default_project: Path | None = (
            self._resolve_inside_roots(default_project, must_exist=True, expect_dir=True)
            if default_project is not None
            else None
        )
        self.default_run_dir: Path | None = (
            self._validate_run_dir(default_run_dir)[0]
            if default_run_dir is not None
            else None
        )

    def _pick_run_dir(self, raw_run_dir: Any) -> tuple[Path, dict[str, Any]]:
        target = self.default_run_dir if raw_run_dir is None else raw_run_dir
        if target is None:
            raise ProtocolError("缺少 run_dir 参数（且未配置 --run-dir 默认值）")
        return self._validate_run_dir(target)

    def _pick_project_dir(self, raw_project_dir: Any) -> Path:
        target = self.default_project if raw_project_dir is None else raw_project_dir
        if target is None:
            raise ProtocolError("缺少 project_dir 参数（且未配置 --project 默认值）")
        return self._resolve_inside_roots(target, must_exist=True, expect_dir=True)

    def _resolve_literature_index(self, raw_index_path: Any) -> Path:
        resolved = self._resolve_inside_roots(
            raw_index_path,
            must_exist=True,
            expect_dir=False,
            allow_sqlite=True,
        )
        folded = resolved.name.casefold()
        if (
            folded.startswith("research.sqlite")
            or folded.startswith("holdout.sqlite")
            or folded.startswith("model-calls.sqlite")
            or folded.startswith("knowledge.sqlite")
        ):
            raise ProtocolError(f"禁止将受保护的研究/保留集数据库作为文献图谱索引读取: {resolved.name}")
        if not (folded.endswith(".sqlite") or folded.endswith(".sqlite3") or folded.endswith(".db")):
            raise ProtocolError(f"文献图谱索引必须是 .sqlite/.sqlite3/.db 文件: {resolved.name}")
        return resolved

    def _resolve_swarm_debate_db(self, raw_db_path: Any, *, must_exist: bool = True) -> Path:
        resolved = self._resolve_inside_roots(
            raw_db_path,
            must_exist=must_exist,
            expect_dir=False,
            allow_sqlite=True,
        )
        folded = resolved.name.casefold()
        if (
            folded.startswith("research.sqlite")
            or folded.startswith("holdout.sqlite")
            or folded.startswith("model-calls.sqlite")
            or folded.startswith("knowledge.sqlite")
        ):
            raise ProtocolError(f"禁止将受保护的研究/保留集数据库作为蜂群辩论队列: {resolved.name}")
        if not (folded.endswith(".sqlite") or folded.endswith(".sqlite3") or folded.endswith(".db")):
            raise ProtocolError(f"蜂群辩论队列必须是 .sqlite/.sqlite3/.db 文件: {resolved.name}")
        return resolved

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "popper_study_status":
            if set(args) - {"run_dir"}:
                raise ProtocolError("popper_study_status 参数不合法")
            run_path, _manifest = self._pick_run_dir(args.get("run_dir"))
            state = read_research_state(run_path)
            if not state.get("ok"):
                raise ProtocolError(state.get("reason") or "读取研究状态失败")
            return {
                "study_id": state["manifest"]["study_id"],
                "summary": summarize_research_status(state),
                "state": state,
            }

        if name == "popper_context_preview":
            if set(args) - {"run_dir", "profile"}:
                raise ProtocolError("popper_context_preview 参数不合法")
            profile = args.get("profile", "evidence_driven")
            run_path, _manifest = self._pick_run_dir(args.get("run_dir"))
            controller = ResearchController(run_path, readonly=True)
            try:
                return ResearchRuntime.preview_context(controller, profile=profile)
            finally:
                controller.close()

        if name == "popper_verify_store":
            if set(args) - {"run_dir"}:
                raise ProtocolError("popper_verify_store 参数不合法")
            run_path, _manifest = self._pick_run_dir(args.get("run_dir"))
            store = ResearchStore(run_path / "research.sqlite", readonly=True)
            try:
                return store.verify()
            finally:
                store.close()

        if name == "popper_check_manuscript":
            allowed_keys = {"manuscript_path", "manuscript_json", "text", "project_dir", "run_dir"}
            if set(args) - allowed_keys:
                raise ProtocolError("popper_check_manuscript 参数不合法")

            roots: list[Path] = []
            run_dirs: list[Path] = []
            if args.get("project_dir") is not None:
                roots.append(self._pick_project_dir(args["project_dir"]))
            elif self.default_project is not None:
                roots.append(self.default_project)

            if args.get("run_dir") is not None:
                run_path, manifest = self._pick_run_dir(args["run_dir"])
                run_dirs.append(run_path)
                proj = self._resolve_inside_roots(manifest["project"], must_exist=True, expect_dir=True)
                if proj not in roots:
                    roots.append(proj)
            elif self.default_run_dir is not None:
                run_dirs.append(self.default_run_dir)
                manifest = read_json(self.default_run_dir / "research.json")
                proj = self._resolve_inside_roots(manifest["project"], must_exist=True, expect_dir=True)
                if proj not in roots:
                    roots.append(proj)

            context = load_known_manuscript_context(*roots, run_dirs=tuple(run_dirs))
            known_ids = context["known_ids"]
            if args.get("manuscript_path") is not None:
                ms_path = self._resolve_inside_roots(
                    args["manuscript_path"], must_exist=True, expect_dir=False
                )
                if ms_path.suffix.lower() == ".json":
                    body_text = manuscript_body_text(read_json(ms_path))
                else:
                    body_text = ms_path.read_text(encoding="utf-8")
            elif args.get("manuscript_json") is not None:
                body_text = manuscript_body_text(args["manuscript_json"])
            elif isinstance(args.get("text"), str):
                body_text = args["text"]
            else:
                raise ProtocolError("popper_check_manuscript 需要 manuscript_path、manuscript_json 或 text")
            return validate_manuscript_writing(
                body_text,
                known_ids=known_ids,
                authoritative_values=context["authoritative_values"],
                liveness_by_id=context["liveness_by_id"],
            )

        if name == "popper_multisource_status":
            if set(args) - {"project_dir"}:
                raise ProtocolError("popper_multisource_status 参数不合法")
            project_path = self._pick_project_dir(args.get("project_dir"))
            intake_dir = project_path / ".popper-intake"
            if _is_symlink_or_reparse(intake_dir):
                raise ProtocolError("路径包含禁止的符号链接或重解析点: .popper-intake")
            manifest_path = intake_dir / "multisource-manifest.json"
            if _is_symlink_or_reparse(manifest_path):
                raise ProtocolError("路径包含禁止的符号链接或重解析点: multisource-manifest.json")
            if not manifest_path.exists():
                return {"registered": False, "project_dir": str(project_path)}
            self._resolve_inside_roots(manifest_path, must_exist=True, expect_dir=False)
            from .research.multisource import (
                summarize_multisource_for_context,
                verify_multisource_bundle,
            )

            try:
                verification = verify_multisource_bundle(project_path)
            except ProtocolError as exc:
                return {
                    "registered": True,
                    "ok": False,
                    "reason": str(exc),
                    "project_dir": str(project_path),
                }
            summary = summarize_multisource_for_context(project_path)
            forbidden = _contains_forbidden_keys(summary)
            if forbidden is not None:
                raise ProtocolError(f"multisource summary 包含禁止导出的字段: {forbidden}")
            return {
                "registered": True,
                "ok": True,
                "project_dir": str(project_path),
                "verification": verification,
                "summary": summary,
            }

        if name == "popper_compile_proof":
            if "out_path" not in args or set(args) - {"run_dir", "out_path", "format", "manuscript_json"}:
                raise ProtocolError("popper_compile_proof 参数不合法")
            run_path, _manifest = self._pick_run_dir(args.get("run_dir"))
            fmt = args.get("format", "zip")
            out_path = self._resolve_inside_roots(
                args["out_path"],
                must_exist=False,
                expect_dir=None if fmt == "dir" else False,
            )
            ms_path = None
            if args.get("manuscript_json") is not None:
                ms_path = self._resolve_inside_roots(
                    args["manuscript_json"], must_exist=True, expect_dir=False
                )
            return compile_proof_bundle(run_path, out_path, format=fmt, manuscript_json=ms_path)

        if name == "popper_verify_proof":
            if "bundle_path" not in args or set(args) - {"bundle_path", "require_signature"}:
                raise ProtocolError("popper_verify_proof 参数不合法")
            bundle_path = self._resolve_inside_roots(args["bundle_path"], must_exist=True)
            req_sig = args.get("require_signature", False)
            if type(req_sig) is not bool:
                raise ProtocolError("require_signature 必须是布尔值")
            return verify_proof_bundle(bundle_path, require_signature=req_sig)

        if name == "popper_memory_note":
            if "text" not in args or set(args) - {"run_dir", "kind", "text", "refs", "study_id"}:
                raise ProtocolError("popper_memory_note 参数不合法")
            text = args.get("text")
            if not isinstance(text, str) or not text.strip():
                raise ProtocolError("text 必须是非空字符串")
            norm_text = normalize_memory_text(text)
            if _MEMORY_NOTE_BLOCKED_RE.search(text) or _MEMORY_NOTE_BLOCKED_RE.search(norm_text):
                raise ProtocolError("popper_memory_note 拒绝包含敏感凭据、保留集数据或越权裁定指令的文本")
            validate_memory_text(text)
            run_path, manifest = self._pick_run_dir(args.get("run_dir"))
            kind = args.get("kind", "resume_checkpoint")
            if not isinstance(kind, str):
                raise ProtocolError("kind 必须是字符串")
            refs = args.get("refs")
            if refs is not None:
                if not isinstance(refs, list) or any(not isinstance(r, str) for r in refs):
                    raise ProtocolError("refs 必须是字符串列表")
                for r in refs:
                    norm_r = normalize_memory_text(r)
                    if _MEMORY_NOTE_BLOCKED_RE.search(r) or _MEMORY_NOTE_BLOCKED_RE.search(norm_r):
                        raise ProtocolError("popper_memory_note refs 包含禁止内容")
                    validate_memory_text(r)
            study_id = args.get("study_id") or manifest["study_id"]
            if study_id != manifest["study_id"]:
                raise ProtocolError("study_id 与 research.json 不一致")
            entry_id = record_memory_entry(
                run_path,
                kind,
                text,
                refs=refs or (),
                study_id=study_id,
            )
            return {
                "status": "recorded" if entry_id else "ignored",
                "id": entry_id,
                "kind": kind,
                "run_dir": str(run_path),
            }

        if name == "popper_literature_gaps":
            allowed_keys = {"index_path", "topic", "limit", "verified_only"}
            if "index_path" not in args or set(args) - allowed_keys:
                raise ProtocolError("popper_literature_gaps 参数不合法")
            index_path = self._resolve_literature_index(args["index_path"])
            topic = args.get("topic")
            if topic is not None and not isinstance(topic, str):
                raise ProtocolError("topic 必须是字符串")
            limit = args.get("limit", 10)
            if type(limit) is not int or not 1 <= limit <= 50:
                raise ProtocolError("limit 必须是 1..50 的整数")
            verified_only = args.get("verified_only", True)
            if type(verified_only) is not bool:
                raise ProtocolError("verified_only 必须是布尔值")
            from .literature import LiteratureGraphStore

            with LiteratureGraphStore(index_path, readonly=True) as lit_store:
                gaps = lit_store.find_knowledge_gaps(limit=limit, topic=topic)
                contradictions = lit_store.find_contradictions(
                    topic=topic, verified_only=verified_only
                )
                return {
                    "index_path": str(index_path),
                    "stats": lit_store.stats(),
                    "contradictions": contradictions,
                    "gaps": [g.to_dict() for g in gaps],
                }

        if name == "popper_propose_charter":
            allowed_keys = {"index_path", "topic", "max_gaps", "evaluator_id", "threshold"}
            if "index_path" not in args or set(args) - allowed_keys:
                raise ProtocolError("popper_propose_charter 参数不合法")
            index_path = self._resolve_literature_index(args["index_path"])
            topic = args.get("topic")
            if topic is not None and not isinstance(topic, str):
                raise ProtocolError("topic 必须是字符串")
            max_gaps = args.get("max_gaps", 3)
            if type(max_gaps) is not int or not 1 <= max_gaps <= 10:
                raise ProtocolError("max_gaps 必须是 1..10 的整数")
            evaluator_id = args.get("evaluator_id", "mae-v1")
            if not isinstance(evaluator_id, str) or not evaluator_id.strip():
                raise ProtocolError("evaluator_id 必须是非空字符串")
            threshold = args.get("threshold", 0.05)
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or threshold < 0:
                raise ProtocolError("threshold 必须是非负数值")
            from .literature import LiteratureGraphStore
            from .research.charter import (
                CharterFormulator,
                compile_charter_to_preregistration_draft,
                validate_charter,
            )

            with LiteratureGraphStore(index_path, readonly=True) as lit_store:
                formulator = CharterFormulator(
                    evaluator_id=evaluator_id,
                    threshold=float(threshold),
                )
                charter = formulator.propose(lit_store, topic=topic, max_gaps=max_gaps)
                validation = validate_charter(charter, lit_store)
                if not validation.ok:
                    raise ProtocolError(
                        "Proposed charter failed validation: "
                        + "; ".join(f"{i.code}({i.path})" for i in validation.issues)
                    )
                draft = compile_charter_to_preregistration_draft(charter, lit_store)
                return {
                    "charter": charter.to_dict(),
                    "validation": validation.to_dict(),
                    "preregistration_draft": draft,
                }

        if name == "popper_swarm_status":
            if set(args) != {"debate_db"}:
                raise ProtocolError("popper_swarm_status 参数不合法")
            debate_path = self._resolve_swarm_debate_db(args["debate_db"], must_exist=True)
            from .swarm import SwarmDebateStore

            with SwarmDebateStore(debate_path, readonly=True) as debate_store:
                return {
                    "debate_db": str(debate_path),
                    "chain_verification": debate_store.verify_chain(),
                    "summary": debate_store.summary(),
                    "decisions": debate_store.list_decisions(),
                }

        if name == "popper_swarm_propose":
            allowed_keys = {"literature_index", "debate_db", "topic", "max_rounds", "dev_budget"}
            if "literature_index" not in args or set(args) - allowed_keys:
                raise ProtocolError("popper_swarm_propose 参数不合法")
            lit_path = self._resolve_literature_index(args["literature_index"])
            topic = args.get("topic")
            if topic is not None and not isinstance(topic, str):
                raise ProtocolError("topic 必须是字符串")
            max_rounds = args.get("max_rounds", 2)
            if type(max_rounds) is not int or not 1 <= max_rounds <= 5:
                raise ProtocolError("max_rounds 必须是 1..5 的整数")
            dev_budget = args.get("dev_budget", 4)
            if type(dev_budget) is not int or not 1 <= dev_budget <= 20:
                raise ProtocolError("dev_budget 必须是 1..20 的整数")

            from .literature import LiteratureGraphStore
            from .swarm import SwarmDebateStore
            from .swarm.coordinator import ResearchSwarmCoordinator

            if args.get("debate_db") is not None:
                debate_path = self._resolve_swarm_debate_db(args["debate_db"], must_exist=False)
                with (
                    LiteratureGraphStore(lit_path, readonly=True) as lit_store,
                    SwarmDebateStore(debate_path, readonly=False) as debate_store,
                ):
                    coord = ResearchSwarmCoordinator(
                        debate_store,
                        literature_store=lit_store,
                        max_rounds=max_rounds,
                        dev_budget=dev_budget,
                    )
                    return coord.run(topic=topic).to_dict()

            import tempfile as _tempfile
            with _tempfile.TemporaryDirectory(prefix="popper_mcp_swarm_") as tmp_dir:
                ephemeral_db = Path(tmp_dir) / "debate.sqlite"
                with (
                    LiteratureGraphStore(lit_path, readonly=True) as lit_store,
                    SwarmDebateStore(ephemeral_db, readonly=False) as debate_store,
                ):
                    coord = ResearchSwarmCoordinator(
                        debate_store,
                        literature_store=lit_store,
                        max_rounds=max_rounds,
                        dev_budget=dev_budget,
                    )
                    return coord.run(topic=topic).to_dict()

        if name == "popper_compile_mechanism":
            if set(args) != {"program"} or not isinstance(args.get("program"), dict):
                raise ProtocolError("popper_compile_mechanism 参数不合法")
            from .mechanism import InterventionCompiler

            return InterventionCompiler().compile(args["program"]).to_dict()

        if name == "popper_compile_paper":
            allowed_keys = {"doc", "out_dir", "literature_index"}
            if not {"doc", "out_dir"} <= set(args) or set(args) - allowed_keys:
                raise ProtocolError("popper_compile_paper 参数不合法")
            if not isinstance(args.get("doc"), dict):
                raise ProtocolError("doc 必须是 JSON 对象")
            out_dir = self._resolve_inside_roots(
                args["out_dir"], must_exist=False, expect_dir=None
            )
            if out_dir.exists() and not out_dir.is_dir():
                raise ProtocolError(f"out_dir 必须是目录路径: {out_dir.name}")
            from contextlib import nullcontext
            from .literature import LiteratureGraphStore
            from .paper import ProofCarryingPaperCompiler

            lit_ctx = (
                LiteratureGraphStore(
                    self._resolve_literature_index(args["literature_index"]), readonly=True
                )
                if args.get("literature_index") is not None
                else nullcontext(None)
            )
            with lit_ctx as lit_store:
                return ProofCarryingPaperCompiler().compile(
                    args["doc"], out_dir, literature_store=lit_store
                ).to_dict()

        if name == "popper_verify_paper":
            allowed_keys = {"paper_dir", "literature_index"}
            if "paper_dir" not in args or set(args) - allowed_keys:
                raise ProtocolError("popper_verify_paper 参数不合法")
            paper_dir = self._resolve_inside_roots(
                args["paper_dir"], must_exist=True, expect_dir=True
            )
            from contextlib import nullcontext
            from .literature import LiteratureGraphStore
            from .paper import verify_compiled_paper

            lit_ctx = (
                LiteratureGraphStore(
                    self._resolve_literature_index(args["literature_index"]), readonly=True
                )
                if args.get("literature_index") is not None
                else nullcontext(None)
            )
            with lit_ctx as lit_store:
                return verify_compiled_paper(paper_dir, literature_store=lit_store).to_dict()

        raise ProtocolError(f"未注册的 MCP 工具: {name}")

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            msg_id = msg.get("id") if isinstance(msg, dict) else None
            return _jsonrpc_error(msg_id, -32600, "Invalid Request")

        method = msg["method"]
        has_id = "id" in msg
        msg_id = msg.get("id")
        params = msg.get("params")

        if method == "notifications/initialized" or (method.startswith("notifications/") and not has_id):
            return None
        if not has_id:
            return None

        if method == "initialize":
            return _jsonrpc_result(msg_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "popper-mcp", "version": self.server_version},
            })

        if method == "ping":
            return _jsonrpc_result(msg_id, {})

        if method == "tools/list":
            return _jsonrpc_result(msg_id, {"tools": _V2_TOOL_DEFINITIONS})

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _jsonrpc_error(msg_id, -32602, "tools/call requires string params.name")
            tool_name = params["name"]
            if tool_name not in _V2_REGISTERED_TOOL_NAMES:
                return _jsonrpc_error(msg_id, -32601, f"Unknown or blocked tool: {tool_name}")
            raw_args = params.get("arguments")
            if raw_args is None:
                raw_args = {}
            if not isinstance(raw_args, dict):
                return _jsonrpc_error(msg_id, -32602, "tools/call arguments must be an object")
            try:
                result = self._call_tool(tool_name, raw_args)
            except (ProtocolError, OSError, ValueError, KeyError, TypeError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {
                "content": [{
                    "type": "text",
                    "text": json.dumps(result, ensure_ascii=False, allow_nan=False),
                }],
                "structuredContent": result,
                "isError": False,
            })

        if method == "resources/list":
            try:
                resources = self._list_resources(include_multisource=True)
            except (ProtocolError, OSError, ValueError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {"resources": resources})

        if method == "resources/read":
            if not isinstance(params, dict) or not isinstance(params.get("uri"), str):
                return _jsonrpc_error(msg_id, -32602, "resources/read requires string params.uri")
            uri = params["uri"]
            try:
                data = self._read_resource(uri, allow_multisource=True)
            except (ProtocolError, OSError, ValueError, KeyError, TypeError) as exc:
                return _jsonrpc_error(msg_id, -32602, str(exc))
            return _jsonrpc_result(msg_id, {
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, ensure_ascii=False, allow_nan=False),
                }],
            })

        return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _read_framed_request(in_stream: Any, *, is_binary: bool) -> tuple[str | None, bytes | None, str | None]:
        """Read one JSON-RPC message using either Content-Length or JSONL framing.

        Returns `(framing, payload_bytes, parse_error_message)`.
        `(None, None, None)` indicates clean EOF.
        """
        while True:
            raw_line = in_stream.readline()
            if not raw_line:
                return None, None, None
            line_bytes = raw_line if is_binary else raw_line.encode("utf-8")
            stripped = line_bytes.strip()
            if not stripped:
                continue
            break

        if stripped.startswith(b"{") or stripped.startswith(b"["):
            return "jsonl", stripped, None

        # Parse Content-Length / LSP header block.
        headers: dict[str, str] = {}
        cur_line = stripped
        while True:
            try:
                decoded_line = cur_line.decode("ascii")
            except UnicodeDecodeError:
                return "jsonl", None, "Invalid header encoding"
            if ":" not in decoded_line:
                # Fallback: malformed JSONL line
                return "jsonl", cur_line, None
            key, val = decoded_line.split(":", 1)
            headers[key.strip().lower()] = val.strip()

            next_raw = in_stream.readline()
            if not next_raw:
                return "content-length", None, "Unexpected EOF in headers"
            next_bytes = next_raw if is_binary else next_raw.encode("utf-8")
            if not next_bytes.strip():
                break
            cur_line = next_bytes.strip()

        raw_len = headers.get("content-length")
        if raw_len is None or not raw_len.isdigit():
            return "content-length", None, "Missing or invalid Content-Length header"
        length = int(raw_len)
        if length <= 0 or length > MAX_CONTENT_LENGTH:
            return "content-length", None, "Content-Length out of bounds"

        if is_binary:
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                chunk = in_stream.read(remaining)
                if not chunk:
                    return "content-length", None, "Unexpected EOF while reading body"
                chunks.append(chunk)
                remaining -= len(chunk)
            body = b"".join(chunks)
        else:
            # Text stream fallback (e.g. io.StringIO in tests): read one char at a time
            # so multibyte UTF-8 bodies never overshoot into the next message.
            text_chunks: list[str] = []
            collected_bytes = 0
            while collected_bytes < length:
                ch = in_stream.read(1)
                if not ch:
                    return "content-length", None, "Unexpected EOF while reading body"
                text_chunks.append(ch)
                collected_bytes += len(ch.encode("utf-8"))
            body = "".join(text_chunks).encode("utf-8")

        return "content-length", body, None

    @staticmethod
    def _write_framed_response(out_stream: Any, resp: dict[str, Any], framing: str, *, is_binary: bool) -> None:
        encoded = json.dumps(resp, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if framing == "content-length":
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            payload = header + encoded
        else:
            payload = encoded + b"\n"
        if is_binary:
            out_stream.write(payload)
        else:
            out_stream.write(payload.decode("utf-8"))
        out_stream.flush()

    def serve_stdio(self, stdin=None, stdout=None) -> int:
        if stdin is None:
            in_stream = getattr(sys.stdin, "buffer", sys.stdin)
        else:
            in_stream = stdin
        if stdout is None:
            out_stream = getattr(sys.stdout, "buffer", sys.stdout)
        else:
            out_stream = stdout

        import io as _io
        in_binary = isinstance(in_stream, (_io.BufferedIOBase, _io.RawIOBase))
        out_binary = isinstance(out_stream, (_io.BufferedIOBase, _io.RawIOBase))

        while True:
            framing, body, header_err = self._read_framed_request(in_stream, is_binary=in_binary)
            if framing is None:
                break
            if header_err is not None or body is None:
                resp = _jsonrpc_error(None, -32700, header_err or "Parse error")
            else:
                try:
                    msg = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    resp = _jsonrpc_error(None, -32700, "Parse error")
                else:
                    resp = self.handle_message(msg)
            if resp is not None:
                self._write_framed_response(out_stream, resp, framing, is_binary=out_binary)
        return 0

    serve = serve_stdio


__all__ = [
    "MAX_SCAN_DEPTH",
    "MAX_SCAN_DIRS",
    "MCPServer",
    "PROTOCOL_VERSION",
    "PopperMCPServer",
]
