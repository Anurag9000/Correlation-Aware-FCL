import json
import shutil

import pytest

from cafcl.diagnostic_controller import CampaignController
from cafcl.diagnostic_coordinator import CoordinatorState, artifact_manifest


class FakeWorker:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.status = {}
        self.pids = []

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
    controller = CampaignController(
        state,
        {"mtech": {"repo_path": "/repo", "python_path": "/venv/bin/python",
                   "data_root": "/data", "remote_output_root": "/results", "worker": remote}},
        tmp_path / "inputs", tmp_path / "verified",
    )
    return controller, remote, state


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
        state.claim("A", "v100", "GPU-1", 0, "/another/attempt")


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
                   "data_root": "/data", "remote_output_root": "/results", "worker": remote}},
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
