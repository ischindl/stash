"""Scheduled-agent failures must page an operator, not just log.

The Memory curator failed silently for four days in July 2026 (the managed
harness broke; the only trace was an ERROR line in celery logs nobody reads).
These tests pin the two alert paths that prevent a repeat: per-run failure
alerts, and the daily stale-watermark watchdog.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from backend.config import settings
from backend.database import get_pool
from backend.integrations.slack import client as slack_client
from backend.services import (
    agent_auth,
    agent_run_accounts,
    agent_service,
    alert_service,
    memory_service,
)
from backend.tasks import agent_schedules

from .conftest import unique_name
from .test_source_sync_claims import _configure_alerts, _disable_alerts


async def _register(client: AsyncClient) -> uuid.UUID:
    name = unique_name("alerts")
    response = await client.post(
        "/api/v1/users/register",
        json={"name": name, "password": "securepassword1", "email": f"{name}@example.com"},
    )
    assert response.status_code == 201
    return uuid.UUID(response.json()["id"])


def _capture_alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # Patching `send_alert` is a claim about configured mode: an installation
    # with no alert destination is never asked to deliver at all (STAS-268).
    # Declare the mode instead of reading the ambient value.
    _configure_alerts(monkeypatch)
    sent: list[str] = []

    async def fake_send_alert(text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(alert_service, "send_alert", fake_send_alert)
    return sent


def _no_delivery(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The Slack transport, watched rather than stubbed: `send_alert` is left
    real here, so the only way this stays unawaited is that nobody asked for a
    delivery at all."""
    post = AsyncMock()
    monkeypatch.setattr(slack_client, "post_message", post)
    return post


async def _failing_scheduled_run(
    client: AsyncClient, sprite_exec, monkeypatch: pytest.MonkeyPatch, *, cause: str
) -> tuple[uuid.UUID, str, list[str]]:
    """Put one scheduled curator on the beat, let its turn die with `cause`, and
    hand back the dispatch so the caller can run the beat's own failure
    handler. Nothing about alerting is patched: the test decides the alert mode
    and reads whatever the handler does. The third element is the lane locks
    still held at the moment the run failed — the baseline that makes "the lock
    was released" a claim about a lock this run really took."""
    from backend.services import agent_auth, sprite_agent_service

    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    held_at_failure: list[str] = []

    async def resolved_credential(user_id, prefer_provider=None, model_id=None, credential_id=None):
        return _runnable_cloud_auth()

    async def failed_turn(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        held_at_failure.extend(
            key for key in sprite_exec.redis.data if key.startswith("agent-run:")
        )
        raise RuntimeError(cause)

    monkeypatch.setattr(agent_auth, "resolve", resolved_credential)
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", failed_turn)
    dispatched: list[tuple] = []
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *args, **kwargs: dispatched.append(args),
    )
    assert await agent_schedules._run_due() == 1
    return uuid.UUID(dispatched[0][0]), dispatched[0][1], held_at_failure


@pytest.mark.asyncio
async def test_queued_curator_does_not_run_after_pause(client, pool, sprite_exec, monkeypatch):
    # `sprite_exec` is requested for its fake Redis, not for a harness turn: the
    # run fence this body takes is a Redis key, and this test never gets as far as
    # executing anything.
    from backend.services import sprite_agent_service

    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    await pool.execute("UPDATE agents SET run_mode='chat' WHERE id=$1", agent["id"])

    async def forbidden(*args, **kwargs):
        pytest.fail("A queued job must respect a subsequent pause")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", forbidden)
    await agent_schedules._run_scheduled_agent(agent["id"], "test")


async def _make_curator(
    user_id: uuid.UUID, *, curated_hours_ago: int, last_run_error: str | None
) -> dict:
    agent = await agent_service.get_or_create_curator(user_id)
    last_run_outcome = "failed" if last_run_error is not None else None
    await get_pool().execute(
        "UPDATE agents SET curated_through = $2, last_run_error = $3, "
        "last_run_outcome = $4 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(hours=curated_hours_ago),
        last_run_error,
        last_run_outcome,
    )
    return agent


@pytest.mark.asyncio
async def test_stale_failing_curator_alerts(client: AsyncClient, monkeypatch):
    user_id = await _register(client)
    await _make_curator(user_id, curated_hours_ago=72, last_run_error="opencode error")
    # A pending change — staleness only matters when there is work to curate.
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 1
    assert len(sent) == 1
    assert "stale" in sent[0] and "opencode error" in sent[0]


@pytest.mark.asyncio
async def test_skipped_by_design_curator_stays_quiet(client: AsyncClient, monkeypatch):
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = 'skipped_no_changes' WHERE id = $1", agent["id"]
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


@pytest.mark.asyncio
async def test_stale_curator_with_unresolved_run_alerts(client: AsyncClient, monkeypatch):
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = 'started' WHERE id = $1", agent["id"]
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 1
    assert len(sent) == 1 and "never resolved" in sent[0]


@pytest.mark.asyncio
async def test_disabled_mode_stale_curator_is_recorded_not_delivered(
    client: AsyncClient, monkeypatch, caplog
):
    """The daily curator watchdog is the other alert path on an installation
    that sends no alerts: it must reach its verdict and record it without
    raising, or a worker with no Slack credentials logs a fresh traceback every
    day forever and never says which curator went stale."""
    user_id = await _register(client)
    await _make_curator(user_id, curated_hours_ago=72, last_run_error="opencode error")
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    _disable_alerts(monkeypatch)
    post = _no_delivery(monkeypatch)

    with caplog.at_level(logging.INFO):
        assert await agent_schedules._alert_stale_curators() == 1

    assert post.await_count == 0
    assert [r for r in caplog.records if r.name == "backend.services.alert_service"] == []
    # The watchdog's decision stays in the log naming the curator and its cause.
    recorded = [
        r.getMessage()
        for r in caplog.records
        if r.name == "backend.tasks.agent_schedules" and r.levelno == logging.ERROR
    ]
    assert any("Memory curator" in m and "opencode error" in m for m in recorded)


@pytest.mark.asyncio
async def test_stale_curator_without_pending_changes_stays_quiet(client: AsyncClient, monkeypatch):
    # An idle user's curator legitimately never advances — nothing to curate.
    user_id = await _register(client)
    await _make_curator(user_id, curated_hours_ago=72, last_run_error="opencode error")
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


@pytest.mark.asyncio
async def test_fresh_curator_stays_quiet(client: AsyncClient, monkeypatch):
    # One bad night must not page — the watchdog only fires past the 48h bar.
    user_id = await _register(client)
    await _make_curator(user_id, curated_hours_ago=1, last_run_error="opencode error")
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


@pytest.mark.asyncio
async def test_successful_but_backlogged_curator_still_alerts(client, pool, monkeypatch):
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await agent_service.mark_run_succeeded(
        agent["id"],
        cost=agent_run_accounts.RunAccount(
            lane="personal",
            wall_seconds=1.0,
            characters_handed=100,
            characters_read=80,
            committed=True,
        ),
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "pending", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)
    assert await agent_schedules._alert_stale_curators() == 1
    assert "backlog remains after a successful batch" in sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["progress", "caught_up", "no_progress", "paused", "exhausted", "failed", "free"]
)
async def test_scoped_curator_catchup_is_bounded_and_requires_progress(
    client, pool, monkeypatch, mode
):
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    agent = await agent_service.get_agent_by_id(agent["id"])
    started = datetime.now(UTC)
    before = agent["curated_through"]
    through = started if mode == "caught_up" else before + timedelta(hours=1)
    if mode == "no_progress":
        through = before
    await pool.execute(
        "UPDATE agents SET curated_through=$2,run_mode=$3,last_run_outcome=$4 WHERE id=$1",
        agent["id"],
        through,
        "chat" if mode == "paused" else "scheduled",
        "failed" if mode == "failed" else "ran",
    )

    async def workspace(_):
        return {"id": uuid.uuid4()}

    async def entitled(_):
        return mode != "free"

    monkeypatch.setattr(billing_service, "is_pro", entitled)
    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    # Every mode here is a scoped lane, which spends the backend's own key — and the
    # chain's cost gate asks whether that key is configured at all before it answers.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")

    async def pending(*args):
        return mode != "caught_up"

    monkeypatch.setattr(agent_schedules, "_pending_input", pending)
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )
    await agent_schedules._queue_curator_catchup(agent, started, 0 if mode == "exhausted" else 2)
    if mode == "progress":
        assert queued == [
            {
                "args": [str(agent["id"])],
                "kwargs": {
                    "metered": False,
                    "platform_initiated": True,
                    "catchup_remaining": 1,
                    "catchup": True,
                },
                "countdown": 15,
            }
        ]
    else:
        assert queued == []


