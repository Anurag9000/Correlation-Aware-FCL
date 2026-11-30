"""Persistent per-attempt worker used by the cross-host campaign controller.

The worker owns one attempt directory and writes atomic heartbeats and a
terminal receipt. It never decides whether an unknown attempt may be retried;
that decision belongs to the durable controller ledger.
"""
from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from .diagnostic_coordinator import artifact_manifest, atomic_json


@contextmanager
def exclusive_worker_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir()
    except FileExistsError as exc:
        raise RuntimeError(f"Attempt worker lock already exists: {path}") from exc
    try:
        yield
    finally:
        try:
            path.rmdir()
        except FileNotFoundError:
            pass


def _source_commit(repo):
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()


def _source_clean(repo):
    output = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo, text=True
    )
    return not bool(output.strip())


def _verify_gpu(index, expected_uuid):
    output = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits"],
        text=True,
    )
    devices = {}
    for line in output.splitlines():
        actual_index, uuid = (part.strip() for part in line.split(",", 1))
        devices[int(actual_index)] = uuid
    if devices.get(int(index)) != expected_uuid:
        raise RuntimeError(
            f"Physical GPU identity changed: index {index} maps to {devices.get(int(index))!r}, "
            f"expected {expected_uuid!r}"
        )


def _progress_snapshot(result_dir):
    result_dir = Path(result_dir)
    metrics = result_dir / "metrics.csv"
    try:
        with metrics.open(newline="") as handle:
            metric_rows = max(0, sum(1 for _ in csv.reader(handle)) - 1)
    except OSError:
        metric_rows = 0
    diagnostics = result_dir / "per_round_metrics"
    try:
        diagnostic_rows = len(list(diagnostics.glob("sync_*.json"))) if diagnostics.is_dir() else 0
    except OSError:
        diagnostic_rows = 0
    checkpoints = result_dir / "checkpoints"
    try:
        checkpoint_bytes = (sum(path.stat().st_size for path in checkpoints.iterdir() if path.is_file())
                            if checkpoints.is_dir() else 0)
    except OSError:
        checkpoint_bytes = 0
    return {"metric_rows": metric_rows, "diagnostic_rows": diagnostic_rows,
            "checkpoint_bytes": checkpoint_bytes}


def run_worker(config, runner=None):
    """Run one campaign job. ``runner`` is injectable for non-GPU tests."""
    config = dict(config)
    repo = Path(config["repo_path"]).resolve()
    attempt_root = Path(config["attempt_root"]).resolve()
    attempt_root.mkdir(parents=True, exist_ok=True)
    status_path = attempt_root / "worker_status.json"
    heartbeat_seconds = max(1.0, float(config.get("heartbeat_seconds", 15)))
    stop_heartbeat = threading.Event()
    lock = attempt_root / ".worker_active"

    with exclusive_worker_lock(lock):
        if status_path.exists():
            raise RuntimeError(f"Attempt already has a worker status receipt: {status_path}")
        status = {
            "schema_version": 1,
            "attempt_id": config["attempt_id"],
            "job_id": config["job_id"],
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "git_commit": None,
            "gpu_index": int(config["gpu_index"]),
            "gpu_uuid": config["gpu_uuid"],
            "state": "starting",
            "started_at": time.time(),
            "heartbeat_at": time.time(),
        }
        job = None
        atomic_json(status_path, status)
        pulse = None
        try:
            job = json.loads(Path(config["job_spec"]).read_text())
            if job.get("job_id") != config["job_id"]:
                raise ValueError("Worker job ID does not match pinned job specification")
            actual_commit = _source_commit(repo)
            if actual_commit != config["git_commit"]:
                raise RuntimeError(f"Worker source commit mismatch: {actual_commit}")
            if not _source_clean(repo):
                raise RuntimeError("Worker tracked source tree is dirty")
            coordinator_hostname = config.get("coordinator_hostname")
            if runner is None and not coordinator_hostname:
                raise RuntimeError("Production worker config must identify its remote coordinator")
            local_names = {socket.gethostname().casefold().rstrip("."),
                           socket.getfqdn().casefold().rstrip(".")}
            if runner is None and coordinator_hostname.casefold().rstrip(".") in local_names:
                raise RuntimeError("Refusing to execute a campaign worker on the coordinating laptop")
            _verify_gpu(config["gpu_index"], config["gpu_uuid"])
            result_dir = attempt_root / job["family"] / job["job_id"] / "attempt_0001"
            status["progress"] = _progress_snapshot(result_dir)
            status["progress_at"] = time.time()
            device = f"cuda:{int(config['gpu_index'])}"
            status.update(git_commit=actual_commit, device=device, state="running")
            atomic_json(status_path, status)

            def heartbeat():
                while not stop_heartbeat.wait(heartbeat_seconds):
                    status["heartbeat_at"] = time.time()
                    progress = _progress_snapshot(result_dir)
                    if progress != status.get("progress"):
                        status["progress"] = progress
                        status["progress_at"] = time.time()
                    atomic_json(status_path, status)

            pulse = threading.Thread(target=heartbeat, name="worker-heartbeat", daemon=True)
            pulse.start()
            if runner is None:
                from .diagnostic_campaign import run_one, validate_artifacts

                args = argparse.Namespace(data_root=config["data_root"], command="run",
                                          download=bool(config.get("download", False)))
                from .diagnostic_campaign import preflight
                preflight([job], args)
                run_one(job, args, attempt_root, device, config["git_commit"])
                validation = validate_artifacts(job, result_dir)
            else:
                result_dir = Path(runner(job, config, device)).resolve()
                validation = {"test_runner": True}
            status.update(
                state="completed",
                ended_at=time.time(),
                result_dir=str(result_dir),
                validation=validation,
                artifact_manifest=artifact_manifest(result_dir),
            )
            atomic_json(status_path, status)
            return status
        except BaseException as exc:
            status.update(state="failed", ended_at=time.time(), error=repr(exc))
            atomic_json(status_path, status)
            raise
        finally:
            stop_heartbeat.set()
            if pulse is not None:
                pulse.join(timeout=heartbeat_seconds + 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text())
    result = run_worker(config)
    print(json.dumps({"attempt_id": result["attempt_id"], "state": result["state"]}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
