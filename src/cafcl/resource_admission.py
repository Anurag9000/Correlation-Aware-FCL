"""VRAM admission from fresh device and per-process memory snapshots.

The projection separates external device use from managed attempt memory so
current allocations are not charged twice. Each running attempt reserves the
larger of its current process allocation and evidence-backed expected peak.
"""
from __future__ import annotations

import math
import re
import time


def validate_peak_profile(profile):
    required = ("profile_id", "expected_peak_mib", "measured_peak_mib", "measured_job_id",
                "source_commit", "hardware_model", "source_artifact_sha256",
                "measurement_type", "sampling_interval_seconds", "expected_host_ram_mib",
                "measured_host_ram_mib", "safety_margin_host_ram_mib",
                "expected_output_disk_bytes", "measured_output_disk_bytes",
                "safety_margin_output_disk_bytes")
    missing = [key for key in required if key not in profile]
    if missing:
        raise ValueError(f"Measured VRAM profile is missing provenance: {missing}")
    try:
        expected = float(profile["expected_peak_mib"])
        measured = float(profile["measured_peak_mib"])
        interval = float(profile["sampling_interval_seconds"])
        expected_ram = float(profile["expected_host_ram_mib"])
        measured_ram = float(profile["measured_host_ram_mib"])
        ram_margin = float(profile["safety_margin_host_ram_mib"])
        expected_disk = int(profile["expected_output_disk_bytes"])
        measured_disk = int(profile["measured_output_disk_bytes"])
        disk_margin = int(profile["safety_margin_output_disk_bytes"])
    except (TypeError, ValueError):
        raise ValueError("Measured VRAM profile has invalid numeric fields") from None
    if (not all(math.isfinite(x) for x in (expected, measured, interval, expected_ram, measured_ram, ram_margin))
            or not (expected >= measured > 0) or interval <= 0
            or not (expected_ram >= measured_ram > 0) or ram_margin < 0
            or not (expected_disk >= measured_disk > 0) or disk_margin < 0):
        raise ValueError("Measured VRAM profile peak or sampling fields are invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", str(profile["source_commit"])):
        raise ValueError("Measured VRAM profile source commit is not a full Git SHA")
    if not re.fullmatch(r"[0-9a-f]{64}", str(profile["source_artifact_sha256"])):
        raise ValueError("Measured VRAM profile has no valid source artifact SHA-256")
    if profile["measurement_type"] != "per_process_nvidia_smi_peak":
        raise ValueError("VRAM profile is not a per-process nvidia-smi peak measurement")
    if not profile["profile_id"] or not profile["measured_job_id"] or not profile["hardware_model"]:
        raise ValueError("Measured VRAM profile provenance is incomplete")
    return expected


