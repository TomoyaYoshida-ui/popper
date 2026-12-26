"""M9-2: Chunked content-addressed streaming artifact store and async job runner.

Breaks the 1MB base64 / 32MB in-memory ceiling by streaming artifacts in fixed
chunks (default 1MB) to compute SHA-256 digests and store immutable blobs on disk.
Enforces strict path-containment, symlink/reparse rejection, and holdout/oracle
exclusion so candidate workers can never stage protected evaluation data.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Iterator

from ...core import ProtocolError, digest, portable_path, read_json, write_json

DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB
_REPARSE_ATTRIBUTE = 0x400

ASYNC_JOB_STATES = frozenset({
    "queued",
    "running",
    "checkpointed",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
})
TERMINAL_ASYNC_STATES = frozenset({
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
})

_FORBIDDEN_EXACT_NAMES = frozenset({
    "test.json",
    "holdout-seal.json",
    "holdout.sqlite",
    "holdout.sqlite-wal",
    "holdout.sqlite-shm",
    "oracle-private.json",
    "research.sqlite",
    "research.sqlite-wal",
    "research.sqlite-shm",
    "model-calls.sqlite",
    "model-calls.sqlite-wal",
    "model-calls.sqlite-shm",
    "knowledge.sqlite",
    ".env",
})

_FORBIDDEN_SUBSTRINGS = (
    "holdout",
    "oracle-private",
    "oracle_private",
    ".popper-index",
    "popper_api_key",
)


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point/junction."""
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & _REPARSE_ATTRIBUTE)


def is_forbidden_artifact_path(path_or_name: str | Path) -> bool:
    """Return True if a path or filename references holdout, oracle, or protected DBs."""
    text = str(path_or_name).replace("\\", "/")
    parts = [p for p in text.split("/") if p and p != "."]
    for part in parts:
        lower = part.lower()
        if lower in _FORBIDDEN_EXACT_NAMES:
            return True
        if any(token in lower for token in _FORBIDDEN_SUBSTRINGS):
            return True
    return False


def _assert_no_symlink_in_chain(path: Path, *, stop_at: Path | None = None) -> None:
    stop_resolved = stop_at.resolve() if stop_at is not None else None
    cur = path
    for _ in range(256):
        if cur.exists() or cur.is_symlink():
            if is_reparse_or_symlink(cur):
                raise ProtocolError(f"Symlink or reparse point is forbidden: {cur.name}")
        if stop_resolved is not None:
            try:
                if cur.resolve() == stop_resolved:
                    return
            except OSError:
                pass
        if cur.parent == cur:
            return
        cur = cur.parent


