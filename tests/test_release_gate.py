import json

import pytest

from cafcl.release_gate import REQUIRED_RELEASE_CHECKS, verify_release_decision


def default_gpu_devices():
    return {
        host: [{"index": 0, "uuid": host + "-GPU", "model": "GPU"}]
        for host in ("mtech", "v100")
    }


def decision(**updates):
    profile = {"profile_id": "p", "expected_peak_mib": 100, "measured_peak_mib": 90,
               "measured_job_id": "smoke", "source_commit": "a" * 40,
               "hardware_model": "GPU", "source_artifact_sha256": "e" * 64,
               "measurement_type": "per_process_nvidia_smi_peak",
               "sampling_interval_seconds": 1, "expected_host_ram_mib": 200,
               "measured_host_ram_mib": 150, "safety_margin_host_ram_mib": 20,
               "expected_output_disk_bytes": 2000, "measured_output_disk_bytes": 1500,
               "safety_margin_output_disk_bytes": 500}
    value = {"decision": "go", "source_commit": "a" * 40,
             "ledger_sha256": "b" * 64, "job_manifest_sha256": "c" * 64,
             "checks": {name: "passed" for name in REQUIRED_RELEASE_CHECKS},
             "server_evidence": {host: {"dataset_sha256": "d" * 64,
                                         "source_commit": "a" * 40, "python_version": "3.12",
                                         "torch_version": "2.5",
                                         "gpu_devices": [{"index": 0, "uuid": host + "-GPU",
                                                          "model": "GPU",
                                                          "smoke_run_id": host + "-smoke",
                                                          "smoke_artifact_sha256": "f" * 64}],
                                         "measured_resource_profiles": {"stationary_reference": profile}}
                                 for host in ("mtech", "v100")},
             "unresolved_executable_job_ids": []}
    value.update(updates)
    return value


def test_release_decision_requires_go_and_exact_campaign_identity(tmp_path):
    path = tmp_path / "release.json"
    path.write_text(json.dumps({"decision": "not_released"}))
    with pytest.raises(RuntimeError, match="not open"):
        verify_release_decision(path, source_commit="a" * 40,
                               ledger_sha256="b" * 64, job_manifest_sha256="c" * 64,
                               required_gpu_devices=default_gpu_devices())
    path.write_text(json.dumps(decision()))
    result = verify_release_decision(path, source_commit="a" * 40,
                                     ledger_sha256="b" * 64, job_manifest_sha256="c" * 64,
                                     required_bindings={"stationary_reference"},
                                     required_gpu_devices=default_gpu_devices())
    assert result["decision"] == "go"
    with pytest.raises(RuntimeError, match="does not match"):
        verify_release_decision(path, source_commit="d" * 40,
                                ledger_sha256="b" * 64, job_manifest_sha256="c" * 64,
                                required_gpu_devices=default_gpu_devices())


def test_release_decision_rejects_missing_checks_servers_and_unresolved_jobs(tmp_path):
    path = tmp_path / "release.json"
    for update, message in (
        ({"checks": {}}, "incomplete checks"),
        ({"server_evidence": {"mtech": {}}}, "configured hosts"),
        ({"unresolved_executable_job_ids": ["FL-001"]}, "unresolved executable jobs"),
    ):
        path.write_text(json.dumps(decision(**update)))
        with pytest.raises(RuntimeError, match=message):
            verify_release_decision(path, source_commit="a" * 40,
                                ledger_sha256="b" * 64, job_manifest_sha256="c" * 64,
                                required_bindings={"stationary_reference"},
                                required_gpu_devices=default_gpu_devices())


def test_checked_in_production_gate_is_closed():
    from cafcl.diagnostic_campaign import ROOT

    path = ROOT / "configs" / "diagnostic_campaign" / "release_decision.json"
    with pytest.raises(RuntimeError, match="not open"):
        verify_release_decision(path, source_commit="a" * 40,
                                ledger_sha256="b" * 64, job_manifest_sha256="c" * 64,
                                required_gpu_devices=default_gpu_devices())


def test_release_decision_covers_every_configured_gpu(tmp_path):
    path = tmp_path / "release.json"
    value = decision()
    devices = {
        "mtech": [{"index": 0, "uuid": "mtech-GPU", "model": "GPU"}],
        "v100": [{"index": 0, "uuid": "v100-GPU", "model": "GPU"}],
        "iiitd": [{"index": 0, "uuid": "iiitd-GPU", "model": "GPU"}],
        "h100": [
            {"index": 0, "uuid": "h100-GPU-0", "model": "GPU"},
            {"index": 1, "uuid": "h100-GPU-1", "model": "GPU"},
        ],
    }
    for host, configured in devices.items():
        value["server_evidence"][host] = {
            "dataset_sha256": "d" * 64, "source_commit": "a" * 40,
            "python_version": "3.12", "torch_version": "2.5",
            "gpu_devices": [dict(device, smoke_run_id=f"{host}-{device['index']}",
                                 smoke_artifact_sha256="f" * 64)
                            for device in configured],
            "measured_resource_profiles": {"stationary_reference": {
                "profile_id": "p", "expected_peak_mib": 100,
                "measured_peak_mib": 90, "measured_job_id": "smoke",
                "source_commit": "a" * 40, "hardware_model": "GPU",
                "source_artifact_sha256": "e" * 64,
                "measurement_type": "per_process_nvidia_smi_peak",
                "sampling_interval_seconds": 1, "expected_host_ram_mib": 200,
                "measured_host_ram_mib": 150, "safety_margin_host_ram_mib": 20,
                "expected_output_disk_bytes": 2000,
                "measured_output_disk_bytes": 1500,
                "safety_margin_output_disk_bytes": 500,
            }},
        }
    path.write_text(json.dumps(value))
    required = {host: entries for host, entries in devices.items()}
    result = verify_release_decision(
        path, source_commit="a" * 40, ledger_sha256="b" * 64,
        job_manifest_sha256="c" * 64,
        required_bindings={"stationary_reference"}, required_gpu_devices=required)
    assert result["decision"] == "go"

    value["server_evidence"]["h100"]["gpu_devices"].pop()
    path.write_text(json.dumps(value))
    with pytest.raises(RuntimeError, match="do not match the configured indices"):
        verify_release_decision(
            path, source_commit="a" * 40, ledger_sha256="b" * 64,
            job_manifest_sha256="c" * 64,
            required_bindings={"stationary_reference"}, required_gpu_devices=required)
