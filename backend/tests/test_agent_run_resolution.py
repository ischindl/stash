"""A curator run that dies mid-turn must still resolve its lane and name its cause.

Two measured founder-stack failures drive these tests; the full measurements are
in the STAS-281 `baseline-evidence` task document.

1. The stranding. On 2026-09-28 the RunFusion lane (local/deepseek-v4) was
   stamped `started` at 12:51:57Z and was still `started` when a later dispatch
   deferred to it at 14:03:19Z ("curator run in flight ... this dispatch defers
   to it and writes nothing"). The soft time limit fired at 14:21:57Z and the
   deployed traceback shows where: `agent_schedules.py:85` -> `_celery_helpers.py:55`
   -> `base_events._run_once` -> `selectors.select` ->
   `billiard.pool.soft_timeout_sighandler`. `SoftTimeLimitExceeded` is raised by
   the loop machinery, not by a frame inside the coroutine, so the coroutine's
   `except` (which calls `mark_run_failed`) and its `finally` (which releases the
   single-flight lock) never run. The row stayed `started` and the Redis lock
   stayed held until its 6600 s TTL: the lane read as "running" for 3 h 25 min.
2. The lost evidence. Thirty-three hours of the heavy worker's logs contain
   eighteen hits of pi's cause as the bare word `terminated` and zero lines
   carrying pi's exit code or its stderr tail, because pi exits 0 whenever it
   names the error itself in-stream. The exit code and the stderr tail are what
   separate "the endpoint died mid-reasoning" from "the client stopped waiting",
   so the runner has to record them while it still has them.

Both violate the invariant `agent_service.mark_run` states: every path after
`started` must resolve the outcome as ran, failed, or skipped.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import signal
from contextlib import contextmanager
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from billiard.exceptions import SoftTimeLimitExceeded

from backend import database
from backend.celery_app import celery
from backend.database import get_pool
from backend.integrations.slack import client as slack_client
from backend.services import (
    agent_run_accounts,
    agent_service,
    alert_service,
    sprite_agent_service,
    sprite_service,
)
from backend.services import harness as harness_mod
from backend.tasks import _celery_helpers, agent_schedules

from .conftest import FakeRedis, unique_name
from .test_source_sync_claims import _configure_alerts, _disable_alerts

# Seeded away from zero so a missing refund OR a double refund is a visible
# number rather than a NULL.
MONTH_COUNT = 5

# Verbatim pi frame (recorded transcript, fixtures/pi_stream.jsonl): a turn that
# answered. Used to prove the evidence recording stays out of clean runs.
_PI_ANSWER_LINE = (
    '{"type":"message_end","message":{"role":"assistant",'
    '"content":[{"type":"text","text":"all curated "}],"api":"openai-completions",'
    '"provider":"local","model":"mock-1","usage":{"input":0,"output":0,'
    '"cacheRead":0,"cacheWrite":0,"totalTokens":0,"cost":{"input":0,"output":0,'
    '"cacheRead":0,"cacheWrite":0,"total":0}},"stopReason":"stop",'
    '"timestamp":1787416541400,"responseId":"chatcmpl-1","rawStopReason":"stop"}}'
)

# The shape the founder's transcript showed four times: pi names the transport
# death itself and exits 0. Same event STAS-288 names a cause from.
_PI_TRANSPORT_DEATH_LINE = (
    '{"type":"message_end","message":{"role":"assistant",'
    '"content":[{"type":"thinking","thinking":"Counting the tokens in my head. '
    'More thinking, still thinking. ","thinkingSignature":"reasoning_content"}],'
    '"api":"openai-completions","provider":"local","model":"mock-cut",'
    '"usage":{"input":0,"output":0,"cacheRead":0,"cacheWrite":0,"totalTokens":0,'
    '"cost":{"input":0,"output":0,"cacheRead":0,"cacheWrite":0,"total":0}},'
    '"stopReason":"error","timestamp":1790515957273,"responseId":"chatcmpl-mock",'
    '"responseModel":"mock","errorMessage":"terminated"}}'
)

# pi's own words, verbatim: a transport failure with no reasoning content to
# blame, the one shape STAS-288 leaves the endpoint's message as the cause for.
# Deriving it from the transport-death line above instead would attach a thinking
# block, whose cause is the reasoning budget and whose endpoint word STAS-288
# deliberately drops (test_pi_reasoning_only_stream.py).
_PI_ENDPOINT_ERROR_LINE = (
    '{"type":"message_end","message":{"role":"assistant","content":[],'
    '"api":"openai-completions","provider":"local","model":"mock-1",'
    '"usage":{"input":0,"output":0,"cacheRead":0,"cacheWrite":0,"totalTokens":0,'
    '"cost":{"input":0,"output":0,"cacheRead":0,"cacheWrite":0,"total":0}},'
    '"stopReason":"error","timestamp":1787416676209,"errorMessage":"Connection error."}}'
)


async def _lane() -> dict:
    """A scheduled curator lane with its month counter rolled to today."""
    user_id = uuid4()
    email = f"{unique_name('resolve')}@example.com"
    await get_pool().execute(
        "INSERT INTO users (id, name, display_name) VALUES ($1, $2, $2)", user_id, email
    )
    agent = await agent_service.get_or_create_curator(user_id)
    await get_pool().execute(
        "UPDATE agents SET run_mode = 'scheduled', month_run_count = $2, "
        "month_run_anchor = date_trunc('month', now())::date WHERE id = $1",
        agent["id"],
        MONTH_COUNT,
    )
    return await agent_service.get_agent_by_id(agent["id"])


async def _row(agent_id: UUID) -> dict:
    return dict(await get_pool().fetchrow("SELECT * FROM agents WHERE id = $1", agent_id))


async def _stamp_run(agent_id: UUID, outcome: str, *, age_seconds: int) -> None:
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = $2, last_run_at = now() - make_interval(secs => $3) "
        "WHERE id = $1",
        agent_id,
        outcome,
        age_seconds,
    )


def _capture_alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    # Patching `send_alert` is a claim about configured mode: a stack with no
    # alert destination is never asked to deliver at all (STAS-268). Declare the
    # mode rather than reading whatever the developer's .env happens to hold.
    _configure_alerts(monkeypatch)
    sent: list[str] = []

    async def fake_send_alert(text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(alert_service, "send_alert", fake_send_alert)
    return sent


def _decorator_of(module, function_name: str) -> str:
    """The decorator line above a module-level def, read from its module source."""
    lines = inspect.getsource(module).splitlines()
    definition = next(i for i, line in enumerate(lines) if line.startswith(f"def {function_name}("))
    return next(
        lines[i].strip() for i in range(definition - 1, -1, -1) if lines[i].strip().startswith("@")
    )


@pytest.fixture
def lane_locks(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    """The Redis behind the single-flight lane lock.

    `FakeRedis` implements no TTL expiry, so a lock that only production's TTL
    would clear stays visibly held here — which is the stranding this task is
    about, not a test artifact."""
    redis = FakeRedis()
    monkeypatch.setattr(sprite_agent_service, "_get_redis", lambda: redis)
    return redis


def _held_lane_locks(redis: FakeRedis) -> list[str]:
    return [key for key in redis.data if key.startswith("agent-run:")]


@pytest.fixture
def worker_loop(pool, monkeypatch: pytest.MonkeyPatch):
    """A Celery worker process, as far as a task body can be simulated.

    `run_async` asserts on the loop that `worker_process_init` opens — a signal
    pytest never fires — and a task body is synchronous, so these tests need
    their own loop that they can drive themselves rather than the loop
    pytest-asyncio is already running. The db pool has to be opened on it too:
    an asyncpg connection belongs to the loop that created it.
    """
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(_celery_helpers, "_loop", loop)
    monkeypatch.setattr(database, "pool", None)
    loop.run_until_complete(database.init_pool())
    try:
        yield loop
    finally:
        # The abandoned run's coroutine is still suspended mid-turn — the defect
        # being reproduced, not a leak to hide. Cancel it before closing.
        abandoned = asyncio.all_tasks(loop)
        for task in abandoned:
            task.cancel()
        if abandoned:
            loop.run_until_complete(asyncio.gather(*abandoned, return_exceptions=True))
        signal.setitimer(signal.ITIMER_REAL, 0)
        loop.run_until_complete(database.close_db())
        loop.close()


@contextmanager
def _billiard_soft_time_limit():
    """Raise `SoftTimeLimitExceeded` the way Celery's prefork pool does.

    billiard installs a SIGALRM handler that raises wherever the interpreter
    happens to be when the timer fires. The stalled turns below arm it just
    before their last `await`, so the loop is parked in `selectors.select` and
    the raise lands in the loop machinery — outside the coroutine — which is
    what leaves its `except`/`finally` unrun. Raising the exception from inside
    the task body would test a much easier bug and pass without the fix."""

    def _handler(signum, frame):
        raise SoftTimeLimitExceeded()

    previous = signal.signal(signal.SIGALRM, _handler)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _arm_soft_time_limit() -> None:
    signal.setitimer(signal.ITIMER_REAL, 0.25)


async def _stall(seconds: float = 30) -> None:
    await asyncio.sleep(seconds)


# --- the escape that the coroutine cannot catch (Step 4's guard) ---


def test_soft_time_limit_escape_resolves_the_lane_and_names_its_cause(
    monkeypatch, lane_locks, worker_loop
):
    lane = worker_loop.run_until_complete(_lane())

    async def stalled_turn(*args, **kwargs):
        _arm_soft_time_limit()
        await _stall()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", stalled_turn)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert "run aborted" in row["last_run_error"]
    # The exception's own name is the cause the operator reads; a bare
    # "agent turn failed" would send them looking at the wrong layer.
    assert "SoftTimeLimitExceeded" in row["last_run_error"]
    # The metered dispatch delivered nothing, so its allowance credit is back.
    assert row["month_run_count"] == MONTH_COUNT
    # And the lane must become dispatchable now, not after the lock's TTL.
    assert _held_lane_locks(lane_locks) == []


def test_soft_time_limit_escape_of_an_unmetered_run_refunds_nothing(
    monkeypatch, lane_locks, worker_loop
):
    """A first-day/platform run never charged a credit, so resolving it must not
    hand one back — `greatest(count - 1, 0)` would silently buy a free run."""
    lane = worker_loop.run_until_complete(_lane())

    async def stalled_turn(*args, **kwargs):
        _arm_soft_time_limit()
        await _stall()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", stalled_turn)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_curator_now.run(str(lane["id"]), metered=False)

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []


def test_escape_before_the_run_is_metered_invents_no_failure(monkeypatch, lane_locks, worker_loop):
    """Dying before `mark_run` leaves a lane that never started: the guard's
    resolution is a compare-and-set on `started`, so it must write nothing — and
    still hand back the lock it did take, or the lane is wedged for its TTL."""
    lane = worker_loop.run_until_complete(_lane())

    async def get_agent_then_stall(agent_id):
        _arm_soft_time_limit()
        await _stall()
        return await agent_service.get_agent_by_id(agent_id)

    monkeypatch.setattr(agent_service, "get_agent_by_id", get_agent_then_stall)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] is None
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []


def test_escape_after_the_lane_recorded_success_leaves_the_record_alone(
    monkeypatch, lane_locks, worker_loop
):
    """A run that already wrote `ran` resolved itself. A guard that stamps
    blindly would report a finished curation as a failure and refund an
    allowance the user actually spent."""
    lane = worker_loop.run_until_complete(_lane())
    real_mark_succeeded = agent_service.mark_run_succeeded

    async def mark_succeeded_then_stall(*args, **kwargs):
        # Forwards whatever the resolve call now carries: the wrapper stands in for
        # the real function, so it has to accept its whole signature.
        await real_mark_succeeded(*args, **kwargs)
        _arm_soft_time_limit()
        await _stall()

    async def succeeding_turn(*args, **kwargs):
        return None

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", succeeding_turn)
    monkeypatch.setattr(agent_service, "mark_run_succeeded", mark_succeeded_then_stall)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "ran"
    assert row["last_run_error"] is None
    assert row["month_run_count"] == MONTH_COUNT + 1
    assert _held_lane_locks(lane_locks) == []


def test_catchable_turn_failure_keeps_its_own_cause(monkeypatch, lane_locks, worker_loop):
    """A catchable turn failure already resolves its own lane from inside the
    coroutine. The escape guard in the task body must leave that record alone —
    the founder's `last_run_error` has to name the provider, not the wrapper.
    It also pins that the alert carries the cause: on 2026-09-28 the founder
    stack's `send_alert` raised for missing Slack credentials, and a lane whose
    bookkeeping depended on alerting would have been lost with the notification.
    """
    lane = worker_loop.run_until_complete(_lane())
    alerts = _capture_alerts(monkeypatch)

    async def failing_turn(*args, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", failing_turn)

    agent_schedules.run_scheduled_agent.run(str(lane["id"]), "202609281200")

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert row["last_run_error"] == "provider exploded"
    # The nightly credit is spent by the beat when it dispatches, so a failed
    # run hands it back — one refund, no more.
    assert row["month_run_count"] == MONTH_COUNT - 1
    assert _held_lane_locks(lane_locks) == []
    assert any("provider exploded" in text for text in alerts)


def test_nightly_body_escape_resolves_the_lane_too(monkeypatch, lane_locks, worker_loop):
    """`run_scheduled_agent` is the other task body, and the one the beat drives.
    It swallows a run's own failure to alert instead of re-raising, so a guard
    written only for the manual task would strand every nightly escape — and the
    nightly dispatch is what the founder's lanes live on."""
    lane = worker_loop.run_until_complete(_lane())
    # The nightly task never calls `mark_run` itself — the beat consumed the tick
    # and stamped `started` when it dispatched, so the escape has to be modelled
    # from the beat's side or this test runs a lane that never started.
    worker_loop.run_until_complete(agent_service.mark_run(lane["id"]))

    async def stalled_turn(*args, **kwargs):
        _arm_soft_time_limit()
        await _stall()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", stalled_turn)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_scheduled_agent.run(str(lane["id"]), "202609281200")

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert "run aborted" in row["last_run_error"]
    assert "SoftTimeLimitExceeded" in row["last_run_error"]
    # The credit the beat charged for this dispatch comes back: the same refund
    # rule the run's own failure path applies, one credit, no more.
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []


