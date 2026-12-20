"""Writer-quiesce barrier contract tests.

The 2026-09-13 deleted-WAL wedge: ``hermes update`` restarted the gateway and the
dashboard independently, the sidecar swap raced a live holder, and the path stayed
poisoned for ~9h while ``/health`` reported 200. The barrier's contract is:

1. If a writer still holds a deleted ``-wal``/``-shm`` inode after the stop phase
   and does not release it within the quiesce budget, the barrier fails
   **before** the swap (no swap into a poisoned path) and names the holder PIDs.
2. When quiesce clears, the swap runs and writers come back in registry order
   (gateway → dashboard → serve).
3. The writer registry is an incarnation list (``pid, create_time``), never
   argv-substring identity, ordered gateway → dashboard → serve.
4. The guard's refusal names the holder PID(s).

Tests are behavior contracts: the ``probe``/``stop``/``start`` collaborators are
injectable so the barrier's ordering and fail-closed verdict are tested directly,
and the real ``iter_deleted_sqlite_sidecar_holders`` probe is exercised end-to-end
on Linux.
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from hermes_cli import writer_quiesce
from hermes_cli.main_dashboard import _try_stop_systemd_service  # noqa: F401  (reviewer R1: import must succeed)
from hermes_cli.writer_quiesce import (
    DEFAULT_QUIESCE_BUDGET_S,
    BarrierResult,
    WriterRecord,
    build_writer_registry,
    run_quiesce_barrier,
    stop_writers,
    wait_for_quiesce,
)
from persistence.sqlite._state.errors import DeletedWalGenerationError
from persistence.sqlite._state.dbfile import refuse_deleted_wal_generation


def _writer(kind, pid, **kwargs) -> WriterRecord:
    from hermes_constants import get_hermes_home
    kwargs.setdefault("home", str(get_hermes_home()))
    return WriterRecord(kind=kind, profile="default", pid=pid, **kwargs)


def _registry() -> list:
    """gateway → dashboard → serve, the settled stop/start order."""
    return [
        _writer("gateway", 101),
        _writer("dashboard", 202),
        _writer("serve", 303),
    ]


# ── The load-bearing invariant: no swap into a poisoned path ──────────────────────


def test_barrier_fails_before_swap_when_holder_survives_stop():
    """A still-holding writer after the stop phase makes the barrier fail before
    the swap runs — even if the budget is generous — and the failure names the
    holder PID."""
    swapped = []
    started = []
    started_stop = []
    holders = [(555, "/x/state.db-wal (deleted)")]

    def probe():
        return list(holders)

    result = run_quiesce_barrier(
        db_path="/x/state.db",
        swap=lambda: swapped.append(1),
        registry=_registry(),
        probe=probe,
        quiesce_budget_s=0.3,
        stop=lambda writers: started_stop.append([w.pid for w in writers]) or [],
        start=lambda writers: (started.append([w.pid for w in writers]), [])[1],
    )
    assert swapped == [], "the swap must not run into a poisoned path"
    assert started == [], "writers must not be started back over a poisoned path"
    assert result.ok is False
    assert result.swapped is False
    assert 555 in result.holder_pids
    assert "555" in (result.error or "")
    # The stop phase ran against the FULL registry, in registry order.
    assert started_stop == [[101, 202, 303]]


def test_barrier_clears_and_swaps_when_holder_releases_within_budget():
    """When the stopped writer releases its inode within the budget, the swap runs
    and the writers are started back in registry order."""
    swapped = []
    started_with = []
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        # Holder released after two polls.
        return [] if calls["n"] >= 2 else [(777, "/x/state.db-shm (deleted)")]

    result = run_quiesce_barrier(
        db_path="/x/state.db",
        swap=lambda: swapped.append(1),
        registry=_registry(),
        probe=probe,
        quiesce_budget_s=1.0,
        stop=lambda writers: [],
        start=lambda writers: (started_with.append([w.pid for w in writers]), [])[1],
    )
    assert swapped == [1]
    assert result.ok is True
    assert result.swapped is True
    assert result.quiesce_holders == []
    assert result.holder_pids == []
    assert started_with == [[101, 202, 303]]


def test_barrier_failures_carry_holder_pids_property():
    holders = [(12, "/x/state.db-wal (deleted)"), (7, "/x/state.db-shm (deleted)")]
    result = BarrierResult(db_path="/x/state.db", writers=[])
    result.quiesce_holders = list(holders)
    assert result.holder_pids == [7, 12]


# ── Quiesce probe: bounded, fail-closed on probe error ───────────────────────────


def test_wait_for_quiesce_returns_when_probe_clears():
    seq = iter([[ (9, "t") ], [], []])
    holders = wait_for_quiesce(
        "/x/state.db", budget_s=5.0, poll_s=0.01, probe=lambda: next(seq),
    )
    assert holders == []


def test_wait_for_quiesce_fails_closed_on_probe_exception():
    """A probe that keeps raising cannot prove the path is clean: the wait must
    consume the budget and return a non-empty result (fail closed), never return
    ``[]``."""
    def probe():
        raise RuntimeError("/proc unreadable")

    holders = wait_for_quiesce(
        "/x/state.db", budget_s=0.1, poll_s=0.02, probe=probe,
    )
    assert holders, "a failing probe must not be treated as quiesced"


# ── Real _kill_writer: the systemd unit-stop path (reviewer R1) ───────────────────
#
# These exercise the REAL ``_kill_writer`` → ``_try_stop_systemd_service`` chain
# (only the subprocess boundary is stubbed), which is exactly the path the
# 2026-09-13 barrier must take to stop a systemd-managed dashboard during the
# quiesce phase. The top-level import of ``_try_stop_systemd_service`` above
# proves the symbol exists; these prove the call is reachable and correct.


def test_kill_writer_systemd_managed_stops_unit_not_pid(monkeypatch):
    """A systemd-managed writer is stopped via ``systemctl stop <unit>`` (the real
    scope-detection path), and the main PID is NOT signalled — a unit stop is a
    clean stop, signalling would just double-respawn it."""
    import hermes_cli.main_dashboard as md

    probed = []

    class _RC:
        returncode = 0

    def fake_probe(cmd, *, timeout):
        probed.append(cmd)
        return _RC()

    monkeypatch.setattr(md, "_run_probe", fake_probe)
    writer = WriterRecord(
        kind="dashboard", profile="default", pid=202,
        supervisor="systemd", unit="hermes-dashboard.service",
        cgroup="/system.slice/hermes-dashboard.service",
    )
    killed = []
    monkeypatch.setattr(writer_quiesce, "os_kill", lambda pid, sig: killed.append((pid, sig)))
    assert writer_quiesce._kill_writer(writer) is True
    # The system-scope unit was stopped first (cgroup says system.slice) and the
    # user-scope variant was never tried.
    assert probed == [["systemctl", "stop", "hermes-dashboard.service"]], probed
    assert killed == [], "a unit stop must not signal the main PID"


def test_kill_writer_user_scope_unit_tries_user_systemctl(monkeypatch):
    """A user-scope cgroup routes the stop to ``systemctl --user stop`` first."""
    import hermes_cli.main_dashboard as md

    probed = []

    class _RC:
        returncode = 0

    monkeypatch.setattr(md, "_run_probe", lambda cmd, *, timeout: probed.append(cmd) or _RC())
    writer = WriterRecord(
        kind="serve", profile="default", pid=303,
        supervisor="systemd", unit="hermes-serve.service",
        cgroup="/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-serve.service",
    )
    monkeypatch.setattr(writer_quiesce, "os_kill", lambda pid, sig: (_ for _ in ()).throw(AssertionError("no signalling")))
    assert writer_quiesce._kill_writer(writer) is True
    assert probed == [["systemctl", "--user", "stop", "hermes-serve.service"]], probed


def test_kill_writer_unknown_scope_tries_system_then_user(monkeypatch):
    """No scope in the cgroup: the real path tries the system unit first, then
    falls through to the user unit — the same fallback order as restart."""
    import hermes_cli.main_dashboard as md

    probed = []

    class _RC:
        returncode = 1  # system unit not found / not permitted

    monkeypatch.setattr(md, "_run_probe", lambda cmd, *, timeout: probed.append(cmd) or _RC())
    writer = WriterRecord(
        kind="dashboard", profile="default", pid=202,
        supervisor="systemd", unit="hermes-dashboard.service", cgroup=None,
    )
    # Both candidates fail → the real fallback: signal the main PID. A live
    # sleep child is the signal target; a reaper thread drains it so the
    # (real) ``_pid_dead`` check can observe the death.
    import threading
    child = _spawn_sleep_child()
    reaper = threading.Thread(target=child.wait, kwargs={"timeout": 30}, daemon=True)
    reaper.start()
    writer.pid = child.pid
    try:
        assert writer_quiesce._kill_writer(writer) is True
    finally:
        reaper.join(timeout=5)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
    assert probed == [
        ["systemctl", "stop", "hermes-dashboard.service"],
        ["systemctl", "--user", "stop", "hermes-dashboard.service"],
    ], probed
    assert child.poll() is not None, "the fallback must SIGTERM the main PID"


def _spawn_sleep_child():
    import subprocess
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def test_stop_writers_real_path_stops_systemd_writer(monkeypatch):
    """The non-mocked ``stop_writers`` → real ``_kill_writer`` → real
    ``_try_stop_systemd_service`` chain stops a systemd-managed dashboard and
    reports nothing failed (the exact production path of the barrier stop
    phase)."""
    import hermes_cli.main_dashboard as md

    class _RC:
        returncode = 0

    monkeypatch.setattr(md, "_run_probe", lambda cmd, *, timeout: _RC())
    writer = WriterRecord(
        kind="dashboard", profile="default", pid=202,
        supervisor="systemd", unit="hermes-dashboard.service",
        cgroup="/system.slice/hermes-dashboard.service",
    )
    monkeypatch.setattr(writer_quiesce, "os_kill", lambda pid, sig: (_ for _ in ()).throw(AssertionError("no signalling")))
    failed = stop_writers([writer])
    assert failed == [], "a clean unit stop must not be reported as failed"


# ── Registry: incarnation identity, never argv; settled ordering ──────────────────


def test_registry_is_ordered_gateway_dashboard_serve(tmp_path, monkeypatch):
    """The registry orders writers gateway → dashboard → serve and identifies each
    by incarnation (pid, create_time). Inject the collectors so identity logic is
    tested, not the process scan."""
    fake_gateways = [
        type("Proc", (), {"pid": 101, "profile": "default"})(),
    ]
    fake_ledger = [
        {"purpose": "serve", "pid": 303, "create_time": 44.0, "profile": "default",
         "spawner_pid": None, "argv": "hermes serve --port 0"},
        {"purpose": "dashboard", "pid": 202, "create_time": 33.0, "profile": "default",
         "spawner_pid": None, "argv": "hermes dashboard --port 9119"},
        {"purpose": "mcp-helper", "pid": 999, "create_time": 11.0, "profile": "default",
         "spawner_pid": None, "argv": "hermes mcp-helper"},  # not a writer: dropped
    ]

    import hermes_cli.gateway as gw
    import hermes_cli.process_identity as pi
    import hermes_cli.main_dashboard as md

    monkeypatch.setattr(gw, "find_profile_gateway_processes", lambda: fake_gateways)
    monkeypatch.setattr(gw, "_get_service_pids", lambda all_profiles=False: set())
    monkeypatch.setattr(pi, "ledger_entries", lambda: list(fake_ledger))
    monkeypatch.setattr(md, "_get_systemd_service_for_pid", lambda pid: None)
    monkeypatch.setattr(md, "_get_pid_cgroup_path", lambda pid: None)
    # Bypass the real psutil liveness check: the fake PIDs don't exist, and the
    # test is about registry ordering/identity, not process liveness.
    monkeypatch.setattr(
        writer_quiesce, "_pid_alive_matches",
        lambda pid, create_time: pid in (101, 202, 303),
    )
    monkeypatch.setattr(writer_quiesce, "_hermes_home_for_pid", lambda pid: str(tmp_path))
    registry = build_writer_registry()
    kinds = [r.kind for r in registry]
    assert kinds == ["gateway", "dashboard", "serve"], kinds
    pids = {r.pid: r for r in registry}
    # Incarnation is carried on the record — never an argv comparison.
    assert pids[303].create_time == 44.0
    assert pids[202].create_time == 33.0
    assert pids[101].kind == "gateway"
    # The non-writer ledger entry must never appear.
    assert 999 not in pids


def test_stop_writers_reports_only_failures(monkeypatch):
    """stop_writers tries every writer in order and returns exactly the ones it
    could not stop; a resisting writer never aborts the rest."""
    attempted = []
    def fake_kill(writer):
        attempted.append(writer.pid)
        return writer.pid != 202  # the dashboard resists

    monkeypatch.setattr(writer_quiesce, "_kill_writer", fake_kill)
    failed = stop_writers(_registry())
    assert attempted == [101, 202, 303]
    assert [w.pid for w in failed] == [202]


def test_registry_dedupes_reused_pid_across_collectors(monkeypatch, tmp_path):
    """A PID the gateway collector already claimed must not be re-listed by the
    ledger collector (one record per process, gateway first)."""
    import hermes_cli.gateway as gw
    import hermes_cli.process_identity as pi
    import hermes_cli.main_dashboard as md

    pid = os.getpid()  # a guaranteed-live PID for the incarnation check
    monkeypatch.setattr(
        gw, "find_profile_gateway_processes",
        lambda: [type("Proc", (), {"pid": pid, "profile": "default"})()],
    )
    monkeypatch.setattr(gw, "_get_service_pids", lambda all_profiles=False: set())
    monkeypatch.setattr(
        pi, "ledger_entries",
        lambda: [{"purpose": "dashboard", "pid": pid, "create_time": None,
                  "profile": "default", "spawner_pid": None, "argv": ""}],
    )
    monkeypatch.setattr(md, "_get_systemd_service_for_pid", lambda p: None)
    monkeypatch.setattr(md, "_get_pid_cgroup_path", lambda p: None)
    monkeypatch.setattr(writer_quiesce, "_hermes_home_for_pid", lambda p: str(tmp_path))
    registry = build_writer_registry()
    assert [r.pid for r in registry].count(pid) == 1
    assert registry[0].kind == "gateway"


# ── Guard recoverability: the refusal names the holder PID(s) ─────────────────────


@pytest.mark.platforms('linux')
def test_guard_error_names_holder_pid(tmp_path, monkeypatch):
    """E2E against the real /proc scan: with this process holding a deleted
    ``-wal`` inode, the guard's refusal names its PID."""
    from sqlite_support import is_sqlite_wal_reset_vulnerable  # noqa: F401

    path = tmp_path / "state.db"
    raw = sqlite3.connect(str(path))
    try:
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        raw.execute("INSERT INTO t VALUES (1, 'held')")
        raw.commit()
        wal = Path(str(path) + "-wal")
        assert wal.exists()
        os.unlink(wal)
        shm = Path(str(path) + "-shm")
        if shm.exists():
            os.unlink(shm)
        with pytest.raises(DeletedWalGenerationError) as excinfo:
            refuse_deleted_wal_generation(path)
        assert str(os.getpid()) in str(excinfo.value), str(excinfo.value)
    finally:
        raw.close()


