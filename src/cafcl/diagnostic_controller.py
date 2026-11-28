"""Durable controller logic for dispatching and reconciling remote attempts.

Capacity measurement/admission is supplied by the caller. The controller's
job/GPU claims remain authoritative and every remote ambiguity fails closed.
"""
from __future__ import annotations

from pathlib import Path
import time

from .diagnostic_coordinator import atomic_json, digest, verify_artifact_manifest
from .diagnostic_remote import SSHRemoteWorker


class CampaignController:
    def __init__(self, state, hosts, input_root, result_root):
        self.state = state
        self.hosts = dict(hosts)
        self.input_root = Path(input_root)
        self.result_root = Path(result_root)
        self.campaign_key = digest(self.state.identity)[:16]
        self.input_root.mkdir(parents=True, exist_ok=True)
        self.result_root.mkdir(parents=True, exist_ok=True)
        self._workers = {}
        for name, host in self.hosts.items():
            self._workers[name] = host.get("worker") or SSHRemoteWorker(host["ssh_target"])

    def _remote_attempt_root(self, host, attempt_id):
        return str(Path(host["remote_output_root"]) / "attempts" / self.campaign_key / attempt_id)

    def _local_result_dir(self, job_id, attempt_no):
        spec = self.state.jobs[job_id]
        return self.result_root / spec["family"] / job_id / f"attempt_{attempt_no:04d}"

    def launch(self, job_id, host_name, gpu):
        """Claim before SSH; any ambiguous launch is retained as unknown."""
        host = self.hosts[host_name]
        gpu_index, gpu_uuid = int(gpu["index"]), str(gpu["uuid"])
        attempt = self.state.claim(job_id, host_name, gpu_uuid, gpu_index,
                                   self._remote_attempt_root(host, "pending"))
        remote_root = self._remote_attempt_root(host, attempt["attempt_id"])
        self.state.set_remote_dir(attempt["attempt_id"], remote_root)
        attempt = self.state.attempt(attempt["attempt_id"])
        try:
            job_file = self.input_root / f"{job_id}.json"
            atomic_json(job_file, self.state.jobs[job_id])
            config = {
                "attempt_id": attempt["attempt_id"],
                "job_id": job_id,
                "repo_path": host["repo_path"],
                "python_path": host["python_path"],
                "data_root": host["data_root"],
                "attempt_root": remote_root,
                "git_commit": self.state.identity["git_commit"],
                "gpu_index": gpu_index,
                "gpu_uuid": gpu_uuid,
            }
            pid, remote_root = self._workers[host_name].launch(
                config, job_file, self.input_root)
            # Persist actual remote path and PID immediately after launch.
            self.state.transition(attempt["attempt_id"], "running", worker_pid=pid,
                                  remote_dir=remote_root)
            return self.state.attempt(attempt["attempt_id"])
        except BaseException as exc:
            current = self.state.attempt(attempt["attempt_id"])
            if current["state"] == "claimed":
                self.state.transition(attempt["attempt_id"], "unknown", error=repr(exc))
            raise

    def reconcile(self, attempt_id):
        attempt = self.state.attempt(attempt_id)
        if attempt is None:
            raise KeyError(attempt_id)
        host = self.hosts[attempt["host"]]
        worker = self._workers[attempt["host"]]
        try:
            status = worker.read_status(attempt["remote_dir"])
        except (OSError, RuntimeError, ValueError) as exc:
            if attempt["state"] not in ("unknown", "collecting"):
                self.state.transition(attempt_id, "unknown", error=f"status unreachable: {exc!r}")
            return self.state.attempt(attempt_id)
        if status is None:
            # The worker may be starting or unreachable at the application layer.
            # Keep its GPU/job claim live until the remote process is reconciled.
            try:
                pids = worker.find_worker(attempt_id)
            except (OSError, RuntimeError, ValueError) as exc:
                if attempt["state"] != "unknown":
                    self.state.transition(attempt_id, "unknown", error=f"worker/status unavailable: {exc!r}")
                return self.state.attempt(attempt_id)
            if pids:
                pid = pids[0]
                if attempt["state"] in ("claimed", "unknown"):
                    self.state.transition(attempt_id, "running", worker_pid=pid)
                return self.state.attempt(attempt_id)
            if time.time() - attempt["started_at"] >= float(host.get("startup_grace_seconds", 60)):
                self.state.transition(attempt_id, "failed", error="no terminal receipt and no matching remote worker process")
            elif attempt["state"] == "claimed":
                self.state.transition(attempt_id, "unknown", error="worker status receipt not yet present")
            return self.state.attempt(attempt_id)
        if status.get("attempt_id") != attempt_id or status.get("job_id") != attempt["job_id"]:
            if attempt["state"] != "unknown":
                self.state.transition(attempt_id, "unknown", error="remote receipt identity mismatch")
            return self.state.attempt(attempt_id)
        if status["state"] == "failed":
            self.state.transition(attempt_id, "failed", worker_pid=status.get("pid"),
                                  exit_code=status.get("exit_code"), error=status.get("error"))
            return self.state.attempt(attempt_id)
        if status["state"] != "starting" and status.get("git_commit") != self.state.identity["git_commit"]:
            if status["state"] in ("completed", "failed"):
                self.state.transition(attempt_id, "failed", error="remote source revision mismatch")
            else:
                if attempt["state"] != "unknown":
                    self.state.transition(attempt_id, "unknown", error="remote source revision mismatch while worker may be live")
            return self.state.attempt(attempt_id)
        if status["state"] in ("starting", "running"):
            if attempt["state"] in ("claimed", "unknown"):
                self.state.transition(attempt_id, "running", worker_pid=status.get("pid"),
                                      heartbeat_at=status.get("heartbeat_at"))
            return self.state.attempt(attempt_id)
        if status["state"] == "unknown":
            if attempt["state"] != "unknown":
                self.state.transition(attempt_id, "unknown", error=status.get("error"))
            return self.state.attempt(attempt_id)
        if status["state"] != "completed":
            self.state.transition(attempt_id, "unknown", error=f"unrecognized remote state {status['state']!r}")
            return self.state.attempt(attempt_id)
        manifest = status.get("artifact_manifest")
        if not manifest:
            self.state.transition(attempt_id, "failed", error="completed receipt has no artifact manifest")
            return self.state.attempt(attempt_id)
        if attempt["state"] != "collecting":
            self.state.transition(attempt_id, "collecting", worker_pid=status.get("pid"),
                                  heartbeat_at=status.get("heartbeat_at"), artifact_manifest=manifest,
                                  exit_code=0)
        dest = self._local_result_dir(attempt["job_id"], attempt["attempt_no"])
        try:
            if not dest.exists():
                worker.collect(status, dest, manifest)
            verify_artifact_manifest(dest, manifest)
            from .diagnostic_campaign import validate_artifacts
            receipt = validate_artifacts(self.state.jobs[attempt["job_id"]], dest)
            self.state.transition(attempt_id, "completed", local_result_dir=str(dest),
                                  artifact_manifest=manifest, exit_code=0,
                                  error=None)
            return self.state.attempt(attempt_id)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            # Collection/validation is retryable without rerunning the worker.
            # A failed transfer staging directory is left intact for diagnosis;
            # the transport chooses a fresh staging name on its next attempt.
            self.state.note(attempt_id, "artifact collection or validation failed", {"error": repr(exc)})
            return self.state.attempt(attempt_id)

    def reconcile_all(self):
        return [self.reconcile(item["attempt_id"]) for item in self.state.live_attempts()]

    def snapshot(self, path):
        self.state.snapshot(path)
