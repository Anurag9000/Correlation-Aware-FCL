import json
import shutil
import time

import pytest

from cafcl.diagnostic_controller import CampaignController
from cafcl.diagnostic_coordinator import CoordinatorState, artifact_manifest


class FakeWorker:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.status = {}
        self.pids = []

    def gpu_snapshot(self, index):
        return {"index": index, "gpu_uuid": f"GPU-{index}", "name": "Test GPU",
                "total_mib": 10000, "used_mib": 1000, "free_mib": 9000,
                "process_memory_mib": {}, "captured_at": time.time(),
                "hostname": "test-host"}

    def gpu_inventory(self):
        return [self.gpu_snapshot(0)]

    def process_tree_pids(self, root_pid):
        return [root_pid]

    def host_resource_snapshot(self, host_name, disk_path, active_attempts=()):
        return {"host": host_name, "ram_total_mib": 64000, "ram_available_mib": 60000,
                "process_pss_mib": {}, "disk_total_bytes": 100 * 1024 ** 3,
                "disk_used_bytes": 10 * 1024 ** 3, "disk_available_bytes": 90 * 1024 ** 3,
                "attempt_dir_bytes": {item["attempt_id"]: 0 for item in active_attempts},
                "captured_at": time.time()}

    def launch(self, config, job_spec, local_config_dir):
        self.status[config["attempt_id"]] = None
        self.attempt_root = config["attempt_root"]
        return 8123, config["attempt_root"]

    def read_status(self, attempt_root):
        return self.status[next(iter(self.status))]

    def find_worker(self, attempt_id):
        return list(self.pids)

    def collect(self, status, destination, expected_manifest):
        source = self.tmp_path / "remote-result"
        destination.mkdir(parents=True)
        for child in source.iterdir():
            if child.is_file():
                shutil.copy2(child, destination / child.name)
        return destination


def setup_controller(tmp_path):
    jobs = [{"job_id": "A", "family": "FL", "binding": "stationary_reference",
             "rounds_per_stage": 1, "clients": 1}]
    identity = {"git_commit": "a" * 40, "ledger_sha256": "b" * 64}
    state = CoordinatorState(tmp_path / "state.sqlite3", identity, jobs)
    remote = FakeWorker(tmp_path)
    profile = {
        "profile_id": "test-profile-v1", "expected_peak_mib": 6000,
        "measured_peak_mib": 6000, "measured_job_id": "SMOKE-A",
        "source_commit": "a" * 40, "hardware_model": "Test GPU",
        "source_artifact_sha256": "b" * 64,
        "measurement_type": "per_process_nvidia_smi_peak",
        "sampling_interval_seconds": 1, "safety_margin_mib": 500,
        "expected_host_ram_mib": 2048, "measured_host_ram_mib": 1024,
        "safety_margin_host_ram_mib": 1024,
        "expected_output_disk_bytes": 1024 ** 3,
        "measured_output_disk_bytes": 512 * 1024 ** 2,
        "safety_margin_output_disk_bytes": 512 * 1024 ** 2,
    }
    controller = CampaignController(
        state,
        {"mtech": {"repo_path": "/repo", "python_path": "/venv/bin/python",
                   "data_root": "/data", "remote_output_root": "/results", "worker": remote,
                   "gpu_devices": [{"index": 0, "uuid": "GPU-0", "model": "Test GPU"}],
                   "resource_profiles": {"stationary_reference": profile}}},
        tmp_path / "inputs", tmp_path / "verified",
    )
    return controller, remote, state


def test_host_ssh_and_scp_options_reach_remote_worker(tmp_path, monkeypatch):
    captured = {}

    class CapturingWorker:
        def __init__(self, target, *, ssh_options=(), scp_options=()):
            captured.update(target=target, ssh_options=list(ssh_options),
                            scp_options=list(scp_options))

    monkeypatch.setattr("cafcl.diagnostic_controller.SSHRemoteWorker", CapturingWorker)
    jobs = [{"job_id": "A", "family": "FL", "binding": "stationary_reference"}]
    state = CoordinatorState(tmp_path / "state.sqlite3", {"git_commit": "a" * 40}, jobs)
    CampaignController(state, {"h100": {
        "ssh_target": "rl-group4@192.168.3.215",
        "ssh_options": ["-J", "b550"],
        "scp_options": ["-J", "b550"],
        "gpu_devices": [{"index": 0, "uuid": "GPU-H100-0", "model": "NVIDIA H100 NVL"}],
        "repo_path": "/repo", "python_path": "/venv/bin/python",
        "data_root": "/data", "remote_output_root": "/results",
    }}, tmp_path / "inputs", tmp_path / "verified")

    assert captured == {"target": "rl-group4@192.168.3.215",
                        "ssh_options": ["-J", "b550"],
                        "scp_options": ["-J", "b550"]}


