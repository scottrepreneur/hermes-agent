"""Offline settings round-trips: real JSON/SQLite stores, no sends or runs."""

import argparse
import json
from contextlib import contextmanager

import pytest

from hermes_cli.report_delivery_settings import UNSET, parse_report_delivery

COPY = {
    "mode": "copy",
    "provider": "fixture",
    "options": {"folder": "Reports", "nested": {"labels": ["daily", 1, True]}},
}
DEFAULT = {"mode": "default", "provider": "", "options": {}}
BAD = [
    {"mode": "invalid", "provider": "fixture", "options": {}},
    {"mode": "replace", "provider": "", "options": {}},
    {"mode": "copy", "provider": "fixture", "options": []},
    {"mode": "default", "provider": "fixture", "options": {}},
    {"mode": "default", "provider": "", "options": {"x": 1}},
]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from cron import jobs

    # cron's paths bind at import time; pin every job path to the disposable home.
    monkeypatch.setattr(jobs, "JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr(jobs, "CRON_DIR", tmp_path / "cron")
    return tmp_path


def test_cron_store_round_trip_and_native_rollback(isolated):
    from cron import jobs
    from cron.job_args import _format_job

    old = jobs.create_job("offline fixture", "every 2h", paused=True)
    assert "report_delivery" not in jobs.get_job(old["id"])
    job = jobs.create_job(
        "offline fixture", "every 2h", paused=True, report_delivery=COPY
    )
    assert jobs.get_job(job["id"])["report_delivery"] == COPY
    assert _format_job(jobs.get_job(job["id"]))["report_delivery"] == COPY
    jobs.update_job(job["id"], {"name": "edited"})
    assert jobs.get_job(job["id"])["report_delivery"] == COPY
    replacement = {**COPY, "mode": "replace"}
    jobs.update_job(job["id"], {"report_delivery": replacement})
    assert jobs.get_job(job["id"])["report_delivery"] == replacement
    jobs.update_job(job["id"], {"report_delivery": None})
    assert jobs.get_job(job["id"])["report_delivery"] == DEFAULT
    assert "report_delivery" not in jobs.get_job(old["id"])


@pytest.mark.parametrize("bad", BAD)
def test_cron_invalid_update_is_atomic(isolated, bad):
    from cron import jobs

    job = jobs.create_job(
        "offline fixture", "every 2h", paused=True, report_delivery=COPY
    )
    before = jobs.JOBS_FILE.read_bytes()
    updates = {"name": "must not stick", "report_delivery": bad}
    with pytest.raises(ValueError):
        jobs.update_job(job["id"], updates)
    assert jobs.JOBS_FILE.read_bytes() == before
    assert updates == {"name": "must not stick", "report_delivery": bad}


@pytest.fixture
def subscription(isolated):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

    kb.init_db()
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="offline fixture", created_by="test")
        yield conn, task


def test_kanban_store_round_trip_and_native_rollback(subscription):
    from hermes_cli import kanban_db_notify as notify

    conn, tid = subscription
    key = dict(task_id=tid, platform="telegram", chat_id="fixture", thread_id="7")
    notify.add_notify_sub(
        conn,
        **key,
        report_delivery=COPY,
        delivery_metadata={"parent_chat_id": "parent"},
    )

    def read():
        return notify.list_notify_subs(conn, tid)[0]["delivery_metadata"]

    assert read() == {"parent_chat_id": "parent", "report_delivery": COPY}
    notify.add_notify_sub(conn, **key, delivery_mode="wake")
    assert read()["report_delivery"] == COPY
    notify.add_notify_sub(conn, **key, report_delivery={**COPY, "mode": "replace"})
    assert read()["report_delivery"]["mode"] == "replace"
    notify.add_notify_sub(conn, **key, report_delivery=None)
    assert read() == {"parent_chat_id": "parent", "report_delivery": DEFAULT}
    # Same task, separate destination: no migration or leakage into old/native rows.
    notify.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="native")
    assert (
        "report_delivery"
        not in notify.list_notify_subs(conn, tid)[1]["delivery_metadata"]
    )


@pytest.mark.parametrize("bad", BAD)
def test_kanban_invalid_update_is_atomic(subscription, bad):
    from hermes_cli import kanban_db_notify as notify

    conn, tid = subscription
    key = dict(task_id=tid, platform="telegram", chat_id="fixture")
    notify.add_notify_sub(conn, **key, report_delivery=COPY)
    before = [tuple(row) for row in conn.execute("SELECT * FROM kanban_notify_subs")]
    with pytest.raises(ValueError):
        notify.add_notify_sub(
            conn, **key, report_delivery=bad, delivery_mode="wake", chat_type="group"
        )
    assert [
        tuple(row) for row in conn.execute("SELECT * FROM kanban_notify_subs")
    ] == before
    with pytest.raises(ValueError):
        notify.add_notify_sub(conn, **{**key, "chat_id": "new"}, report_delivery=bad)
    assert [
        tuple(row) for row in conn.execute("SELECT * FROM kanban_notify_subs")
    ] == before


