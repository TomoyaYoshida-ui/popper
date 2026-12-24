"""Non-destructive workspace discovery & onboarding (`popper attach`).

Scans an existing research workspace (heterogeneous datasets, training/eval
scripts, manuscripts, and Popper artifacts) without modifying files by default.
When `apply=True` is passed explicitly, seals a specified dataset into
`.popper-intake/` via `intake.intake(...)`, initializes `Experiment` /
`ResearchController` ONLY when a valid `experiment.json` and split files
already exist, and writes `.popper-attach.json`. Never invents fake
`experiment.json` or split files, and never overwrites existing
`holdout-seal.json`, `experiment.json`, or `research.sqlite`.
"""
from __future__ import annotations

from collections import deque
from decimal import Decimal, InvalidOperation
import math
import re
from pathlib import Path
from typing import Any

from ..core import (
    ProtocolError,
    initialize as initialize_experiment,
    inside,
    portable_path,
    read_json,
    validate_spec,
    write_json,
)
from .controller import ResearchController
from .intake import (
    COLUMN_STRATEGIES,
    intake as run_intake,
    load_adapter_registry,
    normalize_ratios,
)

SCHEMA_VERSION = "popper.attach/v1"
MAX_SCAN_DEPTH = 6
MAX_SCAN_FILES = 2000

_REPARSE_ATTRIBUTE = 0x400
_SKIP_DIRS = frozenset({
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
    ".popper",
    ".popper-intake",
})
_BUILTIN_DATASET_FORMATS = {
    ".csv": "csv",
    ".json": "json",
    ".parquet": "parquet",
    ".pq": "parquet",
    ".fasta": "fasta",
    ".fa": "fasta",
    ".faa": "fasta",
    ".fna": "fasta",
}
_NON_DATASET_JSON = frozenset({
    "experiment.json",
    "research.json",
    "judgment-protocol.json",
    "search-protocol.json",
    "claim-card.json",
    ".popper-attach.json",
    ".mcp.json",
    "proof-bundle.json",
    "multisource-manifest.json",
    "intake-commitments.json",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "data-card.json",
    "holdout-seal.json",
    "adapter-registry.json",
    "oracle-private.json",
})
_MANUSCRIPT_SUFFIXES = frozenset({".md", ".tex"})
_SCRIPT_STEMS = frozenset({
    "train",
    "eval",
    "evaluate",
    "run",
    "main",
    "model",
    "experiment",
    "reproduce",
    "baseline",
    "benchmark",
    "predict",
    "pipeline",
})
_SCRIPT_MARKERS = (
    "def main",
    "def train",
    "def evaluate",
    "def predict",
    'if __name__ == "__main__"',
    "if __name__ == '__main__'",
    "argparse",
    "sklearn",
    "torch",
)
_RATIO_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _check_not_escaping_symlink(root: Path, path: Path, rel: str) -> None:
    is_link = path.is_symlink()
    if not is_link:
        try:
            attrs = getattr(path.lstat(), "st_file_attributes", 0)
            is_link = bool(attrs & _REPARSE_ATTRIBUTE)
        except OSError:
            return
    if not is_link:
        return
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ProtocolError(f"工作区包含无效或无法解析的符号链接: {rel}") from exc
    if not resolved.is_relative_to(root):
        raise ProtocolError(f"工作区包含指向外部的符号链接: {rel}")


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _normalize_ratio(value: str | int | float | Decimal) -> str:
    if isinstance(value, bool) or value is None:
        raise ProtocolError("切分比例必须是正数或十进制字符串")
    if isinstance(value, int):
        if value <= 0:
            raise ProtocolError("切分比例必须为正")
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            raise ProtocolError("切分比例必须为有限正数")
        try:
            dec = Decimal(str(value))
        except InvalidOperation as exc:
            raise ProtocolError("切分比例格式不合法") from exc
    elif isinstance(value, Decimal):
        dec = value
    elif isinstance(value, str):
        token = value.strip()
        if not _RATIO_RE.fullmatch(token):
            raise ProtocolError("切分比例格式不合法")
        try:
            dec = Decimal(token)
        except InvalidOperation as exc:
            raise ProtocolError("切分比例格式不合法") from exc
    else:
        raise ProtocolError("切分比例类型不合法")

    if not dec.is_finite() or dec <= 0:
        raise ProtocolError("切分比例必须为正")
    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and -exp > 6:
        raise ProtocolError("切分比例最多 6 位小数")
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _approved_adapter_formats(root: Path) -> dict[str, str]:
    reg_path = root / ".popper-intake" / "adapter-registry.json"
    _check_not_escaping_symlink(root, reg_path, ".popper-intake/adapter-registry.json")
    if not reg_path.is_file():
        return {}
    mapping: dict[str, str] = {}
    for entry in load_adapter_registry(root):
        if entry.get("status") != "approved":
            continue
        adapter_id = entry.get("id")
        for suffix in entry.get("suffixes", ()):
            if isinstance(suffix, str) and isinstance(adapter_id, str):
                mapping[suffix.lower()] = adapter_id
    return mapping


