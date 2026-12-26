"""M9-2 tests: StreamingArtifactStore, AsyncJobRunner, ContainerWorker, and SlurmJobCompiler."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import time

import pytest

from popper.core import ProtocolError
from popper.research.workers import (
    EXECUTION_TIER_LOCAL_FALLBACK,
    EXECUTION_TIER_OCI_STRICT,
    ArtifactRef,
    AsyncJobRunner,
    AsyncJobSpec,
    ContainerSpec,
    ContainerWorker,
    MountSpec,
    SecurityError,
    SlurmJobCompiler,
    SlurmSpec,
    StreamingArtifactStore,
    build_oci_command,
    probe_container_runtime,
)


def test_streaming_artifact_store_chunked_put_verify_stage_and_tamper_detection(tmp_path: Path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    # Create a 2.5 MiB binary file and stream with 64 KiB chunks (40 chunks)
    payload = (b"popper-scientific-stream-block!" * 85000)[: 2_621_440]
    big_file = src_dir / "dataset_dev.bin"
    big_file.write_bytes(payload)
    expected_sha = hashlib.sha256(payload).hexdigest()

    store = StreamingArtifactStore(
        tmp_path / "artifacts",
        chunk_size=65536,
        allowed_source_roots=[src_dir],
    )
    ref = store.put_file(big_file, name="inputs/dataset_dev.bin", role="dev_data")
    assert isinstance(ref, ArtifactRef)
    assert ref.sha256 == expected_sha
    assert ref.size_bytes == len(payload)
    assert ref.artifact_id == f"ART-{expected_sha[:16]}"
    assert store.verify(ref) is True

    # Chunk iteration reproduces exact bytes
    reassembled = b"".join(store.iter_chunks(ref))
    assert reassembled == payload

    # Stage to worker workspace and verify exact contents
    stage_dir = tmp_path / "worker_ws"
    staged = store.stage_to(ref, stage_dir)
    assert staged == (stage_dir / "inputs/dataset_dev.bin").resolve()
    assert staged.read_bytes() == payload

    # Tamper 1 byte in stored blob -> verify() returns False and stage_to() raises ProtocolError
    blob = store.blob_path(ref)
    corrupted = bytearray(blob.read_bytes())
    corrupted[12345] ^= 0xFF
    blob.write_bytes(bytes(corrupted))
    assert store.verify(ref) is False
    with pytest.raises(ProtocolError, match="integrity check failed"):
        store.stage_to(ref, tmp_path / "worker_ws_2")


@pytest.mark.parametrize(
    "bad_name",
    [
        "holdout-seal.json",
        "holdout.sqlite",
        "oracle-private.json",
        "test.json",
        "research.sqlite",
        "sub/holdout_labels.csv",
    ],
)
def test_streaming_artifact_store_blocks_holdout_and_protected_files(tmp_path: Path, bad_name: str):
    src_dir = tmp_path / "src"
    bad_file = src_dir / bad_name
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("secret", encoding="utf-8")

    store = StreamingArtifactStore(tmp_path / "artifacts", allowed_source_roots=[src_dir])
    with pytest.raises(ProtocolError):
        store.put_file(bad_file)

    # Also reject outside allowed_source_roots
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"ok")
    with pytest.raises(ProtocolError, match="allowed_source_roots"):
        store.put_file(outside)


def test_async_job_runner_submit_poll_wait_and_output_capture(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = StreamingArtifactStore(tmp_path / "artifacts")
    inp = store.put_bytes(b'{"x": 42}', name="inputs/cfg.json", role="config")
    store.stage_to(inp, ws)

    runner = AsyncJobRunner(tmp_path / "jobs", artifact_store=store)
    try:
        script = (
            "import json, pathlib; "
            "cfg = json.loads(pathlib.Path('inputs/cfg.json').read_text()); "
            "pathlib.Path('outputs').mkdir(exist_ok=True); "
            "pathlib.Path('outputs/result.json').write_text(json.dumps({'ans': cfg['x'] * 2})); "
            "print('done-ok')"
        )
        handle = runner.submit(
            AsyncJobSpec(
                command=(sys.executable, "-c", script),
                workdir=str(ws),
                timeout_s=30.0,
                execution_tier=EXECUTION_TIER_LOCAL_FALLBACK,
                input_artifacts=(inp,),
                expected_outputs=("outputs/result.json",),
            )
        )
        assert handle.job_id.startswith("AJOB-")
        result = runner.wait(handle.job_id, timeout_s=30.0)
        assert result.status.state == "succeeded"
        assert result.status.exit_code == 0
        assert result.receipt.execution_tier == EXECUTION_TIER_LOCAL_FALLBACK
        assert len(result.receipt.input_artifacts) == 1
        assert len(result.output_artifacts) == 1
        assert result.output_artifacts[0].name == "outputs/result.json"
        assert store.verify(result.output_artifacts[0]) is True
        assert "done-ok" in result.stdout_tail
        assert (tmp_path / "jobs" / handle.job_id / "receipt.json").is_file()
    finally:
        runner.close()


def test_async_job_runner_cancel_and_timeout(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    runner = AsyncJobRunner(tmp_path / "jobs")
    try:
        # 1. Cancel a long-running job
        h_cancel = runner.submit(
            AsyncJobSpec(
                command=(sys.executable, "-c", "import time; time.sleep(30)"),
                workdir=str(ws),
                timeout_s=60.0,
            )
        )
        time.sleep(0.2)
        st = runner.cancel(h_cancel.job_id)
        assert st.state == "cancelled"
        res_cancel = runner.wait(h_cancel.job_id, timeout_s=5.0)
        assert res_cancel.receipt.state == "cancelled"

        # 2. Timeout enforcement
        h_to = runner.submit(
            AsyncJobSpec(
                command=(sys.executable, "-c", "import time; time.sleep(30)"),
                workdir=str(ws),
                timeout_s=0.4,
            )
        )
        res_to = runner.wait(h_to.job_id, timeout_s=10.0)
        assert res_to.status.state == "timed_out"
        assert "timeout_s" in (res_to.receipt.error or "")
    finally:
        runner.close()


def test_container_spec_strict_oci_flags_and_holdout_mount_rejection(tmp_path: Path):
    code_dir = tmp_path / "repo"
    out_dir = tmp_path / "outputs"
    data_dir = tmp_path / "dev_data"
    for d in (code_dir, out_dir, data_dir):
        d.mkdir()

    spec = ContainerSpec(
        image="python:3.11-slim",
        command=("python", "run.py", "--seed", "0"),
        code_mount=MountSpec(str(code_dir), "/workspace/code", readonly=True),
        output_mount=MountSpec(str(out_dir), "/workspace/outputs", readonly=False),
        extra_mounts=(MountSpec(str(data_dir), "/workspace/dev", readonly=True),),
        memory_mb=4096,
        cpus=4.0,
        gpus="all",
        env={"OMP_NUM_THREADS": "2"},
    )
    argv = build_oci_command(spec)
    assert argv[:7] == (
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
    )
    assert "--tmpfs" in argv
    assert "/tmp:rw,noexec,nosuid,size=256m" in argv
    assert "--memory=4096m" in argv
    assert "--cpus=4" in argv
    assert "--gpus" in argv and "all" in argv
    assert f"{code_dir}:/workspace/code:ro" in argv
    assert f"{data_dir}:/workspace/dev:ro" in argv
    assert f"{out_dir}:/workspace/outputs:rw" in argv
    assert argv[-5:] == ("python:3.11-slim", "python", "run.py", "--seed", "0")

    # Holdout / oracle / protected mounts MUST be rejected structurally
    for bad_src in (
        str(tmp_path / "holdout.sqlite"),
        str(tmp_path / "holdout-seal.json"),
        str(tmp_path / "oracle-private.json"),
        str(tmp_path / "test.json"),
        str(tmp_path / "research.sqlite"),
    ):
        with pytest.raises(SecurityError):
            MountSpec(bad_src, "/workspace/data", readonly=True)

    with pytest.raises(SecurityError):
        MountSpec(str(data_dir), "/workspace/holdout", readonly=True)

    # Writable code_mount or forbidden env key MUST be rejected
    with pytest.raises(SecurityError):
        ContainerSpec(
            image="python:3.11-slim",
            command=("python", "run.py"),
            code_mount=MountSpec(str(code_dir), "/workspace/code", readonly=False),
            output_mount=MountSpec(str(out_dir), "/workspace/outputs", readonly=False),
        )
    with pytest.raises(SecurityError):
        ContainerSpec(
            image="python:3.11-slim",
            command=("python", "run.py"),
            code_mount=MountSpec(str(code_dir), "/workspace/code", readonly=True),
            output_mount=MountSpec(str(out_dir), "/workspace/outputs", readonly=False),
            env={"POPPER_API_KEY": "sk-secret"},
        )


def test_container_worker_honest_execution_tier_and_explicit_fallback(tmp_path: Path):
    code_dir = tmp_path / "repo"
    out_dir = tmp_path / "outputs"
    code_dir.mkdir()
    out_dir.mkdir()

    spec = ContainerSpec(
        image="python:3.11-slim",
        command=(sys.executable, "-c", "print('hello-container-or-fallback')"),
        code_mount=MountSpec(str(code_dir), "/workspace/code", readonly=True),
        output_mount=MountSpec(str(out_dir), "/workspace/outputs", readonly=False),
    )

    no_daemon_probe = lambda: {
        "available": False,
        "runtime": None,
        "binary": None,
        "execution_tier": None,
        "reason": "no_container_binary_found",
    }

    # 1. Without allow_local_fallback: MUST refuse rather than faking oci_container_strict
    strict_worker = ContainerWorker(
        tmp_path / "jobs_strict",
        allow_local_fallback=False,
        probe_fn=no_daemon_probe,
    )
    try:
        with pytest.raises(ProtocolError, match="refusing to fake oci_container_strict"):
            strict_worker.submit(spec)
    finally:
        strict_worker.close()

    # 2. With allow_local_fallback=True: executes honestly labeled as local_subprocess_fallback
    fb_worker = ContainerWorker(
        tmp_path / "jobs_fb",
        allow_local_fallback=True,
        probe_fn=no_daemon_probe,
    )
    try:
        handle = fb_worker.submit(spec)
        assert handle.execution_tier == EXECUTION_TIER_LOCAL_FALLBACK
        res = fb_worker.wait(handle.job_id, timeout_s=15.0)
        assert res.status.state == "succeeded"
        assert res.receipt.execution_tier == EXECUTION_TIER_LOCAL_FALLBACK
        assert "hello-container-or-fallback" in res.stdout_tail
    finally:
        fb_worker.close()

    # 3. Live probe returns a well-formed dict with honest execution_tier
    live_probe = probe_container_runtime()
    assert isinstance(live_probe["available"], bool)
    if live_probe["available"]:
        assert live_probe["execution_tier"] == EXECUTION_TIER_OCI_STRICT
    else:
        assert live_probe["execution_tier"] is None


def test_slurm_job_compiler_generates_deterministic_sbatch(tmp_path: Path):
    code_dir = tmp_path / "repo"
    out_dir = tmp_path / "outputs"
    code_dir.mkdir()
    out_dir.mkdir()

    cspec = ContainerSpec(
        image="pytorch/pytorch:2.3.0-cuda12.1-cudnn8-runtime",
        command=("python", "train.py", "--epochs", "10"),
        code_mount=MountSpec(str(code_dir), "/workspace/code", readonly=True),
        output_mount=MountSpec(str(out_dir), "/workspace/outputs", readonly=False),
        gpus="1",
    )
    sspec = SlurmSpec(
        job_name="popper-m9-eval",
        partition="a100",
        nodes=1,
        ntasks=1,
        cpus_per_task=8,
        mem_mb=32768,
        gpus=1,
        time_limit="02:00:00",
        workdir=str(out_dir),
        container_spec=cspec,
    )
    sbatch = SlurmJobCompiler.compile_sbatch(sspec)
    assert sbatch.startswith("#!/bin/bash\nset -euo pipefail\n")
    assert "#SBATCH --job-name=popper-m9-eval" in sbatch
    assert "#SBATCH --partition=a100" in sbatch
    assert "#SBATCH --cpus-per-task=8" in sbatch
    assert "#SBATCH --mem=32768M" in sbatch
    assert "#SBATCH --gres=gpu:1" in sbatch
    assert "--network=none" in sbatch
    assert "--read-only" in sbatch

    # Reject shell injection in job_name and holdout workdir
    with pytest.raises(SecurityError):
        SlurmSpec(job_name="bad\nrm -rf /", command=("echo", "hi"), workdir=str(out_dir))
    with pytest.raises(SecurityError):
        SlurmSpec(job_name="ok-job", command=("echo", "hi"), workdir=str(tmp_path / "holdout"))
