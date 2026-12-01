"""Single ledger-driven suite with explicit historical-fidelity boundary."""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
LEDGER=ROOT/"configs"/"diagnostic_campaign"/"job_ledger.json"
MODULES={"stationary_reference":"cafcl.stationary_diagnostic",
         "matched_reference_v1":"cafcl.matched_diagnostic",
         "historical_reconstruction_v1":"cafcl.matched_diagnostic"}


def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value,indent=2,sort_keys=True,allow_nan=False)+"\n")
    os.replace(tmp,path)


def load_jobs(path=LEDGER):
    jobs=json.loads(Path(path).read_text())["jobs"]
    assert len(jobs)==152 and len({j["job_id"] for j in jobs})==152
    assert Counter(j["family"] for j in jobs)=={
        "FL":11,"CC":27,"MC":36,"CM":12,"JR":8,"OF":8,"ST":12,"MO":12,"JC":16,"CF":10}
    assert sum(bool(j.get("reproduction")) for j in jobs)==14
    return jobs


def effective_jobs(allow_reconstruction=False,subset_probes=False):
    result=[]
    for raw in load_jobs():
        j=dict(raw)
        if allow_reconstruction and j.get("reconstruction_binding"):
            j.update(binding=j["reconstruction_binding"],protocol_revision=j["reconstruction_binding"],
                     execution_fidelity="reconstructed_not_exact")
        if j.get("binding") and j["binding"]!="stationary_reference":
            j["subset_probes"]=bool(subset_probes)
        result.append(j)
    return result


def signature(job):
    return hashlib.sha256(json.dumps(job,sort_keys=True).encode()).hexdigest()


def sha_file(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda:f.read(1024*1024),b""):h.update(block)
    return h.hexdigest()


def expected_rounds(job):
    if job["binding"]=="stationary_reference":
        return job["rounds_per_stage"] or 100,0
    if job["binding"]=="matched_reference_v1":
        return 10*job["rounds_per_stage"],int(job["participation"]<1)
    stages=20 if job["curriculum"]=="joint" else math.ceil(50/job["clients"])
    return stages*job["rounds_per_stage"],1


def validate_artifacts(job,path):
    """Validate terminal records before granting completed status."""
    path=Path(path)
    required=["job.json","provenance.json","partition.json","metrics.csv","result_summary.json"]
    for name in required:
        if not (path/name).is_file():raise ValueError(f"Missing {name}")
    if json.loads((path/"job.json").read_text())!=job:raise ValueError("Job config mismatch")
    summary=json.loads((path/"result_summary.json").read_text())
    if summary["job_id"]!=job["job_id"] or summary["protocol"]!=job["binding"]:
        raise ValueError("Summary identity mismatch")
    with (path/"metrics.csv").open(newline="") as f:rows=list(csv.DictReader(f))
    n,flush=expected_rounds(job)
    if len(rows)!=n+flush:raise ValueError(f"Expected {n+flush} rows, found {len(rows)}")
    key="round" if job["binding"]=="stationary_reference" else "sync"
    if [int(x[key]) for x in rows]!=list(range(1,n+flush+1)):
        raise ValueError("Missing/duplicated round numbers")
    if job["binding"]=="stationary_reference":
        value=summary["final"]["test_accuracy"]
        if summary["rounds"]!=n:raise ValueError("Stationary round count mismatch")
        if not (path/"checkpoints"/f"round_{n:03d}.pt").is_file():raise ValueError("Missing final checkpoint")
        required.append(f"checkpoints/round_{n:03d}.pt")
    else:
        value=summary["final_accuracy"]
        if summary["learning_syncs"]!=n or bool(summary["terminal_flush"])!=bool(flush):
            raise ValueError("FCL summary horizon mismatch")
        if job["binding"]=="historical_reconstruction_v1" and summary.get("historical_reproduction_verified") is not False:
            raise ValueError("Historical reconstruction must not be labelled exact")
        for s in range(1,n+flush+1):
            name=f"per_round_metrics/sync_{s:04d}.json"
            if not (path/name).is_file():raise ValueError(f"Missing per-round diagnostic {s}")
            detail=json.loads((path/name).read_text())
            if detail["sync"]!=s:raise ValueError("Per-round diagnostic identity mismatch")
            required.append(name)
        if not (path/"checkpoints"/"latest.pt").is_file():raise ValueError("Missing final checkpoint")
        required.extend(["schedule.json","checkpoints/latest.pt"])
    if not isinstance(value,(float,int)) or not math.isfinite(value) or not 0<=value<=1:
        raise ValueError("Invalid final accuracy")
    receipt={"job_id":job["job_id"],"rows":len(rows),"final_accuracy":value,
            "sha256":{name:sha_file(path/name) for name in required}}
    if (path/"artifact_validation.json").is_file() and json.loads((path/"artifact_validation.json").read_text())!=receipt:
        raise ValueError("Validated artifact checksum mismatch")
    return receipt