def test_password_inventory_route_uses_paramiko_proxy_worker(tmp_path, monkeypatch):
    captured = {}

    class CapturingWorker:
        def __init__(self, target, **kwargs):
            captured.update(target=target, **kwargs)

    monkeypatch.setattr("cafcl.diagnostic_remote.ParamikoProxyRemoteWorker", CapturingWorker)
    jobs = [{"job_id": "A", "family": "FL", "binding": "stationary_reference"}]
    state = CoordinatorState(tmp_path / "state.sqlite3", {"git_commit": "a" * 40}, jobs)
    CampaignController(state, {"h100": {
        "ssh_target": "rl-group4@192.168.3.215",
        "auth_method": "password_inventory_proxy",
        "credential_inventory_path": "/private/machines.md",
        "inventory_label": "H100 server (gpu2)",
        "gateway_host": "100.93.38.91", "gateway_user": "anurag",
        "gateway_key_path": "/private/id_ed25519", "gateway_port": 22,
        "gpu_devices": [{"index": 0, "uuid": "GPU-H100-0", "model": "NVIDIA H100 NVL"}],
        "repo_path": "/repo", "python_path": "/venv/bin/python",
        "data_root": "/data", "remote_output_root": "/results",
    }}, tmp_path / "inputs", tmp_path / "verified")

    assert captured == {
        "target": "rl-group4@192.168.3.215",
        "credential_inventory_path": "/private/machines.md",
        "inventory_label": "H100 server (gpu2)",
        "gateway_host": "100.93.38.91", "gateway_user": "anurag",
        "gateway_key_path": "/private/id_ed25519", "gateway_port": 22,
    }


def test_controller_collects_and_verifies_remote_terminal_receipt(tmp_path, monkeypatch):
    controller, remote, state = setup_controller(tmp_path)
    attempt = controller.launch("A", "mtech", {"index": 0, "uuid": "GPU-0"})
    assert attempt["state"] == "running"
    source = tmp_path / "remote-result"
    source.mkdir()
    (source / "result_summary.json").write_text("valid")
    manifest = artifact_manifest(source)
    remote.status[attempt["attempt_id"]] = {
        "attempt_id": attempt["attempt_id"], "job_id": "A", "git_commit": "a" * 40,
        "state": "completed", "pid": 8123, "result_dir": "/remote/result",
        "artifact_manifest": manifest,
    }
    monkeypatch.setattr("cafcl.diagnostic_campaign.validate_artifacts",
                        lambda job, path: {"job_id": job["job_id"], "ok": True})
    result = controller.reconcile(attempt["attempt_id"])
    assert result["state"] == "completed"
    assert result["local_result_dir"].endswith("FL/A/attempt_0001")
    assert state.events("A")[-1]["to_state"] == "completed"


