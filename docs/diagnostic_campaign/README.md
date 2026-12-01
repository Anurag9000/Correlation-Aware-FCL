# Unified 152-slot FCL diagnostic campaign

Canonical [JSON ledger](../../configs/diagnostic_campaign/job_ledger.json) and [CSV mirror](../../configs/diagnostic_campaign/job_ledger.csv). Separate from the historical 121-job campaign and joint essential suite.

## Scope and execution fidelity

| Family | Jobs | Binding |
|---|---:|---|
| FL | 11 | Stationary reference |
| MC / CM / MO | 60 | Matched reference v1 |
| CC / JR / OF / ST / JC | 71 | Explicit historical reconstruction v1 |
| CF | 10 | Reserved, not executable until configured |

142 fixed configurations have a reference code path; ten confirmation slots are reserved. The 71 historical-dependent conditions, including 14 intended reproductions, are **not exact historical reproductions**: original V25/V27 runtime source variants are absent from main. They retain their original planned IDs but run only with explicit `--allow-reconstruction`; exact historical-fidelity mode remains blocked. Do not compare a reconstructed intervention with an archived baseline as though the only difference is the intervention. Compare against the reconstructed baseline from this suite. The result metadata records the fidelity boundary.

## One-command execution

Production `run`, `resume`, `launch`, `dispatch`, and `supervise` commands fail
closed until an output-root `release_decision.json` records a commit-matched
`go` decision, passed release checks, and verified server/resource evidence.
The tracked `configs/diagnostic_campaign/release_decision.json` is a closed
template only; copy and complete it under the selected output root after checks
pass. Keeping the live decision outside tracked source lets its commit pin stay
stable. Use `plan`, `status`, and `preflight` while completing the release gate.

From a clean checkout with the project dependencies installed:

```bash
git pull origin main
PYTHONPATH=src python -m cafcl.diagnostic_campaign plan --all --allow-reconstruction
PYTHONPATH=src python -m cafcl.diagnostic_campaign preflight --all --allow-reconstruction --data-root data
PYTHONPATH=src python -m cafcl.diagnostic_campaign run --all --allow-reconstruction --gpus 0 1 --data-root data --retries 1
```

Use actual visible GPU indices; for one GPU use `--device cuda:0`. The suite uses one worker process per GPU and assigns the next pending job to the first free device. There is no CPU fallback. `--download` is optional and fetches the data once during preflight. `--subset-probes` enables computationally expensive all nonempty cohort diagnostics for K<=5 and changes the effective configuration signature.

Resume at the job level using the same flags and output root:
```bash
PYTHONPATH=src python -m cafcl.diagnostic_campaign resume --all --allow-reconstruction --gpus 0 1 --data-root data --retries 1
PYTHONPATH=src python -m cafcl.diagnostic_campaign status --all --allow-reconstruction
```

Without reconstruction opt-in, select `--family FL`, `MC`, `CM`, or `MO`, or use `--ready-only` to execute 71 independent reference jobs. `--wave 1`, `--family JR`, and `--job-id CC-001` filter the same canonical ledger. Reserved slots are skipped. The suite is sequential within each GPU job; client models are evaluated/trained sequentially using saved state, not simultaneous CUDA streams. The scheduler does not estimate VRAM or support multiple hosts sharing the same suite lock.

## Durable cross-host controller (implementation under verification)

`cafcl.diagnostic_control` provides a SQLite campaign ledger, append-only
transition events, per-job and physical-GPU claims, attempt-specific SSH
workers, restart reconciliation, and checksum-verified artifact collection.
The controller is single-writer on the machine holding the SQLite database;
remote workers use unique paths and atomic status/heartbeat receipts. An
unreachable worker remains `unknown` and keeps its job/GPU claim until process
and receipt evidence resolves it. Artifact collection does not retain the GPU
reservation, but it keeps the run claim until verification completes.

The SSH transport uses configured host aliases and the user's SSH agent/config.
The host JSON contains no credentials, only paths and targets, for example:

```json
{
  "mtech": {
    "ssh_target": "mtech-cafcl",
    "ssh_options": [],
    "scp_options": [],
    "gpu_devices": [
      {"index": 0, "uuid": "replace-with-live-GPU-UUID", "model": "replace-with-live-GPU-model"}
    ],
    "repo_path": "/home/user/Projects/Correlation-Aware-FCL",
    "python_path": "/home/user/.venvs/cafcl/bin/python",
    "data_root": "/datasets/cifar",
    "remote_output_root": "/scratch/cafcl/coordinator",
    "resource_profiles": {
      "stationary_reference": {
        "profile_id": "replace-with-verified-profile-id",
        "expected_peak_mib": 0,
        "measured_peak_mib": 0,
        "measured_job_id": "replace-with-smoke-run-id",
        "source_commit": "replace-with-full-40-character-git-sha",
        "hardware_model": "replace-with-exact-gpu-model",
        "source_artifact_sha256": "replace-with-verified-64-character-sha256",
        "measurement_type": "per_process_nvidia_smi_peak",
        "sampling_interval_seconds": 1,
        "safety_margin_mib": 0,
        "expected_host_ram_mib": 0,
        "measured_host_ram_mib": 0,
        "safety_margin_host_ram_mib": 0,
        "expected_output_disk_bytes": 0,
        "measured_output_disk_bytes": 0,
        "safety_margin_output_disk_bytes": 0
      }
    }
  }
}
```

