"""M9-2: Strict OCI/Docker container worker & Slurm HPC sbatch compiler.

Hard epistemic & security invariants:
- Structurally forbids mounting any holdout, oracle, secret, or protected
  SQLite path into a container or Slurm job (raises ``SecurityError``).
- Enforces ``--rm``, ``--network=none``, ``--read-only``, ``--cap-drop=ALL``,
  ``--security-opt=no-new-privileges:true``, ``--tmpfs /tmp:rw,noexec,nosuid``,
  explicit ``--memory`` and ``--cpus``, read-only code/dev mounts, and an
  explicit writable output mount.
- Probes real ``docker`` / ``podman`` binary + daemon availability honestly:
  NEVER fakes ``oci_container_strict`` when no container daemon is reachable.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
from typing import Any, Callable

from ...core import ProtocolError
from .async_runner import (
    AsyncJobHandle,
    AsyncJobResult,
    AsyncJobRunner,
    AsyncJobSpec,
    AsyncJobStatus,
    StreamingArtifactStore,
    is_forbidden_artifact_path,
)

EXECUTION_TIER_OCI_STRICT = "oci_container_strict"
EXECUTION_TIER_LOCAL_FALLBACK = "local_subprocess_fallback"

_VALID_RUNTIMES = frozenset({"docker", "podman"})
_FORBIDDEN_ENV_TOKENS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "HOLDOUT", "ORACLE")
_SAFE_SLURM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")


class SecurityError(ProtocolError):
    """Raised when a container or HPC job spec violates holdout/isolation policy."""


def _assert_safe_mount_path(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise SecurityError(f"Mount {label} must be a non-empty path")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise SecurityError(f"Mount {label} contains illegal control characters")
    if is_forbidden_artifact_path(value):
        raise SecurityError(
            f"Mount {label} references a forbidden holdout/oracle/protected path: {value!r}"
        )


def _assert_safe_container_target(target: str) -> str:
    _assert_safe_mount_path(target, "target")
    if not target.startswith("/"):
        raise SecurityError(f"Container mount target must be an absolute POSIX path: {target!r}")
    parts = PurePosixPath(target).parts
    if ".." in parts:
        raise SecurityError(f"Container mount target must not contain '..': {target!r}")
    return target


@dataclass(frozen=True)
class MountSpec:
    """Host-to-container bind mount specification with holdout prohibition."""

    source: str
    target: str
    readonly: bool = True

    def __post_init__(self) -> None:
        _assert_safe_mount_path(self.source, "source")
        _assert_safe_container_target(self.target)
        if type(self.readonly) is not bool:
            raise SecurityError("MountSpec.readonly must be a bool")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContainerSpec:
    """Strict OCI container execution specification."""

    image: str
    command: tuple[str, ...]
    code_mount: MountSpec
    output_mount: MountSpec
    workdir: str = "/workspace"
    extra_mounts: tuple[MountSpec, ...] = field(default_factory=tuple)
    memory_mb: int = 2048
    cpus: float = 2.0
    gpus: str | None = None
    tmpfs_size_mb: int = 256
    timeout_s: float = 600.0
    env: dict[str, str] = field(default_factory=dict)
    runtime: str = "docker"

    def __post_init__(self) -> None:
        if not isinstance(self.image, str) or not self.image.strip() or any(c.isspace() for c in self.image):
            raise SecurityError(f"Invalid OCI image reference: {self.image!r}")
        if not isinstance(self.command, (tuple, list)) or not self.command:
            raise SecurityError("ContainerSpec.command must be a non-empty sequence of strings")
        if not all(isinstance(arg, str) and arg for arg in self.command):
            raise SecurityError("ContainerSpec.command items must be non-empty strings")
        object.__setattr__(self, "command", tuple(self.command))
        _assert_safe_container_target(self.workdir)

        if not isinstance(self.code_mount, MountSpec) or not self.code_mount.readonly:
            raise SecurityError("ContainerSpec.code_mount must be a read-only MountSpec (readonly=True)")
        if not isinstance(self.output_mount, MountSpec) or self.output_mount.readonly:
            raise SecurityError("ContainerSpec.output_mount must be a writable MountSpec (readonly=False)")
        extra = tuple(self.extra_mounts)
        for m in extra:
            if not isinstance(m, MountSpec):
                raise SecurityError("ContainerSpec.extra_mounts entries must be MountSpec instances")
            if not m.readonly:
                raise SecurityError(
                    f"ContainerSpec.extra_mounts must be read-only (got writable {m.target!r})"
                )
        object.__setattr__(self, "extra_mounts", extra)

        if type(self.memory_mb) is not int or self.memory_mb < 64:
            raise SecurityError("ContainerSpec.memory_mb must be an integer >= 64")
        if (
            isinstance(self.cpus, bool)
            or not isinstance(self.cpus, (int, float))
            or not math.isfinite(self.cpus)
            or self.cpus <= 0
        ):
            raise SecurityError("ContainerSpec.cpus must be a positive finite number")
        if type(self.tmpfs_size_mb) is not int or self.tmpfs_size_mb < 16:
            raise SecurityError("ContainerSpec.tmpfs_size_mb must be an integer >= 16")
        if (
            isinstance(self.timeout_s, bool)
            or not isinstance(self.timeout_s, (int, float))
            or not math.isfinite(self.timeout_s)
            or self.timeout_s <= 0
        ):
            raise SecurityError("ContainerSpec.timeout_s must be a positive finite number")
        if self.gpus is not None and (not isinstance(self.gpus, str) or not self.gpus.strip()):
            raise SecurityError("ContainerSpec.gpus must be None or a non-empty string")
        if self.runtime not in _VALID_RUNTIMES:
            raise SecurityError(f"ContainerSpec.runtime must be one of {sorted(_VALID_RUNTIMES)}")
        for k, v in self.env.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise SecurityError("ContainerSpec.env keys and values must be strings")
            upper = k.upper()
            if any(tok in upper for tok in _FORBIDDEN_ENV_TOKENS):
                raise SecurityError(f"Forbidden secret/holdout env key in ContainerSpec: {k!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "image": self.image,
            "command": list(self.command),
            "workdir": self.workdir,
            "code_mount": self.code_mount.to_dict(),
            "output_mount": self.output_mount.to_dict(),
            "extra_mounts": [m.to_dict() for m in self.extra_mounts],
            "memory_mb": self.memory_mb,
            "cpus": self.cpus,
            "gpus": self.gpus,
            "tmpfs_size_mb": self.tmpfs_size_mb,
            "timeout_s": self.timeout_s,
            "env": dict(self.env),
            "runtime": self.runtime,
        }


def build_oci_command(
    spec: ContainerSpec,
    *,
    runtime_binary: str | None = None,
) -> tuple[str, ...]:
    """Build a strict, deterministic OCI/Docker command argv with network=none and read-only rootfs."""
    binary = runtime_binary or spec.runtime
    argv: list[str] = [
        binary,
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,size={spec.tmpfs_size_mb}m",
        f"--memory={spec.memory_mb}m",
        f"--cpus={spec.cpus:g}",
        "--workdir",
        spec.workdir,
    ]
    if spec.gpus is not None:
        argv.extend(["--gpus", spec.gpus])

    for key in sorted(spec.env):
        argv.extend(["-e", f"{key}={spec.env[key]}"])

    all_mounts = [spec.code_mount, *spec.extra_mounts, spec.output_mount]
    for mount in all_mounts:
        mode = "ro" if mount.readonly else "rw"
        argv.extend(["-v", f"{mount.source}:{mount.target}:{mode}"])

    argv.append(spec.image)
    argv.extend(spec.command)
    return tuple(argv)


def probe_container_runtime(
    preferred: tuple[str, ...] = ("docker", "podman"),
    *,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Honestly probe whether a real docker/podman daemon is reachable."""
    last_reason = "no_container_binary_found"
    for name in preferred:
        binary = shutil.which(name)
        if not binary:
            continue
        try:
            proc = subprocess.run(
                [binary, "info", "--format", "{{.ID}}"],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode == 0:
                return {
                    "available": True,
                    "runtime": name,
                    "binary": binary,
                    "execution_tier": EXECUTION_TIER_OCI_STRICT,
                    "reason": None,
                }
            last_reason = f"{name}_daemon_unreachable_exit_{proc.returncode}"
        except subprocess.TimeoutExpired:
            last_reason = f"{name}_info_timed_out"
        except OSError as exc:
            last_reason = f"{name}_os_error_{type(exc).__name__}"
    return {
        "available": False,
        "runtime": None,
        "binary": None,
        "execution_tier": None,
        "reason": last_reason,
    }


class ContainerWorker:
    """Executes ContainerSpecs via real OCI daemon or explicit local subprocess fallback."""

    def __init__(
        self,
        jobs_dir: str | Path,
        *,
        artifact_store: StreamingArtifactStore | None = None,
        allow_local_fallback: bool = False,
        probe_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.runner = AsyncJobRunner(jobs_dir, artifact_store=artifact_store)
        self.allow_local_fallback = bool(allow_local_fallback)
        self._probe_fn = probe_fn or probe_container_runtime

    def probe(self) -> dict[str, Any]:
        return dict(self._probe_fn())

    def submit(
        self,
        spec: ContainerSpec,
        *,
        local_command: tuple[str, ...] | None = None,
        local_workdir: str | Path | None = None,
        expected_outputs: tuple[str, ...] = (),
        job_id: str | None = None,
    ) -> AsyncJobHandle:
        probe = self.probe()
        if probe.get("available"):
            oci_argv = build_oci_command(spec, runtime_binary=probe.get("binary"))
            workdir = str(Path(spec.output_mount.source).resolve())
            job_spec = AsyncJobSpec(
                command=oci_argv,
                workdir=workdir,
                timeout_s=spec.timeout_s,
                execution_tier=EXECUTION_TIER_OCI_STRICT,
                expected_outputs=expected_outputs,
                job_id=job_id,
                metadata={"container_image": spec.image, "runtime": probe.get("runtime")},
            )
            return self.runner.submit(job_spec)

        if not self.allow_local_fallback:
            raise ProtocolError(
                f"OCI container daemon unavailable ({probe.get('reason')}) and "
                "allow_local_fallback=False; refusing to fake oci_container_strict."
            )

        fallback_cmd = tuple(local_command) if local_command is not None else spec.command
        fallback_dir = str(Path(local_workdir or spec.code_mount.source).resolve())
        job_spec = AsyncJobSpec(
            command=fallback_cmd,
            workdir=fallback_dir,
            env=dict(spec.env),
            timeout_s=spec.timeout_s,
            execution_tier=EXECUTION_TIER_LOCAL_FALLBACK,
            expected_outputs=expected_outputs,
            job_id=job_id,
            metadata={"fallback_reason": probe.get("reason"), "requested_image": spec.image},
        )
        return self.runner.submit(job_spec)

    def poll(self, job_id: str) -> AsyncJobStatus:
        return self.runner.poll(job_id)

    def cancel(self, job_id: str) -> AsyncJobStatus:
        return self.runner.cancel(job_id)

    def wait(self, job_id: str, *, timeout_s: float | None = None) -> AsyncJobResult:
        return self.runner.wait(job_id, timeout_s=timeout_s)

    def close(self) -> None:
        self.runner.close()


@dataclass(frozen=True)
class SlurmSpec:
    """Declarative Slurm HPC batch specification."""

    job_name: str
    partition: str = "gpu"
    nodes: int = 1
    ntasks: int = 1
    cpus_per_task: int = 4
    mem_mb: int = 16384
    gpus: int = 0
    time_limit: str = "01:00:00"
    workdir: str = "."
    command: tuple[str, ...] = field(default_factory=tuple)
    container_spec: ContainerSpec | None = None
    stdout_path: str = "slurm-%j.out"
    stderr_path: str = "slurm-%j.err"

    def __post_init__(self) -> None:
        for field_name, val in (
            ("job_name", self.job_name),
            ("partition", self.partition),
            ("time_limit", self.time_limit),
        ):
            if not isinstance(val, str) or not _SAFE_SLURM_TOKEN_RE.fullmatch(val):
                raise SecurityError(f"SlurmSpec.{field_name} contains unsafe characters: {val!r}")
        for field_name, val in (
            ("nodes", self.nodes),
            ("ntasks", self.ntasks),
            ("cpus_per_task", self.cpus_per_task),
            ("mem_mb", self.mem_mb),
        ):
            if type(val) is not int or val < 1:
                raise SecurityError(f"SlurmSpec.{field_name} must be a positive integer")
        if type(self.gpus) is not int or self.gpus < 0:
            raise SecurityError("SlurmSpec.gpus must be a non-negative integer")
        _assert_safe_mount_path(self.workdir, "workdir")
        if self.container_spec is None and not self.command:
            raise SecurityError("SlurmSpec requires either command or container_spec")
        object.__setattr__(self, "command", tuple(self.command))


class SlurmJobCompiler:
    """Pure deterministic Slurm sbatch script compiler."""

    @staticmethod
    def compile_sbatch(spec: SlurmSpec) -> str:
        lines = [
            "#!/bin/bash",
            "set -euo pipefail",
            f"#SBATCH --job-name={spec.job_name}",
            f"#SBATCH --partition={spec.partition}",
            f"#SBATCH --nodes={spec.nodes}",
            f"#SBATCH --ntasks={spec.ntasks}",
            f"#SBATCH --cpus-per-task={spec.cpus_per_task}",
            f"#SBATCH --mem={spec.mem_mb}M",
            f"#SBATCH --time={spec.time_limit}",
            f"#SBATCH --output={spec.stdout_path}",
            f"#SBATCH --error={spec.stderr_path}",
        ]
        if spec.gpus > 0:
            lines.append(f"#SBATCH --gres=gpu:{spec.gpus}")
        lines.append("")
        lines.append(f"cd {shlex.quote(spec.workdir)}")
        if spec.container_spec is not None:
            argv = build_oci_command(spec.container_spec)
        else:
            argv = spec.command
        lines.append(" ".join(shlex.quote(token) for token in argv))
        lines.append("")
        return "\n".join(lines)


__all__ = [
    "EXECUTION_TIER_LOCAL_FALLBACK",
    "EXECUTION_TIER_OCI_STRICT",
    "ContainerSpec",
    "ContainerWorker",
    "MountSpec",
    "SecurityError",
    "SlurmJobCompiler",
    "SlurmSpec",
    "build_oci_command",
    "probe_container_runtime",
]
