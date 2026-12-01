"""Initialize, inspect, dispatch and recover the cross-host diagnostic campaign.

Dispatch is explicit and uses measured GPU, host RAM and output-disk admission.
Each claim is committed before its remote worker is started.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

from .diagnostic_campaign import LEDGER, effective_jobs
from .diagnostic_controller import CampaignController
from .diagnostic_coordinator import CoordinatorState, coordinator_lock, sha_file
from .diagnostic_campaign import ROOT
from .release_gate import configured_gpu_devices, verify_release_decision


def _campaign(args):
    jobs = effective_jobs(args.allow_reconstruction, args.subset_probes)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, text=True
    ).strip()
    if dirty:
        raise RuntimeError("Tracked campaign source is dirty")
    identity = {
        "git_commit": commit,
        "ledger_sha256": sha_file(LEDGER),
        "job_manifest_sha256": hashlib.sha256(
            json.dumps(jobs, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "allow_reconstruction": bool(args.allow_reconstruction),
        "subset_probes": bool(args.subset_probes),
    }
    return CoordinatorState(args.database, identity, jobs)


def _summary(state):
    rows = state.job_rows()
    return {
        "identity": state.campaign_identity(),
        "job_counts": dict(Counter(row["state"] for row in rows)),
        "attempt_counts": dict(Counter(row["state"] for row in state.attempts())),
        "live_attempts": state.live_attempts(),
        "events": len(state.events()),
    }


def _controller(args, state):
    hosts = json.loads(Path(args.hosts).read_text())
    return CampaignController(state, hosts, Path(args.database).parent / "inputs", args.result_root)


def _require_release(state, decision_path, hosts):
    verify_release_decision(decision_path,
        source_commit=state.identity["git_commit"],
        ledger_sha256=state.identity["ledger_sha256"],
        job_manifest_sha256=state.identity["job_manifest_sha256"],
        required_bindings={job.get("binding") for job in state.jobs.values()
                           if job.get("binding")},
        required_gpu_devices=configured_gpu_devices(hosts))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "status", "launch", "dispatch", "reconcile", "supervise"))
    parser.add_argument("--database", required=True)
    parser.add_argument("--allow-reconstruction", action="store_true")
    parser.add_argument("--subset-probes", action="store_true")
    parser.add_argument("--hosts", help="Non-secret JSON host/path configuration")
    parser.add_argument("--result-root", help="Local destination for verified result artifacts")
    parser.add_argument("--release-decision", help="Commit-pinned release record; defaults beside the coordinator database")
    parser.add_argument("--job-id")
    parser.add_argument("--host")
    parser.add_argument("--gpu-index", type=int)
    parser.add_argument("--gpu-uuid")
    parser.add_argument("--poll-seconds", type=int, default=1800)
    parser.add_argument("--max-attempts", type=int, default=2,
                        help="Maximum total attempts per job during automatic dispatch")
    args = parser.parse_args(argv)
    if args.poll_seconds < 60 or args.max_attempts < 1:
        parser.error("--poll-seconds must be at least 60 and --max-attempts positive")
    lock_path = Path(args.database).with_suffix(".controller.lock")
    if args.command == "init":
        with coordinator_lock(lock_path):
            state = _campaign(args)
            print(json.dumps(_summary(state), indent=2, sort_keys=True))
        return 0
    if not Path(args.database).is_file():
        parser.error("coordinator database does not exist; run init first")
    state = _campaign(args)
    if args.command == "status":
        print(json.dumps(_summary(state), indent=2, sort_keys=True))
        return 0
    if args.command in ("launch", "dispatch", "supervise"):
        if not args.hosts:
            parser.error(f"{args.command} requires --hosts")
        hosts = json.loads(Path(args.hosts).read_text())
        decision_path=(Path(args.release_decision).resolve() if args.release_decision
                       else Path(args.database).resolve().parent/"release_decision.json")
        _require_release(state, decision_path, hosts)
    if not args.hosts or not args.result_root:
        parser.error(f"{args.command} requires --hosts and --result-root")
    controller = _controller(args, state)
    if args.command == "launch":
        if not args.job_id or not args.host or args.gpu_index is None or not args.gpu_uuid:
            parser.error("launch requires --job-id, --host, --gpu-index, and --gpu-uuid")
        # This reserves exactly the specified GPU. The operator must first
        # confirm live memory capacity and all scientific release gates.
        with coordinator_lock(lock_path):
            result = controller.launch(args.job_id, args.host,
                                       {"index": args.gpu_index, "uuid": args.gpu_uuid})
            print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "dispatch":
        with coordinator_lock(lock_path):
            result = controller.dispatch_ready(max_attempts=args.max_attempts)
            print(json.dumps({"dispatch": result, "summary": _summary(state)}, indent=2,
                             sort_keys=True))
        return 0
    if args.command == "reconcile":
        with coordinator_lock(lock_path):
            results = controller.reconcile_all()
            print(json.dumps({"reconciled": results, "summary": _summary(state)}, indent=2,
                             sort_keys=True))
        return 0
    with coordinator_lock(lock_path):
        while True:
            controller.reconcile_all()
            dispatch = controller.dispatch_ready(max_attempts=args.max_attempts)
            print(json.dumps({"polled_at": time.time(), "dispatch": dispatch,
                              "summary": _summary(state)}, sort_keys=True), flush=True)
            time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
