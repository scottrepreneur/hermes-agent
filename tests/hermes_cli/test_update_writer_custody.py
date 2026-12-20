"""Production restart owner must retain writers after they disappear from discovery."""
from types import SimpleNamespace

import pytest

from hermes_cli import writer_quiesce as writers
from hermes_cli import update_cmd_fleet as fleet


@pytest.fixture
def restart_probe(monkeypatch, tmp_path):
    import hermes_cli.gateway as gateway
    import hermes_cli.main_dashboard as dashboard
    import hermes_cli.dashboard_procs as procs
    import hermes_cli.update_host_obligation as host
    import hermes_cli.update_receipt as receipt
    import hermes_cli.update_stage as stage
    import hermes_cli.update_cmd as update

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(stage, "publish_stage", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "is_macos", lambda: False)
    monkeypatch.setattr(gateway, "find_gateway_pids", lambda **k: [])
    monkeypatch.setattr(fleet, "_idle_on_demand_gateways", lambda pids: set())
    monkeypatch.setattr(fleet, "_restart_identity_sha", lambda: "synthetic-sha")
    monkeypatch.setattr(fleet, "_restart_manual_gateways", lambda *a: None)
    monkeypatch.setattr(fleet, "_force_kill_stuck_gateways", lambda *a: None)
    monkeypatch.setattr(procs, "_lock_owned_serve_pids", lambda: set())
    monkeypatch.setattr(procs, "_exclude_pids_from_env", lambda: set())
    monkeypatch.setattr(writers, "wait_for_quiesce", lambda *a, **k: [])
    monkeypatch.setattr(update, "_surviving_pre_update_serve_runtimes", lambda plan: [])
    monkeypatch.setattr(update, "_recover_gateway_restart_after_abort", lambda *a, **k: {})
    monkeypatch.setattr(update, "_abort_recovery_is_complete", lambda **k: True)
    monkeypatch.setattr(update, "_warn_stale_serve_runtimes", lambda *a: None)
    monkeypatch.setattr(fleet, "_surviving_gateway_pids_after_failed_restart", lambda: [])
    state = SimpleNamespace(live=[], stopped=[], spawned=[], units=[], receipts=[], stamps=[], order=[])
    monkeypatch.setattr(writers, "build_writer_registry", lambda: list(state.live))

    def stop(writer):
        state.order.append("stop")
        state.stopped.append(writer)
        state.live.remove(writer)  # no later live-backend scan can find the stopped record
        return True

    monkeypatch.setattr(writers, "_kill_writer", stop)
    monkeypatch.setattr(dashboard, "_try_restart_systemd_service", lambda unit, cg: state.units.append((unit, cg)) or True)
    monkeypatch.setattr(fleet, "_wait_for_service_active", lambda *a, **k: True)
    monkeypatch.setattr(dashboard, "_respawn_dashboard_processes", lambda cmds: state.spawned.extend(cmds) or [])
    monkeypatch.setattr(receipt, "_code_identity", lambda **k: {})
    state.receipt = receipt.UpdateReceipt()
    def record_restart(**kwargs):
        state.receipt.gateway_restart_result(**kwargs)  # enforce the real receipt schema
        state.receipts.append(dict(state.receipt.data["gateway_restart"]))
    monkeypatch.setattr(receipt, "record_gateway_restart", record_restart)
    monkeypatch.setattr(receipt, "record_fact", state.receipt.fact)
    monkeypatch.setattr(host, "mark_host_restart_completed", lambda sha: state.stamps.append(sha))

    def restart_units(*a, **k):
        state.order.append("gateway")
        assert not state.live

    monkeypatch.setattr(fleet, "_restart_systemd_gateway_units", restart_units)
    return state


