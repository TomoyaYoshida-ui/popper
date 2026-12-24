"""Project-level onboarding & IDE/CI integration helpers (`popper attach`).

Provides:
- `write_attach_integrations`: writes `.mcp.json` and
  `.github/workflows/popper-verify.yml` without touching `.popper-attach.json`.
- `attach_project`: non-destructive project inspection + optional integration
  writes + `.popper-attach.json` manifest using `schema_version="popper.attach/v1"`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core import ProtocolError, read_json, write_json
from .research.attach import SCHEMA_VERSION, attach_workspace

_REPARSE_ATTRIBUTE = 0x400

MCP_CONFIG_FILENAME = ".mcp.json"
WORKFLOW_REL_PATH = ".github/workflows/popper-verify.yml"
ATTACH_MANIFEST_FILENAME = ".popper-attach.json"

MCP_SERVER_ENTRY: dict[str, Any] = {
    "command": "popper",
    "args": ["mcp", "--mode", "v2", "--project", "."],
}

CI_WORKFLOW_CONTENT = """name: Popper Proof Verification

on:
  push:
  pull_request:
  workflow_dispatch:

jobs:
  verify-proof-bundle:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install popper-research
        run: python -m pip install -e .

      - name: Verify Proof Bundle
        run: |
          if [ -f "proof-bundle.zip" ]; then
            popper research bundle verify proof-bundle.zip
          else
            echo "No proof-bundle.zip found; export one via: popper research bundle export <run_dir> proof-bundle.zip"
          fi
"""


def _is_symlink_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attrs & _REPARSE_ATTRIBUTE)
    except OSError:
        return False


def _validate_project_root(project_dir: Path | str) -> Path:
    raw = Path(project_dir)
    if _is_symlink_or_reparse(raw):
        raise ProtocolError(f"项目根目录不能是符号链接或重解析点: {project_dir}")
    if not raw.exists():
        raise ProtocolError(f"项目目录不存在: {project_dir}")
    if not raw.is_dir():
        raise ProtocolError(f"项目路径必须是目录: {project_dir}")
    return raw.resolve()


def _check_plain_under_root(root: Path, target: Path) -> None:
    cur = target
    while True:
        if _is_symlink_or_reparse(cur):
            raise ProtocolError(f"路径包含禁止的符号链接或重解析点: {cur.name}")
        if cur.exists():
            resolved = cur.resolve()
            if not resolved.is_relative_to(root):
                raise ProtocolError(f"路径越界（不在项目根目录内）: {target}")
            if resolved == root:
                break
        if cur == root or cur == cur.parent:
            break
        cur = cur.parent


def _read_attach_manifest_schema(manifest: dict[str, Any]) -> str | None:
    schema_val = manifest.get("schema_version")
    if isinstance(schema_val, str) and schema_val:
        return schema_val
    legacy_schema = manifest.get("schema")
    if isinstance(legacy_schema, str) and legacy_schema:
        return legacy_schema
    return None


def _write_mcp_config(root: Path, *, force: bool) -> dict[str, Any]:
    mcp_path = root / MCP_CONFIG_FILENAME
    _check_plain_under_root(root, mcp_path)

    if mcp_path.exists():
        if not mcp_path.is_file():
            raise ProtocolError(f"{MCP_CONFIG_FILENAME} 必须是普通文件")
        existing = read_json(mcp_path)
        if not isinstance(existing, dict):
            raise ProtocolError(f"{MCP_CONFIG_FILENAME} 必须是 JSON 对象")
    else:
        existing = {}

    servers = existing.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ProtocolError(f"{MCP_CONFIG_FILENAME} 中的 mcpServers 必须是对象")
    else:
        servers = dict(servers)

    existing_entry = servers.get("popper")
    if existing_entry is not None and existing_entry != MCP_SERVER_ENTRY and not force:
        raise ProtocolError(
            f"{MCP_CONFIG_FILENAME} 已存在不同的 popper MCP 配置，如需覆盖请传入 --force"
        )

    servers["popper"] = dict(MCP_SERVER_ENTRY)
    updated = {**existing, "mcpServers": servers}
    if mcp_path.exists() and existing == updated:
        return {
            "requested": True,
            "written": False,
            "status": "unchanged",
            "path": str(mcp_path),
            "rel_path": MCP_CONFIG_FILENAME,
            "entry": dict(MCP_SERVER_ENTRY),
        }

    write_json(mcp_path, updated)
    return {
        "requested": True,
        "written": True,
        "status": "updated" if existing else "created",
        "path": str(mcp_path),
        "rel_path": MCP_CONFIG_FILENAME,
        "entry": dict(MCP_SERVER_ENTRY),
    }


def _write_ci_workflow(root: Path, *, force: bool) -> dict[str, Any]:
    wf_path = root / WORKFLOW_REL_PATH
    _check_plain_under_root(root, wf_path)

    existed = wf_path.exists()
    if existed:
        if not wf_path.is_file():
            raise ProtocolError(f"{WORKFLOW_REL_PATH} 必须是普通文件")
        current_text = wf_path.read_text(encoding="utf-8")
        if current_text == CI_WORKFLOW_CONTENT:
            return {
                "requested": True,
                "written": False,
                "status": "unchanged",
                "path": str(wf_path),
                "rel_path": WORKFLOW_REL_PATH,
            }
        if not force:
            raise ProtocolError(
                f"{WORKFLOW_REL_PATH} 已存在，如需覆盖请传入 --force"
            )

    wf_path.parent.mkdir(parents=True, exist_ok=True)
    _check_plain_under_root(root, wf_path.parent)
    wf_path.write_text(CI_WORKFLOW_CONTENT, encoding="utf-8")
    return {
        "requested": True,
        "written": True,
        "status": "overwritten" if existed else "created",
        "path": str(wf_path),
        "rel_path": WORKFLOW_REL_PATH,
    }


def _build_recommended_commands(root: Path, plan: dict[str, Any]) -> list[str]:
    commands: list[str] = list(plan.get("recommended_commands") or [])
    existing = (plan.get("detected") or {}).get("existing_popper") or {}
    runs = existing.get("research_runs") or []
    ws_str = str(root)
    run_str = str(root / runs[0]) if runs else str(root / ".popper" / "research-runtime")

    export_cmd = f'popper research bundle export "{run_str}" proof-bundle.zip'
    verify_cmd = "popper research bundle verify proof-bundle.zip"
    mcp_cmd = f'popper mcp --mode v2 --project "{ws_str}"'

    for cmd in (export_cmd, verify_cmd, mcp_cmd):
        if cmd not in commands:
            commands.append(cmd)
    return commands


def write_attach_integrations(
    project_dir: Path | str,
    *,
    write_mcp_config: bool = False,
    write_ci_workflow: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Write `.mcp.json` and/or `.github/workflows/popper-verify.yml` without overwriting `.popper-attach.json`."""
    root = _validate_project_root(project_dir)

    attach_path = root / ATTACH_MANIFEST_FILENAME
    _check_plain_under_root(root, attach_path)
    if attach_path.exists():
        if not attach_path.is_file():
            raise ProtocolError(f"{ATTACH_MANIFEST_FILENAME} 必须是普通文件")
        existing_manifest = read_json(attach_path)
        if isinstance(existing_manifest, dict):
            found_schema = _read_attach_manifest_schema(existing_manifest)
            if found_schema is not None and found_schema != SCHEMA_VERSION:
                raise ProtocolError(
                    f"不支持的 {ATTACH_MANIFEST_FILENAME} schema: {found_schema}"
                )

    mcp_result: dict[str, Any] = {
        "requested": bool(write_mcp_config),
        "written": False,
        "status": "skipped",
        "path": str(root / MCP_CONFIG_FILENAME),
        "rel_path": MCP_CONFIG_FILENAME,
    }
    ci_result: dict[str, Any] = {
        "requested": bool(write_ci_workflow),
        "written": False,
        "status": "skipped",
        "path": str(root / WORKFLOW_REL_PATH),
        "rel_path": WORKFLOW_REL_PATH,
    }
    written_files: list[str] = []

    if write_mcp_config:
        mcp_result = _write_mcp_config(root, force=force)
        if mcp_result["written"]:
            written_files.append(MCP_CONFIG_FILENAME)

    if write_ci_workflow:
        ci_result = _write_ci_workflow(root, force=force)
        if ci_result["written"]:
            written_files.append(WORKFLOW_REL_PATH)

    plan = attach_workspace(root, apply=False)
    recommended = _build_recommended_commands(root, plan)

    return {
        "schema_version": SCHEMA_VERSION,
        "project": str(root),
        "mcp_config": mcp_result,
        "ci_workflow": ci_result,
        "written_files": written_files,
        "recommended_commands": recommended,
    }


