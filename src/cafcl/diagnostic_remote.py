"""SSH transport for persistent diagnostic workers.

Connection details use the user's SSH config and agent; this module never
stores key material. It starts and observes workers but does not select jobs
or decide that a missing heartbeat permits a retry.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from pathlib import PurePosixPath

from .diagnostic_coordinator import atomic_json, verify_artifact_manifest


_SAFE_REMOTE_PATH = re.compile(r"^[A-Za-z0-9_./-]+$")


class SSHRemoteWorker:
    def __init__(self, target, *, ssh_options=(), scp_options=()):
        if not target or not re.fullmatch(r"[A-Za-z0-9_.@:-]+", target) or target.startswith("-"):
            raise ValueError("SSH target must be one configured host alias or user@host")
        self.target = target
        self.ssh_options = list(ssh_options)
        self.scp_options = list(scp_options)

    @staticmethod
    def _remote_path(path):
        value = str(path)
        path = PurePosixPath(value)
        if (not value.startswith("/") or not _SAFE_REMOTE_PATH.fullmatch(value)
                or ".." in path.parts or "." in path.parts):
            raise ValueError(f"Remote path must be absolute and shell-safe: {value!r}")
        return value

    def _ssh(self, command, *, check=True, capture_output=True):
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
             *self.ssh_options, self.target, command],
            check=check, text=True, capture_output=capture_output, timeout=60,
        )

    def _scp_args(self):
        return ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", *self.scp_options]

    def launch(self, config, job_spec, local_config_dir):
        """Copy immutable inputs and detach one worker; return its remote PID."""
        remote_root = self._remote_path(config["attempt_root"])
        remote_repo = self._remote_path(config["repo_path"])
        remote_config = f"{remote_root}/worker_config.json"
        remote_job = f"{remote_root}/job.json"
        remote_log = f"{remote_root}/worker.log"
        self._ssh("mkdir -p " + shlex.quote(remote_root))
        subprocess.run([*self._scp_args(), str(job_spec),
                        f"{self.target}:{remote_job}"], check=True)
        remote_config_value = dict(config)
        remote_config_value["job_spec"] = remote_job
        config_file = Path(local_config_dir) / f"{config['attempt_id']}.worker_config.json"
        atomic_json(config_file, remote_config_value)
        try:
            subprocess.run([*self._scp_args(), str(config_file),
                            f"{self.target}:{remote_config}"], check=True)
        finally:
            config_file.unlink(missing_ok=True)
        command = "cd {repo} && nohup env PYTHONPATH={pythonpath} {python} " \
                  "-m cafcl.diagnostic_worker --config {config} " \
                  "> {log} 2>&1 < /dev/null & echo $!".format(
                      repo=shlex.quote(remote_repo),
                      pythonpath=shlex.quote(f"{remote_repo}/src"),
                      python=shlex.quote(config["python_path"]),
                      config=shlex.quote(remote_config), log=shlex.quote(remote_log))
        output = self._ssh(command).stdout.strip().splitlines()
        if not output or not output[-1].isdigit():
            raise RuntimeError(f"Remote worker launch returned no PID: {output!r}")
        return int(output[-1]), remote_root

    def read_status(self, attempt_root):
        root = self._remote_path(attempt_root)
        command = "cat " + shlex.quote(f"{root}/worker_status.json")
        result = self._ssh(command, check=False)
        if result.returncode:
            if result.returncode == 1:
                return None
            raise RuntimeError(f"Could not read remote worker status: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def find_worker(self, attempt_id):
        """Find the still-live worker by its attempt-specific config path."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", attempt_id):
            raise ValueError(f"Unsafe attempt ID: {attempt_id!r}")
        result = self._ssh("ps -eo pid=,args=", check=True)
        matches = []
        for line in result.stdout.splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) != 2 or not fields[0].isdigit():
                continue
            command = fields[1]
            executable = Path(command.split(None, 1)[0]).name
            if (executable not in ("grep", "ps", "pgrep")
                    and "cafcl.diagnostic_worker" in command and attempt_id in command):
                matches.append(int(fields[0]))
        return matches

    def collect(self, status, destination, expected_manifest):
        """Copy to a fresh staging directory and verify the complete file set."""
        remote_result = self._remote_path(status["result_dir"])
        destination = Path(destination)
        if destination.exists():
            raise FileExistsError(f"Refusing to overwrite collected result: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = destination.parent / f".{destination.name}.transfer-{time.time_ns()}"
        staging.mkdir()
        try:
            subprocess.run([*self._scp_args(), "-r",
                            f"{self.target}:{remote_result}/.", str(staging)], check=True)
            verify_artifact_manifest(staging, expected_manifest)
            shutil.move(str(staging), str(destination))
        except BaseException:
            # Preserve partial transfers for diagnosis; never treat as a result.
            raise
        return destination