def _looks_like_experiment_script(path: Path) -> bool:
    if path.stem.lower() in _SCRIPT_STEMS:
        return True
    try:
        snippet = path.read_bytes()[:65536].decode("utf-8", errors="ignore")
    except OSError:
        return False
    return any(marker in snippet for marker in _SCRIPT_MARKERS)


def _discover_workspace(root: Path) -> dict[str, Any]:
    adapter_formats = {**_BUILTIN_DATASET_FORMATS, **_approved_adapter_formats(root)}
    datasets: list[dict[str, Any]] = []
    experiment_scripts: list[dict[str, Any]] = []
    manuscripts: list[dict[str, Any]] = []
    research_runs: list[str] = []

    scanned_files = 0
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue:
        current, depth = queue.popleft()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise ProtocolError(f"无法读取工作区目录: {current}") from exc

        has_r_json = False
        has_r_db = False
        for entry in entries:
            rel = entry.relative_to(root).as_posix()
            _check_not_escaping_symlink(root, entry, rel)
            if entry.is_dir():
                if entry.is_symlink() or _is_reparse_or_symlink(entry):
                    continue
                if depth < MAX_SCAN_DEPTH and entry.name not in _SKIP_DIRS:
                    queue.append((entry, depth + 1))
                elif entry.name in {".popper", ".popper-intake"} and depth == 0:
                    # Inspect .popper for research runs (bounded), while refusing escaping symlinks.
                    if entry.name == ".popper":
                        queue.append((entry, depth + 1))
                continue

            if not entry.is_file():
                continue
            scanned_files += 1
            if scanned_files > MAX_SCAN_FILES:
                break

            if entry.name == "research.json":
                has_r_json = True
            elif entry.name == "research.sqlite":
                has_r_db = True

            # Skip internal Popper state directories for user asset discovery.
            rel_parts = entry.relative_to(root).parts
            if rel_parts and rel_parts[0] in {".popper", ".popper-intake"}:
                continue

            # Validate file containment via core.inside()
            checked = inside(root, rel)
            size = checked.stat().st_size
            suffix = entry.suffix.lower()

            if suffix in adapter_formats and entry.name.casefold() not in _NON_DATASET_JSON:
                datasets.append({
                    "path": rel,
                    "format": adapter_formats[suffix],
                    "bytes": size,
                })
            elif suffix == ".py":
                name_lower = entry.name.lower()
                if (
                    name_lower not in {"__init__.py", "setup.py", "conftest.py"}
                    and not name_lower.startswith("test_")
                    and not name_lower.endswith("_test.py")
                    and "tests" not in rel_parts[:-1]
                    and "test" not in rel_parts[:-1]
                ):
                    experiment_scripts.append({
                        "path": rel,
                        "bytes": size,
                        "likely_entrypoint": _looks_like_experiment_script(checked),
                    })
            elif suffix in _MANUSCRIPT_SUFFIXES:
                manuscripts.append({
                    "path": rel,
                    "format": suffix.lstrip("."),
                    "bytes": size,
                })

        if has_r_json and has_r_db:
            rel_dir = "." if current == root else current.relative_to(root).as_posix()
            research_runs.append(rel_dir)

        if scanned_files > MAX_SCAN_FILES:
            break

    # Also check .popper-intake files explicitly for escaping or dangling symlinks
    intake_dir = root / ".popper-intake"
    _check_not_escaping_symlink(root, intake_dir, ".popper-intake")
    if intake_dir.exists():
        for fname in ("holdout-seal.json", "data-card.json", "intake.sqlite", "adapter-registry.json"):
            fpath = intake_dir / fname
            _check_not_escaping_symlink(root, fpath, f".popper-intake/{fname}")

    existing_popper = {
        "experiment_json": (root / "experiment.json").is_file(),
        "popper_state_db": (root / ".popper" / "state.db").is_file(),
        "holdout_seal": (root / ".popper-intake" / "holdout-seal.json").is_file(),
        "data_card": (root / ".popper-intake" / "data-card.json").is_file(),
        "intake_dir": intake_dir.is_dir(),
        "attach_manifest": (root / ".popper-attach.json").is_file(),
        "research_runs": sorted(research_runs),
    }

    return {
        "datasets": sorted(datasets, key=lambda item: item["path"]),
        "experiment_scripts": sorted(experiment_scripts, key=lambda item: item["path"]),
        "manuscripts": sorted(manuscripts, key=lambda item: item["path"]),
        "existing_popper": existing_popper,
        "scan_truncated": scanned_files > MAX_SCAN_FILES,
    }