def attach_project(
    project_dir: Path | str,
    *,
    write_mcp_config: bool = False,
    write_ci_workflow: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Attach IDE/CI integrations and record `.popper-attach.json` for a project."""
    root = _validate_project_root(project_dir)
    attach_path = root / ATTACH_MANIFEST_FILENAME
    _check_plain_under_root(root, attach_path)

    existing_manifest: dict[str, Any] = {}
    if attach_path.exists():
        if not attach_path.is_file():
            raise ProtocolError(f"{ATTACH_MANIFEST_FILENAME} 必须是普通文件")
        loaded = read_json(attach_path)
        if not isinstance(loaded, dict):
            raise ProtocolError(f"{ATTACH_MANIFEST_FILENAME} 必须是 JSON 对象")
        found_schema = _read_attach_manifest_schema(loaded)
        if found_schema is not None and found_schema != SCHEMA_VERSION:
            raise ProtocolError(
                f"不支持的 {ATTACH_MANIFEST_FILENAME} schema: {found_schema}"
            )
        existing_manifest = loaded

    integrations = write_attach_integrations(
        root,
        write_mcp_config=write_mcp_config,
        write_ci_workflow=write_ci_workflow,
        force=force,
    )
    plan = attach_workspace(root, apply=False)
    recommended = _build_recommended_commands(root, plan)

    manifest = {
        **existing_manifest,
        "schema_version": SCHEMA_VERSION,
        "status": existing_manifest.get("status") or "attached",
        "workspace": str(root),
        "project": str(root),
        "detected": plan["detected"],
        "missing": plan["missing"],
        "recommended_commands": recommended,
        "next_steps": recommended,
        "integrations": {
            "mcp_config": integrations["mcp_config"],
            "ci_workflow": integrations["ci_workflow"],
        },
        "trust": existing_manifest.get("trust") or "unverified_discovery",
    }
    manifest.pop("schema", None)
    write_json(attach_path, manifest)
    return {
        **manifest,
        "attach_manifest": str(attach_path),
        "written_files": [*integrations["written_files"], ATTACH_MANIFEST_FILENAME],
    }


__all__ = [
    "ATTACH_MANIFEST_FILENAME",
    "CI_WORKFLOW_CONTENT",
    "MCP_CONFIG_FILENAME",
    "MCP_SERVER_ENTRY",
    "SCHEMA_VERSION",
    "WORKFLOW_REL_PATH",
    "attach_project",
    "write_attach_integrations",
]
