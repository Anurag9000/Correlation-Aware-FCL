"""SSH transport for persistent diagnostic workers.

Connection details use the user's SSH config and agent; this module never
stores key material. It starts and observes workers but does not select jobs
or decide that a missing heartbeat permits a retry.
"""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import time
from types import SimpleNamespace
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

    def process_tree_pids(self, root_pid):
        """Return the worker PID and its descendants from the remote process table."""
        root_pid = int(root_pid)
        result = self._ssh("ps -eo pid=,ppid=", check=True)
        parents = {}
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
                parents[int(fields[0])] = int(fields[1])
        descendants = {root_pid} if root_pid in parents else set()
        while True:
            children = {pid for pid, parent in parents.items() if parent in descendants}
            updated = descendants | children
            if updated == descendants:
                return sorted(descendants)
            descendants = updated

    def gpu_inventory(self):
        """Read all device capacities and process VRAM without utilization telemetry."""
        gpu_result = self._ssh(
            "nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,memory.free "
            "--format=csv,noheader,nounits", check=True)
        devices = {}
        for row in csv.reader(gpu_result.stdout.splitlines(), skipinitialspace=True):
            if len(row) != 6:
                continue
            try:
                index = int(row[0].strip())
                total, used, free = (int(row[i].strip()) for i in (3, 4, 5))
            except ValueError:
                continue
            devices[index] = {"index": index, "gpu_uuid": row[1].strip(),
                              "name": row[2].strip(), "total_mib": total,
                              "used_mib": used, "free_mib": free,
                              "process_memory_mib": {}}
        app_result = self._ssh(
            "nvidia-smi --query-compute-apps=gpu_uuid,pid,used_gpu_memory "
            "--format=csv,noheader,nounits", check=False)
        if app_result.returncode == 0:
            for row in csv.reader(app_result.stdout.splitlines(), skipinitialspace=True):
                if len(row) != 3:
                    continue
                try:
                    pid = int(row[1].strip())
                    memory_mib = float(row[2].strip())
                except ValueError:
                    continue
                device = next((d for d in devices.values() if d["gpu_uuid"] == row[0].strip()), None)
                if device is not None:
                    device["process_memory_mib"][str(pid)] = (
                        device["process_memory_mib"].get(str(pid), 0.0) + memory_mib)
        hostname = self._ssh("hostname", check=True).stdout.strip()
        captured_at = time.time()
        for device in devices.values():
            device.update(hostname=hostname, captured_at=captured_at)
        return [devices[index] for index in sorted(devices)]

    def gpu_snapshot(self, gpu_index):
        inventory = {device["index"]: device for device in self.gpu_inventory()}
        try:
            return inventory[int(gpu_index)]
        except KeyError:
            raise RuntimeError(f"Remote GPU index {gpu_index} is absent from nvidia-smi") from None

    def host_resource_snapshot(self, host_name, disk_path, active_attempts=()):
        """Measure host RAM and output-filesystem capacity plus active attempt use.

        PSS is collected for process-tree PIDs supplied by the coordinator. Attempt
        directory sizes are measured without following symlinks, so active output
        is not charged twice when its expected peak is reserved.
        """
        root = self._remote_path(disk_path)
        self._ssh("mkdir -p -- " + shlex.quote(root), check=True)
        pids = sorted({int(pid) for attempt in active_attempts
                       for pid in ([*attempt.get("worker_process_ids", [])] +
                                   ([attempt["worker_pid"]] if attempt.get("worker_pid") else []))
                       if int(pid) > 0})
        dirs = {attempt["attempt_id"]: self._remote_path(attempt["remote_dir"])
                for attempt in active_attempts}
        script = r'''import json, os, sys
root, pids, dirs = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
mem = {}
with open('/proc/meminfo') as f:
    for line in f:
        if line.startswith(('MemTotal:', 'MemAvailable:')):
            k, v = line.split(':', 1); mem[k] = int(v.strip().split()[0]) / 1024.0
pss = {}
for pid in pids:
    try:
        with open('/proc/%s/smaps_rollup' % pid) as f:
            pss[str(pid)] = next(float(line.split()[1]) / 1024.0 for line in f if line.startswith('Pss:'))
    except (OSError, StopIteration, ValueError):
        pass
attempt_bytes = {}
for attempt_id, path in dirs.items():
    total = 0
    try:
        for base, names, files in os.walk(path, followlinks=False):
            names[:] = [n for n in names if not os.path.islink(os.path.join(base, n))]
            for name in files:
                p = os.path.join(base, name)
                try:
                    if not os.path.islink(p): total += os.stat(p, follow_symlinks=False).st_size
                except OSError: pass
    except OSError: pass
    attempt_bytes[attempt_id] = total
st = os.statvfs(root)
print(json.dumps({'ram_total_mib': mem['MemTotal'], 'ram_available_mib': mem['MemAvailable'],
 'process_pss_mib': pss, 'disk_total_bytes': st.f_blocks * st.f_frsize,
 'disk_used_bytes': (st.f_blocks - st.f_bfree) * st.f_frsize,
 'disk_available_bytes': st.f_bavail * st.f_frsize, 'attempt_dir_bytes': attempt_bytes}))'''
        encoded_pids = json.dumps(pids, separators=(",", ":"))
        encoded_dirs = json.dumps(dirs, separators=(",", ":"))
        result = self._ssh("python3 -c " + shlex.quote(script) + " " +
                           shlex.quote(root) + " " + shlex.quote(encoded_pids) + " " +
                           shlex.quote(encoded_dirs), check=True)
        try:
            snapshot = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Remote host resource snapshot returned invalid JSON") from exc
        snapshot.update(host=host_name, captured_at=time.time())
        return snapshot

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