def test_worker_shutdown_cancellation_resolves_the_lane(monkeypatch, lane_locks, worker_loop):
    """A SIGTERM makes Celery cancel the task, and `CancelledError` is a
    `BaseException`: the coroutine's `except Exception` cannot catch it, so the
    lane would be left `started` while the worker exits for a deploy. The guard
    sits at `BaseException` level for exactly this escape."""
    lane = worker_loop.run_until_complete(_lane())

    async def cancelled_turn(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", cancelled_turn)

    with pytest.raises(asyncio.CancelledError):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert "CancelledError" in row["last_run_error"]
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []


def test_guard_releases_the_lock_when_the_coroutine_release_blows_up(
    monkeypatch, lane_locks, worker_loop
):
    """The `finally` that hands the lane back is itself an await on Redis. When
    it raises, the run has already recorded its outcome and the lock is the only
    thing left behind — 6600 s of a healthy lane reading as busy. The guard's
    release is its own delete, not a second call to the seam that just failed.
    """
    lane = worker_loop.run_until_complete(_lane())

    async def finished_turn(*args, **kwargs):
        return None

    async def exploding_release(self) -> None:
        raise RuntimeError("redis is unreachable")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", finished_turn)
    monkeypatch.setattr(sprite_agent_service._TurnLock, "release", exploding_release)

    with pytest.raises(RuntimeError, match="redis is unreachable"):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    # The run recorded its own success on the way out. A guard that stamped on
    # the way through would report a finished curation as an outage and refund a
    # credit the user genuinely spent.
    assert row["last_run_outcome"] == "ran"
    assert row["month_run_count"] == MONTH_COUNT + 1
    assert _held_lane_locks(lane_locks) == []


def test_nightly_body_releases_the_lock_without_stamping_the_resolved_lane(
    monkeypatch, lane_locks, worker_loop
):
    """The beat-driven body is the one the founder's lanes live on, so the
    no-clobber rule is tested through it too: a run that recorded `ran` and then
    lost only its Redis release must come out as `ran` with its credit spent.
    The same guard covers both bodies, but a guard written against one body's
    resolution order would strand the other's bookkeeping, and the nightly
    refund rule differs (`_run_scheduled_agent` never refunds on the happy
    path), so the values asserted here are not the manual task's."""
    lane = worker_loop.run_until_complete(_lane())
    worker_loop.run_until_complete(agent_service.mark_run(lane["id"]))

    async def finished_turn(*args, **kwargs):
        return None

    async def exploding_release(self) -> None:
        raise RuntimeError("redis is unreachable")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", finished_turn)
    monkeypatch.setattr(sprite_agent_service._TurnLock, "release", exploding_release)

    with pytest.raises(RuntimeError, match="redis is unreachable"):
        agent_schedules.run_scheduled_agent.run(str(lane["id"]), "202609281200")

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "ran"
    assert row["last_run_error"] is None
    # Spent, not refunded: the curation happened, and the guard's metered refund
    # rides on the same compare-and-set that refuses to stamp the outcome.
    assert row["month_run_count"] == MONTH_COUNT + 1
    assert _held_lane_locks(lane_locks) == []


def test_a_failing_resolution_still_propagates_the_original_escape(
    monkeypatch, lane_locks, worker_loop
):
    """Losing the resolution write must not lose the fact that the run died. The
    worker has to report its own exception, and the lane stays `started` — the
    one state the reaper is built to read — rather than being logged away."""
    lane = worker_loop.run_until_complete(_lane())

    async def stalled_turn(*args, **kwargs):
        _arm_soft_time_limit()
        await _stall()

    def broken_resolve(*args, **kwargs):
        raise RuntimeError("db is unreachable")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", stalled_turn)
    monkeypatch.setattr(agent_service, "resolve_started_runs", broken_resolve)

    with _billiard_soft_time_limit(), pytest.raises(SoftTimeLimitExceeded):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "started"
    # The charged credit stays charged: the guard never got to refund it, and the
    # sweep that picks the lane up later deliberately does not guess at metering.
    assert row["month_run_count"] == MONTH_COUNT + 1


# --- the one write both rescuers share (Step 4's resolver) ---


@pytest.mark.parametrize(
    "outcome",
    ["ran", "skipped_already_running", "failed", None],
    ids=["ran", "historical-contended-skip", "failed-earlier", "never-started"],
)
async def test_the_resolver_leaves_a_lane_that_is_not_started_alone(pool, outcome):
    """Both rescuers write from outside the run, so the row they meet may already
    have resolved: a finished curation, a pre-STAS-317 row carrying the
    `already_running` skip its contended dispatch used to record in the lane of the
    run in flight, an earlier failure, or a lane whose run died before `mark_run`
    ever stamped it. Rewriting any of those as `failed` reports work that happened
    as an outage and moves an allowance nobody spent, so the `started` test is in
    the statement itself."""
    lane = await _lane()
    if outcome is None:
        await get_pool().execute("UPDATE agents SET last_run_at = now() WHERE id = $1", lane["id"])
    else:
        await _stamp_run(lane["id"], outcome, age_seconds=60)

    flipped = await agent_service.resolve_started_runs([lane["id"]], "run aborted", metered=True)

    assert flipped == []
    row = await _row(lane["id"])
    assert row["last_run_outcome"] == outcome
    assert row["last_run_error"] is None
    assert row["month_run_count"] == MONTH_COUNT


async def test_a_lane_resolved_while_the_sweep_is_looking_is_not_flipped(pool):
    """The race the compare-and-set exists for. A sweep SELECTs its candidates,
    and between that read and its write the run itself can finish — the guard's
    resolution is a second `run_async` on the same loop, and the escaped
    coroutine is only unscheduled, not dead. The UPDATE that follows must find
    no `started` row and move nothing: the recorded success and the spent credit
    belong to the run that actually finished."""
    old_age = agent_schedules.REAP_STRIKE_AGE_SECONDS + 60
    lane = await _lane()
    await _stamp_run(lane["id"], "started", age_seconds=old_age)

    # The sweep's own SELECT, captured before the lane resolves itself.
    candidates = await get_pool().fetch(
        "SELECT id FROM agents WHERE last_run_outcome = 'started'"
        " AND last_run_at < now() - make_interval(secs => $1)",
        agent_schedules.REAP_STRIKE_AGE_SECONDS,
    )
    assert [str(row["id"]) for row in candidates] == [str(lane["id"])]

    await agent_service.mark_run_succeeded(
        lane["id"],
        cost=agent_run_accounts.RunAccount(lane="personal", wall_seconds=1.0, committed=True),
    )

    assert (
        await agent_service.resolve_started_runs(
            [row["id"] for row in candidates], "run aborted", metered=True
        )
        == []
    )
    row = await _row(lane["id"])
    assert row["last_run_outcome"] == "ran"
    assert row["last_run_error"] is None
    assert row["month_run_count"] == MONTH_COUNT


async def test_the_resolver_flips_a_started_lane_once_and_names_its_cause(pool):
    lane = await _lane()
    await _stamp_run(lane["id"], "started", age_seconds=60)

    flipped = await agent_service.resolve_started_runs([lane["id"]], "run aborted", metered=True)

    assert [str(row["id"]) for row in flipped] == [str(lane["id"])]
    row = await _row(lane["id"])
    assert row["last_run_outcome"] == "failed"
    assert row["last_run_error"] == "run aborted"
    # A run that charged the month credit is refunded exactly as
    # `mark_run_failed` refunds it; a second sweep meeting the resolved lane
    # flips nothing, so the refund cannot be applied twice.
    assert row["month_run_count"] == MONTH_COUNT - 1
    assert await agent_service.resolve_started_runs([lane["id"]], "run aborted", metered=True) == []


# --- the escape no in-process handler can catch (Step 5's reaper) ---


async def test_reaper_resolves_only_lanes_past_the_strike_age(pool, monkeypatch, lane_locks):
    fresh = await _lane()
    stranded = await _lane()
    finished = await _lane()

    await _stamp_run(fresh["id"], "started", age_seconds=60)
    await _stamp_run(
        stranded["id"], "started", age_seconds=agent_schedules.REAP_STRIKE_AGE_SECONDS + 600
    )
    await _stamp_run(
        finished["id"], "ran", age_seconds=agent_schedules.REAP_STRIKE_AGE_SECONDS + 600
    )
    await lane_locks.set(f"agent-run:{stranded['id']}", "token-of-a-dead-worker", ex=1)

    alerts = _capture_alerts(monkeypatch)
    assert await agent_schedules._reap_stranded_runs() == 1

    stranded_row = await _row(stranded["id"])
    assert stranded_row["last_run_outcome"] == "failed"
    assert "never resolved" in stranded_row["last_run_error"]
    # The reaper repairs the lane, not the accounting: `mark_run` records no
    # metering flag, so a sweep cannot tell a credit the run was charged for from
    # one the platform ran unmetered. Guessing either way would move a user's
    # allowance on a hunch, so the count is left alone and named in the alert.
    assert stranded_row["month_run_count"] == MONTH_COUNT
    # The lock outlived the worker that took it; deleting it is what makes the
    # lane dispatchable again on the next tick instead of at TTL expiry.
    assert f"agent-run:{stranded['id']}" not in lane_locks.data

    # A `started` younger than the lock TTL is a run still executing — calling
    # that dead would fail a healthy 90-minute curation.
    assert (await _row(fresh["id"]))["last_run_outcome"] == "started"
    # A resolved lane is none of the reaper's business.
    finished_row = await _row(finished["id"])
    assert finished_row["last_run_outcome"] == "ran"
    assert finished_row["month_run_count"] == MONTH_COUNT

    assert len(alerts) == 1
    # The sweep runs unattended, so its report has to identify the lane and say
    # what it did to the allowance.
    assert str(stranded["id"]) in alerts[0]
    assert "allowance untouched" in alerts[0]


async def test_a_second_reaper_pass_resolves_nothing_and_skipped_lanes_are_not_its_business(
    pool, monkeypatch, lane_locks
):
    """Two properties the first pass cannot show. The sweep is periodic, so its
    own second pass must find nothing left to do — that is what makes the refund
    in the resolver safe to run unattended. And `skipped_already_running` stays an
    outcome the CHECK constraint admits for the rows written before STAS-317: a
    sweep that counted the lanes it had already resolved as still stranded would
    report a healthy fleet as an outage on every tick."""
    stranded = await _lane()
    contended = await _lane()
    old_age = agent_schedules.REAP_STRIKE_AGE_SECONDS + 60
    await _stamp_run(stranded["id"], "started", age_seconds=old_age)
    await _stamp_run(contended["id"], "skipped_already_running", age_seconds=old_age)
    await lane_locks.set(f"agent-run:{stranded['id']}", "token-of-a-dead-worker", ex=1)

    alerts = _capture_alerts(monkeypatch)
    assert await agent_schedules._reap_stranded_runs() == 1
    assert await agent_schedules._reap_stranded_runs() == 0

    assert len(alerts) == 1
    contended_row = await _row(contended["id"])
    assert contended_row["last_run_outcome"] == "skipped_already_running"
    assert contended_row["last_run_error"] is None
    assert contended_row["month_run_count"] == MONTH_COUNT
    # The alert names one lane, and the second tick names none.
    assert str(stranded["id"]) in alerts[0]
    assert str(contended["id"]) not in alerts[0]


async def test_reaper_resolves_a_lane_whose_owner_parked_it_mid_run(pool, monkeypatch, lane_locks):
    """Pausing a curator between the beat's dispatch and the run's own gate
    produces exactly one stranded lane: `run_mode` is checked inside the
    coroutine, after `mark_run` had already stamped `started`. The sweep must not
    condition on the lane being runnable, or the lane it exists to free is the
    one lane it will never free."""
    stranded = await _lane()
    await _stamp_run(
        stranded["id"], "started", age_seconds=agent_schedules.REAP_STRIKE_AGE_SECONDS + 600
    )
    await get_pool().execute("UPDATE agents SET run_mode = 'manual' WHERE id = $1", stranded["id"])
    await lane_locks.set(f"agent-run:{stranded['id']}", "token-of-a-dead-worker", ex=1)

    alerts = _capture_alerts(monkeypatch)
    assert await agent_schedules._reap_stranded_runs() == 1

    assert (await _row(stranded["id"]))["last_run_outcome"] == "failed"
    assert f"agent-run:{stranded['id']}" not in lane_locks.data
    assert len(alerts) == 1


async def test_reaper_resolves_a_lane_without_alerting_when_the_mode_is_disabled(
    pool, monkeypatch, lane_locks, caplog
):
    """The five-minute sweep on an installation that sends no operational
    alerts: resolving the lane and dropping its lock is the whole job, and the
    sweep's own summary line is the record. An unset destination is a mode, so
    nothing may be raised here — the sweep that exists to repair stranded lanes
    must not itself end in a Slack traceback after its write already landed.
    """
    stranded = await _lane()
    await _stamp_run(
        stranded["id"], "started", age_seconds=agent_schedules.REAP_STRIKE_AGE_SECONDS + 600
    )
    await lane_locks.set(f"agent-run:{stranded['id']}", "token-of-a-dead-worker", ex=1)
    _disable_alerts(monkeypatch)
    post = AsyncMock()
    monkeypatch.setattr(slack_client, "post_message", post)

    with caplog.at_level(logging.INFO):
        assert await agent_schedules._reap_stranded_runs() == 1

    row = await _row(stranded["id"])
    assert row["last_run_outcome"] == "failed"
    assert "never resolved" in row["last_run_error"]
    assert f"agent-run:{stranded['id']}" not in lane_locks.data
    assert post.await_count == 0
    # `send_alert` logs `ALERT: …` before it delivers: silence from that logger
    # is the proof that no delivery was attempted.
    assert [r for r in caplog.records if r.name == "backend.services.alert_service"] == []
    assert any("stranded-run sweep resolved 1 lane" in r.getMessage() for r in caplog.records)


async def test_reaper_reports_a_configured_delivery_failure_after_resolving_the_lane(
    pool, monkeypatch, lane_locks
):
    """Where alerts are configured, a delivery that genuinely fails is still an
    incident and stays loud. What the mode must never reach is the lane: the
    compare-and-set and the lock drop are one committed write that precedes any
    alert, so the sweep frees the lane even when the page about it fails."""
    stranded = await _lane()
    await _stamp_run(
        stranded["id"], "started", age_seconds=agent_schedules.REAP_STRIKE_AGE_SECONDS + 600
    )
    await lane_locks.set(f"agent-run:{stranded['id']}", "token-of-a-dead-worker", ex=1)
    _configure_alerts(monkeypatch)

    async def undeliverable(text: str) -> None:
        raise ConnectionError("slack transport is down")

    monkeypatch.setattr(alert_service, "send_alert", undeliverable)

    with pytest.raises(ConnectionError, match="slack transport is down"):
        await agent_schedules._reap_stranded_runs()

    row = await _row(stranded["id"])
    assert row["last_run_outcome"] == "failed"
    assert "never resolved" in row["last_run_error"]
    assert f"agent-run:{stranded['id']}" not in lane_locks.data


def test_reaper_runs_on_beat_as_a_sweep():
    # Nothing catches these escapes in-process, so the sweep has to be periodic:
    # a beat entry is the only thing standing between a killed worker and a lane
    # that reads as "running" forever.
    entries = celery.conf.beat_schedule
    assert entries["reap-stranded-agent-runs"]["task"] == (
        "backend.tasks.agent_schedules.reap_stranded_runs"
    )
    # It is a sweep, not a harness run: what keeps it from ever holding a worker
    # slot past a real run is that its decorator declares no ceiling, so the
    # worker enforces the global conf ceiling when it executes the task. Assert
    # that declaration off the source, not off the task object: celery mirrors
    # `task_time_limit` onto the object in some versions (its `Task.from_config`
    # binding) and leaves it None in others, so an attribute equality here has a
    # verdict that moves with the installed dependency instead of with the code.
    assert _decorator_of(agent_schedules, "reap_stranded_runs") == (
        '@celery.task(name="backend.tasks.agent_schedules.reap_stranded_runs")'
    )


def test_reaper_waits_out_the_ceiling_a_live_run_may_still_be_under():
    # Until the longest legal task runtime elapses, a `started` lane may still
    # have a live worker behind it; reaping any earlier would fail a run that is
    # genuinely executing — the personal-wiki lane has no in-process wall, so the
    # worker's own hard ceiling, not one lane's turn timeout, is the bound.
    assert agent_schedules.REAP_STRIKE_AGE_SECONDS == celery.conf.task_time_limit


# --- the evidence a bad turn loses (Step 3) ---


async def _drive_harness(
    monkeypatch: pytest.MonkeyPatch,
    frames: list[dict],
    exit_code: int,
    provider_env: dict[str, str] | None = None,
):
    """Run one `_run_harness` turn over canned exec frames.

    Frames use the `{"stream": "stdout"|"stderr", "data": bytes}` shape both exec
    modes yield — the local mode the founder stack runs separates stderr into its
    own frames, which is the distinction the evidence depends on."""

    async def fake_exec_stream(sprite, argv, *, env, cwd=None):
        for frame in frames:
            yield frame
        yield {"exit_code": exit_code}

    monkeypatch.setattr(sprite_service, "exec_stream", fake_exec_stream)
    state = harness_mod.TurnState()
    events: list[dict] = []
    async for event in sprite_agent_service._run_harness(
        harness_mod.PI,
        sprite_service.Sprite(name="test-sprite"),
        ["pi", "--mode", "json"],
        state,
        provider_env or {},
    ):
        events.append(event)
    return state, events


async def test_bad_turn_names_the_cause_and_records_exit_code_and_stderr(monkeypatch):
    lane = _PI_TRANSPORT_DEATH_LINE
    state, _ = await _drive_harness(
        monkeypatch,
        [
            {"stream": "stdout", "data": (lane + "\n").encode()},
            {"stream": "stderr", "data": b"TypeError: terminated\n"},
        ],
        exit_code=0,
    )

    assert state.error is not None
    # STAS-288's named cause survives.
    assert "no answer content" in state.error
    # pi exited 0 here, so the exit code is only recoverable at this moment.
    assert "exit=0" in state.error
    assert "TypeError: terminated" in state.error


async def test_nonzero_exit_with_a_named_error_still_records_the_code(monkeypatch):
    state, _ = await _drive_harness(
        monkeypatch,
        [{"stream": "stdout", "data": (_PI_ENDPOINT_ERROR_LINE + "\n").encode()}],
        exit_code=1,
    )

    assert "Connection error." in state.error
    assert "exit=1" in state.error


async def test_stderr_never_enters_the_json_parse_buffer(monkeypatch):
    """CLI progress text on stderr is not a transcript line. Concatenating it
    into the parse buffer fabricates unparsed transcript lines and buries the
    one line that carries the cause."""
    state, _ = await _drive_harness(
        monkeypatch,
        [
            {"stream": "stderr", "data": b"npm warn unknown config\n"},
            {"stream": "stdout", "data": (_PI_TRANSPORT_DEATH_LINE + "\n").encode()},
        ],
        exit_code=0,
    )

    assert list(state.unparsed) == []
    assert "npm warn unknown config" in state.error


async def test_stderr_evidence_is_redacted(monkeypatch):
    """A CLI dying on auth echoes the env prefix it was started with, so the tail
    being kept is a secret-carrying string. It lands in a lane row that the API
    surfaces to the user, so the injected key has to be scrubbed before it does."""
    state, _ = await _drive_harness(
        monkeypatch,
        [{"stream": "stderr", "data": b"Authorization: Bearer sk-live-secret\n"}],
        exit_code=127,
        provider_env={"ANTHROPIC_API_KEY": "sk-live-secret"},
    )

    assert "sk-live-secret" not in state.error
    assert "Authorization: Bearer [redacted]" in state.error


async def test_clean_turn_records_no_failure_evidence(monkeypatch):
    state, _ = await _drive_harness(
        monkeypatch,
        [{"stream": "stdout", "data": (_PI_ANSWER_LINE + "\n").encode()}],
        exit_code=0,
    )

    # A clean turn must not collect any of the failure evidence above.
    assert state.error is None


# --- the wall that could not name itself (STAS-457) ---


async def test_a_cancellation_mid_pull_releases_the_generator_before_it_closes(lane_locks):
    """A turn cut while its harness is mid-`anext` has to leave the frame first.

    Red before the reap, with the intake's own string: closing an async generator
    whose frame is still running is what CPython refuses, so the `finally` died
    with `aclose(): asynchronous generator is already running`. That `RuntimeError`
    arrives mid-unwind and REPLACES the cancellation, which is why a walled run
    reported itself as a broken curator instead of a cut, and why this test fails
    with the intake string rather than with a missing assertion.

    Spelled as a plain task cancellation instead of a `wait_for` because this test
    is about the one frame the wall lands in; the wall above it is the next test."""
    entered = asyncio.Event()
    released: list[str] = []

    async def harness_stream():
        try:
            yield {"stream": "stdout", "data": b'{"type":"message_start"}\n'}
            entered.set()
            await asyncio.Event().wait()
        finally:
            released.append("generator released")

    async def consume():
        stream = sprite_agent_service._stoppable(harness_stream(), "mid-pull-session")
        await stream.__anext__()
        return await stream.__anext__()

    consumer = asyncio.create_task(consume())
    # The first event proves the generator is open; `entered` proves its frame is
    # inside the second pull — the exact state in which `aclose()` is refused.
    await entered.wait()
    consumer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert released == ["generator released"]
    # The `finally` ran to its end: the reap, then the stop-key delete it precedes.
    assert "agent-turn-stop:mid-pull-session" not in lane_locks.data


async def _cut_personal_turn(
    agent: dict, monkeypatch, *, draining: bool = False
) -> tuple[str, list[str], object]:
    """Run one personal-lane curator turn to its wall; return (cause, frames, read).

    The wall is the pair the resolver reads: the deployment ceiling, and the reserve a
    commit keeps back from it — two seconds to work, none reserved. Production polls the
    stop flag every 2 s, which here would be the whole wall, so the poll is lowered with
    it: a test that waits a poll per loop turn would be measuring its own polling
    constant. The harness turn emits one frame and then hangs, which is the state a wall
    is asked to end.

    The embedder is stubbed for speed, not for correctness: this developer box loads a
    local sentence-transformers model on the turn's first embed — measured 6.8 s — which
    a 2 s wall would then fire in front of, cutting a phase that is not the one under
    test. The measured entry into the exec seam with a fast embedder is 0.02 s.

    `run_chat` and `run_scheduled` are deliberately NOT patched. Patching either puts a
    mock between the wall and the frame it cuts, and a card whose premise is "a test that
    would not have caught it" cannot repay that."""
    from backend.services import curation_service, embeddings
    from backend.services.embeddings import auto as embeddings_auto

    class InstantEmbedder(embeddings.BaseEmbedder):
        name = "instant"
        dims = 4

        async def embed_batch(self, texts: list[str]):
            return [[0.0, 1.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(embeddings_auto, "_embedder", InstantEmbedder())

    released: list[str] = []

    async def turn_that_never_ends(sprite, argv, *, env, cwd=None):
        try:
            yield {"stream": "stdout", "data": b'{"type":"message_start"}\n'}
            await asyncio.Event().wait()
        finally:
            released.append("exec released")

    monkeypatch.setattr(sprite_service, "exec_stream", turn_that_never_ends)
    monkeypatch.setattr(agent_service.settings, "AGENT_TURN_TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(agent_service, "RUN_COMMIT_RESERVE_SECONDS", 0)
    monkeypatch.setattr(sprite_agent_service, "_STOP_POLL_SECONDS", 0.05)

    read = curation_service.position_of(agent)
    with pytest.raises(sprite_agent_service.RunCeilingExceeded) as raised:
        async with asyncio.timeout(8):
            await sprite_agent_service.run_scheduled(agent, "202611140300", read, draining=draining)
    return str(raised.value), released, read


async def test_the_personal_lane_wall_cuts_the_turn_and_names_the_unread_feed(
    pool, monkeypatch, sprite_exec
):
    """The founder's failure, reproduced on the lane that produced it.

    The heavy worker's log names the personal lane: `sprite_agent_service.py:1144`
    inside `run_chat`, raised out of `async for event in _stoppable(turn, ...)`. So
    this is the personal lane, undiverted, with the real runner and the real wall.

    Red before the fix this test dies with the intake's
    `aclose(): asynchronous generator is already running`: the close error replaced
    the cancellation, `run_chat` recorded it as a turn failure, and the
    `except TimeoutError` that turns a cut into a ceiling never ran."""
    from backend.services import scoped_curation_service

    lane = await _lane()
    agent = await agent_service.get_agent_by_id(lane["id"])
    assert await scoped_curation_service.workspace_for_agent(agent) is None, (
        "the scoped lane has its own wall; this is the one that died"
    )
    assert agent["digest_provider"] is None, "a digest phase would spend a turn before the wall"

    message, released, read = await _cut_personal_turn(agent, monkeypatch)

    assert "Curator curation exceeded its run time limit of 2s" in message
    assert "unread" in message, "a cut has to say the feed was left unread"
    assert str(read.at) in message, "the unread backlog has to be a location, not a guess"
    assert released == ["exec released"], "a cut that ends no harness turn cut nothing"


@pytest.mark.parametrize("freshly_seeded", [True, False])
async def test_the_wall_of_a_draining_run_names_the_drain_it_left_unread(
    pool, monkeypatch, sprite_exec, freshly_seeded
):
    """A cut drain names the pair it stopped on, not the watermark it may write.

    `draining` is the dispatcher's fact — `full_history or drain is not None` — so a run
    can be working a drain whose pair the row does not carry yet: `full_history` seeds one
    inside the run spec, and a backfill of months of history is exactly that run. The
    position its next pass resumes from is the drain pair, which sits BEHIND the watermark
    by design, so a cause pointing at the watermark names a position the drain never read
    from.

    Measured on the founder copy 2026-11-16: the first cut of a seeded drain wrote
    `last_run_error` as `... reading from watermark position at=None event=None`, while
    the run had been handed the first drain slice of a 57,467-event corpus."""
    from datetime import UTC, datetime

    from backend.services import curation_service

    lane = await _lane()
    agent = await agent_service.get_agent_by_id(lane["id"])
    assert agent["digest_provider"] is None, "a digest phase would spend a turn before the wall"

    drain_at = None
    if not freshly_seeded:
        drain_at = datetime(2026, 11, 14, 3, 0, tzinfo=UTC)
        await get_pool().execute(
            "UPDATE agents SET drain_through = $2 WHERE id = $1", agent["id"], drain_at
        )
        # The run reads the pair off the row it was dispatched with, so the row has to be
        # re-read: a test that handed over the pre-update dict would be testing the
        # seeded arm twice.
        agent = await agent_service.get_agent_by_id(agent["id"])
        assert curation_service.drain_of(agent) is not None, (
            "a committed pair is what a resumed drain resumes from"
        )
    else:
        assert curation_service.drain_of(agent) is None, "a seeded drain has no pair to name"

    message, released, _read = await _cut_personal_turn(agent, monkeypatch, draining=True)

    assert "Curator curation exceeded its run time limit of 2s" in message
    assert "unread" in message
    assert "drain position" in message, "the unread source is the drain, not the watermark"
    assert "watermark" not in message, "the watermark is the position this run may not write"
    if freshly_seeded:
        assert "drain position at=None" in message, (
            "a seeded drain has read nothing: the feed's own start is its resume point"
        )
    else:
        assert str(drain_at) in message, "the next pass has to resume from the pair named here"
    assert released == ["exec released"], "a cut that ends no harness turn cut nothing"


@pytest.mark.parametrize("metered", [True, False])
def test_a_beat_tick_whose_agent_stopped_being_scheduled_resolves_its_own_row(
    metered, monkeypatch, lane_locks, worker_loop
):
    """The one post-charge exit in the file with nobody holding its row.

    The beat charges the tick and stamps `started` before it dispatches. When the
    row's `run_mode` had changed since, the nightly body returned, and a clean
    return is exactly what the task wrapper reads as success: the row stayed
    `started`, the credit stayed spent, `last_run_error` stayed NULL and no line was
    written — while `mark_run`'s own promise says every path after `started`
    resolves. A curator switched off mid-dispatch thus read as "running" to every
    reader until the five-minute sweep noticed, and the switched-off curator is
    exactly the row nobody is watching.

    Red before the fix: the row is still `started` and the counter never moves. This
    is a pin of a fixed defect, not of the two escape arms below, which already had
    an owner and had to keep one."""
    lane = worker_loop.run_until_complete(_lane())
    alerts = _capture_alerts(monkeypatch)
    # The beat's side of the dispatch: charge the tick and stamp it `started`...
    worker_loop.run_until_complete(agent_service.mark_run(lane["id"], metered=metered))
    # ...then have the row switch off before the worker ever picks the tick up.
    worker_loop.run_until_complete(
        get_pool().execute("UPDATE agents SET run_mode = 'manual' WHERE id = $1", lane["id"])
    )
    assert worker_loop.run_until_complete(_row(lane["id"]))["last_run_outcome"] == "started"

    agent_schedules.run_scheduled_agent.run(str(lane["id"]), "202611140300", metered=metered)

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert "agent run resolved without running" in row["last_run_error"]
    # The mode it FOUND is the fact the tick has to record, not the mode it expected.
    assert "run_mode=manual" in row["last_run_error"]
    # A metered tick gets its charge back; an unmetered one invented no charge to
    # refund, and the resolver is told which of the two it is rather than guessing.
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []
    # A switched-off curator is a user's decision, not an outage: the handler that
    # pages a human stays out of this exit.
    assert alerts == []


def test_an_escaped_cancellation_resolves_the_lane_under_its_own_prefix(
    monkeypatch, lane_locks, worker_loop
):
    """PIN (not red first): the escape guard already owned this exit, and this
    records the wording the operator reads. The guard's text is the only thing a
    `last_run_error` reader has, and the prefix is what separates "the worker died
    mid-run" from "the run itself failed" — the class name alone reads like a
    provider error. `test_worker_shutdown_cancellation_resolves_the_lane` pins the
    same escape's outcome; this one pins the sentence."""
    lane = worker_loop.run_until_complete(_lane())

    async def cancelled_turn(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", cancelled_turn)

    with pytest.raises(asyncio.CancelledError):
        agent_schedules.run_curator_now.run(str(lane["id"]))

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert row["last_run_error"].startswith("agent run aborted before it resolved")
    assert "CancelledError" in row["last_run_error"]
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []


def test_a_turn_that_fails_without_words_still_resolves_but_records_nothing(
    monkeypatch, lane_locks, worker_loop
):
    """PIN (not red first): today's asymmetry, written down rather than fixed here.

    The catchable path stores `str(e)`, so an exception that says nothing leaves an
    empty `last_run_error` even though the outcome resolved correctly; the escape
    guard above names the class for the same silence. Changing either string is
    outside this card — this test exists so that if one of them is ever unified, it
    is a decision and not a drift, and so nobody reads an empty error column as a
    run that never happened."""
    lane = worker_loop.run_until_complete(_lane())
    _capture_alerts(monkeypatch)
    # The beat's charge, so the refund below lands where the nightly path puts it.
    worker_loop.run_until_complete(agent_service.mark_run(lane["id"]))

    async def silent_turn(*args, **kwargs):
        raise RuntimeError()

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", silent_turn)
    agent_schedules.run_scheduled_agent.run(str(lane["id"]), "202611140300")

    row = worker_loop.run_until_complete(_row(lane["id"]))
    assert row["last_run_outcome"] == "failed"
    assert row["last_run_error"] == ""
    assert row["month_run_count"] == MONTH_COUNT
    assert _held_lane_locks(lane_locks) == []
