import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from cafcl.diagnostic_coordinator import (
    CoordinatorState,
    artifact_manifest,
    verify_artifact_manifest,
)


def job(job_id, status="planned"):
    return {"job_id": job_id, "family": "FL", "binding": "stationary_reference",
            "seed": 42, "status": status}


def state(tmp_path, jobs=None, identity=None):
    return CoordinatorState(tmp_path / "coordinator.sqlite3",
                           identity or {"git_commit": "a" * 40, "ledger_sha256": "b" * 64},
                           jobs or [job("A"), job("B"), job("CF", "reserved")])


def test_claims_are_atomic_per_job_and_physical_gpu(tmp_path):
    coordinator = state(tmp_path)
    barrier = Barrier(2)

    def claim(job_id):
        barrier.wait()
        try:
            return coordinator.claim(job_id, "mtech", "GPU-0", 0, f"/remote/{job_id}")["attempt_id"]
        except RuntimeError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("A", "B")))
    assert sum(value != "rejected" for value in results) == 1
    assert sum(value == "rejected" for value in results) == 1
    assert len(coordinator.live_attempts()) == 1


def test_restart_reconciles_live_attempt_and_unknown_blocks_reassignment(tmp_path):
    coordinator = state(tmp_path)
    attempt = coordinator.claim("A", "mtech", "GPU-0", 0, "/remote/A/attempt_0001")
    coordinator.transition(attempt["attempt_id"], "running", worker_pid=713)
    restarted = state(tmp_path)
    assert [x["attempt_id"] for x in restarted.live_attempts()] == [attempt["attempt_id"]]
    assert "A" not in restarted.ready_jobs()
    restarted.transition(attempt["attempt_id"], "unknown", error="SSH unavailable")
    with pytest.raises(RuntimeError, match="unknown"):
        restarted.claim("A", "v100", "GPU-1", 0, "/remote/A/attempt_0002")
    assert restarted.attempt(attempt["attempt_id"])["state"] == "unknown"


def test_failed_attempt_retries_with_new_id_and_preserves_history(tmp_path):
    coordinator = state(tmp_path)
    first = coordinator.claim("A", "mtech", "GPU-0", 0, "/remote/A/attempt_0001")
    coordinator.transition(first["attempt_id"], "running", worker_pid=17)
    coordinator.transition(first["attempt_id"], "failed", exit_code=9, error="worker failed")
    second = coordinator.claim("A", "v100", "GPU-1", 0, "/remote/A/attempt_0002")
    assert second["attempt_id"] == "A.attempt_0002"
    assert [x["state"] for x in coordinator.attempts("A")] == ["failed", "claimed"]
    coordinator.transition(second["attempt_id"], "running", worker_pid=18)
    coordinator.transition(second["attempt_id"], "collecting")
    result_dir = tmp_path / "local-result"
    result_dir.mkdir()
    artifact = result_dir / "result_summary.json"
    artifact.write_text("{}")
    from cafcl.diagnostic_coordinator import artifact_manifest
    manifest = artifact_manifest(result_dir)
    coordinator.transition(second["attempt_id"], "completed", local_result_dir=str(result_dir),
                           artifact_manifest=manifest)
    assert coordinator.ready_jobs() == ["B"]
    coordinator.snapshot(tmp_path / "snapshot.json")
    snapshot = json.loads((tmp_path / "snapshot.json").read_text())
    assert snapshot["identity"]["git_commit"] == "a" * 40
    assert [x["attempt_id"] for x in snapshot["attempts"]] == ["A.attempt_0001", "A.attempt_0002"]
    events = coordinator.events("A")
    assert [(e["from_state"], e["to_state"]) for e in events] == [
        (None, "ready"), ("ready", "claimed"), ("claimed", "running"), ("running", "failed"),
        ("ready", "claimed"), ("claimed", "running"), ("running", "collecting"),
        ("collecting", "completed"),
    ]


def test_campaign_identity_and_reserved_slots_fail_closed(tmp_path):
    coordinator = state(tmp_path)
    with pytest.raises(RuntimeError, match="execution options changed"):
        state(tmp_path, identity={"git_commit": "c" * 40, "ledger_sha256": "b" * 64})
    with pytest.raises(RuntimeError, match="reserved"):
        coordinator.claim("CF", "mtech", "GPU-0", 0, "/remote/CF")


def test_unbound_specification_is_not_executable(tmp_path):
    coordinator = CoordinatorState(
        tmp_path / "state.sqlite3", {"git_commit": "a" * 40},
        [{"job_id": "UNBOUND", "family": "CF", "status": "planned"}],
    )
    assert coordinator.job_rows()[0]["state"] == "blocked_spec"
    with pytest.raises(RuntimeError, match="blocked_spec"):
        coordinator.claim("UNBOUND", "mtech", "GPU-0", 0, "/remote/UNBOUND")


def test_artifact_collection_releases_gpu_but_keeps_job_claim(tmp_path):
    coordinator = state(tmp_path)
    attempt = coordinator.claim("A", "mtech", "GPU-0", 0, "/remote/A")
    coordinator.transition(attempt["attempt_id"], "running")
    coordinator.transition(attempt["attempt_id"], "collecting")
    other = coordinator.claim("B", "mtech", "GPU-0", 0, "/remote/B")
    assert other["state"] == "claimed"
    with pytest.raises(RuntimeError, match="claimed"):
        coordinator.claim("A", "v100", "GPU-1", 0, "/remote/A/retry")


def test_artifact_manifest_detects_mutation_and_extra_files(tmp_path):
    root = tmp_path / "remote_result"
    root.mkdir()
    (root / "metrics.csv").write_text("round,loss\n1,0.5\n")
    (root / "summary.json").write_text("{}\n")
    manifest = artifact_manifest(root)
    assert verify_artifact_manifest(root, manifest)
    (root / "metrics.csv").write_text("corrupted\n")
    with pytest.raises(ValueError, match="mismatch"):
        verify_artifact_manifest(root, manifest)
    (root / "metrics.csv").write_text("round,loss\n1,0.5\n")
    (root / "extra.txt").write_text("unreceipted")
    with pytest.raises(ValueError, match="file set"):
        verify_artifact_manifest(root, manifest)