# ── The real probe, real db, Linux: the whole stop→quiesce sequence ───────────────


@pytest.mark.platforms('linux')
def test_wait_for_quiesce_real_probe_clears_after_holder_process_exits(tmp_path):
    """E2E: a child process opens a WAL, we unlink the sidecars (child now holds a
    deleted inode), then the child exits — the canonical probe must go from
    non-empty to empty as the kernel releases the fd."""
    path = tmp_path / "state.db"
    raw = sqlite3.connect(str(path))
    try:
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        raw.execute("INSERT INTO t VALUES (1, 'x')")
        raw.commit()
    finally:
        raw.close()

    child_src = (
        "import sqlite3, time\n"
        f"c = sqlite3.connect({str(path)!r})\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute(\"INSERT INTO t VALUES (2, 'y')\")\n"
        "c.commit()\n"
        "time.sleep(30)\n"
    )
    import subprocess
    import time as _t
    from persistence.sqlite._state.dbfile import iter_deleted_sqlite_sidecar_holders
    child = subprocess.Popen([sys.executable, "-c", child_src])
    try:
        # Wait until the child has actually written and is holding the WAL.
        end = _t.monotonic() + 5.0
        while _t.monotonic() < end:
            if (tmp_path / "state.db-wal").exists() and (tmp_path / "state.db-shm").exists():
                break
            _t.sleep(0.1)
        # Unlink the sidecars: the child now holds a deleted generation.
        os.unlink(tmp_path / "state.db-wal")
        os.unlink(tmp_path / "state.db-shm")
        # The child is now a deleted-sidecar holder.
        end = _t.monotonic() + 5.0
        holders = []
        while _t.monotonic() < end:
            holders = iter_deleted_sqlite_sidecar_holders(path)
            if any(pid == child.pid for pid, _ in holders):
                break
            _t.sleep(0.1)
        assert any(pid == child.pid for pid, _ in holders), holders
        # Kill the child; the kernel drops the fd at reap.
        child.kill()
        child.wait(timeout=10)
        cleared = wait_for_quiesce(path, budget_s=10.0, poll_s=0.1)
        assert cleared == [], cleared
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


