from subprocess import CompletedProcess

import pytest

from cafcl.diagnostic_remote import SSHRemoteWorker


def test_remote_paths_and_targets_reject_shell_unsafe_values():
    with pytest.raises(ValueError, match="target"):
        SSHRemoteWorker("host;touch /tmp/nope")
    worker = SSHRemoteWorker("cafcl-host")
    with pytest.raises(ValueError, match="absolute and shell-safe"):
        worker._remote_path("/tmp/run;touch")
    with pytest.raises(ValueError, match="absolute and shell-safe"):
        worker._remote_path("/tmp/../outside")


def test_find_worker_matches_attempt_specific_worker_only(monkeypatch):
    worker = SSHRemoteWorker("cafcl-host")
    monkeypatch.setattr(worker, "_ssh", lambda command, **kwargs: CompletedProcess(
        ["ssh"], 0,
        "100 python -m cafcl.diagnostic_worker --config /runs/A.attempt_0001/worker_config.json\n"
        "101 python -m cafcl.diagnostic_worker --config /runs/B.attempt_0002/worker_config.json\n"
        "102 grep cafcl.diagnostic_worker A.attempt_0001\n", ""))
    assert worker.find_worker("A.attempt_0001") == [100]


def test_find_worker_rejects_unsafe_attempt_id():
    worker = SSHRemoteWorker("cafcl-host")
    with pytest.raises(ValueError, match="Unsafe attempt ID"):
        worker.find_worker("A;rm -rf")
