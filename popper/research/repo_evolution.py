"""Multi-file Git repository evolution & atomic worktree patch engine (M9-1).

Extends Popper beyond single-file `model.py` patches into real multi-module Git
repositories while preserving strict epistemic/security boundaries:
- Atomic multi-file `search_replace`, `replace_file`, `create_file`, `delete_file`
- Hard `RepoEvolutionPolicy` blocking frozen evaluators, holdouts, oracles, `.git`,
  protected SQLite ledgers, path traversal, and symlinks/reparse points
- Isolated Git worktree (or isolated copy) materialization, deterministic
  content-addressed `tree_sha256`, and pre-flight syntax/smoke verification with
  automatic rollback on failure.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
from typing import Any

from ..core import ProtocolError, digest, file_hash, portable_path, read_json
from .revisions import _normalize_newlines, apply_search_replace

REPO_EVOLUTION_SCHEMA_VERSION = "popper.repo-evolution/v1"
PATCH_OP_KINDS = frozenset({"search_replace", "replace_file", "create_file", "delete_file"})
DEFAULT_ALLOWED_EXTENSIONS = frozenset({
    ".py", ".json", ".yaml", ".yml", ".toml", ".sh",
    ".c", ".h", ".cpp", ".hpp", ".cu", ".cuh",
    ".txt", ".md", ".cfg", ".ini",
})
_ALWAYS_PROTECTED_PATTERNS = (
    ".git",
    ".git/*",
    ".popper-*",
    ".popper-index",
    ".popper-index/*",
    "holdout*",
    "oracle*",
    "test.json",
    "research.sqlite*",
    "holdout.sqlite*",
    "model-calls.sqlite*",
)
_TREE_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
_REPARSE_ATTRIBUTE = 0x400


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _assert_contained_no_symlink(root: Path, rel_path: str) -> Path:
    norm = portable_path(rel_path)
    if norm is None:
        raise ProtocolError(f"Unsafe relative path (traversal or absolute): {rel_path!r}")
    root_resolved = root.resolve()
    candidate = root_resolved / norm
    cur = candidate
    while True:
        if cur.exists() or cur.is_symlink():
            if _is_symlink_or_reparse(cur):
                raise ProtocolError(f"Symlink/reparse point rejected: {rel_path!r}")
        if cur == root_resolved:
            break
        if cur == cur.parent:
            raise ProtocolError(f"Path escapes repository root: {rel_path!r}")
        cur = cur.parent
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ProtocolError(f"Path escapes repository root: {rel_path!r}")
    return candidate


@dataclass(frozen=True)
class RepoEvolutionPolicy:
    """Hard security & epistemic policy for multi-file repository evolution."""

    protected_paths: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] | None = None
    allowed_extensions: frozenset[str] = DEFAULT_ALLOWED_EXTENSIONS
    max_added_files: int = 8
    max_deleted_files: int = 8
    max_file_bytes: int = 256 * 1024
    max_total_patch_bytes: int = 2 * 1024 * 1024
    allow_create: bool = True
    allow_delete: bool = True

    def validate_path(self, raw_path: str) -> str:
        """Normalize and validate a repo-relative path against protected patterns & extensions."""
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ProtocolError("Patch path must be a non-empty relative string")
        norm = portable_path(raw_path)
        if norm is None:
            err = ProtocolError(f"Path traversal or absolute path rejected: {raw_path!r}")
            err.details = [{"path": "ops.path", "rule": "unsafe_repo_path"}]
            raise err

        parts = PurePosixPath(norm).parts
        lower_norm = norm.casefold()
        for pat in _ALWAYS_PROTECTED_PATTERNS:
            pat_cf = pat.casefold()
            if fnmatch.fnmatch(lower_norm, pat_cf) or any(
                fnmatch.fnmatch(part.casefold(), pat_cf) for part in parts
            ):
                err = ProtocolError(f"Protected path cannot be modified: {norm!r}")
                err.details = [{"path": "ops.path", "rule": "protected_path_forbidden"}]
                raise err

        for protected in self.protected_paths:
            p_norm = portable_path(protected.rstrip("/")) if not any(ch in protected for ch in "*?[") else protected.replace("\\", "/").lstrip("/")
            if p_norm is None:
                continue
            p_cf = p_norm.casefold()
            if (
                lower_norm == p_cf
                or lower_norm.startswith(p_cf.rstrip("/") + "/")
                or fnmatch.fnmatch(lower_norm, p_cf)
            ):
                err = ProtocolError(f"Frozen protected path cannot be modified: {norm!r}")
                err.details = [{"path": "ops.path", "rule": "protected_path_forbidden"}]
                raise err

        if self.allowed_paths is not None:
            matched = False
            for allowed in self.allowed_paths:
                a_cf = allowed.replace("\\", "/").lstrip("/").casefold()
                if (
                    lower_norm == a_cf
                    or lower_norm.startswith(a_cf.rstrip("/") + "/")
                    or fnmatch.fnmatch(lower_norm, a_cf)
                ):
                    matched = True
                    break
            if not matched:
                err = ProtocolError(f"Path {norm!r} is outside policy.allowed_paths")
                err.details = [{"path": "ops.path", "rule": "disallowed_repo_path"}]
                raise err

        suffix = PurePosixPath(norm).suffix.lower()
        if self.allowed_extensions and suffix not in self.allowed_extensions:
            err = ProtocolError(f"Disallowed file extension {suffix!r} for {norm!r}")
            err.details = [{"path": "ops.path", "rule": "disallowed_file_extension"}]
            raise err

        return norm


@dataclass(frozen=True)
class RepoPatchOp:
    """One atomic file operation inside a `RepoPatchSet`."""

    op: str
    path: str
    edits: tuple[dict[str, str], ...] | None = None
    content: str | None = None
    original_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.op not in PATCH_OP_KINDS:
            raise ProtocolError(f"Unsupported repo patch op: {self.op!r}")
        if not isinstance(self.path, str) or not self.path.strip():
            raise ProtocolError("RepoPatchOp path must be non-empty")
        if self.op == "search_replace":
            if not isinstance(self.edits, (list, tuple)) or not self.edits:
                raise ProtocolError(f"search_replace op for {self.path!r} requires non-empty edits")
            object.__setattr__(self, "edits", tuple(dict(e) for e in self.edits))
        elif self.op in {"replace_file", "create_file"}:
            if not isinstance(self.content, str):
                raise ProtocolError(f"{self.op} op for {self.path!r} requires string content")
        elif self.op == "delete_file":
            if self.edits is not None or self.content is not None:
                raise ProtocolError(f"delete_file op for {self.path!r} must not include edits/content")

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "path": self.path,
            "edits": [dict(e) for e in self.edits] if self.edits is not None else None,
            "content": self.content,
            "original_sha256": self.original_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RepoPatchOp":
        if not isinstance(data, dict):
            raise ProtocolError("RepoPatchOp entry must be a JSON object")
        edits = data.get("edits")
        return cls(
            op=str(data.get("op") or ""),
            path=str(data.get("path") or ""),
            edits=tuple(edits) if isinstance(edits, (list, tuple)) else None,
            content=data.get("content"),
            original_sha256=data.get("original_sha256"),
        )


@dataclass(frozen=True)
class RepoPatchSet:
    """Ordered atomic multi-file patch set applied to an isolated repository worktree."""

    ops: tuple[RepoPatchOp, ...]
    rationale: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ops, (list, tuple)) or not self.ops:
            raise ProtocolError("RepoPatchSet requires at least one RepoPatchOp")
        object.__setattr__(self, "ops", tuple(self.ops))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ops": [op.to_dict() for op in self.ops],
            "rationale": self.rationale,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RepoPatchSet":
        if not isinstance(data, dict):
            raise ProtocolError("RepoPatchSet must be a JSON object")
        raw_ops = data.get("ops")
        if not isinstance(raw_ops, (list, tuple)) or not raw_ops:
            raise ProtocolError("RepoPatchSet requires a non-empty 'ops' list")
        return cls(
            ops=tuple(
                op if isinstance(op, RepoPatchOp) else RepoPatchOp.from_dict(op)
                for op in raw_ops
            ),
            rationale=str(data.get("rationale") or ""),
            metadata=data.get("metadata") if isinstance(data.get("metadata"), dict) else {},
        )

    @classmethod
    def from_json_file(cls, path: str | Path) -> "RepoPatchSet":
        p = Path(path).resolve()
        if _is_symlink_or_reparse(p) or not p.is_file():
            raise ProtocolError(f"Patch JSON file not found or unsafe: {p.name}")
        return cls.from_dict(read_json(p))


@dataclass(frozen=True)
class PreFlightResult:
    ok: bool
    syntax_errors: tuple[dict[str, Any], ...] = ()
    smoke_command: tuple[str, ...] | None = None
    smoke_exit_code: int | None = None
    smoke_stdout: str = ""
    smoke_stderr: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "syntax_errors": [dict(e) for e in self.syntax_errors],
            "smoke_command": list(self.smoke_command) if self.smoke_command is not None else None,
            "smoke_exit_code": self.smoke_exit_code,
            "smoke_stdout": self.smoke_stdout,
            "smoke_stderr": self.smoke_stderr,
            "error": self.error,
        }


@dataclass(frozen=True)
class RepoEvolutionResult:
    ok: bool
    worktree_path: str | None
    isolation_mode: str
    base_commit: str | None
    tree_sha256: str | None
    diff: str
    diff_sha256: str
    modified_files: tuple[str, ...]
    created_files: tuple[str, ...]
    deleted_files: tuple[str, ...]
    preflight: PreFlightResult
    rolled_back: bool = False
    error: str | None = None
    schema_version: str = REPO_EVOLUTION_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "worktree_path": self.worktree_path,
            "isolation_mode": self.isolation_mode,
            "base_commit": self.base_commit,
            "tree_sha256": self.tree_sha256,
            "diff": self.diff,
            "diff_sha256": self.diff_sha256,
            "modified_files": list(self.modified_files),
            "created_files": list(self.created_files),
            "deleted_files": list(self.deleted_files),
            "preflight": self.preflight.to_dict(),
            "rolled_back": self.rolled_back,
            "error": self.error,
        }


def compute_repo_tree_sha256(root: str | Path) -> str:
    """Compute a deterministic content-addressed SHA-256 over all regular files in `root`."""
    root_path = Path(root).resolve()
    file_map: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _TREE_SKIP_DIRS and not _is_symlink_or_reparse(Path(dirpath) / d)
        )
        for fname in sorted(filenames):
            if fname in _TREE_SKIP_DIRS:
                continue
            fpath = Path(dirpath) / fname
            if _is_symlink_or_reparse(fpath):
                raise ProtocolError(f"Symlink/reparse file rejected in repo tree: {fname!r}")
            rel = fpath.relative_to(root_path).as_posix()
            file_map[rel] = file_hash(fpath)
    return digest(file_map)


class MultiFileRepoEvolutionEngine:
    """Applies atomic multi-file patches inside isolated Git worktrees with pre-flight rollback."""

    def __init__(
        self,
        repo_root: str | Path,
        policy: RepoEvolutionPolicy | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        if not self.repo_root.is_dir():
            raise ProtocolError(f"Repository root does not exist: {self.repo_root.name}")
        self.policy = policy or RepoEvolutionPolicy()

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd or self.repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    def _git_head_commit(self, base_ref: str = "HEAD") -> str | None:
        proc = self._git("rev-parse", "--verify", base_ref)
        if proc.returncode != 0:
            return None
        commit = proc.stdout.strip()
        if len(commit) == 40 and all(ch in "0123456789abcdef" for ch in commit):
            return commit
        return None

    def validate_patch_set(self, patch_set: RepoPatchSet) -> list[tuple[RepoPatchOp, str]]:
        """Validate all ops in `patch_set` against `self.policy` before touching disk."""
        seen_paths: set[str] = set()
        added = 0
        deleted = 0
        validated: list[tuple[RepoPatchOp, str]] = []
        for op in patch_set.ops:
            norm = self.policy.validate_path(op.path)
            if norm in seen_paths:
                err = ProtocolError(f"Duplicate patch path in RepoPatchSet: {norm!r}")
                err.details = [{"path": "ops.path", "rule": "duplicate_patch_path"}]
                raise err
            seen_paths.add(norm)
            if op.op == "create_file":
                if not self.policy.allow_create:
                    raise ProtocolError(f"create_file is disallowed by policy: {norm!r}")
                added += 1
                if added > self.policy.max_added_files:
                    raise ProtocolError(
                        f"Created files ({added}) exceed policy.max_added_files ({self.policy.max_added_files})"
                    )
            elif op.op == "delete_file":
                if not self.policy.allow_delete:
                    raise ProtocolError(f"delete_file is disallowed by policy: {norm!r}")
                deleted += 1
                if deleted > self.policy.max_deleted_files:
                    raise ProtocolError(
                        f"Deleted files ({deleted}) exceed policy.max_deleted_files ({self.policy.max_deleted_files})"
                    )
            validated.append((op, norm))
        return validated

    def _materialize_workspace(
        self,
        target_dir: Path,
        *,
        base_ref: str = "HEAD",
    ) -> tuple[str, str | None]:
        commit = self._git_head_commit(base_ref)
        if commit is not None:
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            proc = self._git("-c", "core.autocrlf=false", "worktree", "add", "--detach", str(target_dir), commit)
            if proc.returncode == 0:
                return "git_worktree", commit

        # Fallback: isolated copy for non-git directories
        def _ignore(src: str, names: list[str]) -> set[str]:
            ignored: set[str] = set()
            for name in names:
                if name in _TREE_SKIP_DIRS or _is_symlink_or_reparse(Path(src) / name):
                    ignored.add(name)
            return ignored

        shutil.copytree(self.repo_root, target_dir, ignore=_ignore)
        return "isolated_copy", None

    def cleanup_worktree(self, worktree_path: str | Path) -> None:
        target = Path(worktree_path).resolve()
        if (target / ".git").is_file():
            self._git("worktree", "remove", "--force", str(target))
            self._git("worktree", "prune")
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def _run_preflight(
        self,
        worktree: Path,
        changed_paths: list[str],
        *,
        smoke_command: list[str] | tuple[str, ...] | None = None,
        smoke_timeout_s: float = 30.0,
    ) -> PreFlightResult:
        syntax_errors: list[dict[str, Any]] = []
        for rel in sorted(changed_paths):
            fpath = worktree / rel
            if not fpath.is_file():
                continue
            suffix = PurePosixPath(rel).suffix.lower()
            if suffix == ".py":
                try:
                    compile(fpath.read_text(encoding="utf-8"), rel, "exec")
                except SyntaxError as exc:
                    syntax_errors.append({
                        "path": rel,
                        "line": exc.lineno,
                        "error": f"Python SyntaxError: {exc.msg}",
                    })
            elif suffix == ".json":
                try:
                    json.loads(fpath.read_text(encoding="utf-8"))
                except ValueError as exc:
                    syntax_errors.append({
                        "path": rel,
                        "line": None,
                        "error": f"JSONDecodeError: {exc}",
                    })

        if syntax_errors:
            return PreFlightResult(
                ok=False,
                syntax_errors=tuple(syntax_errors),
                error=f"Pre-flight syntax check failed on {len(syntax_errors)} file(s)",
            )

        if smoke_command:
            cmd = tuple(str(x) for x in smoke_command)
            try:
                proc = subprocess.run(
                    list(cmd),
                    cwd=str(worktree),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=smoke_timeout_s,
                    shell=False,
                )
            except subprocess.TimeoutExpired:
                return PreFlightResult(
                    ok=False,
                    smoke_command=cmd,
                    smoke_exit_code=-1,
                    error=f"Pre-flight smoke command timed out after {smoke_timeout_s}s",
                )
            if proc.returncode != 0:
                return PreFlightResult(
                    ok=False,
                    smoke_command=cmd,
                    smoke_exit_code=proc.returncode,
                    smoke_stdout=proc.stdout[-4000:],
                    smoke_stderr=proc.stderr[-4000:],
                    error=f"Pre-flight smoke command exited with code {proc.returncode}",
                )
            return PreFlightResult(
                ok=True,
                smoke_command=cmd,
                smoke_exit_code=0,
                smoke_stdout=proc.stdout[-4000:],
                smoke_stderr=proc.stderr[-4000:],
            )

        return PreFlightResult(ok=True)

    def apply(
        self,
        patch_set: RepoPatchSet | dict[str, Any],
        *,
        target_dir: str | Path | None = None,
        base_ref: str = "HEAD",
        smoke_command: list[str] | tuple[str, ...] | None = None,
        smoke_timeout_s: float = 30.0,
        cleanup_on_failure: bool = True,
    ) -> RepoEvolutionResult:
        """Apply `patch_set` atomically into an isolated worktree, verify pre-flight, and hash tree."""
        pset = patch_set if isinstance(patch_set, RepoPatchSet) else RepoPatchSet.from_dict(patch_set)
        validated_ops = self.validate_patch_set(pset)

        if target_dir is not None:
            worktree = Path(target_dir).resolve()
            if worktree.exists():
                raise ProtocolError(f"Target worktree directory already exists: {worktree.name}")
        else:
            parent_tmp = Path(tempfile.mkdtemp(prefix="popper-m9-wt-"))
            worktree = parent_tmp / "worktree"

        isolation_mode, base_commit = self._materialize_workspace(worktree, base_ref=base_ref)
        modified: list[str] = []
        created: list[str] = []
        deleted: list[str] = []
        before_snapshots: dict[str, str] = {}
        after_snapshots: dict[str, str] = {}
        total_patch_bytes = 0

        try:
            for op, norm in validated_ops:
                fpath = _assert_contained_no_symlink(worktree, norm)
                exists = fpath.is_file()

                if op.op == "create_file":
                    if exists:
                        raise ProtocolError(f"create_file target already exists: {norm!r}")
                    if op.original_sha256 is not None:
                        raise ProtocolError(f"create_file original_sha256 must be null: {norm!r}")
                    new_text = _normalize_newlines(op.content or "")
                    size = len(new_text.encode("utf-8"))
                    if size > self.policy.max_file_bytes:
                        raise ProtocolError(f"File {norm!r} exceeds policy.max_file_bytes")
                    total_patch_bytes += size
                    if total_patch_bytes > self.policy.max_total_patch_bytes:
                        raise ProtocolError("Total patch bytes exceed policy.max_total_patch_bytes")
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    fpath.write_text(new_text, encoding="utf-8", newline="\n")
                    before_snapshots[norm] = ""
                    after_snapshots[norm] = new_text
                    created.append(norm)

                elif op.op == "delete_file":
                    if not exists:
                        raise ProtocolError(f"delete_file target does not exist: {norm!r}")
                    if op.original_sha256 is not None and file_hash(fpath) != op.original_sha256:
                        raise ProtocolError(f"original_sha256 mismatch for {norm!r}")
                    before_snapshots[norm] = _normalize_newlines(fpath.read_text(encoding="utf-8"))
                    after_snapshots[norm] = ""
                    fpath.unlink()
                    deleted.append(norm)

                elif op.op == "replace_file":
                    if not exists:
                        raise ProtocolError(f"replace_file target does not exist: {norm!r}")
                    if op.original_sha256 is not None and file_hash(fpath) != op.original_sha256:
                        raise ProtocolError(f"original_sha256 mismatch for {norm!r}")
                    before_text = _normalize_newlines(fpath.read_text(encoding="utf-8"))
                    new_text = _normalize_newlines(op.content or "")
                    size = len(new_text.encode("utf-8"))
                    if size > self.policy.max_file_bytes:
                        raise ProtocolError(f"File {norm!r} exceeds policy.max_file_bytes")
                    total_patch_bytes += size
                    if total_patch_bytes > self.policy.max_total_patch_bytes:
                        raise ProtocolError("Total patch bytes exceed policy.max_total_patch_bytes")
                    fpath.write_text(new_text, encoding="utf-8", newline="\n")
                    before_snapshots[norm] = before_text
                    after_snapshots[norm] = new_text
                    modified.append(norm)

                elif op.op == "search_replace":
                    if not exists:
                        raise ProtocolError(f"search_replace target does not exist: {norm!r}")
                    if op.original_sha256 is not None and file_hash(fpath) != op.original_sha256:
                        raise ProtocolError(f"original_sha256 mismatch for {norm!r}")
                    before_text = _normalize_newlines(fpath.read_text(encoding="utf-8"))
                    new_text = apply_search_replace(before_text, op.edits, path=norm)
                    size = len(new_text.encode("utf-8"))
                    if size > self.policy.max_file_bytes:
                        raise ProtocolError(f"File {norm!r} exceeds policy.max_file_bytes")
                    total_patch_bytes += size
                    if total_patch_bytes > self.policy.max_total_patch_bytes:
                        raise ProtocolError("Total patch bytes exceed policy.max_total_patch_bytes")
                    fpath.write_text(new_text, encoding="utf-8", newline="\n")
                    before_snapshots[norm] = before_text
                    after_snapshots[norm] = new_text
                    modified.append(norm)

            diff_parts: list[str] = []
            for norm in sorted(before_snapshots):
                diff_parts.extend(
                    difflib.unified_diff(
                        before_snapshots[norm].splitlines(keepends=True),
                        after_snapshots[norm].splitlines(keepends=True),
                        fromfile=f"a/{norm}",
                        tofile=f"b/{norm}",
                    )
                )
            unified_diff = "".join(diff_parts)
            diff_sha = hashlib.sha256(unified_diff.encode("utf-8")).hexdigest()

            preflight = self._run_preflight(
                worktree,
                modified + created,
                smoke_command=smoke_command,
                smoke_timeout_s=smoke_timeout_s,
            )
            if not preflight.ok:
                if cleanup_on_failure:
                    self.cleanup_worktree(worktree)
                return RepoEvolutionResult(
                    ok=False,
                    worktree_path=None if cleanup_on_failure else str(worktree),
                    isolation_mode=isolation_mode,
                    base_commit=base_commit,
                    tree_sha256=None,
                    diff=unified_diff,
                    diff_sha256=diff_sha,
                    modified_files=tuple(sorted(modified)),
                    created_files=tuple(sorted(created)),
                    deleted_files=tuple(sorted(deleted)),
                    preflight=preflight,
                    rolled_back=bool(cleanup_on_failure),
                    error=preflight.error,
                )

            tree_sha = compute_repo_tree_sha256(worktree)
            return RepoEvolutionResult(
                ok=True,
                worktree_path=str(worktree),
                isolation_mode=isolation_mode,
                base_commit=base_commit,
                tree_sha256=tree_sha,
                diff=unified_diff,
                diff_sha256=diff_sha,
                modified_files=tuple(sorted(modified)),
                created_files=tuple(sorted(created)),
                deleted_files=tuple(sorted(deleted)),
                preflight=preflight,
                rolled_back=False,
                error=None,
            )
        except Exception:
            if cleanup_on_failure:
                self.cleanup_worktree(worktree)
            raise


__all__ = [
    "DEFAULT_ALLOWED_EXTENSIONS",
    "PATCH_OP_KINDS",
    "REPO_EVOLUTION_SCHEMA_VERSION",
    "MultiFileRepoEvolutionEngine",
    "PreFlightResult",
    "RepoEvolutionPolicy",
    "RepoEvolutionResult",
    "RepoPatchOp",
    "RepoPatchSet",
    "compute_repo_tree_sha256",
]
