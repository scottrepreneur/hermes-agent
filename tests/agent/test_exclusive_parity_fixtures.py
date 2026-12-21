"""Phase 4 parity fixtures F7 and F9 for the D5.2 exclusive-custody generalization.

F7 pins the D3 hard constraint: lane keys and payload bytes written by the
pre-generalization core must stay readable and replayable. The scratch rows in
``~/.hermes/cache/scratch/tmpmvac6l7g/report_delivery/lanes.db`` are the only
concrete examples of that shape, so the fixture reproduces them in-process.

F9 pins the generalized prior-lane guard that replaced the inline
``transport == 'exclusive'`` check: a sibling lane for the same producer and
event must suppress a second exclusive claim, whatever target it used.
"""

import hashlib
import json

import pytest

from agent import report_delivery as rd

# The target the pre-generalization core synthesized for exclusive custody.
LEGACY_TARGET = (
    ("platform", "report-provider"),
    ("chat_id", "wallabag"),
    ("thread_id", ""),
    ("scope_id", ""),
    ("user_id", ""),
    ("user_id_alt", ""),
    ("transport", "exclusive"),
)


@pytest.fixture(autouse=True)
def scoped_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rd._reset_for_tests()
    yield
    rd._reset_for_tests()


def envelope(home, target=LEGACY_TARGET, event="job-a:1:result"):
    return rd.ReportEnvelope(
        1, str(home), "cron", event, target, "report", (), False
    )


def legacy_key(home, env):
    """The key derivation the pre-generalization core used, recomputed here."""
    identity = [rd.hermes_home_key(env.profile_home), env.producer, env.event_id, env.target]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


class Provider(rd.ReportDeliveryProvider):
    name = "wallabag"

    def __init__(self, action="accepted"):
        self.action, self.calls = action, []

    def admit(self, envelope, options):
        self.calls.append(dict(options))
        return rd.Admission(self.action, "local-custody" if self.action == "accepted" else None)


def install(home, action="accepted"):
    """Register under the profile scope: snapshot_registration() is exact-slot."""
    provider = Provider(action)
    rd.register_provider(provider, scope=str(home))
    return provider


def legacy_settings(**options):
    """Settings shape the old core wrote: no ``exclusive`` key at all."""
    return {"mode": "replace", "provider": "wallabag", "options": dict(options)}


def write_lane(home, env, settings):
    """Insert a lane row exactly as the old core would have: legacy bytes."""
    key = legacy_key(home, env)
    payload = rd._payload(env)
    config = json.dumps(settings, sort_keys=True)
    with rd._db(rd.hermes_home_key(home)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO lanes(key,payload,settings) VALUES (?,?,?)",
            (key, payload, config),
        )
    return key, payload


# --------------------------------------------------------------------------- F7


def test_f7_legacy_lane_key_and_payload_bytes_are_unchanged(tmp_path):
    """A legacy row's key and payload must match what the new core derives."""
    home = str(tmp_path)
    env = envelope(home)
    key, payload = write_lane(home, env, legacy_settings(source="src", job_id="job-a"))

    assert key == legacy_key(home, env)
    # Absent additions stay omitted so old pending bytes stay byte-identical.
    data = json.loads(payload)
    assert "summary" not in data and "handoff_excerpts" not in data
    assert sorted(dict(env.target)) == ["chat_id", "platform", "scope_id", "thread_id",
                                        "transport", "user_id", "user_id_alt"]

    # Re-deriving through prepare() must land on the same row, not a second one.
    install(home)
    ticket = rd.prepare(
        {"mode": "replace", "provider": "wallabag",
         "options": {"exclusive": True, "source": "src", "job_id": "job-a"}},
        env,
    )
    with rd._db(rd.hermes_home_key(home)) as conn:
        rows = conn.execute("SELECT key FROM lanes").fetchall()
    assert [r[0] for r in rows] == [key], "prepare() must reuse the legacy key"
    assert ticket.action in ("accepted", "retry")


def test_f7_legacy_row_is_upgraded_in_place_and_unrelated_rows_are_untouched(tmp_path):
    """The migration rewrites settings only for the exact matching lane."""
    home = str(tmp_path)
    env = envelope(home)
    other = envelope(home, event="job-b:1:result")
    old = legacy_settings(source="src", job_id="job-a")
    kept_key, _ = write_lane(home, env, old)
    untouched_key, _ = write_lane(home, other, old)
    before = json.dumps(old, sort_keys=True)

    install(home)
    rd.prepare(
        {"mode": "replace", "provider": "wallabag",
         "options": {"exclusive": True, "source": "src", "job_id": "job-a"}},
        env,
    )

    with rd._db(rd.hermes_home_key(home)) as conn:
        rows = dict(conn.execute("SELECT key,settings FROM lanes").fetchall())
    assert json.loads(rows[kept_key])["options"]["exclusive"] is True
    assert rows[untouched_key] == before, "a different event_id must not be migrated"


