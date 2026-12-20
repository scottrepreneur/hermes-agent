"""Atomic writer-quiesce barrier for ``state.db`` during ``hermes update``.

The 2026-09-13 deleted-WAL wedge: an auto-update restarted the gateway and the
dashboard *independently, in no shared order, with no barrier between them*. The
gateway's restart replaced the ``-wal``/``-shm`` sidecars at the path; the dashboard
still held the now-unlinked old generation. The ``hermes_state`` guard correctly
refused to open (so a second WAL could not be minted) but is a *detector*, not a
*coordinator* — it cannot stop the holder, and the update never asked it to. The
condition is sticky, so every subsequent process re-hits it and "restart makes it
worse." Net: ~9h of silently-failed persistence while ``/health`` returned 200.

Root cause in one line: **replacing the sidecars is not atomic with stopping the
writers.**

This module is the fix: a single *stop → quiesce → swap → start* barrier, run by the
updater as one unit instead of three independent restarts.

Stop and start order (settled): **gateway → dashboard → serve** (gateway first
because it owns the in-process cron and the delivery queue; dashboard/serve last
because they are pure readers/writers that must re-open *after* the swap).

The writer registry (Part 1) is the single authoritative answer to "who writes
``state.db``": gateway + dashboard + any serve, each identified by **incarnation**
``(pid, create_time)`` — never argv. It reuses the canonical primitives only:

* spawn ledger: ``hermes_cli.process_identity.ledger_entries()`` (live-verified
  ``(pid, create_time)``),
* cgroup unit lookup: ``hermes_cli.main_dashboard._get_systemd_service_for_pid``,
* gateway collectors: ``hermes_cli.gateway.find_profile_gateway_processes`` /
  ``_get_service_pids``.

It is shared by (a) the updater barrier, (b) the guard's remediation message (which
names the holder PIDs), and (c) any future ``gateway stop`` path, so all three stop
the *same* set.

The quiesce probe (Part 2) is the load-bearing new guarantee: after stopping every
writer we **wait until ``iter_deleted_sqlite_sidecar_holders`` is empty** — no
process holds the old inode — *before* the sidecars are replaced. If it does not
clear within the budget the update fails loudly (non-zero, naming the holder PIDs)
and does NOT swap into a still-poisoned path.
"""

from __future__ import annotations

import logging
import shlex
import signal
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger("hermes_cli.writer_quiesce")

#: Bounded budget for the quiesce wait. A SIGKILL'd writer releases its fds the
#: moment the kernel reaps it, so this only needs to cover the SIGTERM grace plus
#: process teardown; anything longer means a process is refusing to die, which is
#: exactly the case that must fail the update loudly rather than swap into poison.
DEFAULT_QUIESCE_BUDGET_S = 30.0

#: Registry stop/start order: gateway first, then dashboard, then serve.
_KIND_RANK = {"gateway": 0, "dashboard": 1, "serve": 2}


@dataclass
class WriterRecord:
    """One ``state.db`` writer, identified by incarnation — never by argv.

    ``pid`` + ``create_time`` is the identity (PID reuse reads as a different
    incarnation); ``home`` is the profile's ``HERMES_HOME`` so a per-profile
    ``state.db`` can be resolved; ``supervisor``/``unit`` decide the stop/start
    mechanism (unit restart vs recorded-argv respawn).
    """

    kind: str                       # gateway | dashboard | serve
    profile: str
    pid: int
    create_time: Optional[float] = None
    home: Optional[str] = None
    supervisor: str = "manual"      # systemd | desktop | manual
    unit: Optional[str] = None      # systemd unit name (``hermes-*.service``), else None
    cgroup: Optional[str] = None    # unified (0::) cgroup path; the scope is read from here, never the unit name
    detail: dict = field(default_factory=dict)


def _process_create_time(pid: int) -> Optional[float]:
    """Live psutil create time for *pid* (incarnation half of the identity)."""
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:
        return None