def evaluate_gpu_candidate(snapshot, active_attempts, expected_peak_mib, safety_margin_mib,
                           *, now=None, max_snapshot_age_seconds=30):
    now = time.time() if now is None else float(now)
    if not isinstance(snapshot, dict):
        return {"admitted": False, "reason": "missing device snapshot"}
    required = ("host", "gpu_uuid", "index", "total_mib", "used_mib", "free_mib",
                "process_memory_mib", "captured_at")
    missing = [key for key in required if key not in snapshot]
    if missing:
        return {"admitted": False, "reason": f"snapshot missing fields: {missing}"}
    try:
        total = float(snapshot["total_mib"])
        used = float(snapshot["used_mib"])
        free = float(snapshot["free_mib"])
        peak = validate_peak_profile(expected_peak_mib) if isinstance(expected_peak_mib, dict) else float(expected_peak_mib)
        margin = float(safety_margin_mib)
        captured_at = float(snapshot["captured_at"])
        process_memory = {str(pid): float(mib) for pid, mib in
                          snapshot["process_memory_mib"].items()}
    except (TypeError, ValueError, AttributeError):
        return {"admitted": False, "reason": "snapshot/profile has invalid numeric values"}
    if not all(math.isfinite(x) for x in (total, used, free, peak, margin, captured_at)):
        return {"admitted": False, "reason": "snapshot/profile contains non-finite values"}
    if total <= 0 or used < 0 or free < 0 or peak <= 0 or margin < 0:
        return {"admitted": False, "reason": "snapshot/profile contains out-of-range values"}
    age = now - captured_at
    if age < -2 or age > max_snapshot_age_seconds:
        return {"admitted": False, "reason": f"stale or future device snapshot ({age:.1f}s old)"}
    if used > total + 16 or free > total + 16:
        return {"admitted": False, "reason": "device memory fields are inconsistent"}

    managed_current = 0.0
    managed_reserved = 0.0
    profile_margin = margin
    active_rows = []
    claimed_process_ids = set()
    for attempt in active_attempts:
        if attempt["host"] != snapshot["host"] or attempt["gpu_uuid"] != snapshot["gpu_uuid"]:
            continue
        if attempt["state"] not in ("claimed", "running", "unknown"):
            continue
        profile = attempt.get("resource_profile")
        if not profile or not profile.get("peak_profile"):
            return {"admitted": False,
                    "reason": f"active attempt {attempt['attempt_id']} has no peak-memory profile"}
        pids = set(str(pid) for pid in attempt.get("worker_process_ids", []))
        if attempt.get("worker_pid") is not None:
            pids.add(str(attempt["worker_pid"]))
        overlap = claimed_process_ids.intersection(pids)
        if overlap:
            return {"admitted": False, "reason": f"worker process appears in multiple attempts: {sorted(overlap)}"}
        claimed_process_ids.update(pids)
        current = sum(process_memory.get(pid, 0.0) for pid in pids)
        try:
            expected = validate_peak_profile(profile["peak_profile"])
        except ValueError as exc:
            return {"admitted": False,
                    "reason": f"active attempt {attempt['attempt_id']} has invalid profile: {exc}"}
        if not math.isfinite(expected) or expected <= 0:
            return {"admitted": False,
                    "reason": f"active attempt {attempt['attempt_id']} has invalid peak-memory profile"}
        managed_reserved += max(current, expected)
        if current:
            managed_current += current
        profile_margin = max(profile_margin, float(profile.get("safety_margin_mib", 0)))
        active_rows.append({"attempt_id": attempt["attempt_id"], "pids": sorted(pids),
                            "current_mib": current, "reserved_mib": max(current, expected)})

    # The device-level used figure already includes visible managed processes.
    # Subtract only their current allocations; then reserve each attempt's peak.
    external_used = used - managed_current
    if external_used < -16:
        return {"admitted": False, "reason": "managed process memory exceeds device used memory"}
    external_used = max(0.0, external_used)
    projected = external_used + managed_reserved + peak + profile_margin
    return {
        "admitted": projected <= total,
        "reason": "fits measured VRAM budget" if projected <= total else "projected peak exceeds GPU capacity",
        "snapshot_age_seconds": age,
        "gpu_total_mib": total,
        "gpu_used_mib": used,
        "managed_current_mib": managed_current,
        "external_used_mib": external_used,
        "active_reservations_mib": managed_reserved,
        "candidate_peak_mib": peak,
        "safety_margin_mib": profile_margin,
        "projected_peak_mib": projected,
        "remaining_mib": total - projected,
        "active_attempts": active_rows,
    }


