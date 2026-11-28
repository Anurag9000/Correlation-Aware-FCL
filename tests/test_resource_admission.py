import time

from cafcl.resource_admission import (evaluate_gpu_candidate, evaluate_host_candidate,
                                      validate_peak_profile)


def peak_profile(peak=6000):
    return {
        "profile_id": "profile-v1", "expected_peak_mib": peak,
        "measured_peak_mib": peak, "measured_job_id": "smoke-A",
        "source_commit": "a" * 40, "hardware_model": "Test GPU",
        "source_artifact_sha256": "b" * 64,
        "measurement_type": "per_process_nvidia_smi_peak",
        "sampling_interval_seconds": 1,
        "expected_host_ram_mib": 2048, "measured_host_ram_mib": 1024,
        "safety_margin_host_ram_mib": 1024,
        "expected_output_disk_bytes": 1024 ** 3,
        "measured_output_disk_bytes": 512 * 1024 ** 2,
        "safety_margin_output_disk_bytes": 512 * 1024 ** 2,
    }


def snapshot(*, used=10000, total=24000, processes=None, captured_at=None):
    return {"host": "mtech", "gpu_uuid": "GPU-0", "index": 0,
            "total_mib": total, "used_mib": used, "free_mib": total - used,
            "process_memory_mib": processes or {},
            "captured_at": time.time() if captured_at is None else captured_at}


def attempt(attempt_id, pid, peak=8000):
    return {"attempt_id": attempt_id, "host": "mtech", "gpu_uuid": "GPU-0",
            "worker_pid": pid, "worker_process_ids": [pid, pid + 1], "state": "running",
            "resource_profile": {"peak_profile": peak_profile(peak), "safety_margin_mib": 1000}}


def test_admission_subtracts_managed_current_memory_before_reserving_remaining_peak():
    decision = evaluate_gpu_candidate(
        snapshot(used=10000, total=24000, processes={"101": 2500, "102": 1500}),
        [attempt("A.attempt_0001", 101, peak=6000)],
        peak_profile(9000), 1000,
    )
    assert decision["admitted"] is True
    assert decision["managed_current_mib"] == 4000
    assert decision["external_used_mib"] == 6000
    assert decision["active_reservations_mib"] == 6000
    assert decision["projected_peak_mib"] == 22000


def test_admission_denies_when_profiled_peaks_do_not_fit():
    decision = evaluate_gpu_candidate(
        snapshot(used=10000, total=23000, processes={"101": 2500, "102": 1500}),
        [attempt("A.attempt_0001", 101, peak=8000)],
        peak_profile(9000), 1000,
    )
    assert decision["admitted"] is False
    assert decision["projected_peak_mib"] == 24000


def test_admission_fails_closed_on_stale_snapshot_and_missing_attempt_profile():
    stale = evaluate_gpu_candidate(snapshot(captured_at=time.time() - 120), [], peak_profile(), 1000)
    assert stale["admitted"] is False
    missing = evaluate_gpu_candidate(snapshot(), [{
        "attempt_id": "A.attempt_0001", "host": "mtech", "gpu_uuid": "GPU-0",
        "state": "unknown", "worker_pid": 101, "resource_profile": None,
    }], peak_profile(), 1000)
    assert missing["admitted"] is False


def test_profile_requires_measured_peak_and_source_artifact_provenance():
    assert validate_peak_profile(peak_profile()) == 6000
    invalid = peak_profile()
    invalid.pop("source_artifact_sha256")
    try:
        validate_peak_profile(invalid)
    except ValueError as exc:
        assert "source_artifact_sha256" in str(exc)
    else:
        raise AssertionError("profile without artifact provenance should be rejected")


def host_snapshot(*, available_mib=12000, disk_available=8 * 1024 ** 3, captured_at=None):
    return {"host": "mtech", "ram_total_mib": 16000, "ram_available_mib": available_mib,
            "process_pss_mib": {"101": 1000}, "disk_total_bytes": 20 * 1024 ** 3,
            "disk_used_bytes": 12 * 1024 ** 3, "disk_available_bytes": disk_available,
            "attempt_dir_bytes": {"A.attempt_0001": 2 * 1024 ** 3},
            "captured_at": time.time() if captured_at is None else captured_at}


def host_attempt():
    profile = peak_profile()
    profile.update(expected_host_ram_mib=6000, measured_host_ram_mib=4000,
                   safety_margin_host_ram_mib=500,
                   expected_output_disk_bytes=5 * 1024 ** 3,
                   measured_output_disk_bytes=4 * 1024 ** 3,
                   safety_margin_output_disk_bytes=512 * 1024 ** 2)
    return {"attempt_id": "A.attempt_0001", "host": "mtech", "state": "running",
            "worker_pid": 101, "worker_process_ids": [101],
            "remote_dir": "/results/A.attempt_0001",
            "resource_profile": {"peak_profile": profile}}


def test_host_admission_reserves_ram_and_disk_peaks_without_double_counting_current_use():
    profile = peak_profile()
    decision = evaluate_host_candidate(host_snapshot(), [host_attempt()], profile)
    assert decision["admitted"] is True
    assert decision["ram_active_reservations_mib"] == 6000
    assert decision["disk_active_reservations_bytes"] == 5 * 1024 ** 3
    assert decision["disk_writable_budget_bytes"] == 10 * 1024 ** 3


def test_host_admission_denies_exhausted_capacity_and_stale_snapshots():
    profile = peak_profile()
    denied_ram = evaluate_host_candidate(host_snapshot(available_mib=3000), [], profile)
    denied_disk = evaluate_host_candidate(host_snapshot(disk_available=256 * 1024 ** 2), [], profile)
    stale = evaluate_host_candidate(host_snapshot(captured_at=time.time() - 120), [], profile)
    assert denied_ram["admitted"] is False
    assert denied_disk["admitted"] is False
    assert stale["admitted"] is False