def _runnable_cloud_auth() -> agent_auth.RunAuth:
    """A resolved credential for a faked `agent_auth.resolve`.

    These fakes patch the resolver only to say "this lane is runnable", and used
    to return `None` because the call was awaited purely for its side effect.
    `require_run_auth` now answers the metering question off the auth it got back
    — no endpoint means a cloud key the platform funds, so metered — which makes
    the returned object load-bearing. A real `RunAuth` is the honest stub; the
    alternative would be a `None` guard that pretends to know the answer."""
    from backend.services import harness as harness_mod

    return agent_auth.RunAuth(harness=harness_mod.CLAUDE)


@pytest.mark.asyncio
async def test_run_due_failure_sends_alert(client: AsyncClient, sprite_exec, monkeypatch):
    from backend.services import agent_auth, sprite_agent_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    # Make the curator due on the next tick and eligible to run.
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )

    async def fake_resolve(user_id, prefer_provider=None, model_id=None, credential_id=None):
        return _runnable_cloud_auth()

    async def fake_run_scheduled(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        raise RuntimeError("agent turn failed: opencode error")

    monkeypatch.setattr(agent_auth, "resolve", fake_resolve)
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", fake_run_scheduled)
    sent = _capture_alerts(monkeypatch)

    dispatched = []
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *args, **kwargs: dispatched.append(args),
    )
    assert await agent_schedules._run_due() == 1
    await agent_schedules._run_scheduled_agent(uuid.UUID(dispatched[0][0]), dispatched[0][1])
    assert len(sent) == 1
    assert "Scheduled agent run failed" in sent[0] and "opencode error" in sent[0]
    # The failure is also stored on the agent, which is what the stale-curator
    # watchdog keys off — the two alert paths must stay connected.
    row = await get_pool().fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1", agent["id"]
    )
    assert row["last_run_error"] is not None and "opencode error" in row["last_run_error"]
    assert row["last_run_outcome"] == "failed"


@pytest.mark.asyncio
async def test_run_bookkeeping_failure_sends_alert(client: AsyncClient, sprite_exec, monkeypatch):
    """A run whose post-turn bookkeeping fails must record last_run_error and
    alert, exactly like a failed turn — otherwise the watermark silently stops
    advancing with no trace on the agent row."""
    # The run lock needs Redis; sprite_exec is what supplies the fake.
    from backend.services import curation_service, sprite_agent_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)

    async def fake_run_scheduled(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        return ""

    async def boom(user_id, position, now, wiki, folder_id=None, **kwargs):
        raise RuntimeError("watermark write failed")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", fake_run_scheduled)
    monkeypatch.setattr(curation_service, "complete_through", boom)
    sent = _capture_alerts(monkeypatch)

    await agent_schedules._run_scheduled_agent(uuid.UUID(agent["id"]), "202608091200")

    assert len(sent) == 1 and "watermark write failed" in sent[0]
    row = await get_pool().fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1", agent["id"]
    )
    assert row["last_run_error"] is not None and "watermark write failed" in row["last_run_error"]
    assert row["last_run_outcome"] == "failed"


@pytest.mark.asyncio
async def test_disabled_mode_run_failure_records_without_alerting(
    client: AsyncClient, sprite_exec, monkeypatch, caplog
):
    """An installation with no alert destination is in a mode, not in trouble.

    The failure handler used to call `send_alert` unconditionally, so on such a
    stack the operator's log ended in `RuntimeError: ALERT_SLACK_TEAM_ID and
    ALERT_SLACK_CHANNEL_ID are required` — a traceback from the code that tried
    to report, naming a Slack problem nobody had, while the agent's own failure
    was the thing being swallowed. Everything durable still happens: the row
    carries the agent's cause and the lane lock is released.
    """
    agent_id, stamp, held_at_failure = await _failing_scheduled_run(
        client, sprite_exec, monkeypatch, cause="agent turn failed: opencode error"
    )
    _disable_alerts(monkeypatch)
    post = _no_delivery(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="backend.services.alert_service"):
        await agent_schedules._run_scheduled_agent(agent_id, stamp)

    row = await get_pool().fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1", agent_id
    )
    assert row["last_run_outcome"] == "failed"
    assert "agent turn failed: opencode error" in row["last_run_error"]
    assert held_at_failure == [f"agent-run:{agent_id}"]
    assert f"agent-run:{agent_id}" not in sprite_exec.redis.data
    assert post.await_count == 0
    # `send_alert` logs `ALERT: …` before it delivers, so silence from that
    # logger is the proof that no delivery was even attempted.
    assert [r for r in caplog.records if r.name == "backend.services.alert_service"] == []


@pytest.mark.asyncio
async def test_configured_delivery_failure_still_raises_after_the_run_is_recorded(
    client: AsyncClient, sprite_exec, monkeypatch
):
    """The configured/disabled pair's other half: where alerts are configured,
    a delivery that genuinely fails stays loud. The gate decides whether to ask,
    never whether a broken delivery is swallowed — and it fires after the row is
    recorded, so the failure survives the page that failed to go out."""
    agent_id, stamp, held_at_failure = await _failing_scheduled_run(
        client, sprite_exec, monkeypatch, cause="agent turn failed: opencode error"
    )
    _configure_alerts(monkeypatch)

    async def undeliverable(text: str) -> None:
        raise ConnectionError("slack transport is down")

    monkeypatch.setattr(alert_service, "send_alert", undeliverable)

    with pytest.raises(ConnectionError, match="slack transport is down"):
        await agent_schedules._run_scheduled_agent(agent_id, stamp)

    row = await get_pool().fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1", agent_id
    )
    assert row["last_run_outcome"] == "failed"
    assert "agent turn failed: opencode error" in row["last_run_error"]
    assert held_at_failure == [f"agent-run:{agent_id}"]
    assert f"agent-run:{agent_id}" not in sprite_exec.redis.data