def inspect_job(job,root):
    if job["status"]=="reserved":return "reserved"
    if job.get("binding") not in MODULES:return "blocked"
    base=Path(root)/job["family"]/job["job_id"]
    for p in sorted(base.glob("attempt_*/status.json"),reverse=True):
        try:
            status=json.loads(p.read_text())
            if status["signature"]!=signature(job):continue
            if status["state"]=="completed":
                validate_artifacts(job,p.parent)
                return "completed"
            return status["state"]
        except (ValueError,KeyError,OSError,TypeError):
            return "invalid"
    return "ready"


def source_identity():
    head=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
    dirty=bool(subprocess.check_output(["git","status","--porcelain","--untracked-files=no"],cwd=ROOT,text=True).strip())
    return head,dirty


def run_one(job,args,root,device,expected_head):
    base=root/job["family"]/job["job_id"];base.mkdir(parents=True,exist_ok=True)
    lock=base/".active"
    try:lock.mkdir()
    except FileExistsError:raise RuntimeError(f"Active job lock: {lock}; verify worker termination before removal")
    try:
        if inspect_job(job,root)=="completed":return
        commit,dirty=source_identity()
        if commit!=expected_head or dirty:raise RuntimeError("Tracked source changed or is dirty")
        attempts=[int(p.name.split("_")[1]) for p in base.glob("attempt_*") if p.is_dir()]
        path=base/f"attempt_{max(attempts,default=0)+1:04d}";path.mkdir()
        atomic_json(path/"job.json",job)
        atomic_json(path/"provenance.json",{"git_commit":commit,"tracked_dirty":dirty,"python":sys.version,"device":device})
        status={"state":"running","signature":signature(job),"start":time.time()}
        atomic_json(path/"status.json",status)
        cmd=[sys.executable,"-m",MODULES[job["binding"]],"--job",str(path/"job.json"),
             "--output",str(path),"--data-root",str(Path(args.data_root).resolve()),"--device",device]
        if job.get("subset_probes"):cmd.append("--subset-probes")
        if getattr(args,"command",None)=="resume":
            for previous in sorted(base.glob("attempt_*"),reverse=True):
                if previous==path:continue
                candidate=previous/"checkpoints"/("latest.pt" if job["binding"]=="stationary_reference" else "resume.pt")
                if not candidate.is_file():continue
                try:
                    old_job=json.loads((previous/"job.json").read_text())
                    old_source=json.loads((previous/"provenance.json").read_text())
                except (OSError,ValueError):continue
                if old_job==job and old_source.get("git_commit")==commit:
                    cmd.extend(["--resume-from",str(candidate)])
                    break
        try:
            with (path/"stdout.log").open("w") as out,(path/"stderr.log").open("w") as err:
                rc=subprocess.run(cmd,cwd=ROOT,stdout=out,stderr=err).returncode
            if rc:raise RuntimeError(f"Worker exit code {rc}")
            receipt=validate_artifacts(job,path)
            atomic_json(path/"artifact_validation.json",receipt)
            status.update(state="completed",returncode=rc,end=time.time())
        except BaseException as exc:
            status.update(state="failed",error=repr(exc),end=time.time())
            raise
        finally:atomic_json(path/"status.json",status)
    finally:lock.rmdir()


