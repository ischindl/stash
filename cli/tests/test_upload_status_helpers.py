from __future__ import annotations

import time

import pytest

from cli import main
from stashai.plugin import upload_status
from stashai.plugin.upload_status import record_upload_failure, record_upload_success


def test_upload_health_snapshot_reads_local_plugin_status(monkeypatch, tmp_path):
    record_upload_failure(tmp_path, "event", "401 Unauthorized")
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"codex": tmp_path})

    snapshot = main._upload_health_snapshot()

    assert snapshot[0]["agent"] == "codex"
    assert snapshot[0]["label"] == "Codex"
    assert snapshot[0]["health"] == "failing"
    assert snapshot[0]["last_error"] == "401 Unauthorized"


def test_upload_health_label_prefers_queued_failures(monkeypatch, tmp_path):
    record_upload_success(tmp_path, "event")
    (tmp_path / "event_queue.jsonl").write_text("{}\n{}\n")
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"codex": tmp_path})

    assert main._upload_health_label(main._upload_health_snapshot()) == "Codex failing, 2 queued"


def test_single_failure_is_reported_as_failing(monkeypatch, tmp_path):
    record_upload_failure(tmp_path, "event", "temporary outage")
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"codex": tmp_path})

    snapshot = main._upload_health_snapshot()

    assert snapshot[0]["health"] == "failing"
    assert main._failing_upload_agents(snapshot) == snapshot


# A record is only a description of the present while the hook that wrote it is
# still running. Measured 2026-11-30 on the host this was built on: `stash status`
# reported exactly one agent, `{"agent": "opencode", "health": "failing",
# "consecutive_failures": 15, "last_failure_operation": "hook_run"}` — whose
# `last_attempt_at` decoded to 65.4 days earlier. A permanently dead integration was
# wearing the same face as one that broke minutes ago, and the remedies differ.


def _record_failure_from_the_past(data_dir, age_seconds, monkeypatch):
    real_now = upload_status._now
    monkeypatch.setattr(upload_status, "_now", lambda: real_now() - age_seconds)
    record_upload_failure(data_dir, "hook_run", "401 expired api key")
    monkeypatch.setattr(upload_status, "_now", real_now)


def test_a_failure_past_the_cadence_is_stale_not_failing(monkeypatch, tmp_path):
    _record_failure_from_the_past(tmp_path, 66 * 86400, monkeypatch)
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"opencode": tmp_path})

    status = main._upload_health_snapshot()[0]

    assert status["health"] == "stale"
    assert status["stale"] is True
    assert status["last_seen_at"] == pytest.approx(time.time() - 66 * 86400, abs=5)
    assert main._failing_upload_agents([status]) == []


def test_the_stale_report_names_the_agent_and_its_age(monkeypatch, tmp_path):
    """Dead for two months is the fact, and 66d ago is the whole of the report."""
    _record_failure_from_the_past(tmp_path, 66 * 86400, monkeypatch)
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"opencode": tmp_path})

    snapshot = main._upload_health_snapshot()

    assert main._upload_health_label(snapshot) == "opencode stale (last attempt 66d ago)"


def test_the_line_between_stale_and_failing_is_the_age_of_the_record(monkeypatch, tmp_path):
    """The contrast the change exists to draw, side by side: two agents with the
    same failure, one recorded an hour ago and one 66 days ago."""
    recent = tmp_path / "recent"
    ancient = tmp_path / "ancient"
    _record_failure_from_the_past(recent, 3600, monkeypatch)
    _record_failure_from_the_past(ancient, 66 * 86400, monkeypatch)
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"codex": recent, "opencode": ancient})

    snapshot = {item["agent"]: item for item in main._upload_health_snapshot()}

    assert snapshot["codex"]["health"] == "failing"
    assert snapshot["codex"]["stale"] is False
    assert snapshot["opencode"]["health"] == "stale"


def test_staleness_never_clears_the_record_it_describes(monkeypatch, tmp_path):
    """Reporting the age is a read-side verdict: the file a dead integration wrote
    stays as written, so the operator can still read what it last hit."""
    _record_failure_from_the_past(tmp_path, 66 * 86400, monkeypatch)
    before = (tmp_path / "upload_status.json").read_text()

    status = upload_status.read_upload_status(tmp_path)

    assert status["health"] == "stale"
    assert (tmp_path / "upload_status.json").read_text() == before


def test_events_still_waiting_outrank_staleness(monkeypatch, tmp_path):
    """A non-empty queue is present tense — events are sitting here and will not
    reach the server — even when the hook that queued them has gone quiet."""
    _record_failure_from_the_past(tmp_path, 66 * 86400, monkeypatch)
    (tmp_path / "event_queue.jsonl").write_text("{}\n{}\n")
    monkeypatch.setattr(main, "PLUGIN_DATA_DIRS", {"opencode": tmp_path})

    status = main._upload_health_snapshot()[0]

    assert status["health"] == "failing"
    assert status["stale"] is True