@pytest.mark.asyncio
async def test_configured_destination_without_a_bot_install_names_its_own_cause(
    client: AsyncClient, sprite_exec, monkeypatch, caplog
):
    """The state an operator lands in by following the alerting docs halfway.

    Measured on the founder stack 2026-11-03: `slack_bot_installs` held 0 rows,
    so setting the two `ALERT_SLACK_*` variables alone produces an alarm that
    cannot ring. This runs the real `send_alert` — the install lookup is what
    fails, not a stubbed transport — and pins what the operator's log then says:
    the run's own failure is already recorded (row, outcome, traceback) before the
    alert names its own cause, so the two failures sit side by side and neither
    stands in for the other.
    """
    agent_id, stamp, held_at_failure = await _failing_scheduled_run(
        client, sprite_exec, monkeypatch, cause="sprite exploded"
    )
    _configure_alerts(monkeypatch)
    assert await get_pool().fetchval("SELECT count(*) FROM slack_bot_installs") == 0

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="no Stash Slack bot installation"):
            await agent_schedules._run_scheduled_agent(agent_id, stamp)

    row = await get_pool().fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1", agent_id
    )
    assert row["last_run_outcome"] == "failed"
    assert "sprite exploded" in row["last_run_error"]
    assert held_at_failure == [f"agent-run:{agent_id}"]
    assert f"agent-run:{agent_id}" not in sprite_exec.redis.data

    # The run's own record: the handler's traceback, naming the run's cause.
    assert any(
        record.exc_info is not None and str(record.exc_info[1]) == "sprite exploded"
        for record in caplog.records
        if record.name == "backend.tasks.agent_schedules"
    )
    # The alert's own record, distinct from the run's record and from the error
    # the delivery raises: the alarm states what it meant to report even though it
    # could not deliver it.
    alert_lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "backend.services.alert_service"
    ]
    assert len(alert_lines) == 1
    assert alert_lines[0].startswith("ALERT: Scheduled agent run failed:")
    assert "sprite exploded" in alert_lines[0]


@pytest.mark.asyncio
async def test_run_due_records_no_changes_skip(client: AsyncClient, sprite_exec, monkeypatch):
    from backend.services import agent_auth, curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=1, last_run_error=None)
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
    )

    async def fake_resolve(user_id, prefer_provider=None, model_id=None, credential_id=None):
        return _runnable_cloud_auth()

    gated_by: list[str] = []

    async def no_changes(owner_user_id, user_id, position, wiki, folder_id=None):
        gated_by.append(wiki)
        return False

    monkeypatch.setattr(agent_auth, "resolve", fake_resolve)
    monkeypatch.setattr(curation_service, "has_changes_since", no_changes)

    assert await agent_schedules._run_due() == 0
    # The beat judges this curator by ITS wiki, not a hardcoded one.
    assert gated_by == ["internal"]
    outcome = await get_pool().fetchval(
        "SELECT last_run_outcome FROM agents WHERE id = $1", agent["id"]
    )
    assert outcome == "skipped_no_changes"


@pytest.mark.asyncio
async def test_run_due_records_missing_credential_skip(
    client: AsyncClient, sprite_exec, monkeypatch
):
    from backend.services import agent_auth

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=1, last_run_error=None)
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
    )

    async def no_credential(user_id, prefer_provider=None, model_id=None, credential_id=None):
        raise agent_auth.NeedsAuth

    monkeypatch.setattr(agent_auth, "resolve", no_credential)

    assert await agent_schedules._run_due() == 0
    outcome = await get_pool().fetchval(
        "SELECT last_run_outcome FROM agents WHERE id = $1", agent["id"]
    )
    assert outcome == "skipped_no_credential"


@pytest.mark.asyncio
async def test_deleted_agent_run_is_a_quiet_no_op(client: AsyncClient, monkeypatch):
    """An agent deleted between the beat tick and its dispatched run has
    nothing to run and no row left to record a failure on — the task must
    return quietly instead of dying as a bare task error."""
    sent = _capture_alerts(monkeypatch)
    await agent_schedules._run_scheduled_agent(uuid.uuid4(), "202608091200")
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "scheduled"])
async def test_catchup_dispatch_failure_preserves_completed_batch_and_charge(
    client, pool, sprite_exec, monkeypatch, trigger
):
    from backend.services import sprite_agent_service

    uid = await _register(client)
    agent = await _make_curator(uid, curated_hours_ago=72, last_run_error=None)

    async def completed(*args, **kwargs):
        return "Completed."

    async def unavailable(*args, **kwargs):
        raise RuntimeError("broker unavailable")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", completed)
    monkeypatch.setattr(agent_schedules, "_queue_curator_catchup", unavailable)
    alerts = _capture_alerts(monkeypatch)
    if trigger == "manual":
        await agent_schedules._run_curator_now(agent["id"])
    else:
        await agent_service.mark_run(agent["id"])
        await agent_schedules._run_scheduled_agent(agent["id"], "dispatch-failure")
    current = await agent_service.get_agent_by_id(agent["id"])
    assert current["last_run_outcome"] == "ran"
    assert current["last_run_error"] is None
    assert current["month_run_count"] == 1
    assert current["curated_through"] > datetime.now(UTC) - timedelta(minutes=1)
    assert len(alerts) == 1 and "catch-up dispatch failed" in alerts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "scheduled"])
async def test_busy_scoped_curator_refunds_only_skipped_run(
    client, pool, monkeypatch, trigger, sprite_exec
):
    from backend.services import scoped_curation_service, sprite_agent_service

    uid = await _register(client)
    agent = await _make_curator(uid, curated_hours_ago=72, last_run_error=None)
    before = (await agent_service.get_agent_by_id(agent["id"]))["curated_through"]
    await agent_service.mark_run(agent["id"])

    async def workspace(_):
        return {"id": uuid.uuid4()}

    async def busy(*args, **kwargs):
        raise sprite_agent_service.TurnInProgress

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", busy)
    alerts = _capture_alerts(monkeypatch)
    if trigger == "manual":
        await agent_schedules._run_curator_now(agent["id"])
    else:
        await agent_service.mark_run(agent["id"])
        await agent_schedules._run_scheduled_agent(agent["id"], "busy")
    current = await agent_service.get_agent_by_id(agent["id"])
    assert current["month_run_count"] == 1
    assert current["last_run_outcome"] == "started"
    assert current["last_run_error"] is None
    assert current["curated_through"] == before
    assert alerts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["entitlement", "metered_lane", "local_endpoint", "input", "auth"]
)
async def test_queued_catchup_rechecks_execution_gates(
    client, pool, monkeypatch, changed, sprite_exec
):
    """The gates a queued pass re-checks, and the one that was never a gate.

    A mode used to live here that denied a chain because the lane had lost its workspace.
    It is gone, and `local_endpoint` is its replacement: what admits a chained pass is what
    the pass COSTS, so `metered_lane` and `local_endpoint` are one row on one `plan='free'`
    account differing only in the answer the cost resolver gives, and only one of them runs
    a model turn. The plan is not among the variables that separate them.
    """
    from backend.services import (
        agent_auth,
        billing_service,
        scoped_curation_service,
        sprite_agent_service,
    )

    uid = await _register(client)
    agent = await _make_curator(uid, curated_hours_ago=72, last_run_error=None)

    # What the NEXT pass costs, which is the only spend question a chain asks. A scoped
    # workspace pays with the backend's key; a personal lane pays with whatever it dials.
    metered = {"entitlement": True, "metered_lane": True, "local_endpoint": False}.get(
        changed, True
    )

    async def workspace(_):
        return None if changed in ("metered_lane", "local_endpoint") else {"id": uuid.uuid4()}

    async def entitled(_):
        return changed == "input"

    async def pending(*args):
        return changed != "input"

    async def cost(_, **kwargs):
        if changed == "auth":
            raise agent_auth.ProviderNotConfigured("revoked")
        return metered

    started: list[str] = []

    async def pretend_run(*args, **kwargs):
        started.append("ran")
        return "Curated."

    async def forbidden(*args, **kwargs):
        pytest.fail("Catch-up must recheck its gates before starting a model run")

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", cost)
    monkeypatch.setattr(billing_service, "is_pro", entitled)
    monkeypatch.setattr(agent_schedules, "_pending_input", pending)
    monkeypatch.setattr(
        sprite_agent_service,
        "run_scheduled",
        pretend_run if changed == "local_endpoint" else forbidden,
    )
    if changed == "auth":
        with pytest.raises(agent_auth.ProviderNotConfigured):
            await agent_schedules._run_curator_now(agent["id"], metered=False, catchup=True)
    else:
        await agent_schedules._run_curator_now(agent["id"], metered=False, catchup=True)
    if changed == "local_endpoint":
        assert started == ["ran"], (
            "a free account's own endpoint was denied its chained pass: permission is the"
            " cost of the pass, not the plan"
        )
        return
    current = await agent_service.get_agent_by_id(agent["id"])
    assert started == []
    assert current["last_run_outcome"] is None
    assert current["month_run_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["own", "platform"])
async def test_the_chain_permission_line_names_both_answers_and_the_decision(
    client, pool, monkeypatch, caplog, endpoint
):
    """AC (d)'s accounting record, in both directions of the one variable that decides.

    A reader of the log has to be able to tell a declined chain from a stalled one, because
    the row says only that no next pass arrived. So the line carries the cost answer, the
    plan answer, and the decision, and it is written whichever way the decision goes — it is
    the same evidence in both directions, with only the endpoint the curator dials
    differing between these two modes, and the plan `free` fixed in both.
    """
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    agent = await agent_service.get_agent_by_id(agent["id"])
    started = datetime.now(UTC)
    # The chain continues from a successful, advancing batch, so the lane is seeded that
    # way; `agent` keeps the pre-update watermark, which is what makes the advance progress.
    await pool.execute(
        "UPDATE agents SET curated_through=$2, run_mode='scheduled', last_run_outcome='ran' "
        "WHERE id=$1",
        agent["id"],
        started + timedelta(milliseconds=1),
    )
    metered = endpoint == "platform"

    async def cost(_, **kwargs):
        return metered

    async def free(_):
        return False

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", cost)
    monkeypatch.setattr(billing_service, "is_pro", free)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )
    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await agent_schedules._queue_curator_catchup(agent, started, 2, workspace=None)

    lines = [
        record.getMessage()
        for record in caplog.records
        if "may chain its next pass" in record.getMessage()
    ]
    assert len(lines) == 1, f"the chain decision was reported {len(lines)} times: {lines}"
    assert f"metered={metered}" in lines[0], lines[0]
    assert "is_pro=False" in lines[0], lines[0]
    assert ("chaining" if not metered else "declining") in lines[0], lines[0]
    assert (len(queued) == 1) is (not metered), f"queued={queued} metered={metered}"


