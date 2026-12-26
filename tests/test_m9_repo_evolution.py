"""Unit & adversarial tests for M9-1 Multi-File Git Repository Evolution Engine."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from popper.core import ProtocolError, file_hash, write_json
from popper.research.repo_evolution import (
    MultiFileRepoEvolutionEngine,
    RepoEvolutionPolicy,
    RepoPatchOp,
    RepoPatchSet,
    compute_repo_tree_sha256,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_multi_module_git_repo(repo: Path) -> Path:
    (repo / "src").mkdir(parents=True)
    (repo / "configs").mkdir(parents=True)
    (repo / "eval").mkdir(parents=True)

    (repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "src" / "features.py").write_text(
        "def extract(row):\n"
        "    return [row['x']]\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "solver.py").write_text(
        "from src.features import extract\n"
        "\n"
        "def predict(row, cfg):\n"
        "    feats = extract(row)\n"
        "    return cfg['w0'] * feats[0]\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "legacy.py").write_text("OLD_FLAG = True\n", encoding="utf-8", newline="\n")
    (repo / "configs" / "default.json").write_text(
        json.dumps({"w0": 1.0, "use_quad": False}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "eval" / "benchmark.py").write_text(
        "FROZEN_EVAL = True\n",
        encoding="utf-8",
        newline="\n",
    )

    _git(repo, "init")
    _git(repo, "config", "user.email", "test@popper.local")
    _git(repo, "config", "user.name", "Popper Test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial multi-module repo")
    return repo


def test_git_worktree_multifile_patch_create_delete_and_deterministic_tree_sha(tmp_path):
    repo = _init_multi_module_git_repo(tmp_path / "repo")
    orig_tree_sha = compute_repo_tree_sha256(repo)

    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py", "eval/*"))
    engine = MultiFileRepoEvolutionEngine(repo, policy=policy)

    patch_set = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="search_replace",
                path="src/features.py",
                edits=(
                    {
                        "old_text": "    return [row['x']]",
                        "new_text": "    return [row['x'], row['x'] ** 2]",
                    },
                ),
                original_sha256=file_hash(repo / "src" / "features.py"),
            ),
            RepoPatchOp(
                op="search_replace",
                path="src/solver.py",
                edits=(
                    {
                        "old_text": "    return cfg['w0'] * feats[0]",
                        "new_text": "    return cfg['w0'] * feats[0] + cfg.get('w1', 0.0) * feats[1]",
                    },
                ),
            ),
            RepoPatchOp(
                op="replace_file",
                path="configs/default.json",
                content=json.dumps({"w0": 1.0, "w1": 4.0, "use_quad": True}, indent=2) + "\n",
            ),
            RepoPatchOp(
                op="create_file",
                path="src/utils/scaling.py",
                content="def clip(val, lo=-1e6, hi=1e6):\n    return max(lo, min(hi, val))\n",
            ),
            RepoPatchOp(
                op="delete_file",
                path="src/legacy.py",
            ),
        ),
        rationale="Add quadratic feature, update solver & config, add scaling util, drop legacy.",
    )

    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    smoke_cmd = [
        sys.executable,
        "-c",
        (
            "import json; from src.solver import predict; "
            "cfg = json.load(open('configs/default.json')); "
            "assert abs(predict({'x': 2.0}, cfg) - 18.0) < 1e-9"
        ),
    ]
    res1 = engine.apply(patch_set, target_dir=wt1, smoke_command=smoke_cmd)
    res2 = engine.apply(patch_set, target_dir=wt2, smoke_command=smoke_cmd)
    try:
        assert res1.ok is True, res1
        assert res1.isolation_mode == "git_worktree"
        assert res1.base_commit is not None and len(res1.base_commit) == 40
        assert res1.preflight.ok is True and res1.preflight.smoke_exit_code == 0
        assert res1.modified_files == ("configs/default.json", "src/features.py", "src/solver.py")
        assert res1.created_files == ("src/utils/scaling.py",)
        assert res1.deleted_files == ("src/legacy.py",)
        assert not (wt1 / "src" / "legacy.py").exists()
        assert (wt1 / "src" / "utils" / "scaling.py").is_file()
        assert res1.diff and "src/features.py" in res1.diff

        # Deterministic tree_sha256 and diff_sha256 across independent worktrees
        assert res1.tree_sha256 == res2.tree_sha256
        assert res1.diff_sha256 == res2.diff_sha256
        assert res1.tree_sha256 != orig_tree_sha

        # Original repository must remain 100% untouched
        assert compute_repo_tree_sha256(repo) == orig_tree_sha
        assert (repo / "src" / "legacy.py").is_file()
        assert not (repo / "src" / "utils" / "scaling.py").exists()
    finally:
        engine.cleanup_worktree(wt1)
        engine.cleanup_worktree(wt2)


@pytest.mark.parametrize(
    "bad_path",
    [
        "eval/benchmark.py",
        "eval/sub/metric.py",
        "holdout-seal.json",
        "data/holdout_labels.json",
        "oracle-private.json",
        "test.json",
        ".git/config",
        "research.sqlite",
        "research.sqlite-wal",
        ".popper-index/knowledge.sqlite",
        "../outside.py",
        "/etc/passwd",
        "C:/Windows/System32/drivers/etc/hosts",
    ],
)
def test_policy_blocks_protected_paths_holdouts_and_traversal(tmp_path, bad_path):
    repo = _init_multi_module_git_repo(tmp_path / "repo")
    policy = RepoEvolutionPolicy(protected_paths=("eval/benchmark.py", "eval/*"))
    engine = MultiFileRepoEvolutionEngine(repo, policy=policy)

    pset = RepoPatchSet(
        ops=(RepoPatchOp(op="create_file", path=bad_path, content="x = 1\n"),)
    )
    with pytest.raises(ProtocolError):
        engine.apply(pset, target_dir=tmp_path / "wt_blocked")
    assert not (tmp_path / "wt_blocked").exists()


def test_preflight_syntax_and_smoke_failure_triggers_automatic_rollback(tmp_path):
    repo = _init_multi_module_git_repo(tmp_path / "repo")
    engine = MultiFileRepoEvolutionEngine(repo)

    # 1. Python syntax error -> rolled back cleanly
    bad_py = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="replace_file",
                path="src/solver.py",
                content="def broken(:\n    pass\n",
            ),
        )
    )
    wt_py = tmp_path / "wt_bad_py"
    res_py = engine.apply(bad_py, target_dir=wt_py)
    assert res_py.ok is False
    assert res_py.rolled_back is True
    assert res_py.worktree_path is None
    assert not wt_py.exists()
    assert res_py.preflight.ok is False
    assert len(res_py.preflight.syntax_errors) == 1
    assert res_py.preflight.syntax_errors[0]["path"] == "src/solver.py"

    # 2. Invalid JSON -> rolled back cleanly
    bad_json = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="replace_file",
                path="configs/default.json",
                content="{not valid json",
            ),
        )
    )
    wt_json = tmp_path / "wt_bad_json"
    res_json = engine.apply(bad_json, target_dir=wt_json)
    assert res_json.ok is False
    assert res_json.rolled_back is True
    assert not wt_json.exists()
    assert res_json.preflight.syntax_errors[0]["path"] == "configs/default.json"

    # 3. Failing smoke command -> rolled back cleanly with exit code & stderr
    good_syntax = RepoPatchSet(
        ops=(
            RepoPatchOp(
                op="search_replace",
                path="src/solver.py",
                edits=({"old_text": "return cfg['w0'] * feats[0]", "new_text": "return -999.0"},),
            ),
        )
    )
    wt_smoke = tmp_path / "wt_bad_smoke"
    res_smoke = engine.apply(
        good_syntax,
        target_dir=wt_smoke,
        smoke_command=[sys.executable, "-c", "import sys; sys.stderr.write('smoke failed'); sys.exit(2)"],
    )
    assert res_smoke.ok is False
    assert res_smoke.rolled_back is True
    assert not wt_smoke.exists()
    assert res_smoke.preflight.smoke_exit_code == 2
    assert "smoke failed" in res_smoke.preflight.smoke_stderr


def test_non_git_isolated_copy_and_json_patch_loader_and_caps(tmp_path):
    plain = tmp_path / "plain_repo"
    (plain / "src").mkdir(parents=True)
    (plain / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")

    patch_file = tmp_path / "patch.json"
    write_json(
        patch_file,
        {
            "rationale": "Update VALUE via JSON patch file",
            "ops": [
                {
                    "op": "search_replace",
                    "path": "src/app.py",
                    "edits": [{"old_text": "VALUE = 1", "new_text": "VALUE = 42"}],
                }
            ],
        },
    )
    pset = RepoPatchSet.from_json_file(patch_file)
    engine = MultiFileRepoEvolutionEngine(
        plain,
        policy=RepoEvolutionPolicy(max_added_files=1, max_file_bytes=128),
    )
    wt = tmp_path / "plain_wt"
    res = engine.apply(pset, target_dir=wt)
    try:
        assert res.ok is True
        assert res.isolation_mode == "isolated_copy"
        assert res.base_commit is None
        assert (wt / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
        assert (plain / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    finally:
        engine.cleanup_worktree(wt)

    # Exceeding max_added_files is rejected
    too_many = RepoPatchSet(
        ops=(
            RepoPatchOp(op="create_file", path="src/a.py", content="A = 1\n"),
            RepoPatchOp(op="create_file", path="src/b.py", content="B = 2\n"),
        )
    )
    with pytest.raises(ProtocolError, match="max_added_files"):
        engine.apply(too_many)

    # Exceeding max_file_bytes is rejected
    too_big = RepoPatchSet(
        ops=(RepoPatchOp(op="replace_file", path="src/app.py", content="X = '" + "a" * 300 + "'\n"),)
    )
    with pytest.raises(ProtocolError, match="max_file_bytes"):
        engine.apply(too_big)
