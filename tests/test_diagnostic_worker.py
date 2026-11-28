import json

from cafcl import diagnostic_worker
from cafcl.diagnostic_coordinator import verify_artifact_manifest


def test_worker_writes_terminal_receipt_and_artifact_checksums(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    job = {"job_id": "A", "family": "FL"}
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps(job))
    monkeypatch.setattr(diagnostic_worker, "_source_commit", lambda _: "a" * 40)
    monkeypatch.setattr(diagnostic_worker, "_source_clean", lambda _: True)
    monkeypatch.setattr(diagnostic_worker, "_verify_gpu", lambda *_: None)

    def runner(actual_job, config, device):
        assert actual_job == job
        assert device == "cuda:0"
        output = tmp_path / "output"
        output.mkdir()
        (output / "summary.json").write_text("complete")
        return output

    config = {
        "attempt_id": "A.attempt_0001", "job_id": "A", "repo_path": str(repo),
        "attempt_root": str(tmp_path / "attempt"), "job_spec": str(job_file),
        "git_commit": "a" * 40, "gpu_index": 0, "gpu_uuid": "GPU-0",
        "heartbeat_seconds": 1,
    }
    result = diagnostic_worker.run_worker(config, runner=runner)
    assert result["state"] == "completed"
    assert result["artifact_manifest"]["summary.json"]["size_bytes"] == 8
    status = json.loads((tmp_path / "attempt" / "worker_status.json").read_text())
    assert status["pid"] > 0
    assert status["attempt_id"] == "A.attempt_0001"
    assert verify_artifact_manifest(tmp_path / "output", result["artifact_manifest"])


def test_worker_failure_leaves_durable_failed_receipt(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({"job_id": "A"}))
    monkeypatch.setattr(diagnostic_worker, "_source_commit", lambda _: "wrong")
    monkeypatch.setattr(diagnostic_worker, "_source_clean", lambda _: True)
    config = {
        "attempt_id": "A.attempt_0001", "job_id": "A", "repo_path": str(repo),
        "attempt_root": str(tmp_path / "attempt"), "job_spec": str(job_file),
        "git_commit": "a" * 40, "gpu_index": 0, "gpu_uuid": "GPU-0",
    }
    try:
        diagnostic_worker.run_worker(config, runner=lambda *_: None)
    except RuntimeError:
        pass
    else:
        raise AssertionError("revision mismatch should fail closed")
    status_path = tmp_path / "attempt" / "worker_status.json"
    status = json.loads(status_path.read_text())
    assert status["state"] == "failed"
    assert "source commit mismatch" in status["error"]