def evaluate_host_candidate(snapshot, active_attempts, peak_profile, *, now=None,
                            max_snapshot_age_seconds=30):
    """Apply RAM and result-filesystem reservations using the same no-double-count rule."""
    now = time.time() if now is None else float(now)
    try:
        validate_peak_profile(peak_profile)
        expected_ram = float(peak_profile["expected_host_ram_mib"])
        ram_margin = float(peak_profile["safety_margin_host_ram_mib"])
        expected_disk = int(peak_profile["expected_output_disk_bytes"])
        disk_margin = int(peak_profile["safety_margin_output_disk_bytes"])
        ram_total = float(snapshot["ram_total_mib"])
        ram_available = float(snapshot["ram_available_mib"])
        ram_by_pid = {str(pid): float(mib) for pid, mib in snapshot["process_pss_mib"].items()}
        disk_total = int(snapshot["disk_total_bytes"])
        disk_used = int(snapshot["disk_used_bytes"])
        disk_available = int(snapshot["disk_available_bytes"])
        captured_at = float(snapshot["captured_at"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return {"admitted": False, "reason": "host snapshot/profile is incomplete"}
    age = now - captured_at
    if age < -2 or age > max_snapshot_age_seconds:
        return {"admitted": False, "reason": f"stale host snapshot ({age:.1f}s old)"}
    if snapshot.get("host") is None:
        return {"admitted": False, "reason": "host snapshot has no host identity"}
    if (not all(math.isfinite(v) for v in (ram_total, ram_available))
            or ram_total <= 0 or ram_available < 0 or ram_available > ram_total
            or disk_total <= 0 or disk_used < 0 or disk_used > disk_total
            or disk_available < 0 or disk_available > disk_total
            or disk_used + disk_available > disk_total):
        return {"admitted": False, "reason": "host RAM or disk snapshot is inconsistent"}

    ram_current_managed = 0.0
    ram_reserved = 0.0
    disk_current_managed = 0
    disk_reserved = 0
    ram_margin = max(0.0, ram_margin)
    disk_margin = max(0, disk_margin)
    seen_pids = set()
    seen_dirs = set()
    for attempt in active_attempts:
        if attempt["host"] != snapshot["host"] or attempt["state"] not in LIVE_STATES_FOR_RESOURCES:
            continue
        profile = (attempt.get("resource_profile") or {}).get("peak_profile")
        if not profile:
            return {"admitted": False, "reason": f"active attempt {attempt['attempt_id']} has no host profile"}
        try:
            pids = set(str(pid) for pid in attempt.get("worker_process_ids", []))
            if attempt.get("worker_pid") is not None:
                pids.add(str(attempt["worker_pid"]))
            overlap = seen_pids.intersection(pids)
            if overlap:
                return {"admitted": False, "reason": f"worker process appears in multiple attempts: {sorted(overlap)}"}
            seen_pids.update(pids)
            if attempt["attempt_id"] in seen_dirs:
                return {"admitted": False, "reason": "attempt directory is assigned to multiple active attempts"}
            seen_dirs.add(attempt["attempt_id"])
            current_ram = sum(ram_by_pid.get(pid, 0.0) for pid in pids)
            validate_peak_profile(profile)
            expected_attempt_ram = float(profile["expected_host_ram_mib"])
            current_disk = int(snapshot["attempt_dir_bytes"].get(attempt["attempt_id"], 0))
            expected_attempt_disk = int(profile["expected_output_disk_bytes"])
            ram_margin = max(ram_margin, float(profile["safety_margin_host_ram_mib"]))
            disk_margin = max(disk_margin, int(profile["safety_margin_output_disk_bytes"]))
            if (not math.isfinite(current_ram) or current_ram < 0 or current_disk < 0
                    or not math.isfinite(expected_attempt_ram) or expected_attempt_ram <= 0):
                raise ValueError("active host resource fields are out of range")
        except (KeyError, TypeError, ValueError, AttributeError):
            return {"admitted": False, "reason": f"active attempt {attempt['attempt_id']} host profile is invalid"}
        ram_current_managed += current_ram
        ram_reserved += max(current_ram, expected_attempt_ram)
        disk_current_managed += current_disk
        disk_reserved += max(current_disk, expected_attempt_disk)

    ram_used = ram_total - ram_available
    ram_external = ram_used - ram_current_managed
    disk_external = disk_used - disk_current_managed
    if ram_external < -1 or disk_external < 0:
        return {"admitted": False, "reason": "managed RAM/disk exceeds host used resources"}
    ram_projected = max(0.0, ram_external) + ram_reserved + expected_ram + ram_margin
    disk_projected = disk_reserved + expected_disk + disk_margin
    writable_budget = disk_available + disk_current_managed
    admitted = ram_projected <= ram_total and disk_projected <= writable_budget
    return {
        "admitted": admitted,
        "reason": "host RAM/disk fit" if admitted else "projected host RAM or disk exceeds capacity",
        "ram_total_mib": ram_total,
        "ram_available_mib": ram_available,
        "ram_external_used_mib": max(0.0, ram_external),
        "ram_active_reservations_mib": ram_reserved,
        "ram_candidate_peak_mib": expected_ram,
        "ram_safety_margin_mib": ram_margin,
        "ram_projected_mib": ram_projected,
        "disk_total_bytes": disk_total,
        "disk_available_bytes": disk_available,
        "disk_external_used_bytes": disk_external,
        "disk_active_reservations_bytes": disk_reserved,
        "disk_candidate_bytes": expected_disk,
        "disk_safety_margin_bytes": disk_margin,
        "disk_projected_bytes": disk_projected,
        "disk_writable_budget_bytes": writable_budget,
    }


LIVE_STATES_FOR_RESOURCES = ("claimed", "running", "unknown", "collecting")