# ── Integration: the updater stops dashboard/serve before restarting gateways ────


def _make_outcome():
    from hermes_cli.update_cmd_fleet import _GatewayRestartOutcome
    return _GatewayRestartOutcome(
        incomplete=False, phase_errors=[], pre_restart_gateway_pids=[], restarted_services=[],
        failed_or_stale_units=[], relaunched_profiles=[], externally_supervised_profiles=[],
        killed_pids=set(),
    )


def test_pre_quiesce_stops_non_gateway_writers_and_proceeds_when_clean(monkeypatch):
    """Happy path: dashboard+serve are stopped in registry order, quiesce clears,
    and the phase returns True (safe to restart the gateways); the gateway itself is
    NOT part of the stop set."""
    import hermes_cli.update_cmd_fleet as fleet
    stopped_order = []

    def fake_stop(writers):
        stopped_order.append([w.pid for w in writers])
        return []  # everything stopped

    monkeypatch.setattr(
        fleet, "_pre_quiesce_non_gateway_writers", fleet._pre_quiesce_non_gateway_writers,
    )
    from hermes_cli import writer_quiesce
    monkeypatch.setattr(
        writer_quiesce, "build_writer_registry",
        lambda: [
            _writer("gateway", 101),
            _writer("dashboard", 202, supervisor="systemd", unit="hermes-dashboard"),
            _writer("serve", 303),
        ],
    )
    monkeypatch.setattr(writer_quiesce, "stop_writers", fake_stop)
    monkeypatch.setattr(writer_quiesce, "wait_for_quiesce", lambda db, **kw: [])

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is True
    # Only the non-gateway writers were handed to the stop phase.
    assert stopped_order == [[202], [303]]
    assert out.killed_pids == set()
    assert [w.pid for w in out.stopped_writers] == [202, 303]
    assert out.phase_errors == []