def preflight(jobs,args):
    # One dataset initialization before workers start; prevents download races.
    from .data import get_data_bank
    from .diagnostic_designs import compile_matched,compile_reconstructed
    if any(j.get("binding")=="stationary_reference" for j in jobs):
        from .stationary_diagnostic import check_data
        check_data(args.data_root,args.download)
    if any(j.get("binding") in ("matched_reference_v1","historical_reconstruction_v1") for j in jobs):
        bank=get_data_bank("cifar100",args.data_root,download=args.download,seed=0)
        for j in jobs:
            if j.get("binding")=="matched_reference_v1":
                compile_matched(j,bank.train.targets,bank.num_classes)
            elif j.get("binding")=="historical_reconstruction_v1":
                compile_reconstructed(j,bank.train.targets,bank.num_classes)


def states(jobs,root):
    return [{"job_id":j["job_id"],"family":j["family"],"state":inspect_job(j,root),
             "binding":j.get("binding"),"blocker":j.get("blocker") if j.get("binding") not in MODULES else None}
            for j in jobs]


def write_status(root,jobs,failures):
    rows=states(jobs,root)
    atomic_json(root/"suite_status.json",{"counts":dict(Counter(r["state"] for r in rows)),
                                         "failures":failures,"jobs":rows})
    tmp=root/"suite_status.csv.tmp"
    with tmp.open("w",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=["job_id","family","state","binding","blocker"])
        writer.writeheader();writer.writerows(rows)
    tmp.replace(root/"suite_status.csv")


def device_list(args):
    import torch
    devices=[f"cuda:{x}" for x in args.gpus] if args.gpus else [args.device]
    if len(set(devices))!=len(devices):raise ValueError("Duplicate devices")
    for device in devices:
        d=torch.device(device)
        if d.type=="cuda":
            if not torch.cuda.is_available() or (d.index or 0)>=torch.cuda.device_count():
                raise RuntimeError(f"Unavailable GPU {device}; refusing CPU fallback")
        elif d.type!="cpu":raise ValueError(f"Unsupported device {device}")
    return devices


def run_suite(jobs,all_jobs,args,root,devices):
    if getattr(args,"hosts",None):
        return run_coordinated_suite(jobs,all_jobs,args,root)
    raise RuntimeError("Local campaign execution is disabled; configure remote hosts via --hosts")