For key-authenticated targets that need a jump host, set both `ssh_options`
and `scp_options` to `["-J", "b550"]`. For the password-authenticated H100,
use the Paramiko proxy adapter and keep only the local inventory path and row
label in the host config:

```json
{
  "ssh_target": "rl-group4@192.168.3.215",
  "auth_method": "password_inventory_proxy",
  "credential_inventory_path": "/home/anurag-basistha/machines.md",
  "inventory_label": "H100 server (gpu2)",
  "gateway_host": "100.93.38.91",
  "gateway_user": "anurag",
  "gateway_key_path": "/home/anurag-basistha/.ssh/id_ed25519",
  "gateway_port": 22,
  "gpu_devices": [
    {"index": 0, "uuid": "replace-with-live-H100-GPU-UUID-0", "model": "NVIDIA H100 NVL"},
    {"index": 1, "uuid": "replace-with-live-H100-GPU-UUID-1", "model": "NVIDIA H100 NVL"}
  ]
}
```

`gpu_devices` is a required allowlist of physical index, UUID, and model.
The dispatcher ignores every device outside this list, even when it has free
VRAM. `release_decision.json` must contain a matching smoke run and verified
artifact hash for every listed device and measured resource profiles for every
binding on every configured host. Host-level profiles apply only when all
listed GPUs on that host have the same model.

Install the optional coordinator dependency with `pip install -e '.[remote]'`.
The password is read in memory from the named local inventory row and is not
copied to the host config, commands, logs, or remote worker files.

The existing suite command can use that same coordinator and canonical ledger
instead of its local GPU executor by passing `--hosts`:

```bash
PYTHONPATH=src python -m cafcl.diagnostic_campaign run --all \
  --allow-reconstruction --hosts configs/diagnostic_campaign/hosts.json \
  --output runs/diagnostic_campaign --coordinator-db runs/diagnostic_campaign/coordinator.sqlite3 \
  --release-decision runs/diagnostic_campaign/release_decision.json \
  --poll-seconds 1800 --retries 1
```

In this mode the worker preflights its selected job, writes progress counters
from completed metrics/diagnostics, and returns a verified terminal receipt.
The coordinator limits retries, keeps unknown workers reserved, and pauses
further admission if the five-minute post-admission check sees no training
progress. A fresh output root is required when migrating existing local
attempts into coordinator scheduling.

The example profile is deliberately unusable until replaced with a measured
smoke receipt, positive expected peaks, and measured RAM/disk values. At
admission the controller takes fresh GPU, host RAM, and output-filesystem
snapshots, records worker process trees and attempt-directory use, and
transactionally checks external use plus active and candidate peak reservations
with safety margins. It can admit multiple measured jobs on one GPU when all
GPU and host projections fit. A job without a binding profile stays unlaunched.

Initialize an isolated coordinator ledger, inspect it, and reconcile existing
remote attempts with commands like:

```bash
PYTHONPATH=src python -m cafcl.diagnostic_control init \
  --database runs/diagnostic_campaign/coordinator.sqlite3 --allow-reconstruction
PYTHONPATH=src python -m cafcl.diagnostic_control status \
  --database runs/diagnostic_campaign/coordinator.sqlite3 --allow-reconstruction
PYTHONPATH=src python -m cafcl.diagnostic_control reconcile \
  --database runs/diagnostic_campaign/coordinator.sqlite3 --allow-reconstruction \
  --hosts configs/diagnostic_campaign/hosts.json \
  --result-root runs/diagnostic_campaign/verified
```

After verifying the production release gate and supplying measured profiles
for each eligible job binding, `dispatch` fills available capacity once. It
prioritizes failed attempts, then larger profiled jobs, and leaves jobs without
a matching reachable profile or safe placement queued. `supervise` reconciles
and dispatches at each configured poll interval (30 minutes by default).

```bash
PYTHONPATH=src python -m cafcl.diagnostic_control dispatch \
  --database runs/diagnostic_campaign/coordinator.sqlite3 --allow-reconstruction \
  --hosts configs/diagnostic_campaign/hosts.json \
  --release-decision runs/diagnostic_campaign/release_decision.json \
  --result-root runs/diagnostic_campaign/verified
```

An explicit `launch` command requires a physical GPU index and UUID and a
measured binding profile. The controller checks GPU, host RAM, and output disk
capacity itself. The remote dispatcher is separate from the existing local
`run_suite`; it has not yet passed an actual Mtech/V100 SSH failure-injection
campaign. The fake transport tests cover local
claims, resource projection, restart/process reconciliation, worker receipts,
and artifact integrity; they do not establish production readiness.

## Results