def _pid_alive_matches(pid: int, create_time: Optional[float]) -> bool:
    """True when *pid* is alive AND (create_time is unknown OR matches within 2 s).

    Never infers identity from argv; the ``(pid, create_time)`` pair is the whole
    identity, so a reused PID is a different incarnation.
    """
    if pid is None or pid <= 0:
        return False
    try:
        import psutil
        proc = psutil.Process(pid)
        if create_time is None:
            return True
        return abs(float(proc.create_time()) - float(create_time)) < 2.0
    except Exception:
        return False


def _hermes_home_for_pid(pid: int) -> Optional[str]:
    """Best-effort ``HERMES_HOME`` from *pid*'s environment (psutil, then /proc)."""
    try:
        import psutil
        if home := psutil.Process(pid).environ().get("HERMES_HOME"):
            return home
    except Exception:
        pass
    try:
        raw = open(f"/proc/{pid}/environ", "rb").read()
    except OSError:
        return None
    for part in raw.split(b"\x00"):
        if part.startswith(b"HERMES_HOME="):
            return part.split(b"=", 1)[1].decode("utf-8", errors="replace") or None
    return None


def _gateway_unit_for_pid(pid: int, service_pids: set) -> Optional[str]:
    """The ``hermes-gateway*`` unit *pid* runs under, via the cgroup (not argv).

    Returns None when the PID is not in the service-PID set (a manual gateway) or
    the cgroup carries no ``.service``. Reuses the exact cgroup lookup the fleet
    inventory uses, so a systemd-owned gateway is classified by its cgroup, never
    by command-line guessing.
    """
    if pid not in service_pids:
        return None
    try:
        from hermes_cli.main_dashboard import _get_systemd_service_for_pid
        return _get_systemd_service_for_pid(pid)
    except Exception:
        return None


def build_writer_registry() -> list[WriterRecord]:
    """Return every live ``state.db`` writer, ordered gateway → dashboard → serve.

    Read-only; never raises — a collector that fails contributes fewer rows. One
    multiplex gateway answers for several profiles, so gateway PIDs are deduped
    across profiles (one record per process); serve/dashboard are deduped by PID.
    """
    gateways: list[WriterRecord] = []
    serves: list[WriterRecord] = []
    seen_pids: set[int] = set()

    service_pids: set = set()
    try:
        from hermes_cli.gateway import _get_service_pids
        service_pids = _get_service_pids(all_profiles=True) or set()
    except Exception:
        pass

    # ── Gateways: canonical PID-file/profile identity (never argv) ─────────────────
    try:
        from hermes_cli.gateway import find_profile_gateway_processes
        from hermes_cli.main_dashboard import _get_pid_cgroup_path
        for proc in find_profile_gateway_processes():
            pid = int(getattr(proc, "pid", 0) or 0)
            if pid <= 0 or pid in seen_pids:
                continue
            seen_pids.add(pid)
            unit = _gateway_unit_for_pid(pid, service_pids)
            sup = "systemd" if unit else "manual"
            gateways.append(WriterRecord(
                kind="gateway",
                profile=str(getattr(proc, "profile", "default") or "default"),
                pid=pid,
                create_time=_process_create_time(pid),
                home=_hermes_home_for_pid(pid),
                supervisor=sup,
                unit=unit,
                cgroup=_get_pid_cgroup_path(pid),
            ))
    except Exception as exc:
        logger.debug("writer registry: gateway collector failed: %s", exc)

    # ── Serve / dashboard: spawn-ledger identity (live-verified incarnation) ────────
    try:
        from hermes_cli.process_identity import ledger_entries
        from hermes_cli.main_dashboard import _get_systemd_service_for_pid, _get_pid_cgroup_path
        for entry in ledger_entries():
            purpose = entry.get("purpose")
            if purpose not in ("serve", "dashboard"):
                continue
            pid = entry.get("pid")
            if not isinstance(pid, int) or pid <= 0 or pid in seen_pids:
                continue
            # Live-verify the incarnation: a reused PID is a different process.
            if not _pid_alive_matches(pid, entry.get("create_time")):
                continue
            seen_pids.add(pid)
            # A unit-owned serve/dashboard (cgroup under a .service) is systemd-managed even
            # when the ledger's spawner_pid is null (a unit sets neither HERMES_SPAWN nor
            # HERMES_PARENT_PID); the cgroup is the authoritative ownership signal.
            unit = _get_systemd_service_for_pid(pid)
            if unit:
                sup = "systemd"
            elif entry.get("spawner_pid") is None:
                sup = "manual"
            else:
                # A live spawner means a supervisor (Desktop) owns this backend.
                sup = "desktop"
            # Snapshot argv while alive; ledger display strings cannot preserve token boundaries.
            from hermes_cli.main_dashboard import _dashboard_cmdline_for_pid
            from hermes_cli.dashboard_procs import _hermes_home_for_pid as launch_home
            argv = _dashboard_cmdline_for_pid(pid)
            record = WriterRecord(
                kind=str(purpose),
                profile=str(entry.get("profile") or "default"),
                pid=pid,
                create_time=entry.get("create_time"),
                home=launch_home(pid, require_launch_identity=True),
                supervisor=sup,
                unit=unit,
                cgroup=_get_pid_cgroup_path(pid),
                detail={"argv": list(argv) if argv else []},
            )
            serves.append(record)
    except Exception as exc:
        logger.debug("writer registry: ledger collector failed: %s", exc)

    dashboard = [r for r in serves if r.kind == "dashboard"]
    serve = [r for r in serves if r.kind == "serve"]
    ordered = gateways + dashboard + serve
    ordered.sort(key=lambda r: (_KIND_RANK.get(r.kind, 99), r.pid))
    return ordered


