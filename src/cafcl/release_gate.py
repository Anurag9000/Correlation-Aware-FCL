"""Require a commit- and inventory-pinned production release decision."""
from __future__ import annotations

import json
import re
from pathlib import Path


REQUIRED_RELEASE_CHECKS = (
    "original_audit_mapping",
    "full_repository_test_suite",
    "github_test_workflow",
    "github_joint_workflow",
    "synthetic_path_integration",
    "all_authorized_device_smokes_and_artifact_verification",
    "cross_host_ssh_failure_injection",
    "measured_resource_admission_e2e",
    "executable_inventory_reconciled",
)


def configured_gpu_devices(hosts):
    """Validate and return the explicit host/GPU allowlist used by dispatch."""
    if not isinstance(hosts, dict) or not hosts:
        raise RuntimeError("Remote host configuration must list authorized GPU devices")
    result = {}
    seen_uuids = set()
    for host_name, host in hosts.items():
        devices = host.get("gpu_devices") if isinstance(host, dict) else None
        if not isinstance(devices, list) or not devices:
            raise RuntimeError(f"Remote host {host_name!r} has no explicit gpu_devices allowlist")
        normalized = []
        seen_indices = set()
        for device in devices:
            if not isinstance(device, dict):
                raise RuntimeError(f"Invalid GPU allowlist entry for {host_name!r}")
            index, uuid, model = device.get("index"), device.get("uuid"), device.get("model")
            if (not isinstance(index, int) or isinstance(index, bool) or index < 0
                    or not isinstance(uuid, str) or not uuid.strip()
                    or not isinstance(model, str) or not model.strip()):
                raise RuntimeError(f"GPU allowlist entry for {host_name!r} needs index, UUID, and model")
            if index in seen_indices or uuid in seen_uuids:
                raise RuntimeError("GPU allowlist contains a duplicate index or UUID")
            seen_indices.add(index)
            seen_uuids.add(uuid)
            normalized.append({"index": index, "uuid": uuid, "model": model})
        result[str(host_name)] = sorted(normalized, key=lambda item: item["index"])
    return result


def verify_release_decision(path, *, source_commit, ledger_sha256, job_manifest_sha256,
                           required_bindings=(), required_gpu_devices):
    """Fail closed unless a complete go decision matches this exact campaign."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"Production release decision is missing: {path}")
    try:
        decision = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Production release decision is invalid: {exc}") from exc
    if not isinstance(decision, dict):
        raise RuntimeError("Production release decision must be a JSON object")
    if decision.get("decision") != "go":
        raise RuntimeError("Production release gate is not open")
    expected = {"source_commit": source_commit, "ledger_sha256": ledger_sha256,
                "job_manifest_sha256": job_manifest_sha256}
    mismatches = [key for key, value in expected.items() if decision.get(key) != value]
    if mismatches:
        raise RuntimeError(f"Production release decision does not match current campaign: {mismatches}")
    checks = decision.get("checks")
    if not isinstance(checks, dict):
        raise RuntimeError("Production release decision has no check results")
    incomplete = [name for name in REQUIRED_RELEASE_CHECKS if checks.get(name) != "passed"]
    if incomplete:
        raise RuntimeError(f"Production release decision has incomplete checks: {incomplete}")
    required_gpu_devices = configured_gpu_devices(
        {host: {"gpu_devices": devices} for host, devices in required_gpu_devices.items()})
    servers = decision.get("server_evidence")
    if not isinstance(servers, dict):
        raise RuntimeError("Production release decision lacks host evidence")
    missing_hosts = [host for host in required_gpu_devices if not isinstance(servers.get(host), dict)]
    if missing_hosts:
        raise RuntimeError(f"Production release decision lacks evidence for configured hosts: {missing_hosts}")
    required_host_fields = ("dataset_sha256", "source_commit", "python_version", "torch_version")
    observed_uuids = set()
    for host, expected_devices in required_gpu_devices.items():
        evidence = servers[host]
        missing = [name for name in required_host_fields if not evidence.get(name)]
        observed_devices = evidence.get("gpu_devices")
        if not isinstance(observed_devices, list):
            missing.append("gpu_devices")
            observed_devices = []
        expected_by_index = {item["index"]: item for item in expected_devices}
        observed_by_index = {}
        for device in observed_devices:
            if not isinstance(device, dict):
                missing.append("invalid gpu_devices entry")
                continue
            index = device.get("index")
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                missing.append("invalid gpu_devices index")
                continue
            if index in observed_by_index:
                missing.append(f"duplicate gpu_devices index {index}")
                continue
            observed_by_index[index] = device
        if set(observed_by_index) != set(expected_by_index):
            missing.append("gpu_devices do not match the configured indices")
        model_names = set()
        for index, expected_device in expected_by_index.items():
            observed = observed_by_index.get(index)
            if observed is None:
                continue
            for field, expected in (("uuid", expected_device["uuid"]),
                                    ("model", expected_device["model"])):
                if observed.get(field) != expected:
                    missing.append(f"gpu_devices[{index}].{field} mismatch")
            for field in ("smoke_run_id", "smoke_artifact_sha256"):
                if not observed.get(field):
                    missing.append(f"gpu_devices[{index}].{field}")
            digest = observed.get("smoke_artifact_sha256", "")
            if digest and not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
                missing.append(f"gpu_devices[{index}].smoke_artifact_sha256 is invalid")
            model_names.add(expected_device["model"])
            if expected_device["uuid"] in observed_uuids:
                missing.append(f"GPU UUID {expected_device['uuid']} is duplicated across hosts")
            observed_uuids.add(expected_device["uuid"])
        profiles = evidence.get("measured_resource_profiles")
        if not isinstance(profiles, dict):
            missing.append("measured_resource_profiles")
        else:
            missing.extend(f"measured_resource_profiles.{binding}"
                           for binding in required_bindings if not profiles.get(binding))
        if len(model_names) > 1:
            missing.append("host has mixed GPU models but only host-level resource profiles")
        if missing:
            raise RuntimeError(f"Production release decision has incomplete {host} evidence: {missing}")
        if evidence["source_commit"] != source_commit:
            raise RuntimeError(f"Production release decision has a different {host} source revision")
        from .resource_admission import validate_peak_profile
        for binding in required_bindings:
            profile = profiles[binding]
            try:
                validate_peak_profile(profile)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"Production release decision has invalid {host}/{binding} peak profile: {exc}") from exc
            if (profile.get("source_commit") != source_commit
                    or profile.get("hardware_model") not in model_names):
                raise RuntimeError(f"Production release decision has mismatched {host}/{binding} profile provenance")
    if decision.get("unresolved_executable_job_ids"):
        raise RuntimeError("Production release decision lists unresolved executable jobs")
    return decision
