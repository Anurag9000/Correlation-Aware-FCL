"""Durable local state for a cross-host diagnostic campaign coordinator.

The database is the authoritative claim and attempt ledger. Remote workers are
never rescheduled while their state is unknown; a controller restart must
reconcile their durable status before admitting a retry.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time


LIVE_STATES = ("claimed", "running", "unknown", "collecting")
GPU_RESERVED_STATES = ("claimed", "running", "unknown")
TERMINAL_STATES = ("completed", "failed")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def sha_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def coordinator_lock(path):
    """Single-controller lock for one local coordinator directory."""
    import fcntl

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Coordinator is already active: {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class CoordinatorState:
    """SQLite-backed campaign claims, reservations, attempts and receipts."""

    def __init__(self, database, identity, jobs):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.identity = dict(identity)
        job_list = [dict(job) for job in jobs]
        self.jobs = {job["job_id"]: job for job in job_list}
        if len(self.jobs) != len(job_list):
            raise ValueError("Duplicate stable job IDs")
        for job_id, job in self.jobs.items():
            if Path(job_id).name != job_id or job_id in (".", ".."):
                raise ValueError(f"Unsafe job ID: {job_id!r}")
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialize(self):
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS campaign (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    identity_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    signature TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(job_id),
                    attempt_no INTEGER NOT NULL,
                    host TEXT NOT NULL,
                    gpu_uuid TEXT NOT NULL,
                    gpu_index INTEGER NOT NULL,
                    remote_dir TEXT NOT NULL,
                    worker_pid INTEGER,
                    worker_process_ids_json TEXT NOT NULL DEFAULT '[]',
                    worker_progress_json TEXT NOT NULL DEFAULT '{}',
                    state TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    heartbeat_at REAL,
                    exit_code INTEGER,
                    artifact_manifest_json TEXT,
                    resource_profile_json TEXT NOT NULL DEFAULT '{}',
                    local_result_dir TEXT,
                    error TEXT,
                    UNIQUE(job_id, attempt_no)
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    job_id TEXT NOT NULL,
                    attempt_id TEXT,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_live_attempt_per_job
                    ON attempts(job_id)
                    WHERE state IN ('claimed','running','unknown','collecting');
            """)
            old_gpu_index = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                                       ("one_live_attempt_per_gpu",)).fetchone()
            if old_gpu_index:
                db.execute("DROP INDEX one_live_attempt_per_gpu")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(attempts)")}
            if "resource_profile_json" not in columns:
                db.execute("ALTER TABLE attempts ADD COLUMN resource_profile_json TEXT NOT NULL DEFAULT '{}'")
            if "worker_process_ids_json" not in columns:
                db.execute("ALTER TABLE attempts ADD COLUMN worker_process_ids_json TEXT NOT NULL DEFAULT '[]'")
            if "worker_progress_json" not in columns:
                db.execute("ALTER TABLE attempts ADD COLUMN worker_progress_json TEXT NOT NULL DEFAULT '{}'")
            identity_json = canonical_json(self.identity)
            prior = db.execute("SELECT identity_json FROM campaign WHERE singleton=1").fetchone()
            if prior and prior["identity_json"] != identity_json:
                raise RuntimeError("Campaign source, ledger, or execution options changed; use a new coordinator root")
            campaign_existed = prior is not None
            if not prior:
                db.execute("INSERT INTO campaign VALUES(1,?,?)", (identity_json, time.time()))
            existing_ids = {row["job_id"] for row in db.execute("SELECT job_id FROM jobs")}
            if campaign_existed and existing_ids != set(self.jobs):
                raise RuntimeError("Stable job inventory changed; use a new coordinator root")
            for job_id, job in self.jobs.items():
                signature = digest(job)
                encoded = canonical_json(job)
                prior_job = db.execute("SELECT signature FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                if prior_job and prior_job["signature"] != signature:
                    raise RuntimeError(f"Stable job specification changed: {job_id}")
                if not prior_job:
                    initial = ("reserved" if job.get("status") == "reserved"
                               else ("blocked_spec" if not job.get("binding") else "ready"))
                    db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                               (job_id, signature, encoded, initial, time.time()))
                    self._event(db, job_id, None, None, initial,
                                {"observation": "job registered", "signature": signature}, time.time())

    def claim(self, job_id, host, gpu_uuid, gpu_index, remote_dir, resource_profile):
        """Atomically reserve one job and its measured host/GPU resources."""
        if job_id not in self.jobs:
            raise KeyError(job_id)
        if not host or not gpu_uuid or int(gpu_index) < 0:
            raise ValueError("A claim requires a host, physical GPU UUID, and nonnegative index")
        if not isinstance(resource_profile, dict):
            raise ValueError("A fresh VRAM snapshot and measured peak profile are required for every claim")
        snapshot = resource_profile.get("snapshot")
        if (not isinstance(snapshot, dict) or snapshot.get("host") != host
                or snapshot.get("gpu_uuid") != gpu_uuid or int(snapshot.get("index", -1)) != int(gpu_index)):
            raise ValueError("VRAM snapshot identity does not match the claimed host/GPU")
        host_snapshot = resource_profile.get("host_snapshot")
        if not isinstance(host_snapshot, dict) or host_snapshot.get("host") != host:
            raise ValueError("Fresh host RAM/disk snapshot identity does not match the claimed host")
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row["state"] not in ("ready", "failed"):
                raise RuntimeError(f"Job cannot be claimed from state {row['state']}: {job_id}")
            from .resource_admission import evaluate_gpu_candidate
            marks = ",".join("?" for _ in GPU_RESERVED_STATES)
            active_rows = db.execute(
                f"SELECT * FROM attempts WHERE host=? AND gpu_uuid=? AND state IN ({marks})",
                (host, gpu_uuid, *GPU_RESERVED_STATES),
            ).fetchall()
            active_attempts = [self._attempt_dict(item) for item in active_rows]
            decision = evaluate_gpu_candidate(
                snapshot, active_attempts,
                resource_profile.get("peak_profile"),
                resource_profile.get("safety_margin_mib", 0),
            )
            if not decision["admitted"]:
                raise RuntimeError(f"GPU admission denied for {job_id}: {decision['reason']}; "
                                   f"details={decision}")
            host_rows = db.execute(
                f"SELECT * FROM attempts WHERE host=? AND state IN ({','.join('?' for _ in LIVE_STATES)})",
                (host, *LIVE_STATES),
            ).fetchall()
            host_attempts = [self._attempt_dict(item) for item in host_rows]
            from .resource_admission import evaluate_host_candidate
            host_decision = evaluate_host_candidate(
                host_snapshot, host_attempts, resource_profile["peak_profile"])
            if not host_decision["admitted"]:
                raise RuntimeError(f"Host admission denied for {job_id}: {host_decision['reason']}; "
                                   f"details={host_decision}")
            decision["host"] = host_decision
            attempt_no = db.execute("SELECT COALESCE(MAX(attempt_no),0)+1 FROM attempts WHERE job_id=?",
                                    (job_id,)).fetchone()[0]
            attempt_id = f"{job_id}.attempt_{attempt_no:04d}"
            try:
                db.execute("""INSERT INTO attempts
                    (attempt_id,job_id,attempt_no,host,gpu_uuid,gpu_index,remote_dir,state,started_at,updated_at,
                     resource_profile_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (attempt_id, job_id, attempt_no, host, gpu_uuid, int(gpu_index),
                     str(remote_dir), "claimed", now, now, canonical_json(resource_profile)))
            except sqlite3.IntegrityError as exc:
                raise RuntimeError("Job or physical GPU already has an active claim") from exc
            db.execute("UPDATE jobs SET state='claimed',updated_at=? WHERE job_id=?", (now, job_id))
            self._event(db, job_id, attempt_id, row["state"], "claimed", {
                "host": host, "gpu_uuid": gpu_uuid, "gpu_index": int(gpu_index),
                "remote_dir": str(remote_dir), "attempt_no": attempt_no,
                "resource_profile": resource_profile, "admission": decision,
            }, now)
            db.execute("COMMIT")
        return self.attempt(attempt_id)

    def set_remote_dir(self, attempt_id, remote_dir):
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            if row["state"] != "claimed":
                raise RuntimeError(f"Remote path can only be pinned before launch: {attempt_id}")
            db.execute("UPDATE attempts SET remote_dir=?,updated_at=? WHERE attempt_id=?",
                       (str(remote_dir), now, attempt_id))
            self._event(db, row["job_id"], attempt_id, "claimed", "claimed",
                        {"remote_dir_pinned": str(remote_dir)}, now)
            db.execute("COMMIT")

    def set_worker_process_ids(self, attempt_id, process_ids):
        process_ids = sorted({int(pid) for pid in process_ids if int(pid) > 0})
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            if row["state"] not in GPU_RESERVED_STATES:
                raise RuntimeError(f"Cannot update GPU worker process set in state {row['state']}")
            db.execute("UPDATE attempts SET worker_process_ids_json=?,updated_at=? WHERE attempt_id=?",
                       (canonical_json(process_ids), now, attempt_id))
            self._event(db, row["job_id"], attempt_id, row["state"], row["state"],
                        {"worker_process_ids": process_ids}, now)
            db.execute("COMMIT")

    def set_worker_progress(self, attempt_id, progress):
        encoded = canonical_json(progress)
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,state,worker_progress_json FROM attempts WHERE attempt_id=?",
                             (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            if row["state"] not in GPU_RESERVED_STATES:
                db.execute("COMMIT")
                return False
            if row["worker_progress_json"] == encoded:
                db.execute("COMMIT")
                return False
            db.execute("UPDATE attempts SET worker_progress_json=?,updated_at=? WHERE attempt_id=?",
                       (encoded, now, attempt_id))
            self._event(db, row["job_id"], attempt_id, row["state"], row["state"],
                        {"worker_progress": progress}, now)
            db.execute("COMMIT")
        return True

    def transition(self, attempt_id, state, *, worker_pid=None, remote_dir=None, heartbeat_at=None,
                   exit_code=None, artifact_manifest=None, local_result_dir=None, error=None):
        if state not in (*LIVE_STATES, *TERMINAL_STATES):
            raise ValueError(f"Invalid attempt state: {state}")
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if attempt is None:
                raise KeyError(attempt_id)
            if attempt["state"] in TERMINAL_STATES:
                if attempt["state"] == state:
                    db.execute("COMMIT")
                    return self.attempt(attempt_id)
                raise RuntimeError(f"Terminal attempt cannot transition: {attempt_id} {attempt['state']} -> {state}")
            allowed = {
                "claimed": {"running", "unknown", "collecting", "failed"},
                "running": {"unknown", "collecting", "failed"},
                "unknown": {"running", "collecting", "failed"},
                "collecting": {"unknown", "completed", "failed"},
            }
            if state not in allowed.get(attempt["state"], set()):
                raise RuntimeError(f"Invalid attempt transition: {attempt_id} {attempt['state']} -> {state}")
            if state == "completed" and (not local_result_dir or artifact_manifest is None):
                raise ValueError("Completion requires a verified local result directory and artifact manifest")
            if state == "completed":
                if not Path(local_result_dir).is_dir() or not artifact_manifest:
                    raise ValueError("Completion receipt must reference a present result directory and nonempty manifest")
                for rel, record in artifact_manifest.items():
                    if (not isinstance(record, dict)
                            or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("sha256", "")))
                            or int(record.get("size_bytes", -1)) < 0):
                        raise ValueError(f"Invalid artifact receipt record: {rel}")
                verify_artifact_manifest(local_result_dir, artifact_manifest)
            manifest = canonical_json(artifact_manifest) if artifact_manifest is not None else None
            db.execute("""UPDATE attempts SET state=?,updated_at=?,worker_pid=COALESCE(?,worker_pid),
                remote_dir=COALESCE(?,remote_dir),heartbeat_at=COALESCE(?,heartbeat_at),exit_code=COALESCE(?,exit_code),
                artifact_manifest_json=COALESCE(?,artifact_manifest_json),
                local_result_dir=COALESCE(?,local_result_dir),error=COALESCE(?,error)
                WHERE attempt_id=?""",
                (state, now, worker_pid, remote_dir, heartbeat_at, exit_code, manifest,
                 local_result_dir, error, attempt_id))
            job_state = "completed" if state == "completed" else ("ready" if state == "failed" else state)
            db.execute("UPDATE jobs SET state=?,updated_at=? WHERE job_id=?",
                       (job_state, now, attempt["job_id"]))
            payload = {"worker_pid": worker_pid, "heartbeat_at": heartbeat_at,
                       "exit_code": exit_code, "artifact_manifest": artifact_manifest,
                       "local_result_dir": local_result_dir, "error": error}
            self._event(db, attempt["job_id"], attempt_id, attempt["state"], state, payload, now)
            db.execute("COMMIT")
        return self.attempt(attempt_id)

    @staticmethod
    def _event(db, job_id, attempt_id, from_state, to_state, payload, created_at):
        db.execute("INSERT INTO events(created_at,job_id,attempt_id,from_state,to_state,payload_json) "
                   "VALUES(?,?,?,?,?,?)",
                   (created_at, job_id, attempt_id, from_state, to_state, canonical_json(payload)))

    def events(self, job_id=None):
        with self._connect() as db:
            if job_id is None:
                rows = db.execute("SELECT * FROM events ORDER BY event_id").fetchall()
            else:
                rows = db.execute("SELECT * FROM events WHERE job_id=? ORDER BY event_id", (job_id,)).fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value["payload"] = json.loads(value.pop("payload_json"))
            result.append(value)
        return result

    def note(self, attempt_id, message, payload=None):
        """Append an observation without changing attempt or reservation state."""
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            self._event(db, row["job_id"], attempt_id, row["state"], row["state"],
                        {"observation": message, **(payload or {})}, now)
            db.execute("UPDATE attempts SET updated_at=? WHERE attempt_id=?", (now, attempt_id))
            db.execute("COMMIT")

    def attempt(self, attempt_id):
        with self._connect() as db:
            row = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt_dict(row) if row else None

    @staticmethod
    def _attempt_dict(row):
        value = dict(row)
        for key in ("artifact_manifest_json", "resource_profile_json", "worker_process_ids_json",
                    "worker_progress_json"):
            raw = value.pop(key)
            output_key = key.removesuffix("_json")
            value[output_key] = json.loads(raw) if raw else None
        return value

    def attempts(self, job_id=None):
        with self._connect() as db:
            if job_id is None:
                rows = db.execute("SELECT * FROM attempts ORDER BY job_id,attempt_no").fetchall()
            else:
                rows = db.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY attempt_no", (job_id,)).fetchall()
        return [self._attempt_dict(row) for row in rows]

    def live_attempts(self):
        with self._connect() as db:
            marks = ",".join("?" for _ in LIVE_STATES)
            rows = db.execute(f"SELECT * FROM attempts WHERE state IN ({marks}) ORDER BY started_at",
                              LIVE_STATES).fetchall()
        return [self._attempt_dict(row) for row in rows]

    def job_rows(self):
        with self._connect() as db:
            rows = db.execute("SELECT * FROM jobs ORDER BY job_id").fetchall()
        return [dict(row) for row in rows]

    def campaign_identity(self):
        with self._connect() as db:
            row = db.execute("SELECT identity_json FROM campaign WHERE singleton=1").fetchone()
        return json.loads(row["identity_json"])

    def ready_jobs(self):
        with self._connect() as db:
            return [row["job_id"] for row in db.execute(
                "SELECT job_id FROM jobs WHERE state IN ('ready','failed') ORDER BY job_id")]

    def snapshot(self, path):
        with self._connect() as db:
            campaign = db.execute("SELECT * FROM campaign WHERE singleton=1").fetchone()
        atomic_json(path, {
            "identity": json.loads(campaign["identity_json"]),
            "jobs": self.job_rows(),
            "attempts": self.attempts(),
            "written_at": time.time(),
        })


def artifact_manifest(root):
    """Return sorted SHA-256 and byte count for every regular artifact file."""
    root = Path(root)
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Artifact tree contains a symlink: {path}")
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = {"sha256": sha_file(path), "size_bytes": path.stat().st_size}
    if not result:
        raise ValueError("Artifact tree is empty")
    return result


def verify_artifact_manifest(root, manifest):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"Artifact root is not a regular directory: {root}")
    expected = dict(manifest)
    for rel in expected:
        rel_path = Path(rel)
        if (not rel or "\\" in rel or rel_path.is_absolute()
                or ".." in rel_path.parts or "." in rel_path.parts):
            raise ValueError(f"Unsafe artifact path: {rel}")
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Artifact tree contains a symlink: {path}")
    actual_names = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if set(expected) != actual_names:
        raise ValueError("Transferred artifact file set differs from remote receipt")
    for rel, record in expected.items():
        path = root / rel
        if path.is_symlink() or path.stat().st_size != int(record["size_bytes"]):
            raise ValueError(f"Artifact size or type mismatch: {rel}")
        if sha_file(path) != record["sha256"]:
            raise ValueError(f"Artifact checksum mismatch: {rel}")
    return True