def _sha256_file_chunked(path: Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


@dataclass(frozen=True)
class ArtifactRef:
    """Immutable content-addressed reference to a stored streaming artifact."""

    artifact_id: str
    name: str
    sha256: str
    size_bytes: int
    content_type: str = "application/octet-stream"
    role: str = "artifact"

    def __post_init__(self) -> None:
        norm = portable_path(self.name)
        if norm is None or is_forbidden_artifact_path(norm):
            raise ProtocolError(f"ArtifactRef name is unsafe or forbidden: {self.name!r}")
        object.__setattr__(self, "name", norm)
        if not isinstance(self.sha256, str) or len(self.sha256) != 64:
            raise ProtocolError("ArtifactRef sha256 must be a 64-char hex digest")
        try:
            int(self.sha256, 16)
        except ValueError as exc:
            raise ProtocolError("ArtifactRef sha256 must be valid hexadecimal") from exc
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise ProtocolError("ArtifactRef size_bytes must be a non-negative integer")
        if not isinstance(self.artifact_id, str) or not self.artifact_id.strip():
            raise ProtocolError("ArtifactRef artifact_id must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StreamingArtifactStore:
    """Chunked, content-addressed, tamper-verifiable on-disk artifact store."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        allowed_source_roots: tuple[str | Path, ...] | list[str | Path] | None = None,
    ) -> None:
        if type(chunk_size) is not int or chunk_size < 1024:
            raise ProtocolError("chunk_size must be an integer >= 1024 bytes")
        self.root = Path(root_dir).resolve()
        self.chunk_size = chunk_size
        self.blobs_dir = self.root / "blobs"
        self.meta_dir = self.root / "meta"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self._allowed_roots = (
            tuple(Path(r).resolve() for r in allowed_source_roots)
            if allowed_source_roots is not None
            else None
        )

    def _validate_sha256(self, sha256: str) -> str:
        if not isinstance(sha256, str) or len(sha256) != 64:
            raise ProtocolError("Invalid artifact sha256")
        try:
            int(sha256, 16)
        except ValueError as exc:
            raise ProtocolError("Invalid artifact sha256 hex") from exc
        return sha256.lower()

    def blob_path(self, ref_or_sha: ArtifactRef | str) -> Path:
        sha = ref_or_sha.sha256 if isinstance(ref_or_sha, ArtifactRef) else ref_or_sha
        clean = self._validate_sha256(sha)
        return self.blobs_dir / clean[:2] / clean

    def put_file(
        self,
        source_path: str | Path,
        *,
        name: str | None = None,
        role: str = "artifact",
        content_type: str = "application/octet-stream",
    ) -> ArtifactRef:
        """Stream a file in chunks into the content-addressed store."""
        src = Path(source_path)
        if is_reparse_or_symlink(src):
            raise ProtocolError(f"Refusing to ingest symlink/reparse artifact: {src.name}")
        if is_forbidden_artifact_path(src):
            raise ProtocolError(f"Refusing to stage protected/holdout artifact: {src.name}")
        resolved = src.resolve()
        if not resolved.is_file():
            raise ProtocolError(f"Artifact source file not found: {src}")
        if self._allowed_roots is not None:
            if not any(resolved.is_relative_to(root) for root in self._allowed_roots):
                raise ProtocolError(f"Artifact source outside allowed_source_roots: {src.name}")

        logical_name = name if name is not None else resolved.name
        norm_name = portable_path(logical_name)
        if norm_name is None or is_forbidden_artifact_path(norm_name):
            raise ProtocolError(f"Artifact logical name is unsafe or forbidden: {logical_name!r}")

        h = hashlib.sha256()
        total = 0
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".art-", dir=str(self.blobs_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "wb") as out_fh, resolved.open("rb") as in_fh:
                while True:
                    chunk = in_fh.read(self.chunk_size)
                    if not chunk:
                        break
                    h.update(chunk)
                    out_fh.write(chunk)
                    total += len(chunk)
            sha = h.hexdigest()
            dest = self.blob_path(sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_file():
                tmp_path.unlink(missing_ok=True)
            else:
                os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        ref = ArtifactRef(
            artifact_id="ART-" + sha[:16],
            name=norm_name,
            sha256=sha,
            size_bytes=total,
            content_type=content_type,
            role=role,
        )
        meta_path = self.meta_dir / f"{ref.artifact_id}.json"
        if not meta_path.is_file():
            write_json(meta_path, ref.to_dict())
        return ref

    def put_bytes(
        self,
        data: bytes,
        *,
        name: str,
        role: str = "artifact",
        content_type: str = "application/octet-stream",
    ) -> ArtifactRef:
        """Store raw bytes into the content-addressed store."""
        if not isinstance(data, (bytes, bytearray)):
            raise ProtocolError("put_bytes requires bytes")
        norm_name = portable_path(name)
        if norm_name is None or is_forbidden_artifact_path(norm_name):
            raise ProtocolError(f"Artifact logical name is unsafe or forbidden: {name!r}")
        sha = hashlib.sha256(data).hexdigest()
        dest = self.blob_path(sha)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file():
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".art-", dir=str(dest.parent))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(tmp_fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp_path, dest)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        ref = ArtifactRef(
            artifact_id="ART-" + sha[:16],
            name=norm_name,
            sha256=sha,
            size_bytes=len(data),
            content_type=content_type,
            role=role,
        )
        meta_path = self.meta_dir / f"{ref.artifact_id}.json"
        if not meta_path.is_file():
            write_json(meta_path, ref.to_dict())
        return ref

    def verify(self, ref: ArtifactRef) -> bool:
        """Stream-verify that the stored blob matches ref.sha256 and ref.size_bytes."""
        path = self.blob_path(ref)
        if not path.is_file() or is_reparse_or_symlink(path):
            return False
        actual_sha, actual_size = _sha256_file_chunked(path, self.chunk_size)
        return actual_sha == ref.sha256 and actual_size == ref.size_bytes

    def iter_chunks(self, ref: ArtifactRef) -> Iterator[bytes]:
        """Yield immutable blob bytes in chunk_size pieces."""
        path = self.blob_path(ref)
        if not path.is_file() or is_reparse_or_symlink(path):
            raise ProtocolError(f"Artifact blob missing or unsafe: {ref.artifact_id}")
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(self.chunk_size)
                if not chunk:
                    break
                yield chunk

    def stage_to(
        self,
        ref: ArtifactRef,
        dest_root: str | Path,
        *,
        relative_target: str | None = None,
    ) -> Path:
        """Stream-copy a verified artifact into dest_root/<relative_target>."""
        root = Path(dest_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        rel = relative_target if relative_target is not None else ref.name
        norm = portable_path(rel)
        if norm is None or is_forbidden_artifact_path(norm):
            raise ProtocolError(f"Refusing to stage artifact to unsafe/forbidden target: {rel!r}")
        target = (root / norm)
        _assert_no_symlink_in_chain(target, stop_at=root)
        resolved_target = target.resolve()
        if not resolved_target.is_relative_to(root):
            raise ProtocolError("Artifact stage target escapes dest_root")
        resolved_target.parent.mkdir(parents=True, exist_ok=True)

        blob = self.blob_path(ref)
        if not blob.is_file() or is_reparse_or_symlink(blob):
            raise ProtocolError(f"Artifact blob missing: {ref.artifact_id}")

        h = hashlib.sha256()
        total = 0
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".stage-", dir=str(resolved_target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "wb") as out_fh, blob.open("rb") as in_fh:
                while True:
                    chunk = in_fh.read(self.chunk_size)
                    if not chunk:
                        break
                    h.update(chunk)
                    out_fh.write(chunk)
                    total += len(chunk)
            if h.hexdigest() != ref.sha256 or total != ref.size_bytes:
                raise ProtocolError(
                    f"Artifact integrity check failed while staging {ref.artifact_id} (tampered blob)"
                )
            os.replace(tmp_path, resolved_target)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return resolved_target


@dataclass(frozen=True)
class AsyncJobSpec:
    """Immutable specification for an asynchronous worker job."""

    command: tuple[str, ...]
    workdir: str
    env: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 300.0
    execution_tier: str = "local_subprocess_fallback"
    input_artifacts: tuple[ArtifactRef, ...] = field(default_factory=tuple)
    expected_outputs: tuple[str, ...] = field(default_factory=tuple)
    job_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.command, (tuple, list)) or not self.command:
            raise ProtocolError("AsyncJobSpec.command must be a non-empty sequence of strings")
        if not all(isinstance(arg, str) and arg for arg in self.command):
            raise ProtocolError("AsyncJobSpec.command elements must be non-empty strings")
        object.__setattr__(self, "command", tuple(self.command))
        if not isinstance(self.workdir, str) or not self.workdir.strip():
            raise ProtocolError("AsyncJobSpec.workdir must be a non-empty path")
        if (
            isinstance(self.timeout_s, bool)
            or not isinstance(self.timeout_s, (int, float))
            or not math.isfinite(self.timeout_s)
            or self.timeout_s <= 0
        ):
            raise ProtocolError("AsyncJobSpec.timeout_s must be a positive finite number")
        if not isinstance(self.execution_tier, str) or not self.execution_tier.strip():
            raise ProtocolError("AsyncJobSpec.execution_tier must be a non-empty string")
        clean_outputs = []
        for out in self.expected_outputs:
            norm = portable_path(out)
            if norm is None or is_forbidden_artifact_path(norm):
                raise ProtocolError(f"Unsafe expected_output path: {out!r}")
            clean_outputs.append(norm)
        object.__setattr__(self, "expected_outputs", tuple(clean_outputs))
        object.__setattr__(self, "input_artifacts", tuple(self.input_artifacts))

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "command": list(self.command),
            "workdir": self.workdir,
            "timeout_s": self.timeout_s,
            "execution_tier": self.execution_tier,
            "input_artifacts": [a.to_dict() for a in self.input_artifacts],
            "expected_outputs": list(self.expected_outputs),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AsyncJobHandle:
    job_id: str
    execution_tier: str
    submitted_at: float
    workdir: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AsyncJobStatus:
    job_id: str
    state: str
    exit_code: int | None
    elapsed_s: float
    execution_tier: str
    checkpoint_path: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AsyncJobReceipt:
    schema_version: str
    job_id: str
    state: str
    command: tuple[str, ...]
    exit_code: int | None
    execution_tier: str
    elapsed_s: float
    input_artifacts: tuple[dict[str, Any], ...]
    output_artifacts: tuple[dict[str, Any], ...]
    stdout_sha256: str
    stderr_sha256: str
    stdout_path: str
    stderr_path: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["command"] = list(self.command)
        data["input_artifacts"] = list(self.input_artifacts)
        data["output_artifacts"] = list(self.output_artifacts)
        return data


@dataclass(frozen=True)
class AsyncJobResult:
    status: AsyncJobStatus
    receipt: AsyncJobReceipt
    output_artifacts: tuple[ArtifactRef, ...]
    stdout_tail: str
    stderr_tail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.to_dict(),
            "receipt": self.receipt.to_dict(),
            "output_artifacts": [a.to_dict() for a in self.output_artifacts],
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
        }


class _RunningJob:
    def __init__(self, job_id: str, spec: AsyncJobSpec, job_dir: Path, submitted_at: float) -> None:
        self.job_id = job_id
        self.spec = spec
        self.job_dir = job_dir
        self.submitted_at = submitted_at
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.state = "queued"
        self.exit_code: int | None = None
        self.error: str | None = None
        self.cancel_requested = False
        self.started_monotonic = time.monotonic()
        self.finished_monotonic: float | None = None
        self.proc: subprocess.Popen | None = None
        self.receipt: AsyncJobReceipt | None = None
        self.output_artifacts: tuple[ArtifactRef, ...] = ()
        self.thread: threading.Thread | None = None


def _read_tail(path: Path, max_bytes: int = 4096) -> str:
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


class AsyncJobRunner:
    """Non-blocking subprocess/container job manager with timeouts, cancel, and receipts."""

    def __init__(
        self,
        jobs_dir: str | Path,
        *,
        artifact_store: StreamingArtifactStore | None = None,
    ) -> None:
        self.jobs_dir = Path(jobs_dir).resolve()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.artifact_store = artifact_store
        self._lock = threading.Lock()
        self._jobs: dict[str, _RunningJob] = {}

    def submit(self, spec: AsyncJobSpec) -> AsyncJobHandle:
        workdir = Path(spec.workdir).resolve()
        if not workdir.is_dir():
            raise ProtocolError(f"Job workdir does not exist: {spec.workdir}")
        if is_forbidden_artifact_path(workdir):
            raise ProtocolError(f"Job workdir is forbidden: {spec.workdir}")

        job_id = spec.job_id or ("AJOB-" + digest({
            "cmd": list(spec.command),
            "workdir": str(workdir),
            "nonce": uuid.uuid4().hex,
        })[:16])
        job_dir = self.jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        submitted_at = time.time()
        record = _RunningJob(job_id, spec, job_dir, submitted_at)

        with self._lock:
            if job_id in self._jobs:
                raise ProtocolError(f"Duplicate job_id: {job_id}")
            self._jobs[job_id] = record

        write_json(job_dir / "spec.json", spec.to_dict())
        t = threading.Thread(
            target=self._run_job,
            args=(record, workdir),
            name=f"popper-async-{job_id}",
            daemon=True,
        )
        record.thread = t
        t.start()
        return AsyncJobHandle(
            job_id=job_id,
            execution_tier=spec.execution_tier,
            submitted_at=submitted_at,
            workdir=str(workdir),
        )

    def _run_job(self, record: _RunningJob, workdir: Path) -> None:
        stdout_path = record.job_dir / "stdout.log"
        stderr_path = record.job_dir / "stderr.log"
        env = dict(os.environ)
        env.update(record.spec.env)
        with record.lock:
            if record.cancel_requested:
                record.state = "cancelled"
                record.finished_monotonic = time.monotonic()
                self._finalize_receipt(record, workdir, stdout_path, stderr_path)
                record.done.set()
                return
            record.state = "running"

        try:
            with stdout_path.open("wb") as out_fh, stderr_path.open("wb") as err_fh:
                proc = subprocess.Popen(
                    list(record.spec.command),
                    cwd=str(workdir),
                    env=env,
                    stdout=out_fh,
                    stderr=err_fh,
                )
                with record.lock:
                    record.proc = proc
                deadline = record.started_monotonic + record.spec.timeout_s
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        with record.lock:
                            record.exit_code = rc
                            if record.cancel_requested:
                                record.state = "cancelled"
                            elif rc == 0:
                                record.state = "succeeded"
                            else:
                                record.state = "failed"
                                record.error = f"Process exited with code {rc}"
                        break
                    with record.lock:
                        cancelled = record.cancel_requested
                    if cancelled:
                        self._terminate_proc(proc)
                        with record.lock:
                            record.exit_code = proc.poll()
                            record.state = "cancelled"
                        break
                    if time.monotonic() >= deadline:
                        self._terminate_proc(proc)
                        with record.lock:
                            record.exit_code = proc.poll()
                            record.state = "timed_out"
                            record.error = f"Job exceeded timeout_s={record.spec.timeout_s}"
                        break
                    time.sleep(0.05)
        except Exception as exc:
            with record.lock:
                record.state = "failed"
                record.error = f"{type(exc).__name__}: {exc}"
        finally:
            with record.lock:
                record.finished_monotonic = time.monotonic()
                self._finalize_receipt(record, workdir, stdout_path, stderr_path)
            record.done.set()

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen) -> None:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3.0)
            except Exception:
                pass

    def _finalize_receipt(
        self,
        record: _RunningJob,
        workdir: Path,
        stdout_path: Path,
        stderr_path: Path,
    ) -> None:
        elapsed = (record.finished_monotonic or time.monotonic()) - record.started_monotonic
        out_sha, _ = _sha256_file_chunked(stdout_path) if stdout_path.is_file() else (hashlib.sha256(b"").hexdigest(), 0)
        err_sha, _ = _sha256_file_chunked(stderr_path) if stderr_path.is_file() else (hashlib.sha256(b"").hexdigest(), 0)

        captured: list[ArtifactRef] = []
        if record.state == "succeeded" and self.artifact_store is not None:
            for rel in record.spec.expected_outputs:
                candidate = workdir / rel
                if candidate.is_file() and not is_reparse_or_symlink(candidate):
                    captured.append(
                        self.artifact_store.put_file(candidate, name=rel, role="output")
                    )
        record.output_artifacts = tuple(captured)
        receipt = AsyncJobReceipt(
            schema_version="popper.async-job-receipt/v1",
            job_id=record.job_id,
            state=record.state,
            command=record.spec.command,
            exit_code=record.exit_code,
            execution_tier=record.spec.execution_tier,
            elapsed_s=round(max(0.0, elapsed), 6),
            input_artifacts=tuple(a.to_dict() for a in record.spec.input_artifacts),
            output_artifacts=tuple(a.to_dict() for a in captured),
            stdout_sha256=out_sha,
            stderr_sha256=err_sha,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
            error=record.error,
        )
        record.receipt = receipt
        write_json(record.job_dir / "receipt.json", receipt.to_dict())

    def _get(self, job_id: str) -> _RunningJob:
        with self._lock:
            rec = self._jobs.get(job_id)
        if rec is None:
            raise ProtocolError(f"Unknown async job_id: {job_id!r}")
        return rec

    def poll(self, job_id: str) -> AsyncJobStatus:
        rec = self._get(job_id)
        with rec.lock:
            elapsed = (rec.finished_monotonic or time.monotonic()) - rec.started_monotonic
            checkpoint_file = rec.job_dir / "checkpoint.json"
            checkpoint_path = str(checkpoint_file) if checkpoint_file.is_file() else None
            state = rec.state
            if state == "running" and checkpoint_path is not None:
                state = "checkpointed"
            return AsyncJobStatus(
                job_id=rec.job_id,
                state=state,
                exit_code=rec.exit_code,
                elapsed_s=round(max(0.0, elapsed), 6),
                execution_tier=rec.spec.execution_tier,
                checkpoint_path=checkpoint_path,
                error=rec.error,
            )

    def cancel(self, job_id: str) -> AsyncJobStatus:
        rec = self._get(job_id)
        with rec.lock:
            if rec.state not in TERMINAL_ASYNC_STATES:
                rec.cancel_requested = True
                proc = rec.proc
                if proc is not None and proc.poll() is None:
                    self._terminate_proc(proc)
        rec.done.wait(timeout=5.0)
        return self.poll(job_id)

    def wait(self, job_id: str, *, timeout_s: float | None = None) -> AsyncJobResult:
        rec = self._get(job_id)
        if not rec.done.wait(timeout=timeout_s):
            raise TimeoutError(f"Timed out waiting for async job {job_id}")
        status = self.poll(job_id)
        with rec.lock:
            receipt = rec.receipt
            outputs = rec.output_artifacts
        assert receipt is not None
        return AsyncJobResult(
            status=status,
            receipt=receipt,
            output_artifacts=outputs,
            stdout_tail=_read_tail(rec.job_dir / "stdout.log"),
            stderr_tail=_read_tail(rec.job_dir / "stderr.log"),
        )

    def get_receipt(self, job_id: str) -> AsyncJobReceipt | None:
        rec = self._get(job_id)
        with rec.lock:
            return rec.receipt

    def close(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for rec in jobs:
            if not rec.done.is_set():
                try:
                    self.cancel(rec.job_id)
                except Exception:
                    pass
            if rec.thread is not None and rec.thread.is_alive():
                rec.thread.join(timeout=2.0)


__all__ = [
    "ASYNC_JOB_STATES",
    "DEFAULT_CHUNK_SIZE",
    "TERMINAL_ASYNC_STATES",
    "ArtifactRef",
    "AsyncJobHandle",
    "AsyncJobReceipt",
    "AsyncJobResult",
    "AsyncJobRunner",
    "AsyncJobSpec",
    "AsyncJobStatus",
    "StreamingArtifactStore",
    "is_forbidden_artifact_path",
    "is_reparse_or_symlink",
]