@pytest.mark.parametrize("abort", [False, True])
@pytest.mark.parametrize("unit_owned", [False, True])
def test_production_restart_recovers_disappearing_writer(restart_probe, monkeypatch, tmp_path, abort, unit_owned):
    state = restart_probe
    argv = ["/synthetic/python with spaces", "-m", "hermes_cli.main", "serve", "--port", "9123"]
    record = writers.WriterRecord(
        kind="serve", profile="default", pid=987654, create_time=123.5,
        home=str(tmp_path), supervisor="systemd" if unit_owned else "manual",
        unit="hermes-serve.service" if unit_owned else None,
        cgroup="/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-serve.service" if unit_owned else None,
        detail={"argv": argv},
    )
    state.live.append(record)
    if abort:
        def fail(*a, **k):
            state.order.append("gateway")
            raise RuntimeError("synthetic phase abort")
        monkeypatch.setattr(fleet, "_restart_systemd_gateway_units", fail)
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert state.stopped == [record]
    assert state.order == ["stop", "gateway"]
    assert state.units == ([(record.unit, record.cgroup)] if unit_owned else [])
    assert state.spawned == ([] if unit_owned else [argv])
    assert result.stopped_writers == [record]
    assert result.unrecovered_writers == []
    assert result.killed_pids == set()  # writer stops do not predict gateway matrix rows
    assert result.incomplete is False
    assert state.receipt.data["writer_quiesce"]["stopped_writers"][0]["home"] == str(tmp_path)
    assert state.stamps == ["synthetic-sha"]
    if abort:
        assert state.receipts[-1]["phase_error"] == "synthetic phase abort"
        assert "fresh_recovery" in state.receipts[-1]


@pytest.mark.parametrize("abort", [False, True])
def test_production_restart_retains_unresolved_writer_obligation(restart_probe, monkeypatch, tmp_path, abort):
    import hermes_cli.main_dashboard as dashboard
    state = restart_probe
    record = writers.WriterRecord("dashboard", "default", 987654, home=str(tmp_path),
                                  detail={"argv": ["hermes", "dashboard", "--port", "9123"]})
    state.live.append(record)
    monkeypatch.setattr(dashboard, "_respawn_dashboard_processes", lambda commands: commands)
    if abort:
        monkeypatch.setattr(fleet, "_restart_manual_gateways", lambda *a: (_ for _ in ()).throw(RuntimeError("abort")))
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert result.incomplete is True
    assert result.unrecovered_writers == [record]
    assert state.stamps == []
    assert state.receipts[-1]["incomplete"] is True
    assert state.receipt.data["writer_quiesce"]["unrecovered_writers"][0]["detail"] == record.detail
    assert any("987654" in error for error in result.phase_errors)


def test_pre_quiesce_respects_ownership_before_stop(restart_probe, monkeypatch, tmp_path):
    import hermes_cli.dashboard_procs as procs
    state = restart_probe
    monkeypatch.setattr(procs, "_exclude_pids_from_env", lambda: {906})
    monkeypatch.setattr(procs, "_lock_owned_serve_pids", lambda: {907})
    for pid, supervisor, home, argv in [
        (901, "desktop", str(tmp_path), ["hermes", "serve"]),
        (902, "desktop-ssh", str(tmp_path), ["hermes", "serve"]),
        (903, "manual", str(tmp_path / "foreign"), ["hermes", "serve"]),
        (904, "manual", None, ["hermes", "serve"]),
        (905, "manual", str(tmp_path), ["hermes", "serve", "--port", "0"]),
        (906, "manual", str(tmp_path), ["hermes", "serve"]),
        (907, "manual", str(tmp_path), ["hermes", "serve"]),
        (908, "manual", str(tmp_path), ["hermes", "serve", "--ssh-session-token-file", "/synthetic/token"]),
    ]:
        state.live.append(writers.WriterRecord("serve", "default", pid, home=home,
                                               supervisor=supervisor, detail={"argv": argv}))
    out = fleet._GatewayRestartOutcome(False, [], [], [], [], [], [], set())
    assert fleet._pre_quiesce_non_gateway_writers(out) is True
    assert state.stopped == []


def test_start_writers_does_not_coalesce_scoped_units(monkeypatch):
    import hermes_cli.main_dashboard as dashboard
    calls = []
    monkeypatch.setattr(dashboard, "_try_restart_systemd_service", lambda unit, cg: calls.append((unit, cg)) or True)
    monkeypatch.setattr(fleet, "_wait_for_service_active", lambda *a, **k: True)
    records = [writers.WriterRecord("serve", "default", pid, unit="hermes-serve.service", cgroup=cg)
               for pid, cg in [(901, "/system.slice/hermes-serve.service"),
                               (902, "/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-serve.service")]]
    assert writers.start_writers(records) == []
    assert calls == [(w.unit, w.cgroup) for w in records]