def test_pre_quiesce_fails_loud_and_blocks_restart_when_holder_survives(monkeypatch):
    """A still-holding writer after the stop phase makes the phase return False (the
    caller skips the gateway restart), records a phase error naming the PID, and never
    treats the path as clean."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce

    monkeypatch.setattr(
        writer_quiesce, "build_writer_registry",
        lambda: [_writer("dashboard", 202, supervisor="systemd", unit="hermes-dashboard")],
    )
    monkeypatch.setattr(writer_quiesce, "stop_writers", lambda writers: [])
    monkeypatch.setattr(writer_quiesce, "start_writers", lambda writers: [])
    monkeypatch.setattr(
        writer_quiesce, "wait_for_quiesce",
        lambda db, **kw: [(202, "/tmp/hermes_test/state.db-wal (deleted)")],
    )

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is False
    assert "202" in out.phase_errors[0]
    assert out.killed_pids == set()
    assert [w.pid for w in out.stopped_writers] == [202]


def test_pre_quiesce_restarts_writers_it_stopped_when_it_refuses(monkeypatch):
    """The refusal path skips the gateway restart, which also skips the cleanup that
    would revive dashboard/serve. So the barrier must restart what it stopped itself —
    otherwise a refusal strands a unit-managed dashboard down for good (the PartOf
    drop-in propagates stop, never start)."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce
    restarted = []

    monkeypatch.setattr(
        writer_quiesce, "build_writer_registry",
        lambda: [
            _writer("gateway", 101),
            _writer("dashboard", 202, supervisor="systemd", unit="hermes-dashboard"),
            _writer("serve", 303),
        ],
    )
    monkeypatch.setattr(writer_quiesce, "stop_writers", lambda writers: [])

    def fake_start(writers):
        restarted.append([w.pid for w in writers])
        return []

    monkeypatch.setattr(writer_quiesce, "start_writers", fake_start)
    monkeypatch.setattr(
        writer_quiesce, "wait_for_quiesce",
        lambda db, **kw: [(202, "/tmp/hermes_test/state.db-wal (deleted)")],
    )

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is False
    # Every writer we successfully stopped is handed back to the start phase — and
    # only those; the gateway was never in the stop set.
    assert restarted == [[202, 303]]
    # A clean rollback adds no extra error beyond the refusal itself.
    assert len(out.phase_errors) == 1