def _compute_missing_and_commands(
    root: Path,
    detected: dict[str, Any],
    *,
    run_dir: Path | None = None,
) -> tuple[list[str], list[str]]:
    existing = detected["existing_popper"]
    missing: list[str] = []
    commands: list[str] = []

    if not existing["holdout_seal"]:
        missing.append("holdout_seal")
    if not existing["experiment_json"]:
        missing.append("experiment_json")
    if not existing["popper_state_db"]:
        missing.append("popper_state_db")
    if not existing["research_runs"]:
        missing.append("research_run")

    ws_str = str(root)
    run_str = str(run_dir) if run_dir is not None else (
        str(root / existing["research_runs"][0])
        if existing["research_runs"]
        else str(root / ".popper" / "research-runtime")
    )

    if not existing["holdout_seal"]:
        if detected["datasets"]:
            first_ds = detected["datasets"][0]["path"]
            commands.append(
                f'popper attach "{ws_str}" --apply --data "{first_ds}" '
                '--source-note "Attached local workspace dataset"'
            )
        else:
            commands.append(
                f'popper research intake "{ws_str}" --raw <dataset_rel_path> '
                '--split-strategy random --seed 42 --train-ratio 0.6 '
                '--dev-ratio 0.2 --holdout-ratio 0.2 '
                '--source-note "Attached local workspace dataset"'
            )

    if not existing["experiment_json"]:
        commands.append(
            f'popper research formulate propose "{ws_str}" --proposal <proposal.json>'
        )
        commands.append(
            f'popper research formulate approve "{ws_str}" --proposal <proposal_id>'
        )
        commands.append('popper demo init "<new_empty_dir>" --case ode-convergence')
    elif not existing["popper_state_db"]:
        commands.append(f'popper attach "{ws_str}" --apply')

    if not existing["research_runs"]:
        commands.append(f'popper research init "{ws_str}" "{run_str}"')
    else:
        commands.append(f'popper research run "{run_str}" --trusted-local')
        commands.append(f'popper research confirm "{run_str}" --trusted-local')
        commands.append(
            f'popper research bundle export "{run_str}" "{run_str}/proof-bundle.zip"'
        )

    return missing, commands