def test_settled_scoped_writer_is_not_restarted_twice(restart_probe, monkeypatch, tmp_path):
    state = restart_probe
    record = writers.WriterRecord("serve", "default", 901, home=str(tmp_path),
                                  unit="hermes-serve.service", supervisor="systemd",
                                  cgroup="/system.slice/hermes-serve.service")
    state.live.append(record)
    def settled(services, failed, scoped, *a):
        services.append("hermes-serve")
        scoped.add("system/hermes-serve")
    monkeypatch.setattr(fleet, "_restart_systemd_gateway_units", settled)
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert result.stopped_writers == [record]
    assert result.unrecovered_writers == []
    assert not result.incomplete
    assert state.units == []


def test_previously_restarted_unit_stopped_by_barrier_is_not_assumed_live(restart_probe, monkeypatch, tmp_path):
    state = restart_probe
    record = writers.WriterRecord("serve", "default", 901, home=str(tmp_path),
                                  unit="hermes-serve.service", supervisor="systemd",
                                  cgroup="/system.slice/hermes-serve.service")
    state.live.append(record)
    def previously_settled(services, failed, scoped, *args):
        scoped.add("system/hermes-serve")
    monkeypatch.setattr(fleet, "_restart_systemd_gateway_units", previously_settled)
    activity = iter([False, True])  # the barrier stopped the formerly restarted unit
    monkeypatch.setattr(fleet, "_wait_for_service_active", lambda *a, **k: next(activity))
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert state.units == [(record.unit, record.cgroup)]
    assert result.unrecovered_writers == []
    assert not result.incomplete


def test_unit_restart_returning_zero_is_not_recovery(monkeypatch):
    import hermes_cli.main_dashboard as dashboard
    monkeypatch.setattr(dashboard, "_try_restart_systemd_service", lambda *a: True)
    monkeypatch.setattr(fleet, "_wait_for_service_active", lambda *a, **k: False)
    record = writers.WriterRecord("serve", "default", 901, unit="hermes-serve.service",
                                  cgroup="/system.slice/hermes-serve.service")
    assert writers.start_writers([record]) == [record]


def test_probe_exception_restores_successful_stops_and_refuses(restart_probe, monkeypatch, tmp_path):
    state = restart_probe
    record = writers.WriterRecord("serve", "default", 901, home=str(tmp_path),
                                  detail={"argv": ["hermes", "serve", "--port", "9123"]})
    state.live.append(record)
    def fail_probe(*a, **k):
        raise RuntimeError("synthetic probe failure")
    monkeypatch.setattr(writers, "wait_for_quiesce", fail_probe)
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert result.incomplete
    assert state.order == ["stop"]
    assert state.spawned == [record.detail["argv"]]
    assert result.stopped_writers == [record]
    assert result.unrecovered_writers == []
    assert state.stamps == []


def test_partial_stop_retains_only_successful_stop_custody(restart_probe, monkeypatch, tmp_path):
    state = restart_probe
    records = [writers.WriterRecord("serve", "default", pid, home=str(tmp_path),
                                    detail={"argv": ["hermes", "serve", "--port", str(port)]})
               for pid, port in [(901, 9123), (902, 9124)]]
    state.live.extend(records)
    monkeypatch.setattr(writers, "_kill_writer", lambda w: w.pid == 901)
    result = fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert result.incomplete
    assert result.stopped_writers == records[:1]
    assert state.spawned == [records[0].detail["argv"]]
    assert result.unrecovered_writers == []
    assert state.order == []  # no gateway restart over a failed stop