def test_cli_parsers_preserve_omission_and_parse_rollback():
    from hermes_cli.subcommands.cron import build_cron_parser
    from hermes_cli.kanban_parser import build_parser

    parser = argparse.ArgumentParser()
    build_cron_parser(parser.add_subparsers(), cmd_cron=lambda args: None)
    for command in (("create", "every 2h", "fixture"), ("edit", "fixture")):
        assert parser.parse_args(["cron", *command]).report_delivery is UNSET
        assert (
            parser.parse_args(
                ["cron", *command, "--report-delivery", "null"]
            ).report_delivery
            == DEFAULT
        )
        assert (
            parser.parse_args(
                ["cron", *command, "--report-delivery", json.dumps(COPY)]
            ).report_delivery
            == COPY
        )
    kp = build_parser(argparse.ArgumentParser().add_subparsers())
    command = [
        "notify-subscribe",
        "fixture",
        "--platform",
        "telegram",
        "--chat-id",
        "fixture",
    ]
    assert kp.parse_args(command).report_delivery is UNSET
    assert (
        kp.parse_args([*command, "--report-delivery", json.dumps(COPY)]).report_delivery
        == COPY
    )
    for bad in BAD + ["not json"]:
        with pytest.raises(argparse.ArgumentTypeError):
            parse_report_delivery(json.dumps(bad))


def test_cron_tool_create_and_cli_edit_round_trip(isolated, monkeypatch, capsys):
    from cron import jobs, scheduler
    from hermes_cli import cron as cli
    from hermes_cli.subcommands.cron import build_cron_parser
    from tools.cronjob_tools import _cronjob_handler

    # Use real persistence while forbidding scheduler/plugin registration in this offline test.
    monkeypatch.setattr(
        scheduler, "create_job_with_scheduler_registration", jobs.create_job
    )
    monkeypatch.setattr(cli, "_warn_if_gateway_not_running", lambda: None)
    monkeypatch.setattr(
        "tools.cronjob_tools._notify_provider_jobs_changed_safe", lambda: None
    )
    result = json.loads(
        _cronjob_handler(
            {
                "action": "create",
                "prompt": "offline fixture",
                "schedule": "every 2h",
                "paused": True,
                "report_delivery": COPY,
            }
        )
    )
    assert result["success"], result
    jid = result["job_id"]
    assert jobs.get_job(jid)["report_delivery"] == COPY
    parser = argparse.ArgumentParser()
    build_cron_parser(parser.add_subparsers(), cmd_cron=lambda _: None)
    args = parser.parse_args(["cron", "edit", jid, "--report-delivery", "null"])
    assert cli.cron_edit(args) == 0
    assert jobs.get_job(jid)["report_delivery"] == DEFAULT
    assert "Report delivery:" in capsys.readouterr().out
    assert ("Report delivery", json.dumps(DEFAULT, sort_keys=True)) in cli._job_rows(
        jobs.get_job(jid)
    )


def test_kanban_cli_create_edit_inspect(subscription, monkeypatch, capsys):
    from hermes_cli import kanban as cli, kanban_db_notify as notify
    from hermes_cli.kanban_parser import build_parser

    conn, tid = subscription

    @contextmanager
    def connected():
        yield conn

    monkeypatch.setattr(cli.kbc, "connect_closing", connected)
    parser = build_parser(argparse.ArgumentParser().add_subparsers())
    key = ["notify-subscribe", tid, "--platform", "telegram", "--chat-id", "fixture"]
    assert (
        cli._cmd_notify_subscribe(
            parser.parse_args([*key, "--report-delivery", json.dumps(COPY)])
        )
        == 0
    )
    assert (
        notify.list_notify_subs(conn, tid)[0]["delivery_metadata"]["report_delivery"]
        == COPY
    )
    assert cli._cmd_notify_list(parser.parse_args(["notify-list", tid])) == 0
    assert "report_delivery=" in capsys.readouterr().out
    assert (
        cli._cmd_notify_subscribe(
            parser.parse_args([*key, "--report-delivery", "null"])
        )
        == 0
    )
    assert (
        notify.list_notify_subs(conn, tid)[0]["delivery_metadata"]["report_delivery"]
        == DEFAULT
    )
    capsys.readouterr()
    assert cli._cmd_notify_list(parser.parse_args(["notify-list", tid, "--json"])) == 0
    assert (
        json.loads(capsys.readouterr().out)[0]["delivery_metadata"]["report_delivery"]
        == DEFAULT
    )


def test_cron_tool_update_preserves_null_and_inspects(isolated):
    from cron import jobs
    from tools.cronjob_tools import _cronjob_handler

    job = jobs.create_job(
        "offline fixture", "every 2h", paused=True, report_delivery=COPY
    )
    result = json.loads(
        _cronjob_handler(
            {"action": "update", "job_id": job["id"], "report_delivery": None}
        )
    )
    assert result["success"], result
    assert result["job"]["report_delivery"] == DEFAULT
    result = json.loads(_cronjob_handler({"action": "list"}))
    assert result["jobs"][0]["report_delivery"] == DEFAULT

def test_authored_job_definition_round_trip_and_validation(isolated):
    from cron import jobs
    from cron.job_definition import merge_job_definition
    local = jobs.create_job("offline fixture", "every 2h", paused=True)
    authored = dict(local, report_delivery=COPY)
    merged = merge_job_definition(local, authored)
    assert merged["report_delivery"] == COPY
    assert "report_delivery" not in local
    with pytest.raises(ValueError):
        merge_job_definition(local, dict(authored, report_delivery=BAD[0]))
    assert "report_delivery" not in local