def _send_term(pid: int) -> bool:
    """SIGTERM *pid*; True when the signal was delivered (or the process was
    already gone).

    Signal delivery is asynchronous — a just-TERMed process is still alive when
    this returns, so callers must poll for death (see :func:`_kill_writer`),
    never treat this as "the process is dead."
    """
    try:
        os_kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return True
    except OSError:
        return False


def _pid_dead(pid: int) -> bool:
    try:
        import psutil
        return not psutil.pid_exists(pid)
    except Exception:
        return not _pid_alive_matches(pid, None)


def _kill_writer(writer: WriterRecord) -> bool:
    """Stop one writer: unit stop for systemd-managed, SIGTERM→SIGKILL otherwise.

    A unit-managed writer is stopped via its unit (so systemd treats it as a clean
    stop and does not double-respawn); a manual writer is signalled directly.
    Returns True when the writer is gone.
    """
    if writer.unit:
        from hermes_cli.main_dashboard import _try_stop_systemd_service
        if _try_stop_systemd_service(writer.unit, writer.cgroup):
            return True
        # Fall through to signalling the main PID if the unit stop could not be
        # resolved (no manage-units privileges, non-systemd host).
    if not _send_term(writer.pid):
        return False
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not _pid_dead(writer.pid):
        time.sleep(0.1)
    if _pid_dead(writer.pid):
        return True
    try:
        os_kill(writer.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return _pid_dead(writer.pid)


def stop_writers(writers: list[WriterRecord]) -> list[WriterRecord]:
    """Stop *writers* in registry order; return those that could NOT be stopped.

    Never raises; a single writer that resists is reported and the rest continue.
    """
    failed: list[WriterRecord] = []
    for writer in writers:
        try:
            ok = _kill_writer(writer)
        except Exception as exc:
            logger.debug("stop_writers: %s pid %s failed: %s", writer.kind, writer.pid, exc)
            ok = False
        if not ok:
            failed.append(writer)
    return failed


def _systemd_holder_scan(db_path) -> list:
    """The live deleted-WAL sidecar holders for *db_path* (canonical probe)."""
    from persistence.sqlite._state.dbfile import iter_deleted_sqlite_sidecar_holders
    return iter_deleted_sqlite_sidecar_holders(db_path)


def wait_for_quiesce(
    db_path,
    *,
    budget_s: float = DEFAULT_QUIESCE_BUDGET_S,
    probe: Optional[Callable[[], list]] = None,
    poll_s: float = 0.2,
) -> list:
    """Wait until no process holds a deleted ``-wal``/``-shm`` generation of *db_path*.

    Returns the remaining holders when the budget is exhausted without clearing —
    a non-empty result means the path is still poisoned and the caller MUST NOT
    swap into it. ``probe`` is injectable for tests (defaults to the canonical
    ``iter_deleted_sqlite_sidecar_holders`` scan).
    """
    probe = probe or (lambda: _systemd_holder_scan(db_path))
    deadline = time.monotonic() + max(budget_s, 0.0)
    while True:
        try:
            holders = list(probe()) or []
        except Exception as exc:
            # A failed probe cannot prove the path is clean: treat it as "still poisoned"
            # and burn the budget rather than swap into an unverifiable state.
            logger.debug("wait_for_quiesce: probe failed: %s", exc)
            holders = [(0, "probe failed: %s" % exc)]
        if not holders:
            return []
        if time.monotonic() >= deadline:
            return holders
        time.sleep(poll_s)


def start_writers(writers: list[WriterRecord]) -> list[WriterRecord]:
    """Bring *writers* back in registry order; return those NOT confirmed back.

    Unit-managed writers are restarted via their unit (systemd relaunches them on
    the fresh code); manual writers are respawned from their recorded launch argv
    (detached, never ``--port 0``, deduped per profile — the same filter the
    dashboard cleanup uses, so the barrier and ``_kill_stale_dashboard_processes``
    resurrect the same set). Never raises; a writer that does not come back is
    reported so the caller can surface a manual recovery command.
    """
    from hermes_cli.main_dashboard import _try_restart_systemd_service, _respawn_dashboard_processes
    from hermes_cli.main_dashboard import _extract_scope_from_cgroup
    from hermes_cli.update_cmd_fleet import _wait_for_service_active
    from hermes_cli.dashboard_procs import _filter_dashboard_respawn_candidates
    unrecovered: list[WriterRecord] = []
    unit_results: dict[tuple, bool] = {}
    manual: list[WriterRecord] = []
    for writer in writers:
        if writer.unit:
            scope = _extract_scope_from_cgroup(writer.cgroup) if writer.cgroup else None
            key = (scope, writer.unit)
            if key not in unit_results:
                unit_results[key] = False
                try:
                    if _try_restart_systemd_service(writer.unit, writer.cgroup) and scope:
                        cmd = ["systemctl", "--user"] if scope == "user" else ["systemctl"]
                        unit_results[key] = _wait_for_service_active(cmd, writer.unit)
                except Exception as exc:
                    logger.debug("start_writers: unit restart %s failed: %s", writer.unit, exc)
            if not unit_results[key]:
                unrecovered.append(writer)
        else:
            manual.append(writer)
    # Manual respawn: one candidate per writer, deduped by the shared filter.
    if manual:
        candidates = [(w.pid, _argv_for_writer(w) or [], w.home) for w in manual]
        selected = _filter_dashboard_respawn_candidates(candidates)
        selected_set = {tuple(c) for c in selected}
        failed_cmds = _respawn_dashboard_processes(selected) if selected else []
        failed_set = {tuple(c) for c in (failed_cmds or [])}
        for writer in manual:
            argv = _argv_for_writer(writer)
            argv_t = tuple(argv) if argv else ()
            # A writer is "back" only if its exact argv survived the filter AND the
            # respawn of that argv did not fail. An argv the filter dropped
            # (--port 0 / foreign home / duplicate) never comes back from us either.
            if argv_t not in selected_set or argv_t in failed_set:
                unrecovered.append(writer)
    return unrecovered


def _argv_for_writer(writer: WriterRecord) -> Optional[list[str]]:
    """The recorded launch argv for a manual (non-unit) serve/dashboard writer."""
    argv = (writer.detail or {}).get("argv") or []
    if isinstance(argv, (list, tuple)):
        return list(argv) or None
    try:
        return shlex.split(argv) or None  # compatibility with older string records
    except ValueError:
        return None


# os.kill imported lazily so the module is importable under a stubbed os in tests.
def os_kill(pid: int, sig) -> None:
    import os as _os
    _os.kill(pid, sig)


def _restore_quiesced_writers(out, restarted_scoped_units=()) -> None:
    """Discharge our stop custody, or retain exact unresolved records in the receipt."""
    from hermes_cli import writer_quiesce
    from hermes_cli.main_dashboard import _extract_scope_from_cgroup

    def already_recovered(writer):
        scope = _extract_scope_from_cgroup(writer.cgroup) if writer.cgroup else None
        unit = (writer.unit or "").removesuffix(".service")
        if not (scope and unit and f"{scope}/{unit}" in restarted_scoped_units):
            return False
        # A pre-update pause may mark a unit restarted BEFORE this barrier stopped
        # it again. Historical bookkeeping is not evidence that it is active now.
        from hermes_cli.update_cmd_fleet import _wait_for_service_active
        cmd = ["systemctl", "--user"] if scope == "user" else ["systemctl"]
        try:
            return _wait_for_service_active(cmd, writer.unit)
        except Exception:
            return False  # unreadable activity never discharges stop custody

    out.unrecovered_writers = [w for w in out.unrecovered_writers if not already_recovered(w)]
    if not out.unrecovered_writers:
        if out.stopped_writers:
            out.record_receipt()
        return
    try:
        out.unrecovered_writers = list(writer_quiesce.start_writers(out.unrecovered_writers))
    except Exception as exc:
        logger.debug("writer-quiesce recovery raised: %s", exc)
    if out.unrecovered_writers:
        out.incomplete = True
        names = ", ".join(f"{w.unit or w.kind} (pid {w.pid}, home {w.home})"
                          for w in out.unrecovered_writers)
        message = f"state.db quiesce barrier rollback incomplete: {names} did not come back; start manually"
        if message not in out.phase_errors:
            out.phase_errors.append(message)
        print(f"  ⚠ Could not restart after the barrier: {names} — start manually.")
    out.record_receipt()


def _pre_quiesce_non_gateway_writers(out) -> bool:
    """Stop only this home's non-client writers before gateway restart.

    Keep exact successful-stop records in ``out``: later pin refresh discovers live
    backends only, and cannot resurrect a stopped one. The production restart owner
    restores this custody on both success and abort. Refusal restores it here.
    """
    from hermes_cli import writer_quiesce
    from hermes_cli.dashboard_procs import (
        _exclude_pids_from_env, _is_ephemeral_port_zero_backend, _lock_owned_serve_pids,
        _normalized_home_for_compare,
    )
    from hermes_cli._startup_fast import is_desktop_ssh_backend_argv
    from hermes_constants import get_hermes_home

    try:
        registry = writer_quiesce.build_writer_registry()
    except Exception as exc:
        logger.debug("writer-quiesce barrier: registry enumeration failed: %s", exc)
        return True

    own_home = _normalized_home_for_compare(str(get_hermes_home()))
    excluded = _exclude_pids_from_env() | _lock_owned_serve_pids()
    non_gw = [w for w in registry if w.kind in ("dashboard", "serve")
              and w.pid not in excluded and w.supervisor not in ("desktop", "desktop-ssh", "launchd")
              and w.home and _normalized_home_for_compare(w.home) == own_home
              and not _is_ephemeral_port_zero_backend(writer_quiesce._argv_for_writer(w) or [])
              and not is_desktop_ssh_backend_argv(writer_quiesce._argv_for_writer(w) or [])]
    if not non_gw:
        return True

    def retain(writer):
        out.stopped_writers.append(writer)
        out.unrecovered_writers.append(writer)
        out.record_receipt()

    try:
        failed = []
        for writer in non_gw:
            try:
                resisted = writer_quiesce.stop_writers([writer])
            except BaseException:
                # A stop may take effect before its acknowledgement is interrupted.
                # Preserve that obligation too, but never respawn a still-live owner.
                if not writer_quiesce._pid_alive_matches(writer.pid, writer.create_time):
                    retain(writer)
                raise
            if resisted:
                failed.extend(resisted)
            else:
                retain(writer)  # durable before attempting the next writer
        failed_pids = {w.pid for w in failed}
        holders = writer_quiesce.wait_for_quiesce(get_hermes_home() / "state.db", budget_s=30.0)
    except Exception as exc:
        # Once stopping began, an unverified probe must not authorize a gateway restart.
        out.phase_errors.append(f"state.db quiesce barrier failed: {exc}")
        _restore_quiesced_writers(out)
        return False

    if holders or failed:
        pids = sorted({pid for pid, _ in holders} | failed_pids)
        out.phase_errors.append(
            f"state.db quiesce barrier failed: holder(s) pids {pids} still hold a deleted WAL/SHM after the stop phase"
        )
        print(f"  ⚠ state.db quiesce barrier: pids {pids}; refusing to restart gateways. "
              "Stop the named writer(s) and retry `hermes update`.")
        _restore_quiesced_writers(out)
        return False
    return True


def run_quiesce_barrier(
    *,
    db_path,
    swap: Callable[[], None],
    registry: Optional[list[WriterRecord]] = None,
    quiesce_budget_s: float = DEFAULT_QUIESCE_BUDGET_S,
    probe: Optional[Callable[[], list]] = None,
    stop: Optional[Callable[[list[WriterRecord]], list[WriterRecord]]] = None,
    start: Optional[Callable[[list[WriterRecord]], list[WriterRecord]]] = None,
) -> "BarrierResult":
    """Run the stop → quiesce → swap → start barrier as one unit.

    * ``registry``: the writer roster (defaults to :func:`build_writer_registry`).
    * ``swap``: the sidecar/code replacement, executed ONLY after quiesce clears.
    * injectable ``probe``/``stop``/``start`` for tests.

    The contract: if a writer still holds the old inode after the stop phase and
    does not release it within the budget, the barrier fails **before** ``swap``
    runs (no swap into a poisoned path) and reports the holder PIDs. Otherwise the
    swap runs and writers come back in registry order.
    """
    registry = list(registry) if registry is not None else build_writer_registry()
    stop = stop or stop_writers
    start = start or start_writers

    result = BarrierResult(db_path=db_path, writers=list(registry), swapped=False)

    if registry:
        result.stop_failed = list(stop(registry))

    result.quiesce_holders = wait_for_quiesce(
        db_path, budget_s=quiesce_budget_s, probe=probe,
    )
    if result.quiesce_holders:
        # The path is still poisoned: do NOT swap into it. Fail loudly, naming holders.
        pids = result.holder_pids
        if pids == [0]:
            # Probe itself failed the whole budget: we cannot prove the path is clean.
            reason = "the holder probe never returned a clean result"
        else:
            reason = f"holder(s) still hold a deleted WAL/SHM after the stop phase (pids {pids})"
        result.ok = False
        result.error = (
            "state.db quiesce barrier: " + reason +
            "; refusing to swap sidecars into a poisoned path. "
            "Stop the named writer(s) and retry `hermes update`."
        )
        return result

    swap()
    result.swapped = True

    result.start_failed = start(registry)
    result.ok = True
    return result


@dataclass
class BarrierResult:
    """Outcome of a quiesce barrier run; ``ok``/``swapped`` gate the update exit code."""

    db_path: object
    writers: list
    swapped: bool = False
    ok: bool = False
    error: Optional[str] = None
    stop_failed: list = field(default_factory=list)
    quiesce_holders: list = field(default_factory=list)
    start_failed: list = field(default_factory=list)

    @property
    def holder_pids(self) -> list[int]:
        return sorted({pid for pid, _ in self.quiesce_holders})