def run_coordinated_suite(jobs,all_jobs,args,root,*,state=None,controller=None):
    """Run the canonical suite through the durable cross-host coordinator."""
    from .diagnostic_coordinator import coordinator_lock
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    lock=root/".suite_active"
    try:lock.mkdir()
    except FileExistsError:raise RuntimeError(f"Active suite lock {lock}; verify workers stopped before removal")
    database=Path(args.coordinator_db).resolve() if args.coordinator_db else root/"coordinator.sqlite3"
    had_database=database.is_file()
    try:
        if shutil.disk_usage(root).free<args.min_disk_gib*1024**3:
            raise RuntimeError("Insufficient free local verification disk space")
        if not had_database and any(root.glob("*/*/attempt_*/status.json")):
            raise RuntimeError("Existing local attempts need reconciliation first; use a new output root for remote coordination")
        head,dirty=source_identity()
        if dirty:raise RuntimeError("Use a clean tracked checkout")
        identity={"git_commit":head,"ledger_sha256":sha_file(LEDGER)}
        identity_file=root/"campaign_identity.json"
        if identity_file.exists() and json.loads(identity_file.read_text())!=identity:
            raise RuntimeError("Campaign source/ledger differs; choose a new --output root")
        if not identity_file.exists():atomic_json(identity_file,identity)
        if state is None or controller is None:
            from .diagnostic_control import _campaign
            from .diagnostic_controller import CampaignController
            control_args=argparse.Namespace(database=str(database),
                allow_reconstruction=args.allow_reconstruction,subset_probes=args.subset_probes)
            state=_campaign(control_args)
            hosts=json.loads(Path(args.hosts).read_text())
            if not isinstance(hosts,dict) or not hosts:raise ValueError("Host configuration must be a nonempty JSON object")
            controller=CampaignController(state,hosts,database.parent/"inputs",root/"verified")

        selected={job["job_id"] for job in jobs if job.get("binding") in MODULES
                 and job.get("status")!="reserved"}
        max_attempts=args.retries+1
        poll_seconds=args.poll_seconds
        failure_notes=[]

        def make_status():
            job_rows={row["job_id"]:row for row in state.job_rows()}
            attempt_rows=state.attempts()
            active={row["job_id"] for row in state.live_attempts()}
            failure_notes.clear()
            rows=[]
            for spec in all_jobs:
                job_id=spec["job_id"]
                row=job_rows[job_id]
                tries=sum(item["job_id"]==job_id for item in attempt_rows)
                value=row["state"]
                if job_id in selected and value not in ("completed",) and tries>=max_attempts and job_id not in active:
                    value="failed"
                    history=[item for item in attempt_rows if item["job_id"]==job_id]
                    failure_notes.append({"job_id":job_id,"attempt_id":history[-1]["attempt_id"] if history else None,
                                          "error":history[-1].get("error") if history else "attempt limit reached"})
                elif spec.get("status")=="reserved":value="reserved"
                elif spec.get("binding") not in MODULES:value="blocked"
                rows.append({"job_id":job_id,"family":spec["family"],"state":value,
                             "binding":spec.get("binding"),"blocker":spec.get("blocker")
                             if value in ("blocked","failed") else None})
            counts=dict(Counter(row["state"] for row in rows))
            atomic_json(root/"suite_status.json",{"counts":counts,"failures":failure_notes,
                "jobs":rows,"coordinator":str(database),"updated_at":time.time()})
            tmp=root/"suite_status.csv.tmp"
            with tmp.open("w",newline="") as handle:
                writer=csv.DictWriter(handle,fieldnames=["job_id","family","state","binding","blocker"])
                writer.writeheader();writer.writerows(rows)
            tmp.replace(root/"suite_status.csv")
            state.snapshot(root/"coordinator_snapshot.json")
            return rows,active

        atomic_json(root/"last_launch.json",{"git_commit":head,"mode":"coordinated_multi_host",
            "selected":sorted(selected),"allow_reconstruction":args.allow_reconstruction,
            "subset_probes":args.subset_probes,"coordinator_database":str(database)})
        if not selected:return 0
        controller_lock=database.with_suffix(".controller.lock")
        while True:
            with coordinator_lock(controller_lock):
                controller.reconcile_all()
                dispatch=controller.dispatch_ready(job_ids=selected,max_attempts=max_attempts)
                rows,active=make_status()
            counts={row["job_id"]:row["state"] for row in rows}
            attempt_counts=Counter(item["job_id"] for item in state.attempts())
            done=all(counts[job_id]=="completed" or
                     (attempt_counts[job_id]>=max_attempts and job_id not in active)
                     for job_id in selected)
            if done:return int(any(counts[job_id]!="completed" for job_id in selected))
            if dispatch["launched"]:
                # Admission is followed by a five-minute progress check before
                # the scheduler can admit another batch.
                with coordinator_lock(controller_lock):controller.reconcile_all()
                baseline={item["attempt_id"]:item.get("worker_progress") or {}
                          for item in state.live_attempts() if item["job_id"] in selected}
                time.sleep(300)
                with coordinator_lock(controller_lock):
                    controller.reconcile_all()
                    current={item["attempt_id"]:item.get("worker_progress") or {}
                             for item in state.live_attempts() if item["job_id"] in selected}
                progressed=any(
                    int(current.get(attempt_id,{}).get("metric_rows",0))>int(progress.get("metric_rows",0))
                    or int(current.get(attempt_id,{}).get("diagnostic_rows",0))>int(progress.get("diagnostic_rows",0))
                    for attempt_id,progress in baseline.items())
                if baseline and not progressed and current:
                    failure_notes.append({"class":"no_observed_training_progress_after_admission",
                                          "attempt_ids":sorted(current),"seconds":300})
                    make_status()
                    return 1
                continue
            incomplete=[job_id for job_id in selected if counts[job_id]!="completed"
                        and not (attempt_counts[job_id]>=max_attempts and job_id not in active)]
            if incomplete and not active and all(
                    dispatch["blocked"].get(job_id)=="no reachable GPU with a measured profile for this binding"
                    for job_id in incomplete) and not dispatch["inventory_errors"]:
                failure_notes.append({"class":"no_measured_host_gpu_profile","job_ids":sorted(incomplete)})
                make_status()
                return 2
            # With no newly admitted work, preserve live attempts and use the
            # requested steady-state observation interval.
            time.sleep(poll_seconds)
    finally:lock.rmdir()


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=["plan","status","preflight","run","resume"])
    p.add_argument("--family");p.add_argument("--wave",type=int);p.add_argument("--job-id")
    p.add_argument("--all",action="store_true")
    p.add_argument("--ready-only",action="store_true")
    p.add_argument("--allow-reconstruction",action="store_true",help="Explicitly allow non-exact historical reference jobs")
    p.add_argument("--subset-probes",action="store_true")
    p.add_argument("--fork-probes",action="store_true",help="Run 12 short fixed-checkpoint branches after validated MC anchors")
    p.add_argument("--output",default="runs/diagnostic_campaign")
    p.add_argument("--data-root",default="data")
    p.add_argument("--device",default="cuda:0")
    p.add_argument("--gpus",nargs="+",type=int)
    p.add_argument("--download",action="store_true")
    p.add_argument("--retries",type=int,default=0)
    p.add_argument("--min-disk-gib",type=float,default=10.)
    p.add_argument("--hosts",help="Use the durable coordinator with a measured multi-host configuration")
    p.add_argument("--coordinator-db",help="SQLite coordinator database; defaults inside --output")
    p.add_argument("--release-decision",help="Commit-pinned release record; defaults to <output>/release_decision.json")
    p.add_argument("--poll-seconds",type=int,default=1800)
    args=p.parse_args(argv)
    if args.retries<0 or args.min_disk_gib<0 or args.poll_seconds<60:p.error("Invalid resource limits or poll interval")
    if args.hosts and args.command not in ("run","resume"):
        p.error("--hosts is supported only for run/resume; plan and preflight remain read-only")
    if args.command in ("run","resume") and not args.hosts:
        p.error("Local campaign execution is disabled; production work must use configured remote hosts")
    if args.all and (args.family or args.wave is not None or args.job_id):p.error("--all cannot be combined with filters")
    root=Path(args.output).resolve()
    all_jobs=effective_jobs(args.allow_reconstruction,args.subset_probes)
    jobs=[j for j in all_jobs if (not args.family or j["family"]==args.family) and
          (args.wave is None or j["wave"]==args.wave) and (not args.job_id or j["job_id"]==args.job_id)]
    if not jobs:p.error("No matching jobs")
    rows=states(jobs,root)
    print(json.dumps({"counts":dict(Counter(s["state"] for s in rows)),"jobs":rows},indent=2),flush=True)
    if args.command in ("plan","status"):return 0
    if any(s["state"]=="blocked" for s in rows) and not args.ready_only:
        print("Unbound historical-fidelity jobs; no training launched. Use --allow-reconstruction or --ready-only.",file=sys.stderr)
        return 2
    jobs=[j for j in jobs if j.get("binding") in MODULES]
    if not jobs:return 0
    if args.command=="preflight":
        preflight(jobs,args);return 0
    from .release_gate import configured_gpu_devices, verify_release_decision
    head,dirty=source_identity()
    if dirty:p.error("Use a clean tracked checkout before a production run")
    job_manifest_sha256=hashlib.sha256(
        json.dumps(all_jobs,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    release_decision=Path(args.release_decision).resolve() if args.release_decision else root/"release_decision.json"
    host_config=json.loads(Path(args.hosts).read_text())
    verify_release_decision(release_decision,
        source_commit=head,ledger_sha256=sha_file(LEDGER),
        job_manifest_sha256=job_manifest_sha256,
        required_bindings={job.get("binding") for job in all_jobs if job.get("binding")},
        required_gpu_devices=configured_gpu_devices(host_config))
    if args.hosts:
        return run_suite(jobs,all_jobs,args,root,[])
    devices=device_list(args)
    return run_suite(jobs,all_jobs,args,root,devices)


if __name__=="__main__":sys.exit(main())
