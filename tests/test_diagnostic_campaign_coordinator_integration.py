from argparse import Namespace

from cafcl import diagnostic_campaign


def test_run_suite_routes_host_config_to_coordinator(tmp_path, monkeypatch):
    jobs = [{"job_id": "A", "family": "FL", "binding": "stationary_reference"}]
    args = Namespace(hosts="hosts.json")
    called = {}

    def coordinated(selected, inventory, parsed_args, root):
        called.update(selected=selected, inventory=inventory, args=parsed_args, root=root)
        return 7

    monkeypatch.setattr(diagnostic_campaign, "run_coordinated_suite", coordinated)
    assert diagnostic_campaign.run_suite(jobs, jobs, args, tmp_path, []) == 7
    assert called["selected"] == jobs
    assert called["root"] == tmp_path


def test_coordinated_suite_persists_queue_state_and_stops_without_profiles(tmp_path, monkeypatch):
    from cafcl.diagnostic_coordinator import CoordinatorState

    jobs = [{"job_id": "A", "family": "FL", "binding": "stationary_reference",
             "status": "planned"},
            {"job_id": "CF-001", "family": "CF", "binding": None,
             "status": "reserved", "blocker": "unspecified"}]
    state = CoordinatorState(tmp_path / "coordinator.sqlite3", {"git_commit": "a" * 40}, jobs)

    class Controller:
        def reconcile_all(self):
            return []

        def dispatch_ready(self, *, job_ids, max_attempts):
            assert job_ids == {"A"}
            assert max_attempts == 1
            return {"launched": [], "inventory_errors": {},
                    "blocked": {"A": "no reachable GPU with a measured profile for this binding"}}

    monkeypatch.setattr(diagnostic_campaign, "source_identity", lambda: ("a" * 40, False))
    args = Namespace(coordinator_db=str(tmp_path / "coordinator.sqlite3"), retries=0,
                     poll_seconds=60, allow_reconstruction=False, subset_probes=False,
                     hosts="hosts.json", min_disk_gib=0)
    result = diagnostic_campaign.run_coordinated_suite(
        jobs, jobs, args, tmp_path / "out", state=state, controller=Controller())
    assert result == 2
    assert (tmp_path / "out" / "suite_status.json").is_file()
    assert (tmp_path / "out" / "coordinator_snapshot.json").is_file()