def test_f7_legacy_row_without_exclusive_settings_stays_replayable(tmp_path):
    """Non-exclusive prepare() must not rewrite a legacy row at all."""
    home = str(tmp_path)
    env = envelope(home)
    old = legacy_settings(source="src", job_id="job-a")
    key, _ = write_lane(home, env, old)
    before = json.dumps(old, sort_keys=True)

    install(home)
    rd.prepare(
        {"mode": "replace", "provider": "wallabag", "options": {"source": "src", "job_id": "job-a"}},
        env,
    )
    with rd._db(rd.hermes_home_key(home)) as conn:
        assert conn.execute("SELECT settings FROM lanes WHERE key=?", (key,)).fetchone()[0] == before


# --------------------------------------------------------------------------- F9


def _sibling(home, env, *, native="pending", alternate="pending", external_key=None, settings=None):
    """A second lane for the same producer/event under a different target."""
    other_target = tuple(
        (k, "signal" if k == "platform" else ("other" if k == "chat_id" else v))
        for k, v in env.target
    )
    sibling = rd.ReportEnvelope(1, str(home), env.producer, env.event_id, other_target, "report", (), False)
    key = legacy_key(home, sibling)
    with rd._db(rd.hermes_home_key(home)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO lanes(key,payload,settings) VALUES (?,?,?)",
            (key, rd._payload(sibling), json.dumps(settings or legacy_settings(), sort_keys=True)),
        )
        conn.execute(
            "UPDATE lanes SET native=?,alternate=?,external_key=? WHERE key=?",
            (native, alternate, external_key, key),
        )
    return key


@pytest.mark.parametrize(
    "sibling_state,blocked",
    [
        (dict(native="sent"), True),
        (dict(native="sending"), True),
        (dict(native="pending", alternate="reconcile"), True),
        # An accepted sibling with a real external key IS durable custody: block.
        (dict(native="pending", alternate="accepted", external_key="k"), True),
        # An accepted sibling with no external key is unfinalized, so the guard
        # cannot confirm custody and lets the claim through. Exclusive lanes can
        # never reach this state (prepare() retries a keyless accept), so it is
        # only reachable from a non-exclusive replace lane. Pinned as current
        # behavior, not endorsed: see the note below.
        (dict(native="pending", alternate="accepted", external_key=None), False),
        (dict(native="pending", alternate="accepted", external_key=""), False),
        (dict(native="pending", alternate="pending"), False),
    ],
)
def test_f9_sibling_lane_suppresses_a_second_exclusive_claim(tmp_path, sibling_state, blocked):
    """A prior/native lane for the same event blocks the exclusive claim.

    Note the `external_key <> ''` term is NULL-propagating in SQLite, so an
    accepted sibling with a NULL key does not match. That leaves a narrow window
    where a non-exclusive replace lane accepted without a key does not suppress a
    later exclusive claim for the same event. Reachable only via a mixed
    copy/replace configuration; worth a decision before the config migration.
    """
    home = str(tmp_path)
    env = envelope(home)
    _sibling(home, env, **sibling_state)
    install(home)

    ticket = rd.prepare(
        {"mode": "replace", "provider": "wallabag",
         "options": {"exclusive": True, "source": "src", "job_id": "job-a"}},
        env,
    )
    assert (ticket.action == "retry") is blocked


def test_f9_guard_is_scoped_to_the_same_event(tmp_path):
    """A sibling under a different event_id must not suppress the claim."""
    home = str(tmp_path)
    env = envelope(home)
    other_target = tuple((k, "other" if k == "chat_id" else v) for k, v in env.target)
    unrelated = rd.ReportEnvelope(
        1, str(home), "cron", "job-zz:1:result", other_target, "report", (), False
    )
    with rd._db(rd.hermes_home_key(home)) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO lanes(key,payload,settings) VALUES (?,?,?)",
            (legacy_key(home, unrelated), rd._payload(unrelated),
             json.dumps(legacy_settings(), sort_keys=True)),
        )
        conn.execute("UPDATE lanes SET native='sent' WHERE key=?", (legacy_key(home, unrelated),))

    install(home)
    ticket = rd.prepare(
        {"mode": "replace", "provider": "wallabag",
         "options": {"exclusive": True, "source": "src", "job_id": "job-a"}},
        env,
    )
    assert ticket.action == "accepted"


def test_f9_native_start_is_refused_once_an_exclusive_sibling_exists(tmp_path):
    """start_native() must not send natively when an exclusive lane owns the event."""
    home = str(tmp_path)
    env = envelope(home)
    _sibling(home, env, alternate="reconcile")
    install(home)

    ticket = rd.prepare(
        {"mode": "replace", "provider": "wallabag",
         "options": {"exclusive": True, "source": "src", "job_id": "job-a"}},
        env,
    )
    if ticket.action != "retry":
        with pytest.raises(rd.ReportDeliveryRetry):
            rd.start_native(ticket)