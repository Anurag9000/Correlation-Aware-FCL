from subprocess import CompletedProcess
import json
from types import SimpleNamespace

import pytest

from cafcl.diagnostic_remote import SSHRemoteWorker


def test_remote_paths_and_targets_reject_shell_unsafe_values():
    with pytest.raises(ValueError, match="target"):
        SSHRemoteWorker("host;touch /tmp/nope")
    worker = SSHRemoteWorker("cafcl-host")
    with pytest.raises(ValueError, match="absolute and shell-safe"):
        worker._remote_path("/tmp/run;touch")
    with pytest.raises(ValueError, match="absolute and shell-safe"):
        worker._remote_path("/tmp/../outside")


def test_find_worker_matches_attempt_specific_worker_only(monkeypatch):
    worker = SSHRemoteWorker("cafcl-host")
    monkeypatch.setattr(worker, "_ssh", lambda command, **kwargs: CompletedProcess(
        ["ssh"], 0,
        "100 python -m cafcl.diagnostic_worker --config /runs/A.attempt_0001/worker_config.json\n"
        "101 python -m cafcl.diagnostic_worker --config /runs/B.attempt_0002/worker_config.json\n"
        "102 grep cafcl.diagnostic_worker A.attempt_0001\n", ""))
    assert worker.find_worker("A.attempt_0001") == [100]


def test_find_worker_rejects_unsafe_attempt_id():
    worker = SSHRemoteWorker("cafcl-host")
    with pytest.raises(ValueError, match="Unsafe attempt ID"):
        worker.find_worker("A;rm -rf")


def test_gpu_snapshot_uses_capacity_and_process_memory_without_utilization(monkeypatch):
    worker = SSHRemoteWorker("cafcl-host")
    commands = []

    def fake_ssh(command, **kwargs):
        commands.append(command)
        if "--query-gpu=" in command:
            output = "0, GPU-0, Test GPU, 10000, 3500, 6500\n"
        elif "--query-compute-apps=" in command:
            output = "GPU-0, 101, 2500\nGPU-0, 102, 1000\nGPU-1, 103, 500\n"
        else:
            output = "mtech.example\n"
        return CompletedProcess(["ssh"], 0, output, "")

    monkeypatch.setattr(worker, "_ssh", fake_ssh)
    result = worker.gpu_snapshot(0)
    assert result["total_mib"] == 10000
    assert result["used_mib"] == 3500
    assert result["process_memory_mib"] == {"101": 2500.0, "102": 1000.0}
    assert all("utilization" not in command for command in commands)


def test_host_resource_snapshot_parses_ram_disk_and_attempt_usage(monkeypatch):
    worker = SSHRemoteWorker("mtech-cafcl")
    payload = {"ram_total_mib": 64000, "ram_available_mib": 50000,
               "process_pss_mib": {"123": 256.5}, "disk_total_bytes": 1000,
               "disk_used_bytes": 400, "disk_available_bytes": 500,
               "attempt_dir_bytes": {"A.attempt_0001": 250}}
    commands = []

    def fake_ssh(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(stdout=json.dumps(payload))

    monkeypatch.setattr(worker, "_ssh", fake_ssh)
    result = worker.host_resource_snapshot(
        "mtech", "/results", [{"attempt_id": "A.attempt_0001",
                                 "remote_dir": "/results/attempts/A.attempt_0001",
                                 "worker_pid": 123, "worker_process_ids": [123, 124]}])
    assert result["host"] == "mtech"
    assert result["process_pss_mib"] == {"123": 256.5}
    assert result["attempt_dir_bytes"]["A.attempt_0001"] == 250
    assert "mkdir -p" in commands[0]
    assert "smaps_rollup" in commands[1]


def test_process_tree_reconciles_worker_descendants(monkeypatch):
    worker = SSHRemoteWorker("cafcl-host")
    monkeypatch.setattr(worker, "_ssh", lambda *_args, **_kwargs: CompletedProcess(
        ["ssh"], 0, "100 1\n101 100\n102 101\n200 1\n", ""))
    assert worker.process_tree_pids(100) == [100, 101, 102]