def test_pre_quiesce_rollback_skips_writers_that_never_stopped(monkeypatch):
    """A writer that resisted the stop is still running — restarting it would spawn a
    duplicate backend. Only the ones we actually took down get revived."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce
    restarted = []

    monkeypatch.setattr(
        writer_quiesce, "build_writer_registry",
        lambda: [_writer("dashboard", 202), _writer("serve", 303)],
    )
    # 303 could not be stopped; 202 went down.
    monkeypatch.setattr(
        writer_quiesce, "stop_writers", lambda writers: [w for w in writers if w.pid == 303],
    )
    monkeypatch.setattr(
        writer_quiesce, "start_writers",
        lambda writers: restarted.append([w.pid for w in writers]) or [],
    )
    monkeypatch.setattr(writer_quiesce, "wait_for_quiesce", lambda db, **kw: [])

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is False
    assert restarted == [[202]]


def test_pre_quiesce_rollback_failure_is_surfaced_not_swallowed(monkeypatch):
    """A writer that does not come back is named in the phase errors, so the update
    receipt tells the operator exactly what to start by hand."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce

    dashboard = _writer("dashboard", 202, supervisor="systemd", unit="hermes-dashboard.service")
    monkeypatch.setattr(writer_quiesce, "build_writer_registry", lambda: [dashboard])
    monkeypatch.setattr(writer_quiesce, "stop_writers", lambda writers: [])
    monkeypatch.setattr(writer_quiesce, "start_writers", lambda writers: [dashboard])
    monkeypatch.setattr(
        writer_quiesce, "wait_for_quiesce",
        lambda db, **kw: [(202, "/tmp/hermes_test/state.db-wal (deleted)")],
    )

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is False
    assert any("hermes-dashboard.service" in e for e in out.phase_errors)