@pytest.mark.parametrize("point", ["probe", "between-stops", "after-stop"])
@pytest.mark.parametrize("recover", [False, True])
def test_interrupt_recovers_incremental_stop_custody(restart_probe, monkeypatch, tmp_path, point, recover):
    import hermes_cli.main_dashboard as dashboard
    state = restart_probe
    records = [writers.WriterRecord("serve", "default", pid, home=str(tmp_path), create_time=123.5,
                                    unit=f"synthetic-{pid}.service", cgroup=f"/system.slice/synthetic-{pid}.service",
                                    detail={"argv": ["hermes", "serve", "--port", str(port)]})
               for pid, port in [(901, 9123), (902, 9124)]]
    state.live.extend(records)
    original_stop = writers._kill_writer
    def interrupting_stop(writer):
        if point == "between-stops" and writer == records[1]:
            raise KeyboardInterrupt("synthetic between stops")
        result = original_stop(writer)
        if point == "after-stop" and writer == records[1]:
            raise KeyboardInterrupt("synthetic stop acknowledgement lost")
        return result
    def probe(*a, **k):
        raise KeyboardInterrupt("synthetic quiesce interrupt")
    monkeypatch.setattr(writers, "_kill_writer", interrupting_stop)
    monkeypatch.setattr(writers, "_pid_alive_matches", lambda pid, birth: any(w.pid == pid for w in state.live))
    monkeypatch.setattr(writers, "wait_for_quiesce", probe)
    attempts = []
    def restart(unit, cgroup):
        attempts.append(unit)
        return recover
    monkeypatch.setattr(dashboard, "_try_restart_systemd_service", restart)
    with pytest.raises(KeyboardInterrupt, match="synthetic"):
        fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    stopped = records[:1] if point == "between-stops" else records
    assert state.stopped == stopped
    assert attempts == [w.unit for w in stopped]
    custody = state.receipt.data["writer_quiesce"]
    assert [w["pid"] for w in custody["stopped_writers"]] == [w.pid for w in stopped]
    assert [w["pid"] for w in custody["unrecovered_writers"]] == ([] if recover else [w.pid for w in stopped])
    assert state.stamps == []
    assert "gateway" not in state.order
    if not recover:
        assert state.receipts[-1]["incomplete"]


@pytest.mark.parametrize("recover", [False, True])
def test_interrupt_during_probe_restores_manual_backend(restart_probe, monkeypatch, tmp_path, recover):
    import hermes_cli.main_dashboard as dashboard
    state = restart_probe
    record = writers.WriterRecord("serve", "default", 901, home=str(tmp_path),
                                  detail={"argv": ["hermes", "serve", "--port", "9123"]})
    state.live.append(record)
    def probe(*a, **k):
        raise KeyboardInterrupt("synthetic manual probe")
    attempts = []
    def respawn(commands):
        attempts.extend(commands)
        return [] if recover else commands
    monkeypatch.setattr(writers, "wait_for_quiesce", probe)
    monkeypatch.setattr(dashboard, "_respawn_dashboard_processes", respawn)
    with pytest.raises(KeyboardInterrupt, match="synthetic manual"):
        fleet._restart_gateway_fleet_after_update(SimpleNamespace(runtimes=[]), gateway_mode=False)
    assert attempts == [record.detail["argv"]]
    assert len(state.receipt.data["writer_quiesce"]["unrecovered_writers"]) == (0 if recover else 1)
    assert state.stamps == []


def test_registry_snapshots_exact_launch_tokens_and_home(monkeypatch, tmp_path):
    import hermes_cli.gateway as gateway
    import hermes_cli.process_identity as identity
    import hermes_cli.main_dashboard as dashboard
    import hermes_cli.dashboard_procs as procs
    argv = ["/synthetic/python with spaces", "-m", "hermes_cli.main", "-p", "example", "serve"]
    monkeypatch.setattr(gateway, "find_profile_gateway_processes", lambda: [])
    monkeypatch.setattr(gateway, "_get_service_pids", lambda **k: set())
    monkeypatch.setattr(identity, "ledger_entries", lambda: [{"purpose": "serve", "pid": 901,
                        "create_time": 123.5, "profile": "example", "argv": "lossy display text"}])
    monkeypatch.setattr(writers, "_pid_alive_matches", lambda *a: True)
    monkeypatch.setattr(dashboard, "_get_systemd_service_for_pid", lambda pid: None)
    monkeypatch.setattr(dashboard, "_get_pid_cgroup_path", lambda pid: None)
    monkeypatch.setattr(dashboard, "_dashboard_cmdline_for_pid", lambda pid: list(argv))
    monkeypatch.setattr(procs, "_hermes_home_for_pid", lambda pid, **k: str(tmp_path))
    record, = writers.build_writer_registry()
    assert record.home == str(tmp_path)
    assert record.detail["argv"] == argv
    assert writers._argv_for_writer(record) == argv
