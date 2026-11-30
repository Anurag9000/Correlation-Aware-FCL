"""Require a commit- and inventory-pinned production release decision."""
from __future__ import annotations

import json
from pathlib import Path


REQUIRED_RELEASE_CHECKS = (
    "original_audit_mapping",
    "full_local_test_suite",
    "github_test_workflow",
    "github_joint_workflow",
    "synthetic_path_integration",
    "mtech_gpu_smoke_and_artifact_verification",
    "v100_gpu_smoke_and_artifact_verification",
    "cross_host_ssh_failure_injection",
    "measured_resource_admission_e2e",
    "executable_inventory_reconciled",
)


def verify_release_decision(path, *, source_commit, ledger_sha256, job_manifest_sha256,
                           required_bindings=()):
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
    servers = decision.get("server_evidence")
    if not isinstance(servers, dict) or any(not isinstance(servers.get(host), dict)
                                             for host in ("mtech", "v100")):
        raise RuntimeError("Production release decision lacks evidence for both servers")
    required_server_fields = ("gpu_uuid", "gpu_model", "dataset_sha256", "source_commit",
                              "python_version", "torch_version", "smoke_run_id")
    for host in ("mtech", "v100"):
        evidence = servers[host]
        missing = [name for name in required_server_fields if not evidence.get(name)]
        profiles = evidence.get("measured_resource_profiles")
        if not isinstance(profiles, dict):
            missing.append("measured_resource_profiles")
        else:
            missing.extend(f"measured_resource_profiles.{binding}"
                           for binding in required_bindings if not profiles.get(binding))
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
                    or profile.get("hardware_model") != evidence["gpu_model"]):
                raise RuntimeError(f"Production release decision has mismatched {host}/{binding} profile provenance")
    if decision.get("unresolved_executable_job_ids"):
        raise RuntimeError("Production release decision lists unresolved executable jobs")
    return decision