def test_dispatch_fills_only_measured_gpu_capacity(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    state = CoordinatorState(tmp_path / "dispatch.sqlite3", state.identity,
                             [{"job_id": "A", "family": "FL", "binding": "stationary_reference",
                               "rounds_per_stage": 1, "clients": 1},
                              {"job_id": "B", "family": "FL", "binding": "stationary_reference",
                               "rounds_per_stage": 1, "clients": 1}])
    controller.state = state
    result = controller.dispatch_ready()
    assert [item["job_id"] for item in result["launched"]] == ["A"]
    assert "projected peak exceeds GPU capacity" in result["blocked"]["B"]
    assert [item["job_id"] for item in state.live_attempts()] == ["A"]
    state.transition(state.live_attempts()[0]["attempt_id"], "failed", error="smoke failure")
    retried = controller.dispatch_ready(job_ids={"A"}, max_attempts=1)
    assert retried["launched"] == []
    assert retried["blocked"] == {"A": "retry limit reached (1 attempts)"}
    assert state.job_rows()[0]["state"] == "ready"


def test_dispatch_ignores_gpus_outside_explicit_allowlist(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    larger_unlisted = remote.gpu_snapshot(1)
    larger_unlisted.update(total_mib=20000, free_mib=19000)
    remote.gpu_inventory = lambda: [remote.gpu_snapshot(0), larger_unlisted]
    result = controller.dispatch_ready()
    assert len(result["launched"]) == 1
    assert result["launched"][0]["gpu_index"] == 0
    assert state.live_attempts()[0]["gpu_uuid"] == "GPU-0"


def test_launch_rejects_unlisted_gpu_before_claiming_job(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    with pytest.raises(RuntimeError, match="not authorized"):
        controller.launch("A", "mtech", {"index": 1, "uuid": "GPU-1"})
    assert state.live_attempts() == []
    assert remote.status == {}


def test_unreachable_worker_keeps_job_and_physical_gpu_claimed(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    attempt = controller.launch("A", "mtech", {"index": 0, "uuid": "GPU-0"})

    def unreachable(_):
        raise RuntimeError("SSH unavailable")

    remote.read_status = unreachable
    result = controller.reconcile(attempt["attempt_id"])
    assert result["state"] == "unknown"
    assert "A" not in state.ready_jobs()
    with pytest.raises(RuntimeError, match="unknown"):
        state.claim("A", "v100", "GPU-1", 0, "/another/attempt", {
            "peak_profile": {"profile_id": "p", "expected_peak_mib": 1,
                             "measured_peak_mib": 1, "measured_job_id": "m",
                             "source_commit": "a" * 40, "hardware_model": "Test",
                             "source_artifact_sha256": "b" * 64,
                             "measurement_type": "per_process_nvidia_smi_peak",
                             "sampling_interval_seconds": 1,
                             "expected_host_ram_mib": 2, "measured_host_ram_mib": 1,
                             "safety_margin_host_ram_mib": 0,
                             "expected_output_disk_bytes": 2, "measured_output_disk_bytes": 1,
                             "safety_margin_output_disk_bytes": 0},
            "snapshot": {"host": "v100", "gpu_uuid": "GPU-1", "index": 0,
                         "total_mib": 10000, "used_mib": 1000, "free_mib": 9000,
                         "process_memory_mib": {}, "captured_at": time.time()},
            "host_snapshot": {"host": "v100", "ram_total_mib": 100,
                              "ram_available_mib": 90, "process_pss_mib": {},
                              "disk_total_bytes": 100, "disk_used_bytes": 10,
                              "disk_available_bytes": 90, "attempt_dir_bytes": {},
                              "captured_at": time.time()},
        })


def test_worker_receipt_from_other_job_is_not_accepted(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    attempt = controller.launch("A", "mtech", {"index": 0, "uuid": "GPU-0"})
    remote.status[attempt["attempt_id"]] = {
        "attempt_id": attempt["attempt_id"], "job_id": "B", "git_commit": "a" * 40,
        "state": "completed", "artifact_manifest": {"x": {"sha256": "0" * 64, "size_bytes": 1}},
        "result_dir": "/remote/result",
    }
    result = controller.reconcile(attempt["attempt_id"])
    assert result["state"] == "unknown"
    assert result["error"] == "remote receipt identity mismatch"


def test_restart_reconciles_live_process_without_status_and_releases_only_after_absence(tmp_path):
    controller, remote, state = setup_controller(tmp_path)
    attempt = controller.launch("A", "mtech", {"index": 0, "uuid": "GPU-0"})
    remote.read_status = lambda _: None
    remote.pids = [8123]
    restarted_state = CoordinatorState(tmp_path / "state.sqlite3", state.identity,
                                       list(state.jobs.values()))
    restarted_controller = CampaignController(
        restarted_state,
        {"mtech": {"repo_path": "/repo", "python_path": "/venv/bin/python",
                   "data_root": "/data", "remote_output_root": "/results", "worker": remote,
                   "gpu_devices": [{"index": 0, "uuid": "GPU-0", "model": "Test GPU"}]}},
        tmp_path / "inputs", tmp_path / "verified",
    )
    result = restarted_controller.reconcile(attempt["attempt_id"])
    assert result["state"] == "running"
    assert result["worker_pid"] == 8123
    remote.pids = []
    # A second host observation after the startup window proves the missing
    # receipt was not left behind by a still-live worker.
    with state._connect() as db:
        db.execute("UPDATE attempts SET started_at=0 WHERE attempt_id=?", (attempt["attempt_id"],))
    result = restarted_controller.reconcile(attempt["attempt_id"])
    assert result["state"] == "failed"
    assert "no matching remote worker process" in result["error"]