def test_pre_quiesce_rollback_exception_does_not_mask_the_refusal(monkeypatch):
    """Rollback is best-effort: if start_writers itself raises, the barrier still
    returns False (never swap into a poisoned path) and reports the writers as down."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce

    def boom(writers):
        raise RuntimeError("systemctl unavailable")

    monkeypatch.setattr(
        writer_quiesce, "build_writer_registry",
        lambda: [_writer("dashboard", 202, supervisor="systemd", unit="hermes-dashboard.service")],
    )
    monkeypatch.setattr(writer_quiesce, "stop_writers", lambda writers: [])
    monkeypatch.setattr(writer_quiesce, "start_writers", boom)
    monkeypatch.setattr(
        writer_quiesce, "wait_for_quiesce",
        lambda db, **kw: [(202, "/tmp/hermes_test/state.db-wal (deleted)")],
    )

    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is False
    assert any("hermes-dashboard.service" in e for e in out.phase_errors)


def test_pre_quiesce_degrades_when_registry_enumeration_fails(monkeypatch):
    """A barrier that can't even enumerate writers provides no safety: the phase
    degrades to the legacy behavior (True) rather than blocking the update."""
    import hermes_cli.update_cmd_fleet as fleet
    from hermes_cli import writer_quiesce

    def boom():
        raise RuntimeError("psutil unavailable")

    monkeypatch.setattr(writer_quiesce, "build_writer_registry", boom)
    out = _make_outcome()
    assert fleet._pre_quiesce_non_gateway_writers(out) is True
    assert out.phase_errors == []


def test_restart_phase_quiesces_before_restarting_gateway_units(monkeypatch):
    """Ordering contract on the orchestrator: the non-gateway-writer quiesce runs
    BEFORE any gateway unit restart; on barrier failure the unit pass never runs and
    the outcome is marked incomplete (no restart into a poisoned path)."""
    import hermes_cli.update_cmd_fleet as fleet

    order = []
    monkeypatch.setattr(
        fleet, "_pre_quiesce_non_gateway_writers",
        lambda out: order.append("quiesce") or True,
    )
    monkeypatch.setattr(
        fleet, "_restart_systemd_gateway_units",
        lambda *a, **kw: order.append("restart_units"),
    )
    monkeypatch.setattr(fleet, "_restart_manual_gateways", lambda out, budget: order.append("restart_manual"))
    monkeypatch.setattr(fleet, "_force_kill_stuck_gateways", lambda killed: None)
    # The abort-recovery must NOT fire: the failure is a clean barrier verdict.
    def _abort(*a, **kw):
        raise AssertionError("abort recovery must not run on a barrier verdict")
    monkeypatch.setattr(fleet, "_recover_after_restart_phase_abort", _abort)
    monkeypatch.setattr(fleet, "_warn_incomplete_gateway_fleet_restart", lambda units: None)
    monkeypatch.setattr(fleet, "_write_gateway_update_exit_code", lambda ok: None)

    # Gateway imports the phase pulls up front; stub the collector set.
    import hermes_cli.gateway as gw
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda all_profiles=False: [101])
    monkeypatch.setattr(gw, "find_profile_gateway_processes", lambda exclude_pids=None: [])
    monkeypatch.setattr(gw, "_prepare_profile_gateway_update_restart", lambda profile, pid: None)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **kw: None)
    monkeypatch.setattr(gw, "_get_service_pids", lambda all_profiles=False: set())
    monkeypatch.setattr(gw, "_get_restart_exit_wait_budget", lambda: 45.0)

    # Case 1: barrier passes → the quiesce ran FIRST, before any gateway restart, and
    # the (systemd + manual) restart paths both ran after it.
    out = _make_outcome()
    fleet._restart_gateway_fleet_after_update(_pre_update_plan=None, gateway_mode=False)
    assert order[0] == "quiesce", order
    assert "restart_units" in order and "restart_manual" in order, order
    assert order.index("quiesce") < order.index("restart_units"), order


def test_restart_phase_skips_gateway_restart_when_barrier_fails(monkeypatch):
    """On barrier failure the gateway unit pass never runs (no restart into a poisoned
    path) and the outcome is marked incomplete with the barrier error recorded."""
    import hermes_cli.update_cmd_fleet as fleet

    order = []
    monkeypatch.setattr(
        fleet, "_pre_quiesce_non_gateway_writers",
        lambda out: order.append("quiesce") or False,
    )
    monkeypatch.setattr(
        fleet, "_restart_systemd_gateway_units",
        lambda *a, **kw: order.append("restart_units"),
    )
    monkeypatch.setattr(fleet, "_restart_manual_gateways", lambda out, budget: order.append("restart_manual"))
    monkeypatch.setattr(fleet, "_force_kill_stuck_gateways", lambda killed: None)
    def _abort(*a, **kw):
        raise AssertionError("abort recovery must not run on a barrier verdict")
    monkeypatch.setattr(fleet, "_recover_after_restart_phase_abort", _abort)
    monkeypatch.setattr(fleet, "_warn_incomplete_gateway_fleet_restart", lambda units: None)
    monkeypatch.setattr(fleet, "_write_gateway_update_exit_code", lambda ok: None)

    import hermes_cli.gateway as gw
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda all_profiles=False: [101])
    monkeypatch.setattr(gw, "find_profile_gateway_processes", lambda exclude_pids=None: [])
    monkeypatch.setattr(gw, "_prepare_profile_gateway_update_restart", lambda profile, pid: None)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **kw: None)
    monkeypatch.setattr(gw, "_get_service_pids", lambda all_profiles=False: set())
    monkeypatch.setattr(gw, "_get_restart_exit_wait_budget", lambda: 45.0)

    out = _make_outcome()
    result = fleet._restart_gateway_fleet_after_update(_pre_update_plan=None, gateway_mode=False)
    assert order == ["quiesce"], order  # quiesce ran, the unit pass did NOT
    assert result.incomplete is True
    assert result.restarted_services == []
    assert result.relaunched_profiles == []