class ParamikoProxyRemoteWorker(SSHRemoteWorker):
    """Password-authenticated worker routed through a configured SSH gateway.

    Host configuration stores only the local inventory path and row label.
    The password is parsed in memory per connection, never placed in process
    arguments, and never written to a campaign artifact.
    """

    def __init__(self, target, *, credential_inventory_path, inventory_label,
                 gateway_host, gateway_user, gateway_key_path, gateway_port=22):
        super().__init__(target)
        match = re.fullmatch(r"(?P<user>[A-Za-z0-9_.-]+)@(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>[0-9]+))?", target)
        if not match:
            raise ValueError("Password-authenticated SSH target must be user@host[:port]")
        self.remote_user = match.group("user")
        self.remote_host = match.group("host")
        self.remote_port = int(match.group("port") or 22)
        self.credential_inventory_path = Path(credential_inventory_path)
        self.inventory_label = str(inventory_label)
        self.gateway_host = str(gateway_host)
        self.gateway_user = str(gateway_user)
        self.gateway_key_path = str(gateway_key_path)
        self.gateway_port = int(gateway_port)

    def _inventory_password(self):
        for line in self.credential_inventory_path.read_text().splitlines():
            if not line.startswith(f"| {self.inventory_label} |"):
                continue
            cells = [part.strip() for part in line.strip("|").split("|")]
            if len(cells) < 4:
                break
            found = re.search(r"\bpassword\s+([^;|]+)", cells[3], re.IGNORECASE)
            if found:
                return found.group(1).strip()
            break
        raise RuntimeError("Configured password inventory row is missing or has no password")

    def _connect(self):
        import paramiko

        gateway = paramiko.SSHClient()
        gateway.load_system_host_keys()
        gateway.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            gateway.connect(self.gateway_host, port=self.gateway_port,
                            username=self.gateway_user, key_filename=self.gateway_key_path,
                            allow_agent=True, look_for_keys=False, timeout=20)
            channel = gateway.get_transport().open_channel(
                "direct-tcpip", (self.remote_host, self.remote_port), ("127.0.0.1", 0), timeout=20)
            remote = paramiko.SSHClient()
            remote.load_system_host_keys()
            remote.set_missing_host_key_policy(paramiko.RejectPolicy())
            remote.connect(self.remote_host, port=self.remote_port, username=self.remote_user,
                           password=self._inventory_password(), sock=channel,
                           allow_agent=False, look_for_keys=False, timeout=30)
            return gateway, remote
        except BaseException:
            gateway.close()
            raise

    def _ssh(self, command, *, check=True, capture_output=True):
        gateway, remote = self._connect()
        try:
            _, stdout, stderr = remote.exec_command(command, timeout=60)
            output = stdout.read().decode(errors="replace")
            error = stderr.read().decode(errors="replace")
            code = stdout.channel.recv_exit_status()
            result = SimpleNamespace(returncode=code,
                                     stdout=output, stderr=error)
        finally:
            remote.close()
            gateway.close()
        if check and result.returncode:
            raise RuntimeError(f"Remote command failed ({result.returncode}): {result.stderr.strip()}")
        return result

    def launch(self, config, job_spec, local_config_dir):
        remote_root = self._remote_path(config["attempt_root"])
        remote_repo = self._remote_path(config["repo_path"])
        remote_config = f"{remote_root}/worker_config.json"
        remote_job = f"{remote_root}/job.json"
        remote_log = f"{remote_root}/worker.log"
        remote_config_value = dict(config)
        remote_config_value["job_spec"] = remote_job
        gateway, remote = self._connect()
        try:
            _, stdout, stderr = remote.exec_command("mkdir -p -- " + shlex.quote(remote_root), timeout=60)
            code = stdout.channel.recv_exit_status()
            if code:
                raise RuntimeError(f"Could not create remote attempt directory ({code})")
            sftp = remote.open_sftp()
            try:
                sftp.put(str(job_spec), remote_job)
                with sftp.file(remote_config + ".tmp", "w") as stream:
                    stream.write(json.dumps(remote_config_value, sort_keys=True) + "\n")
                sftp.rename(remote_config + ".tmp", remote_config)
            finally:
                sftp.close()
            command = "cd {repo} && nohup env PYTHONPATH={pythonpath} {python} " \
                      "-m cafcl.diagnostic_worker --config {config} " \
                      "> {log} 2>&1 < /dev/null & echo $!".format(
                          repo=shlex.quote(remote_repo),
                          pythonpath=shlex.quote(f"{remote_repo}/src"),
                          python=shlex.quote(config["python_path"]),
                          config=shlex.quote(remote_config), log=shlex.quote(remote_log))
            _, stdout, stderr = remote.exec_command(command, timeout=60)
            code = stdout.channel.recv_exit_status()
            output = stdout.read().decode(errors="replace").strip().splitlines()
            if code or not output or not output[-1].isdigit():
                raise RuntimeError("Remote worker launch returned no PID")
            return int(output[-1]), remote_root
        finally:
            remote.close()
            gateway.close()

    def collect(self, status, destination, expected_manifest):
        remote_result = self._remote_path(status["result_dir"])
        destination = Path(destination)
        if destination.exists():
            raise FileExistsError(f"Refusing to overwrite collected result: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = destination.parent / f".{destination.name}.transfer-{time.time_ns()}"
        staging.mkdir()
        gateway, remote = self._connect()
        try:
            sftp = remote.open_sftp()

            def copy_tree(source, target):
                target.mkdir(parents=True, exist_ok=True)
                for item in sftp.listdir_attr(source):
                    source_item = f"{source}/{item.filename}"
                    target_item = target / item.filename
                    mode = item.st_mode
                    if stat.S_ISLNK(mode):
                        raise RuntimeError("Refusing symlink in remote result artifact")
                    if stat.S_ISDIR(mode):
                        copy_tree(source_item, target_item)
                    elif stat.S_ISREG(mode):
                        sftp.get(source_item, str(target_item))
                    else:
                        raise RuntimeError("Refusing special file in remote result artifact")

            try:
                copy_tree(remote_result, staging)
            finally:
                sftp.close()
        finally:
            remote.close()
            gateway.close()
        verify_artifact_manifest(staging, expected_manifest)
        shutil.move(str(staging), str(destination))
        return destination
