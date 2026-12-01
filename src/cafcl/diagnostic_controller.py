"""Durable controller logic for dispatching and reconciling remote attempts.

Capacity measurement/admission is supplied by the caller. The controller's
job/GPU claims remain authoritative and every remote ambiguity fails closed.
"""
from __future__ import annotations

from pathlib import Path
import socket
import time

from .diagnostic_coordinator import atomic_json, digest, verify_artifact_manifest
from .diagnostic_remote import SSHRemoteWorker
from .release_gate import configured_gpu_devices


class CampaignController:
    def __init__(self, state, hosts, input_root, result_root):
        self.state = state
        self.hosts = dict(hosts)
        self.gpu_allowlist = configured_gpu_devices(self.hosts)
        self.input_root = Path(input_root)
        self.result_root = Path(result_root)
        self.campaign_key = digest(self.state.identity)[:16]
        self.input_root.mkdir(parents=True, exist_ok=True)
        self.result_root.mkdir(parents=True, exist_ok=True)
        self._workers = {}
        for name, host in self.hosts.items():
            if host.get("worker"):
                self._workers[name] = host["worker"]
            elif host.get("auth_method") == "password_inventory_proxy":
                from .diagnostic_remote import ParamikoProxyRemoteWorker
                self._workers[name] = ParamikoProxyRemoteWorker(
                    host["ssh_target"],
                    credential_inventory_path=host["credential_inventory_path"],
                    inventory_label=host["inventory_label"],
                    gateway_host=host["gateway_host"],
                    gateway_user=host["gateway_user"],
                    gateway_key_path=host["gateway_key_path"],
                    gateway_port=host.get("gateway_port", 22),
                )
            else:
                self._workers[name] = SSHRemoteWorker(
                    host["ssh_target"],
                    ssh_options=host.get("ssh_options", ()),
                    scp_options=host.get("scp_options", ()),
                )

    def _remote_attempt_root(self, host, attempt_id):
        return str(Path(host["remote_output_root"]) / "attempts" / self.campaign_key / attempt_id)

    def _local_result_dir(self, job_id, attempt_no):
        spec = self.state.jobs[job_id]
        return self.result_root / spec["family"] / job_id / f"attempt_{attempt_no:04d}"

    def launch(self, job_id, host_name, gpu):
        """Claim before SSH; any ambiguous launch is retained as unknown."""
        host = self.hosts[host_name]
        gpu_index, gpu_uuid = int(gpu["index"]), str(gpu["uuid"])
        if not any(item["index"] == gpu_index and item["uuid"] == gpu_uuid
                   for item in self.gpu_allowlist[host_name]):
            raise RuntimeError(f"GPU {gpu_index}/{gpu_uuid} is not authorized on {host_name}")
        job = self.state.jobs[job_id]
        peak_profile = host.get("resource_profiles", {}).get(job.get("binding"))
        if peak_profile is None:
            raise RuntimeError(f"No measured VRAM profile for job binding {job.get('binding')!r} on {host_name}")
        from .resource_admission import validate_peak_profile
        expected_peak = validate_peak_profile(peak_profile)
        worker = self._workers[host_name]
        for running in self.state.live_attempts():
            if running["host"] == host_name and running.get("worker_pid") is not None:
                pids = worker.process_tree_pids(running["worker_pid"])
                self.state.set_worker_process_ids(running["attempt_id"], pids)
        snapshot = worker.gpu_snapshot(gpu_index)
        local_names={socket.gethostname().casefold().rstrip("."),socket.getfqdn().casefold().rstrip(".")}
        if snapshot.get("hostname", "").casefold().rstrip(".") in local_names:
            raise RuntimeError("Refusing to launch a campaign worker on the coordinating laptop")
        if snapshot.get("gpu_uuid") != gpu_uuid:
            raise RuntimeError(f"Physical GPU changed at {host_name}:{gpu_index}: "
                               f"{snapshot.get('gpu_uuid')} != {gpu_uuid}")
        if snapshot.get("name") != peak_profile["hardware_model"]:
            raise RuntimeError(f"Measured VRAM profile hardware mismatch: "
                               f"{peak_profile['hardware_model']} != {snapshot.get('name')}")
        snapshot["host"] = host_name
        active_host_attempts = [item for item in self.state.live_attempts()
                                 if item["host"] == host_name]
        host_snapshot = worker.host_resource_snapshot(
            host_name, host["remote_output_root"], active_host_attempts)
        resource_profile = {
            "peak_profile": peak_profile,
            "expected_peak_mib": expected_peak,
            "safety_margin_mib": float(peak_profile.get("safety_margin_mib", 0)),
            "snapshot": snapshot,
            "host_snapshot": host_snapshot,
        }
        attempt = self.state.claim(job_id, host_name, gpu_uuid, gpu_index,
                                   self._remote_attempt_root(host, "pending"), resource_profile)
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
                "download": bool(host.get("download", False)),
                "attempt_root": remote_root,
                "git_commit": self.state.identity["git_commit"],
                "coordinator_hostname": socket.gethostname(),
                "gpu_index": gpu_index,
                "gpu_uuid": gpu_uuid,
            }
            pid, remote_root = worker.launch(
                config, job_file, self.input_root)
            # Persist actual remote path and PID immediately after launch.
            self.state.transition(attempt["attempt_id"], "running", worker_pid=pid,
                                  remote_dir=remote_root)
            self.state.set_worker_process_ids(attempt["attempt_id"], [pid])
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
        if isinstance(status.get("progress"), dict):
            self.state.set_worker_progress(attempt_id, status["progress"])
            attempt = self.state.attempt(attempt_id)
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

    def dispatch_ready(self, *, job_ids=None, max_attempts=None):
        """Fill currently measured host/GPU capacity, retrying failed jobs first.

        Every actual placement is still freshly measured and transactionally
        admitted by ``launch``. An ambiguous claimed attempt is never retried
        onto another device in this pass.
        """
        if max_attempts is not None and int(max_attempts) < 1:
            raise ValueError("max_attempts must be positive")
        inventory = {}
        inventory_errors = {}
        for host_name, worker in self._workers.items():
            try:
                inventory[host_name] = worker.gpu_inventory()
            except (OSError, RuntimeError, ValueError) as exc:
                inventory_errors[host_name] = repr(exc)

        ready = self.state.ready_jobs()
        attempts = self.state.attempts()
        if job_ids is not None:
            allowed = set(job_ids)
            ready = [job_id for job_id in ready if job_id in allowed]
        prior_attempts = {job_id: sum(row["job_id"] == job_id for row in attempts)
                          for job_id in ready}

        def scheduling_key(job_id):
            job = self.state.jobs[job_id]
            peaks = []
            for host in self.hosts.values():
                profile = host.get("resource_profiles", {}).get(job.get("binding"))
                if profile:
                    try:
                        from .resource_admission import validate_peak_profile
                        peaks.append(validate_peak_profile(profile))
                    except ValueError:
                        pass
            return (0 if prior_attempts[job_id] else 1, -max(peaks, default=0), job_id)

        ready.sort(key=scheduling_key)
        launched, blocked = [], {}
        for job_id in ready:
            job = self.state.jobs[job_id]
            if max_attempts is not None and prior_attempts[job_id] >= int(max_attempts):
                blocked[job_id] = f"retry limit reached ({max_attempts} attempts)"
                continue
            candidates = []
            for host_name, devices in inventory.items():
                host = self.hosts[host_name]
                profile = host.get("resource_profiles", {}).get(job.get("binding"))
                if profile is None:
                    continue
                allowed = {(item["index"], item["uuid"], item["model"])
                           for item in self.gpu_allowlist[host_name]}
                for device in devices:
                    identity = (device.get("index"), device.get("gpu_uuid"), device.get("name"))
                    if (identity in allowed
                            and device.get("name") == profile.get("hardware_model")):
                        candidates.append((host_name, device))
            candidates.sort(key=lambda item: (-item[1].get("total_mib", 0),
                                               item[0], item[1].get("index", -1)))
            if not candidates:
                blocked[job_id] = "no reachable GPU with a measured profile for this binding"
                continue
            last_error = None
            attempted_count = prior_attempts[job_id]
            for host_name, device in candidates:
                try:
                    result = self.launch(job_id, host_name,
                                         {**device, "uuid": device["gpu_uuid"]})
                    launched.append(result)
                    last_error = None
                    break
                except (OSError, RuntimeError, ValueError) as exc:
                    last_error = repr(exc)
                    new_attempts = [a for a in self.state.attempts(job_id)
                                    if a["attempt_no"] > attempted_count]
                    if new_attempts:
                        # A claim/launch may be live even if SSH returned an
                        # error. Keep it reserved and do not duplicate it.
                        blocked[job_id] = f"attempt retained for reconciliation: {last_error}"
                        break
            else:
                blocked[job_id] = last_error or "no admissible host/GPU placement"
        return {"inventory_errors": inventory_errors, "launched": launched, "blocked": blocked}

    def snapshot(self, path):
        self.state.snapshot(path)