def attach_workspace(
    workspace: Path | str,
    *,
    apply: bool = False,
    data: str | None = None,
    target_column: str | None = None,
    split_column: str | None = None,
    source_note: str = "Attached local workspace dataset",
    split_strategy: str | None = None,
    seed: int = 42,
    train_ratio: str | int = "0.6",
    dev_ratio: str | int = "0.2",
    holdout_ratio: str | int = "0.2",
    run_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Discover a local research workspace and optionally attach Popper artifacts."""
    ws_input = Path(workspace)
    if _is_reparse_or_symlink(ws_input):
        raise ProtocolError(f"工作区根目录不能是符号链接或重解析点: {workspace}")
    if not ws_input.exists():
        raise ProtocolError(f"工作区目录不存在: {workspace}")
    if not ws_input.is_dir():
        raise ProtocolError(f"工作区路径必须是目录: {workspace}")
    root = ws_input.resolve()

    run_path: Path | None = None
    if run_dir is not None:
        run_input = Path(run_dir)
        cur = run_input
        while True:
            if _is_reparse_or_symlink(cur):
                raise ProtocolError("run_dir 不能是符号链接或重解析点")
            try:
                cur_resolved = cur.resolve()
            except OSError:
                cur_resolved = None
            if cur_resolved == root or cur == cur.parent:
                break
            cur = cur.parent
        run_path = run_input.resolve()

    detected = _discover_workspace(root)
    missing, recommended = _compute_missing_and_commands(root, detected, run_dir=run_path)

    if not apply:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "plan_only",
            "workspace": str(root),
            "detected": detected,
            "missing": missing,
            "recommended_commands": recommended,
            "trust": "unverified_discovery",
        }

    # Explicit apply=True conflict checks (never overwrite existing artifacts).
    intake_dir = root / ".popper-intake"
    holdout_seal = intake_dir / "holdout-seal.json"
    if data is not None and holdout_seal.exists():
        raise ProtocolError("holdout-seal.json 已存在，禁止覆盖")

    if run_path is not None:
        if (run_path / "research.sqlite").exists() or (run_path / "research.json").exists():
            raise ProtocolError("research.sqlite 或 research.json 已存在，禁止覆盖")

    intake_result: dict[str, Any] | None = None
    if data is not None:
        data_rel = portable_path(data)
        if data_rel is not None:
            _check_not_escaping_symlink(root, root / data_rel, data)
        data_path = inside(root, data)
        _check_not_escaping_symlink(root, data_path, data)
        norm_train = _normalize_ratio(train_ratio)
        norm_dev = _normalize_ratio(dev_ratio)
        norm_holdout = _normalize_ratio(holdout_ratio)
        normalize_ratios(norm_train, norm_dev, norm_holdout)

        effective_strategy = split_strategy or (
            "stratified" if (split_column or target_column) else "random"
        )
        effective_column = (
            (split_column or target_column)
            if effective_strategy in COLUMN_STRATEGIES
            else None
        )
        if not intake_dir.exists() or not holdout_seal.exists():
            intake_result = run_intake(
                root,
                raw=data,
                split_strategy=effective_strategy,
                seed=seed,
                train_ratio=norm_train,
                dev_ratio=norm_dev,
                holdout_ratio=norm_holdout,
                source_note=source_note,
                column=effective_column,
                target_column=target_column,
            )

    experiment_initialized_now = False
    research_initialized_now = False
    exp_json_path = root / "experiment.json"
    state_db_path = root / ".popper" / "state.db"

    _check_not_escaping_symlink(root, exp_json_path, "experiment.json")
    if exp_json_path.is_file():
        spec = read_json(exp_json_path)
        validate_spec(spec)
        for field in ("train", "dev", "test"):
            inside(root, spec[field])
        for code_file in spec["code_files"]:
            inside(root, code_file)
        if not state_db_path.exists():
            initialize_experiment(root)
            experiment_initialized_now = True
        if run_path is not None:
            ResearchController.initialize(root, run_path)
            research_initialized_now = True

    detected_after = _discover_workspace(root)
    missing_after, next_steps = _compute_missing_and_commands(
        root, detected_after, run_dir=run_path
    )

    resolved_run_dir: str | None = None
    if run_path is not None and (run_path / "research.json").is_file():
        resolved_run_dir = str(run_path)
    elif detected_after["existing_popper"]["research_runs"]:
        resolved_run_dir = str(root / detected_after["existing_popper"]["research_runs"][0])

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "status": "attached",
        "workspace": str(root),
        "project": str(root),
        "intake_dir": str(intake_dir) if intake_dir.is_dir() else None,
        "intake_result": intake_result,
        "experiment_initialized": (root / ".popper" / "state.db").is_file(),
        "experiment_initialized_now": experiment_initialized_now,
        "research_initialized": research_initialized_now,
        "run_dir": resolved_run_dir,
        "detected": detected_after,
        "missing": missing_after,
        "recommended_commands": next_steps,
        "next_steps": next_steps,
        "trust": "unverified_discovery",
    }
    write_json(root / ".popper-attach.json", manifest)
    return manifest


__all__ = [
    "MAX_SCAN_DEPTH",
    "MAX_SCAN_FILES",
    "SCHEMA_VERSION",
    "attach_workspace",
]