@pytest.mark.asyncio
async def test_weekly_curator_is_not_stale_before_its_next_scheduled_run(client, pool, monkeypatch):
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    previous = datetime.now(UTC) - timedelta(days=3)
    cron = f"0 0 * * {(previous.weekday() + 1) % 7}"
    await pool.execute(
        "UPDATE agents SET last_run_outcome='ran',schedule_cron=$2 WHERE id=$1", agent["id"], cron
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "pending", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)
    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


@pytest.mark.asyncio
async def test_failed_without_message_is_not_reported_as_stuck(client, pool, monkeypatch):
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await pool.execute("UPDATE agents SET last_run_outcome='failed' WHERE id=$1", agent["id"])
    await memory_service.push_event(
        user_id, "test", "user_message", "pending", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)
    assert await agent_schedules._alert_stale_curators() == 1
    assert "last run failed without an error message" in sent[0]
    assert "never resolved" not in sent[0]


@pytest.mark.asyncio
async def test_catchup_budget_is_atomic_shared_and_expires_after_24_hours(client, pool):
    import asyncio

    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    claims = await asyncio.gather(*(agent_service.claim_catchup(agent["id"], 7) for _ in range(20)))
    assert sum(claims) == 7
    # Starting other manual/scheduled/first-day runs cannot reset this allowance.
    await agent_service.mark_run(agent["id"])
    await agent_service.mark_run(agent["id"], metered=False)
    assert not await agent_service.claim_catchup(agent["id"], 7)
    await pool.execute(
        "UPDATE agents SET catchup_window_started=now()-interval '25 hours' WHERE id=$1",
        agent["id"],
    )
    assert await agent_service.claim_catchup(agent["id"], 7)
    assert await pool.fetchval("SELECT catchup_runs FROM agents WHERE id=$1", agent["id"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "beat"])
async def test_busy_attempt_does_not_erase_previous_status_or_consume_tick(
    client, pool, monkeypatch, sprite_exec, trigger
):
    from backend.services import scoped_curation_service, sprite_agent_service

    user_id = await _register(client)
    agent = await _make_curator(
        user_id, curated_hours_ago=72, last_run_error="Previous worker error"
    )
    await pool.execute(
        "UPDATE agents SET schedule_cron='* * * * *',last_run_at=now()-interval '5 minutes' WHERE id=$1",
        agent["id"],
    )

    async def workspace(_):
        return {"id": uuid.uuid4()}

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    before = await agent_service.get_agent_by_id(agent["id"])
    async with sprite_agent_service._TurnLock(
        f"scoped-curator-{agent['id']}", settings.AGENT_TURN_TIMEOUT_SECONDS
    ):
        if trigger == "manual":
            await agent_schedules._run_curator_now(agent["id"])
        else:
            assert await agent_schedules._run_due() == 0
    after = await agent_service.get_agent_by_id(agent["id"])
    for key in (
        "last_run_at",
        "last_run_error",
        "last_run_outcome",
        "month_run_count",
        "month_run_anchor",
    ):
        assert before[key] == after[key]


@pytest.mark.asyncio
async def test_catchup_uses_pending_input_not_outer_task_start_time(client, pool, monkeypatch):
    from backend.services import billing_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    agent = await agent_service.get_agent_by_id(agent["id"])
    started = datetime.now(UTC)
    await pool.execute(
        "UPDATE agents SET curated_through=$2,last_run_outcome='ran' WHERE id=$1",
        agent["id"],
        started + timedelta(milliseconds=1),
    )

    async def yes(*args):
        return True

    monkeypatch.setattr(billing_service, "is_pro", yes)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    # The lane this queues on is scoped, so its cost answer needs the backend key present.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )
    await agent_schedules._queue_curator_catchup(agent, started, 2, workspace={"id": uuid.uuid4()})
    assert len(queued) == 1


@pytest.mark.asyncio
async def test_exhausted_shared_catchup_allowance_never_starts_model(
    client, pool, monkeypatch, sprite_exec
):
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error="Earlier error")
    await pool.execute(
        "UPDATE agents SET catchup_window_started=now(),catchup_runs=7 WHERE id=$1", agent["id"]
    )

    async def workspace(_):
        return {"id": uuid.uuid4()}

    async def yes(*args, **kwargs):
        return True

    async def forbidden(*args, **kwargs):
        pytest.fail("Exhausted catch-up budget must stop before execution")

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", yes)
    monkeypatch.setattr(billing_service, "is_pro", yes)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    monkeypatch.setattr(agent_schedules, "_run_turn", forbidden)
    before = await agent_service.get_agent_by_id(agent["id"])
    await agent_schedules._run_curator_now(agent["id"], metered=False, catchup=True)
    after = await agent_service.get_agent_by_id(agent["id"])
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["busy", "failure"])
async def test_refunds_do_not_change_an_old_month_counter(client, pool, reason):
    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    await pool.execute(
        "UPDATE agents SET month_run_anchor=(now()-interval '2 months')::date,month_run_count=3 WHERE id=$1",
        agent["id"],
    )
    if reason == "busy":
        await agent_schedules._skip_busy_curator(
            agent["id"],
            metered=True,
            cost=agent_run_accounts.RunAccount(
                lane="personal", reason="already_running", wall_seconds=1.0
            ),
        )
    else:
        await agent_service.mark_run_failed(
            agent["id"],
            "Failed",
            cost=agent_run_accounts.RunAccount(
                lane="personal", reason="error", wall_seconds=1.0, committed=None
            ),
        )
    assert await pool.fetchval("SELECT month_run_count FROM agents WHERE id=$1", agent["id"]) == 3