`runs/diagnostic_campaign/<family>/<job-id>/attempt_NNNN/` contains immutable job spec, commit/device provenance, status, logs, partition and schedule, metrics, diagnostics, checkpoints and terminal summary. The suite validates expected round count, sequential IDs, terminal summary identity, output files and final accuracy before completion. It writes central `suite_status.json`, `suite_status.csv`, `last_launch.json` and per-attempt `artifact_validation.json`. Job retries restart from scratch; this is not full-state mid-job continuation. An interrupted active lock must be cleared only after verifying its worker has stopped. Use a new output root for a new scientific source revision; configuration signatures separate reconstruction and diagnostic options.

## Protocol notes

- FL: stationary 30-class fixed subset, same data across K, common or restricted CE, sample-weighted FedAvg, reset SGD momentum each block, deterministic preprocessing. Central reference matches single-client's 100 blocks ×10 epochs. Validation each block, official test at checkpoints; no test feedback.
- MC/CM: 100 classes, ten classes per stage, ten stages, every unique TRAIN index once. IID or 80% dominant class mixture +20% uniform, with allocation audits. Global observed-class CE or semantic binary heads. For CM the parent-stage replay archive is frozen and epoch-indexed batch stream is unchanged across R=1/5/10; logs actual steps/current/replay draws.
- MO: disjoint and complete-task overlap share semantic pairs; partial overlap changes the second matching. Two 450-sample units per client per stage, same seeded cohorts at fixed participation, fixed 50/class shared replay cap. Partial overlap changes TIL discrimination objectives.
- Historical reconstruction: archived class sequences and exact archived 40%/60% cohorts (or explicit OF cycles); unique occurrence-specific heads, final duplicate pair in joint chain, local-known competitor CE in original CIL, global observed CE intervention. Repeated rounds preserve parent task/cohort. Replay cap 50/class occurrence; deterministic independent sample partition and crop/flip; paired physical-batch padding. Task-ID accuracy and documented class-membership union evaluation are distinct outputs.
- ST: beta 0/2; fresh-only discards stale pending upload and refreshes selected clients while retaining private replay; pre-train download discards unsent displacement; reset momentum; TRAIN-only BN recalibration on received data/shared replay. These are explicitly new diagnostic policies, not verified original mechanisms.
- FCL: persistent client SGD unless reset intervention, sample-weighted full-model FedAvg, stale parameter rebasing, stale BN buffers retained. Shared replay is simulated TRAIN-index sharing and is not privacy preserving. Global-seen objective shares current label metadata even with offline clients; no future labels enter the loss.
- Diagnostics: local/pre/post aggregation/download fixed validation panels, sampled current and current-plus-replay gradient norm and backbone cosine before and after each communication, historical gradient-to-update alignment, candidate-update geometry; official test by stage and terminal flush; optional subset evaluation. Full exact population gradient norm, full-state checkpoint/resume, and automatic inferential multi-seed confirmation remain open. No GPU validation is claimed by the authoring session.


## Central scientific analysis

The run suite automatically generates `analysis/job_summary.csv`,
`learning_trajectories.csv`, `controlled_contrasts.csv`,
`compute_matching.json` and `analysis_summary.json` after execution.
Rebuild without training:
```bash
PYTHONPATH=src python -m cafcl.diagnostic_analysis --allow-reconstruction
```
Use the same `--subset-probes` flag if used for execution. The report reads
only terminal artifact-validated attempts with matching effective job specs.
Acquisition-conditioned retention uses 50/70/90% thresholds and a fixed
mid-horizon cohort. CM reports actual budget equality, not nominal epochs.
All contrasts are descriptive at seed zero; no test results drive training.
The optional subset probes evaluate all nonempty cohorts (K<=5) and
parameter-only pair nonadditivity for actual uploaders using fixed base BN
buffers. Gradient norms use fixed sampled TRAIN panels, not full exact
population gradients. Historical directional probes use fixed validation
panels. Exact full-population-gradient convergence claims remain future work.


## Fixed-checkpoint matched acquisition diagnostic

The two MC K=2 IID R=1 arms save a common historical reference after stage
five. After those anchors are artifact-validated, the optional
`--fork-probes` flag runs 12 short next-stage branches: 2 IL protocols ×
2 partitions × K={2,3,10}. Each branch begins with the identical historical
checkpoint and replay archive for its IL protocol, reset local optimizer
states, identical next-stage data, ten communications × two local epochs.
These are additional diagnostic branches, not extra full-training ledger
slots. Results include fixed historical accuracy loss at the earliest
measured 50/60/70/80/90% validation acquisition crossing; unreachable
thresholds are reported as such. The final official test is never used to
select thresholds or train.

```bash
PYTHONPATH=src python -m cafcl.diagnostic_campaign run --all --allow-reconstruction --subset-probes --fork-probes --gpus 0 1 --retries 1
```

Or independently after the anchors exist:
```bash
PYTHONPATH=src python -m cafcl.diagnostic_forks --allow-reconstruction --subset-probes --device cuda:0
```

A result root is pinned to its tracked Git revision and ledger digest;
use a different output root when changing code. Terminal artifact receipts
are checked against the recorded checksums when a completed job is reused.