# ---------------------------------------------------------------------------
# STAS-376: the catch-up cadence ceiling is derived from the curator allowance,
# and an allowance-blocked lane is reported instead of reading as healthy.
# ---------------------------------------------------------------------------


def test_the_catchup_ceiling_is_the_floor_at_default_settings():
    """The bug being closed lives only in deployments that raise their own
    allowance, so the regression that must be impossible is a default install
    drifting by even one run."""
    assert agent_schedules.curator_catchup_pass_ceiling() == settings.CURATOR_CATCHUP_PASSES


def test_a_declared_cadence_is_the_deployments_own_number(monkeypatch):
    """The bound became a deployment setting, so both terms of it must answer.

    A stack that declares 96 gets 96, the month's allowance still wins over a declared
    cadence once it is wide enough to, and neither of those touches what a run is metered
    at -- `test_a_free_lanes_chain_refuses...` next to this one is what proves the
    entitlement itself never moved.
    """
    monkeypatch.setattr(settings, "CURATOR_CATCHUP_PASSES", 96)
    monkeypatch.setattr(settings, "FREE_CURATOR_RUNS_PER_MONTH", 10)
    assert agent_schedules.curator_catchup_pass_ceiling() == 96
    monkeypatch.setattr(settings, "FREE_CURATOR_RUNS_PER_MONTH", 3411)
    assert agent_schedules.curator_catchup_pass_ceiling() == 3411 // 31


@pytest.mark.asyncio
async def test_catchup_bound_a_lane_claims_tracks_the_allowance_not_the_constant(
    client, pool, monkeypatch
):
    """Raising the month's curator allowance widens the catch-up bound, and the
    bound a pass actually *claims* is the widened one.

    The claim is the assertion that matters: a pass that planned 10 but claimed 7
    would still stop at 7, which is the bug. The constant would allow only 7
    attempts, so a limit of 9 is only reachable through the entitlement.
    """
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await pool.execute("UPDATE agents SET run_mode='scheduled' WHERE id=$1", agent["id"])
    agent = await agent_service.get_agent_by_id(agent["id"])

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", lambda _a: {"id": None})
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", yes)
    monkeypatch.setattr(billing_service, "is_pro", yes)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    # Stop the pass at the claim so nothing runs: returning False is the real
    # "allowance spent" outcome and takes the function straight to its return.
    claim = AsyncMock(return_value=False)
    monkeypatch.setattr(agent_service, "claim_catchup", claim)

    await agent_schedules._run_curator_locked(
        agent, {"id": uuid.uuid4()}, False, False, None, True, True
    )
    assert claim.await_args.args[1] == settings.CURATOR_CATCHUP_PASSES - 1

    monkeypatch.setattr(settings, "FREE_CURATOR_RUNS_PER_MONTH", 310)
    assert agent_schedules.curator_catchup_pass_ceiling() == 10
    await agent_schedules._run_curator_locked(
        agent, {"id": uuid.uuid4()}, False, False, None, True, True
    )
    assert claim.await_args.args[1] == 10 - 1


@pytest.mark.asyncio
async def test_a_chain_started_under_a_raised_allowance_queues_the_wider_budget(
    client, pool, monkeypatch
):
    """The queued dispatch carries the entitlement's budget, so the chain is
    planned against the allowance the operator declared rather than the floor."""
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    started = datetime.now(UTC)
    # A catch-up chain only continues from a successful, advancing batch, so the
    # lane is seeded that way before the dispatch is attempted. `agent` keeps its
    # pre-update watermark: the advance is what the chain reads as progress.
    await pool.execute(
        "UPDATE agents SET curated_through=$2, run_mode='scheduled', last_run_outcome='ran' "
        "WHERE id=$1",
        agent["id"],
        started,
    )

    async def yes(*args, **kwargs):
        return True

    async def workspace(_agent):
        return {"id": None}

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(billing_service, "is_pro", yes)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    # A scoped lane's cost answer is only resolvable with the backend key it spends.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )

    monkeypatch.setattr(settings, "FREE_CURATOR_RUNS_PER_MONTH", 310)
    await agent_schedules._queue_curator_catchup(
        agent, started, agent_schedules.curator_catchup_pass_ceiling() - 1
    )
    # The chain start hands over ceiling - 1 and each dispatch reserves one for
    # itself, so a raised allowance plans 8 further passes where the constant
    # plans 6. The floor value is asserted in the same test so a drift in either
    # direction fails.
    assert queued == [
        {
            "args": [str(agent["id"])],
            "kwargs": {
                "metered": False,
                "platform_initiated": True,
                "catchup_remaining": 8,
                "catchup": True,
            },
            "countdown": 15,
        }
    ]

    queued.clear()
    monkeypatch.setattr(settings, "FREE_CURATOR_RUNS_PER_MONTH", 10)
    await agent_schedules._queue_curator_catchup(
        agent, started, agent_schedules.curator_catchup_pass_ceiling() - 1
    )
    assert queued == [
        {
            "args": [str(agent["id"])],
            "kwargs": {
                "metered": False,
                "platform_initiated": True,
                "catchup_remaining": 6,
                "catchup": True,
            },
            "countdown": 15,
        }
    ]


# The catch-up chain that continues: switched on, its last run resolved `ran`, a
# checkpoint on the row, the lane advanced past the watermark its dispatch carried,
# a pass the platform is not paying for, and input still pending. Each case below
# spoils exactly one of those facts, so the token it must print is the fact it spoiled.
# A lost workspace is not among them: what admits a chained pass is what the pass COSTS
# (`_chain_permitted`), and a lane with no workspace is simply an unmetered one.
_CHAIN_CONTINUES = {
    "guard": "",
    "column": None,
    "value": None,
    "patch": None,
    "carried_watermark": "stale",
}

_CHAIN_STOPS = [
    pytest.param({"guard": "curator_off", "column": "run_mode", "value": "chat"}, id="curator_off"),
    pytest.param(
        {"guard": "outcome_not_ran", "column": "last_run_outcome", "value": "failed"},
        id="outcome_not_ran",
    ),
    # A row with no checkpoint at all and a row whose checkpoint did not move are one
    # stop for the chain — nothing was committed to chain onto — so both print `no_progress`.
    pytest.param(
        {"guard": "no_progress", "column": "curated_through", "value": None},
        id="no_checkpoint",
    ),
    pytest.param({"guard": "no_progress", "carried_watermark": "current"}, id="no_progress"),
    pytest.param({"guard": "not_pro", "patch": "not_pro"}, id="not_pro"),
    pytest.param({"guard": "no_pending_input", "patch": "no_pending_input"}, id="no_pending_input"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", _CHAIN_STOPS)
async def test_a_catch_up_chain_that_stops_names_the_condition_that_stopped_it(
    client: AsyncClient,
    pool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stop: dict,
):
    """A chain that halted mid-backlog must not read like a chain that finished.

    Most of the exits from `_queue_curator_catchup` used to return without a word, so
    the backlog that stopped advancing was indistinguishable from a lane that had
    caught up — and the operator's remaining history was the thing left unspoken
    about. The compound `or` became sequential checks in the same order, which is
    behavior-identical (no `apply_async` on any of these paths) and buys exactly this
    line. The cost answer is the exception: `_chain_permitted` already wrote its own
    line, so it carries the `guard=` token rather than gaining a second one.
    """
    from backend.services import billing_service, scoped_curation_service

    case = _CHAIN_CONTINUES | stop
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    started = datetime.now(UTC)
    await pool.execute(
        "UPDATE agents SET curated_through=$2, run_mode='scheduled', last_run_outcome='ran'"
        " WHERE id=$1",
        agent["id"],
        started,
    )
    if case["column"] is not None:
        await pool.execute(
            f"UPDATE agents SET {case['column']} = $2 WHERE id = $1",
            agent["id"],
            case["value"],
        )
    current = await agent_service.get_agent_by_id(agent["id"])
    # `stale` is the normal case: the dispatch carries the watermark its own run
    # read, and the lane advanced underneath it. `current` is a run that
    # checkpointed nothing, which is the `no_progress` gate.
    carried = current if case["carried_watermark"] == "current" else agent

    async def yes(*args, **kwargs):
        return True

    async def no(*args, **kwargs):
        return False

    async def workspace(_agent):
        return {"id": None}

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(billing_service, "is_pro", no if case["patch"] == "not_pro" else yes)
    monkeypatch.setattr(
        agent_schedules, "_pending_input", no if case["patch"] == "no_pending_input" else yes
    )
    # The cases that reach the cost gate ask it of a scoped lane, whose answer is only
    # resolvable with the backend key that lane spends.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await agent_schedules._queue_curator_catchup(carried, started, 5)

    assert queued == [], "a stopped chain must not queue another paid pass"
    stopped = [
        record.getMessage()
        for record in caplog.records
        if record.name == "backend.tasks.agent_schedules"
        and f"guard={case['guard']}" in record.getMessage()
    ]
    assert stopped, f"no INFO line naming guard={case['guard']}: {caplog.text}"
    assert str(agent["id"]) in stopped[0]


@pytest.mark.asyncio
async def test_a_chain_that_ran_out_of_passes_says_that_instead_of_a_guard(
    client: AsyncClient, pool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The exhausted bound is the one stop that was already loud, and it stays the
    only one at WARNING: it is the case where input is still pending and nothing
    will re-queue the lane until the next scheduled tick. Naming it with a `guard=`
    token too would collapse the two readings this card exists to separate.
    """
    from backend.services import billing_service, scoped_curation_service

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    started = datetime.now(UTC)
    await pool.execute(
        "UPDATE agents SET curated_through=$2, run_mode='scheduled', last_run_outcome='ran'"
        " WHERE id=$1",
        agent["id"],
        started,
    )

    async def yes(*args, **kwargs):
        return True

    async def workspace(_agent):
        return {"id": None}

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", workspace)
    monkeypatch.setattr(billing_service, "is_pro", yes)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    # The lane reaches the cost gate, and a scoped lane's answer needs the key it spends.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    queued = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await agent_schedules._queue_curator_catchup(agent, started, 0)

    assert queued == []
    assert "exhausted" in caplog.text
    assert "guard=" not in caplog.text


@pytest.mark.asyncio
async def test_an_allowance_blocked_curator_is_reported_with_its_backlog(client, pool, monkeypatch):
    """A lane frozen by the monthly allowance used to be indistinguishable from
    a healthy one, and the drain could not survive it.

    `last_run_error` is deliberately populated with an unrelated older failure:
    `mark_run_skipped` writes the outcome and nothing else, so a line built from
    the error column would print a cause that has nothing to do with the stop.
    The report must name the allowance and carry the backlog number, because the
    decision it triggers is about an account, not a lane.
    """
    from datetime import date

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error="opencode error")
    await pool.execute(
        "UPDATE agents SET last_run_outcome='skipped_credits', month_run_count=10, "
        "month_run_anchor=$2 WHERE id=$1",
        agent["id"],
        date.today(),
    )
    for _ in range(2):
        await memory_service.push_event(
            user_id, "test", "user_message", "curate me", user_id, f"sess-{uuid.uuid4()}"
        )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 1
    assert len(sent) == 1
    assert "credits" in sent[0] and "allowance" in sent[0]
    assert "10 of 10 runs used" in sent[0]
    assert "2 distinct events pending" in sent[0]
    assert "opencode error" not in sent[0]


@pytest.mark.asyncio
async def test_an_allowance_blocked_curator_with_an_open_drain_reports_the_drain_backlog(
    client, pool, monkeypatch
):
    """A lane frozen mid-backfill must be reported at the size of what it has left.

    The selection SQL finds this row on its stale watermark and `_pending_input`
    already honours the drain, so the lane reaches `stale` today — and today the
    line that follows prints the watermark's zero, because the backlog was counted
    from the watermark too. An operator reading `0 distinct events pending` beside
    a lane that has not moved in three days cannot tell a drained account from a
    wedged drain, and the decision this line triggers is about an account.
    """
    from datetime import date

    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error="opencode error")
    # Two events BEHIND the watermark and AHEAD of the drain: the only seed shape
    # where the watermark-relative and drain-relative figures disagree. They are
    # pushed first, because an ingest arriving behind the watermark rewinds that
    # watermark to just before itself — setting `curated_through` afterwards is what
    # puts the events back behind it, which is the shape a real month has.
    behind = datetime.now(UTC) - timedelta(hours=96)
    for _ in range(2):
        await memory_service.push_event(
            user_id,
            "test",
            "user_message",
            "curate me",
            user_id,
            f"sess-{uuid.uuid4()}",
            created_at=behind,
        )
    drain_at = datetime.now(UTC) - timedelta(hours=120)
    await pool.execute(
        "UPDATE agents SET last_run_outcome='skipped_credits', month_run_count=10, "
        "month_run_anchor=$2, curated_through=$3, curated_through_event_id = NULL,"
        " drain_through=$4, drain_cursor='{}'::jsonb WHERE id=$1",
        agent["id"],
        date.today(),
        datetime.now(UTC) - timedelta(hours=72),
        drain_at,
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 1
    assert len(sent) == 1
    assert "2 distinct events pending" in sent[0]
    # The line says which instant it counted from, because "2 pending" beside a
    # `last curated` date two days ago is only readable if the reader knows the
    # backlog was never measured against that date.
    assert str(drain_at) in sent[0]
    assert "0 distinct events pending" not in sent[0]


@pytest.mark.asyncio
async def test_a_curator_that_found_nothing_to_do_still_stays_quiet(client, pool, monkeypatch):
    """The widened predicate must not turn every designed skip into a page. A
    lane that resolved as `skipped_no_changes` had a run and found nothing; it is
    not the bug and must stay silent."""
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await pool.execute(
        "UPDATE agents SET last_run_outcome='skipped_no_changes' WHERE id=$1", agent["id"]
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


async def _descending_lane(user_id: uuid.UUID, *, watermark_hours_ago: int, drain_hours_ago: int):
    """A curator whose lane is mid-descent, at two ages the watchdog must tell apart.

    The watermark is written stale in BOTH cases, because that is the state a descent leaves it
    in for days: a descending drain commits windows into its own column and the incremental
    position does not move until the descent retires. What differs is the age of the drain
    column, which is the only place a running descent can be seen at all. The cursor is built by
    `descending_plan` and the column by `drain_derived_through` rather than pasted in, so the row
    is a row a run could have left behind.
    """
    from datetime import UTC

    from backend.services import curation_service

    agent = await _make_curator(user_id, curated_hours_ago=watermark_hours_ago, last_run_error=None)
    now = datetime.now(UTC)
    plan = curation_service.descending_plan(
        part_hours=24,
        floor=now - timedelta(days=40),
        seam=now - timedelta(hours=25),
        published=now - timedelta(hours=drain_hours_ago),
    )
    cursor = {"plan": plan, "parts": {}}
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome='failed', drain_through=$2, drain_cursor=$3::jsonb"
        " WHERE id=$1",
        agent["id"],
        curation_service.drain_derived_through(cursor),
        cursor,
    )
    return agent


@pytest.mark.asyncio
async def test_a_descending_curator_that_moved_its_drain_forward_stays_quiet(
    client, pool, monkeypatch
):
    """A descent that is working is not a stale curator, and the watermark cannot tell.

    The lane's watermark has not moved for three days because a descending drain commits into
    its OWN column and hands the watermark over only at retirement — which is the design, and the
    shape that would page every healthy curator in the product if the watchdog asked the
    watermark alone. Asking the further of the two positions is what lets a descent run for a
    month without an operator being told it stopped, and a just-seeded descent cannot fake it:
    that column starts at the watermark the lane is behind and only a committed boundary moves
    it, so a lane with no fresh drain edge has nothing to hide behind.
    """
    user_id = await _register(client)
    await _descending_lane(user_id, watermark_hours_ago=72, drain_hours_ago=1)
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == [], f"a descent that advanced its own column was paged: {sent}"


@pytest.mark.asyncio
async def test_a_descending_curator_that_stopped_moving_still_alerts(client, pool, monkeypatch):
    """The other half: a descent that froze mid-backlog is the bug this watchdog exists for.

    Both positions behind the cutoff is a lane that has read nothing and committed nothing for
    three days, and the drain column being present must not become an excuse that silences it —
    the widened predicate reads the FURTHER edge, so a stale lane with a pair is still stale on
    its best number.
    """
    user_id = await _register(client)
    await _descending_lane(user_id, watermark_hours_ago=72, drain_hours_ago=72)
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 1
    assert len(sent) == 1 and "stale" in sent[0]


@pytest.mark.asyncio
async def test_a_curator_that_reached_no_position_at_all_is_not_selected(client, pool, monkeypatch):
    """The guard the widened predicate REPLACED, pinned from the other side.

    STAS-492 dropped `a.curated_through IS NOT NULL` in favour of `GREATEST(curated_through,
    drain_through) < cutoff`, and the safety of that drop is SQL's own: the greatest of two NULLs
    is NULL, `NULL < cutoff` is NULL, and a NULL predicate selects nothing. A lane that has never
    reached either position therefore stays out of the report exactly as it did under the explicit
    guard — which is why no Python-side `or` stands where the guard used to be, and why
    re-introducing one as a "just be safe" COALESCE would page every never-run curator daily.

    The cursor goes back to the `{}` the column ships with: it is NOT NULL, and an empty cursor is
    exactly "no drain in flight", so this is a curator that has never run rather than a row built
    to trip a guard.
    """
    user_id = await _register(client)
    agent = await _make_curator(user_id, curated_hours_ago=72, last_run_error=None)
    await get_pool().execute(
        "UPDATE agents SET curated_through = NULL, curated_through_event_id = NULL,"
        " drain_through = NULL, drain_cursor = '{}'::jsonb, last_run_outcome = 'failed'"
        " WHERE id = $1",
        agent["id"],
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == [], f"a lane holding no position at all was paged: {sent}"

    # The same row, one instant older than the cutoff, and everything about it that could have
    # excluded it — outcome, schedule, the pending event pushed above — is unchanged. That is what
    # makes the assertion above a measurement of the NULL rather than of an unrelated filter.
    await get_pool().execute(
        "UPDATE agents SET curated_through = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(hours=72),
    )
    assert await agent_schedules._alert_stale_curators() == 1, (
        "the row was excluded by something other than its NULL positions, so the check above "
        "proves nothing about GREATEST"
    )


# ---------------------------------------------------------------------------
# The chain's progress oracle for a DRAINED lane (STAS-512).
#
# The gate that decides whether a curator gets another pass today compares the row before
# the run against the row after it. For a draining lane it compared the whole `drain_cursor`
# jsonb — and that jsonb is also where `claim_drain_part` writes a slot's
# `claim_expires_at`, so a dispatch that claimed a part, spent nothing, and committed
# nothing still made the jsonb compare unequal. On the founder stack each of the four wiki
# lanes carried `last_run_outcome: failed` with `catchup_runs` stuck at 1: a part the row's
# wall cut left no committed edge, and the next link was refused even when a sibling slot
# had committed one seconds earlier. These three pin which movements the gate may call
# progress: a committed edge, and nothing else.
# ---------------------------------------------------------------------------

HISTORICAL = datetime(2020, 1, 1, tzinfo=UTC)


def _chain_stubs(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The outside world a chained personal pass touches, stubbed the way this file stubs
    it everywhere: a lane with no workspace (so the chain asks the cost question, not the
    entitlement one), a self-funded endpoint (STAS-448: what admits a chained pass is what
    it costs), and the celery queue recorded instead of called.
    """
    from backend.services import scoped_curation_service

    async def no_workspace(_):
        return None

    async def self_funded(*_a, **_k):
        return False

    async def something_left(*_a, **_k):
        return True

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", no_workspace)
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", self_funded)
    monkeypatch.setattr(agent_schedules, "_pending_input", something_left)
    queued: list[dict] = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: queued.append(kw)
    )
    return queued


@pytest.mark.asyncio
async def test_a_bare_part_claim_is_not_the_progress_that_rearms_a_chain(
    client, pool, monkeypatch, caplog
):
    """The defect in one assertion. A slot whose ONLY change is `claim_expires_at` — the
    field `claim_drain_part` writes when a dispatch takes a part and commits nothing — must
    not read as progress, or every cut part re-arms the chain on a lane that has got
    nowhere, spending the day's bound on an unmoving cursor.
    """
    import logging

    from backend.services import curation_service

    from .test_drain_fan_out import _cut_cursor, _seed_drain

    caplog.set_level(logging.INFO, logger="backend.tasks.agent_schedules")
    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    agent_id = agent["id"]
    cursor, ids = _cut_cursor(HISTORICAL, 24, 2, max_open=4)
    await _seed_drain(pool, agent_id, curation_service.drain_derived_through(cursor), cursor)
    queued = _chain_stubs(monkeypatch)

    before = await agent_service.get_agent_by_id(agent_id)
    await pool.execute(
        "UPDATE agents SET drain_cursor = jsonb_set(drain_cursor,"
        " '{parts," + ids[0] + ",claim_expires_at}',"
        " to_jsonb(now() + interval '900 seconds')) WHERE id = $1",
        agent_id,
    )
    after = await agent_service.get_agent_by_id(agent_id)
    assert after["drain_cursor"] != before["drain_cursor"], (
        "the fixture did not change the jsonb, so this test would pass on a broken gate"
    )
    assert curation_service.drain_newest_edge(after["drain_cursor"] or {}) == (
        curation_service.drain_newest_edge(before["drain_cursor"] or {})
    ), "the fixture moved a committed edge, which is not the shape under test"

    await agent_schedules._queue_curator_catchup(
        before, datetime.now(UTC), 2, drained=True, after_ceiling=True
    )
    assert queued == [], "a bare claim re-armed the chain"
    assert any("guard=no_progress" in r.getMessage() for r in caplog.records), (
        "the chain stopped without naming its guard, so it still reads as a stall"
    )


@pytest.mark.asyncio
async def test_a_cut_part_with_a_sibling_committed_edge_continues_the_chain(
    client, pool, monkeypatch, caplog, sprite_exec
):
    """The other side of that gate, and the case the founder lanes were denied: the cut part
    committed nothing itself, but its SIBLING committed an edge while the cut turn ran. The
    drain moved, so the chain continues, and the pass it dispatches is a catch-up pass whose
    durable per-day claim is what turns `catchup_runs` from 1 into 2.

    `catchup_runs` is the number that was stuck at 1 on all four lanes, so the re-armed
    dispatch is executed as its worker would execute it rather than only inspected: the
    counter moving is the evidence that the chain really resumed and not merely spoke.
    """
    import logging

    from backend.services import curation_service

    from .test_drain_fan_out import _cut_cursor, _seed_drain

    caplog.set_level(logging.INFO, logger="backend.tasks.agent_schedules")
    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    agent_id = agent["id"]
    cursor, ids = _cut_cursor(HISTORICAL, 24, 2, max_open=4)
    await _seed_drain(pool, agent_id, curation_service.drain_derived_through(cursor), cursor)
    await pool.execute(
        "UPDATE agents SET catchup_runs = 1, catchup_window_started = now() WHERE id = $1",
        agent_id,
    )
    queued = _chain_stubs(monkeypatch)
    # The resumed pass plans and coordinates; it spends no turn of its own. The parts it
    # hands off are recorded here rather than executed, exactly as the two tests above
    # record the chain's own dispatches.
    monkeypatch.setattr(agent_schedules.run_curator_part, "apply_async", lambda *a, **k: None)
    before = await agent_service.get_agent_by_id(agent_id)
    assert await pool.fetchval("SELECT catchup_runs FROM agents WHERE id = $1", agent_id) == 1

    # The sibling's commit: its slot now carries the edge a turn would have left there.
    committed = curation_service.slot_instant(cursor["parts"][ids[1]], "to")
    await pool.execute(
        "UPDATE agents SET drain_cursor = jsonb_set("
        "drain_cursor, '{parts," + ids[1] + ",through}', to_jsonb($2::text)) WHERE id = $1",
        agent_id,
        committed.isoformat(),
    )
    moved = await agent_service.get_agent_by_id(agent_id)
    assert curation_service.drain_newest_edge(moved["drain_cursor"] or {}) == committed

    await agent_schedules._queue_curator_catchup(
        before, datetime.now(UTC), 2, drained=True, after_ceiling=True
    )
    assert len(queued) == 1, queued
    dispatch = queued[0]["kwargs"]
    assert dispatch["catchup"] is True and dispatch["catchup_remaining"] >= 1, (
        "the re-arm dispatched an ordinary run, which spends no per-day claim"
    )

    await agent_schedules._run_curator_now(
        agent_id,
        metered=dispatch["metered"],
        catchup_remaining=dispatch["catchup_remaining"],
        catchup=True,
        platform_initiated=True,
    )
    row = await pool.fetchrow(
        "SELECT catchup_runs, drain_through, drain_cursor FROM agents WHERE id = $1", agent_id
    )
    assert row["catchup_runs"] == 2, (
        "the chain spoke but the day's claim was never spent: this is the number that sat"
        " at 1 on every founder lane while its backlog grew"
    )
    assert row["drain_cursor"]["parts"], "the resumed run retired the plan it was resuming"


@pytest.mark.asyncio
async def test_a_cut_part_with_no_commit_anywhere_still_halts_at_no_progress(
    client, pool, monkeypatch, caplog
):
    """The bound survives the fix. A cut part whose run committed nothing anywhere IS the
    no-progress case the gate exists for; re-arming there would let a lane burn its whole
    day's bound — the founder's 96 passes — on slots that never move. The re-arm is for a
    sibling that moved, never for a part that did not.
    """
    import logging

    from backend.services import curation_service

    from .test_drain_fan_out import _cut_cursor, _seed_drain

    caplog.set_level(logging.INFO, logger="backend.tasks.agent_schedules")
    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    agent_id = agent["id"]
    cursor, _ids = _cut_cursor(HISTORICAL, 24, 2, max_open=4)
    await _seed_drain(pool, agent_id, curation_service.drain_derived_through(cursor), cursor)
    queued = _chain_stubs(monkeypatch)

    before = await agent_service.get_agent_by_id(agent_id)
    await agent_schedules._queue_curator_catchup(
        before, datetime.now(UTC), 2, drained=True, after_ceiling=True
    )
    assert queued == [], "a cut that followed no commit anywhere re-armed the chain"
    halt = [r.getMessage() for r in caplog.records if "guard=no_progress" in r.getMessage()]
    assert len(halt) == 1, halt


@pytest.mark.asyncio
async def test_the_beat_tick_that_seeds_a_drain_charges_itself_once_and_runs_no_turn(
    client, pool, monkeypatch, caplog, sprite_exec
):
    """The tick that opens the door spends ONE run of the monthly allowance, not two.

    `_dispatch_due_agent` charges the tick it dispatches (`mark_run`) before the run body
    ever starts, and the door fires inside that body. A body that then charged again for the
    seeded pass would bill the user a second run for the same tick, and a body that handed
    `metered=True` down into the seeded pass would spend the allowance of a lane that is
    about to run a whole gate of parts. So the answer the hand-off passes is measured here
    rather than reasoned about: one `mark_run` for the tick, `metered=False` into the seed.

    The other half is that the tick spends NO turn of its own. `_run_scheduled_locked` has no
    planned-drain branch, and `advance_drain` refuses an un-parted pass on a planned row, so a
    tick that seeded and then ran would fail on the row it just seeded. The lane is handed to
    the coordinator instead, which is what `run_curator_part` arriving and
    `sprite_agent_service.run_scheduled` never being called together prove.

    `sprite_exec` is requested for its fake Redis: the run fence this path takes is a
    Redis key, not a harness turn.
    """
    import logging

    from backend.services import agent_auth, curation_service, sprite_agent_service

    caplog.set_level(logging.INFO, logger="backend.tasks.agent_schedules")
    user_id = await _register(client)
    agent = await agent_service.get_or_create_curator(user_id)
    agent_id = uuid.UUID(str(agent["id"]))
    # Due on the next tick, three days behind, and with unread material older than one
    # window: the exact geometry the founder lanes sat in, which is what opens the door.
    watermark = datetime.now(UTC) - timedelta(days=3)
    await pool.execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2, curated_through = $3, "
        "curated_through_event_id = NULL WHERE id = $1",
        agent_id,
        datetime.now(UTC) - timedelta(minutes=5),
        watermark,
    )
    await memory_service.push_event(
        user_id,
        "test",
        "user_message",
        "three days of unread feed",
        user_id,
        f"sess-{uuid.uuid4()}",
        created_at=watermark + timedelta(hours=1),
    )

    async def resolved_credential(user_id, prefer_provider=None, model_id=None, credential_id=None):
        return _runnable_cloud_auth()

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "the tick that seeded ran a turn of its own: a planned row refuses an "
            "un-parted pass, so this turn could only have failed on the row it just seeded"
        )

    dispatched: list[tuple] = []
    parts: list = []
    monkeypatch.setattr(agent_auth, "resolve", resolved_credential)
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", forbidden)
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *a, **k: dispatched.append(a),
    )
    monkeypatch.setattr(
        agent_schedules.run_curator_part, "apply_async", lambda *a, **k: parts.append((a, k))
    )

    assert await agent_schedules._run_due() == 1, "the beat did not dispatch this curator's tick"
    assert len(dispatched) == 1, dispatched
    charged = await pool.fetchval("SELECT month_run_count FROM agents WHERE id = $1", agent_id)
    assert charged == 1, "the beat's own dispatch did not charge this tick exactly once"

    # The dispatched body, run as the worker runs it. `metered=True` is the answer
    # `_dispatch_due_agent` resolved and handed along with this tick.
    await agent_schedules._run_scheduled_agent(agent_id, "stas512-seed-tick", metered=True)

    row = await pool.fetchrow(
        "SELECT month_run_count, last_run_outcome, drain_through, drain_cursor"
        " FROM agents WHERE id = $1",
        agent_id,
    )
    assert row["month_run_count"] == charged, (
        "the seeded tick charged the monthly allowance a second time: the beat already "
        "charged it in `_dispatch_due_agent`, so the hand-off owes `metered=False`"
    )
    assert row["drain_through"] == watermark, (
        "the tick the door opened did not leave a drain rooted at its own watermark behind"
    )
    assert curation_service.drain_is_planned(dict(row)), (
        "a seeded row was handed over unplanned, so no coordinator would ever run it"
    )
    assert parts, "the tick seeded a plan and then handed nothing to the part coordinator"
    assert row["last_run_outcome"] == "ran", (
        "the seeded tick did not resolve its own row: a `started` outcome left behind is the "
        "orphan this file's whole existence is about"
    )
